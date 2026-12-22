"""
tests/test_export_field_permissions.py — export files never carry a column the
requesting user may not read (``api_field_permissions``).
"""

from __future__ import annotations

from decimal import Decimal
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.test import override_settings

from demo.apps.shop.models import LegacyStockLevel
from snapadmin import exporting
from snapadmin.exporting import output_path, run_export_job
from snapadmin.models import SnapExportJob
from snapadmin.tenancy import use_tenant


@pytest.fixture(autouse=True)
def export_dir(tmp_path):
    with override_settings(SNAPADMIN_EXPORT_DIR=str(tmp_path)):
        yield


@pytest.fixture
def rows(db):
    for index in range(3):
        LegacyStockLevel.objects.create(
            sku=f"S{index}", warehouse="n", reorder_cost=Decimal("77.5")
        )


def _user(name, **kwargs):
    return get_user_model().objects.create_user(username=name, password="x", **kwargs)


def _job(user, **kwargs):
    return SnapExportJob.objects.create(
        app_label="demo", model="legacystocklevel", requested_by=user, **kwargs
    )


def _run(job):
    run_export_job(job.pk)
    job.refresh_from_db()
    return job


def _text(job):
    with open(output_path(job), encoding="utf-8-sig") as handle:
        return handle.read()


@pytest.mark.parametrize("export_format", ["csv", "json"])
def test_the_column_and_its_header_are_left_out(rows, export_format):
    fmt = "jsonl" if export_format == "json" else "csv"
    text = _text(_run(_job(_user("clerk"), export_format=fmt)))
    assert "S0" in text
    assert "reorder_cost" not in text and "77.5" not in text


@pytest.mark.parametrize("who", ["inactive", "gone"])
def test_fails_closed(rows, who):
    user = None if who == "gone" else _user("off", is_active=False, is_superuser=True)
    assert "reorder_cost" not in _text(_run(_job(user)))


def test_a_permitted_requester_gets_the_column(rows):
    assert "77.5" in _text(_run(_job(_user("boss", is_superuser=True))))


def test_permissions_are_read_at_run_time(rows):
    user = _user("boss", is_superuser=True)
    job = _job(user)
    user.is_superuser = False
    user.save()
    assert "77.5" not in _text(_run(job))


def test_every_column_hidden_is_an_error(rows):
    names = [f.name for f in LegacyStockLevel._meta.fields]
    rules = {name: {"read": "demo.view_stock_cost"} for name in names}
    with patch.object(LegacyStockLevel, "api_field_permissions", rules):
        job = _run(_job(_user("clerk")))
    assert job.status == SnapExportJob.Status.FAILED
    assert "api_field_permissions" in job.error


def test_a_subject_export_is_whole_or_fails(rows):
    job = _job(_user("clerk"))
    exporting._run_export_job(job.pk, use_tenant(None))
    job.refresh_from_db()
    assert job.status == SnapExportJob.Status.FAILED
    assert "reorder_cost" in job.error


def test_a_guarded_export_never_resumes_a_partial_file(rows, tmp_path):
    job = _job(_user("clerk"), cursor_pk="999999", cursor_bytes=5, processed_rows=2)
    (tmp_path / f"export_{job.pk}.csv").write_text("reorder_cost\n77.5\n")
    job = _run(job)
    assert job.processed_rows == 3
    assert "77.5" not in _text(job)


class _Source:
    """A custom source: a model column, a related path, and one of its own."""

    def __init__(self, job):
        pass

    def field_names(self):
        return ["sku", "reorder_cost", "note"]

    def count(self):
        return 1

    def iter_batches(self, *, cursor, chunk_size):
        yield [{"sku": "S0", "reorder_cost": "77.5", "note": "n"}], "1"


@pytest.mark.parametrize("model", ["legacystocklevel", "nothing"])
def test_custom_source(rows, model):
    with override_settings(SNAPADMIN_EXPORT_SOURCES={"c": _Source}):
        job = SnapExportJob.objects.create(
            app_label="demo", model=model, source="c", requested_by=_user("clerk")
        )
        text = _text(_run(job))
    assert ("77.5" in text) is (model == "nothing")
    assert "note" in text
