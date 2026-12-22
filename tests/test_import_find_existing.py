"""The ``find_existing`` duplicate hook of the import (#62)."""

import json
from functools import partial
from io import StringIO

import pytest
from django.core.management import CommandError, call_command

from demo.apps.shop.importers import find_product_by_name
from demo.apps.shop.models import Category, Order, Product
from snapadmin.importing import SnapImportError, run_import_job, start_import
from snapadmin.models import SnapImportJob
from snapadmin.tenancy import use_tenant

pytestmark = pytest.mark.django_db


def by_name(model, row):
    return model.objects.filter(name__iexact=row["name"]).first()


def other_hook(model, row):
    return None


def exploding(model, row):
    raise RuntimeError(f"secret {row['name']}")


def wrong_type(model, row):
    return "a row"


def unsaved(model, row):
    return model()


def mutating(model, row):
    row["name"] = "changed"


NOT_CALLABLE = 1


def _file(tmp_path, text="name,slug\nDesks,desks\n"):
    path = tmp_path / "in.csv"
    path.write_text(text, encoding="utf-8")
    return str(path)


def _run(path, hook, **options):
    job = start_import(Category, file_path=path, find_existing=hook, **options)
    summary = run_import_job(job, file_path=path, find_existing=hook)
    job.refresh_from_db()
    return job, summary


def _report(job):
    from snapadmin.importing import _report_path

    with open(_report_path(job), encoding="utf-8") as fh:
        return [json.loads(line) for line in fh]


@pytest.mark.parametrize(("conflict", "outcome"), [("skip", "skipped"), ("update", "updated")])
def test_match_follows_on_conflict(tmp_path, conflict, outcome):
    Category.objects.create(name="desks", slug="old")
    job, summary = _run(_file(tmp_path), by_name, on_conflict=conflict)
    assert summary[outcome] == 1
    assert job.find_existing == f"{__name__}.by_name"


def test_match_fails_by_default(tmp_path):
    row = Category.objects.create(name="desks", slug="old")
    job, _ = _run(_file(tmp_path), by_name)
    assert f"find_existing matched pk={row.pk}" in _report(job)[0]["errors"]["__all__"][0]


def test_no_match_creates_and_the_default_key_is_not_used(tmp_path):
    _, summary = _run(_file(tmp_path), other_hook)
    assert summary["created"] == 1


def test_hook_gets_a_copy(tmp_path):
    _run(_file(tmp_path), mutating)
    assert Category.objects.get().name == "Desks"


@pytest.mark.parametrize(
    ("hook", "message"),
    [
        (exploding, "find_existing raised RuntimeError."),
        (wrong_type, "must return a demo.Category"),
        (unsaved, "may not reach"),
    ],
)
def test_bad_hook_fails_the_row_without_leaking(tmp_path, hook, message):
    job, summary = _run(_file(tmp_path), hook)
    error = _report(job)[0]["errors"]["__all__"][0]
    assert summary["failed"] == 1 and message in error and "secret" not in error


def test_row_of_another_tenant_is_refused(tmp_path):
    with use_tenant("other"):
        hidden = Order.objects.create(total=1, tenant_id="other")
    path = _file(tmp_path, "total\n5\n")

    def hook(model, row):
        return hidden

    job = start_import(
        Order, file_path=path, find_existing=hook, on_conflict="update", tenant="mine"
    )
    summary = run_import_job(job, file_path=path, find_existing=hook)
    job.refresh_from_db()
    assert summary["failed"] == 1, summary
    assert "may not reach" in _report(job)[0]["errors"]["__all__"][0]
    with use_tenant("other"):
        assert Order.objects.get().total == 1


def test_hook_and_natural_key_exclude_each_other(tmp_path):
    path = _file(tmp_path)
    with pytest.raises(SnapImportError, match="not both"):
        start_import(Category, file_path=path, find_existing=by_name, natural_key="slug")
    job = start_import(Category, file_path=path, natural_key="slug")
    assert "not both" in run_import_job(job, file_path=path, find_existing=by_name)["errors"][0]


@pytest.mark.parametrize("passed", [None, other_hook])
def test_run_needs_the_recorded_hook(tmp_path, passed):
    path = _file(tmp_path)
    job = start_import(Category, file_path=path, find_existing=by_name)
    summary = run_import_job(job, file_path=path, find_existing=passed)
    assert "--find-existing" in summary["errors"][0]


def test_hook_passed_only_at_run_time_is_recorded(tmp_path):
    path = _file(tmp_path)
    job = start_import(Category, file_path=path)
    run_import_job(job, file_path=path, find_existing=other_hook)
    job.refresh_from_db()
    assert job.find_existing.endswith("other_hook")


def test_resume_rules(tmp_path):
    path = _file(tmp_path)
    job, _ = _run(path, by_name)
    SnapImportJob.objects.filter(pk=job.pk).update(status="failed")
    with pytest.raises(SnapImportError, match="Cannot resume with find_existing"):
        start_import(Category, file_path=path, resume=True, find_existing=other_hook)
    assert start_import(Category, file_path=path, resume=True).find_existing.endswith("by_name")
    resumed = start_import(Category, file_path=path, resume=True, find_existing=by_name)
    assert resumed.find_existing.endswith("by_name")


def test_job_run_without_a_hook_cannot_gain_one(tmp_path):
    path = _file(tmp_path)
    SnapImportJob.objects.create(
        app_label="demo", model="Category", source_name="in.csv", processed_rows=1
    )
    with pytest.raises(SnapImportError, match="its natural key"):
        start_import(Category, file_path=path, resume=True, find_existing=by_name)
    job = SnapImportJob.objects.get()
    job.status = "pending"
    job.save()
    summary = run_import_job(job, file_path=path, find_existing=by_name)
    assert "cannot be resumed with one" in summary["errors"][0]


def test_callable_without_a_qualname_is_named_by_its_type(tmp_path):
    job = start_import(Category, file_path=_file(tmp_path), find_existing=partial(by_name))
    assert job.find_existing == "functools.partial"


def test_demo_hook(tmp_path):
    product = Product.objects.create(name="Chair", price=1)
    assert find_product_by_name(Product, {"Name": " chair "}) == product
    assert find_product_by_name(Product, {"price": "1"}) is None


def _command(path, hook):
    call_command(
        "snapadmin_import",
        "--model=demo.Category",
        f"--file={path}",
        f"--find-existing={hook}",
        "--on-conflict=skip",
        stdout=StringIO(),
    )


def test_command_imports_the_hook(tmp_path):
    Category.objects.create(name="desks", slug="old")
    _command(_file(tmp_path), f"{__name__}.by_name")
    assert Category.objects.count() == 1


@pytest.mark.parametrize(
    ("hook", "message"),
    [("no.such.hook", "cannot be imported"), (f"{__name__}.NOT_CALLABLE", "not callable")],
)
def test_command_refuses_a_bad_path(tmp_path, hook, message):
    with pytest.raises(CommandError, match=message):
        _command(_file(tmp_path), hook)
