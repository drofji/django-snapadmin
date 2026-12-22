"""manage.py snapadmin_export (#33)."""

import sys
from io import StringIO

import pytest
from django.contrib.auth.models import Permission, User
from django.core.management import CommandError, call_command

from snapadmin.models import SnapExportJob
from tests.test_export_sources_start import MASKED, SOURCES

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def registry(settings, tmp_path):
    settings.SNAPADMIN_EXPORT_SOURCES = {
        **SOURCES,
        "lost": {**SOURCES["cust"], "model": "demo.Nope"},
    }
    settings.SNAPADMIN_MASKED_FIELDS = MASKED
    settings.SNAPADMIN_EXPORT_DIR = str(tmp_path / "jobs")


def run(*args):
    out = StringIO()
    call_command("snapadmin_export", *args, stdout=out)
    return out.getvalue()


def test_no_user_means_masked_and_works_with_export_disabled(customer, tmp_path, settings):
    settings.SNAPADMIN_EXPORT_ENABLED = False
    target = tmp_path / "out.csv"
    out = run("--model", "demo.Customer", "--output", str(target))
    assert str(target) in out
    assert "alice@example.com" not in target.read_text()
    assert SnapExportJob.objects.get().requested_by is None


def test_a_source_needs_no_model_and_takes_filters(customer, customer_inactive):
    out = run("--source", "cust", "--filters", '{"active": true}', "--format", "json")
    assert "1 rows" in out


def test_a_plain_source_needs_a_model(customer):
    with pytest.raises(CommandError, match="--model is required"):
        run("--source", "plain")
    assert "rows" in run("--source", "plain", "--model", "demo.Customer")


@pytest.mark.parametrize(
    ("args", "message"),
    [
        ((), "--model is required"),
        (("--source", "nope"), "Unknown export source"),
        (("--source", "lost"), "unknown model"),
        (("--model", "demo.Nope"), "Unknown model"),
        (("--model", "auth.User"), "Only SnapModel"),
        (("--source", "cust", "--model", "demo.Product"), "belongs to"),
        (("--model", "demo.Order"), "--tenant is required"),
        (("--model", "demo.Customer", "--tenant", "a"), "drop --tenant"),
        (("--model", "demo.Customer", "--filters", "{"), "not valid JSON"),
        (("--model", "demo.Customer", "--filters", "[1]"), "JSON object"),
        (("--model", "demo.Customer", "--user", "ghost"), "No user"),
        (("--model", "demo.Customer", "--background", "--output", "x"), "cannot be combined"),
        (("--model", "demo.Customer", "--filters", '{"nope": 1}'), "failed"),
    ],
)
def test_refusals(args, message):
    with pytest.raises(CommandError, match=message):
        run(*args)


def test_tenant_is_stamped(order):
    run("--model", "demo.Order", "--tenant", "other.com")
    job = SnapExportJob.objects.get()
    assert (job.tenant_id, job.processed_rows) == ("other.com", 0)


@pytest.mark.parametrize("args", [("--model", "demo.Customer"), ("--source", "cust")])
def test_user_permissions_are_checked(args, customer):
    user = User.objects.create_user("u")
    with pytest.raises(CommandError, match="permission"):
        run(*args, "--user", "u")
    user.user_permissions.add(Permission.objects.get(codename="view_customer"))
    run(*args, "--user", "u")
    assert SnapExportJob.objects.get().requested_by == user


def test_xlsx_without_openpyxl(monkeypatch):
    monkeypatch.setattr(
        "snapadmin.management.commands.snapadmin_export.xlsx_available", lambda: False
    )
    with pytest.raises(CommandError, match="xlsx"):
        run("--model", "demo.Customer", "--format", "xlsx")


def test_background_queues(monkeypatch, customer):
    from snapadmin import tasks

    queued = []
    monkeypatch.setattr(tasks.run_export, "delay", queued.append)
    run("--model", "demo.Customer", "--background")
    job = SnapExportJob.objects.get()
    assert queued == [str(job.pk)] and job.status == "pending"


def test_background_without_celery(monkeypatch):
    monkeypatch.setitem(sys.modules, "snapadmin.tasks", None)
    with pytest.raises(CommandError, match="Celery"):
        run("--model", "demo.Customer", "--background")
    assert not SnapExportJob.objects.exists()
