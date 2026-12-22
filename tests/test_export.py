"""
tests/test_export.py — async background export (issue #6)

Covers the SnapExportJob model (progress/ETA), the resumable/cancellable chunk
writer (snapadmin.exporting), and the /api/exports/ endpoints (create → poll →
download, cancel, permissions).
"""

import datetime
import json
import os
import sys
import tempfile
import uuid
from decimal import Decimal

import pytest
from django.core.files.base import ContentFile
from django.core.files.storage import FileSystemStorage, Storage
from django.test import override_settings
from django.utils import timezone
from rest_framework import serializers

from snapadmin import exporting
from snapadmin.models import SnapExportJob


# A FileSystemStorage rooted at a *different* directory than export_dir(), used
# to exercise the SNAPADMIN_EXPORT_STORAGE path: the worker publishes the finished
# working file into it and the download endpoint reads back through it — the
# split-deployment (worker-disk ≠ web-disk) scenario, emulated locally.
_ALT_STORAGE_DIR = tempfile.mkdtemp(prefix="snap-alt-export-")


class AltExportStorage(FileSystemStorage):
    def __init__(self, *args, **kwargs):
        kwargs.setdefault("location", _ALT_STORAGE_DIR)
        super().__init__(*args, **kwargs)


_NOPATH_STORAGE_DIR = tempfile.mkdtemp(prefix="snap-nopath-export-")


class NoPathExportStorage(Storage):
    """Emulates a remote backend (S3/GCS): no local ``path()``, only open/save.

    Composition rather than a ``FileSystemStorage`` subclass — ``path()`` is
    called from *within* ``FileSystemStorage``'s own ``_save``/``exists``
    machinery, so overriding it there to raise breaks construction. Here it
    delegates to a private inner ``FileSystemStorage`` for the actual I/O and
    only ``path()`` itself is unimplemented, forcing ``_publish``'s
    storage-agnostic upload branch (the one a real S3/GCS backend takes).
    """

    def __init__(self, *args, **kwargs):
        self._inner = FileSystemStorage(location=_NOPATH_STORAGE_DIR)
        super().__init__(*args, **kwargs)

    def _open(self, name, mode="rb"):
        return self._inner._open(name, mode)

    def _save(self, name, content):
        return self._inner._save(name, content)

    def exists(self, name: str) -> bool:
        return self._inner.exists(name)

    def delete(self, name: str) -> None:
        self._inner.delete(name)

    def get_available_name(self, name: str, max_length=None) -> str:
        return self._inner.get_available_name(name, max_length=max_length)

    def size(self, name: str) -> int:
        return self._inner.size(name)

    def url(self, name: str) -> str:
        return self._inner.url(name)

    def path(self, name: str) -> str:
        raise NotImplementedError("This backend does not support absolute paths.")


@pytest.fixture
def products(db):
    from demo.apps.shop.models import Product
    for i in range(5):
        Product.objects.create(name=f"P{i}", price=Decimal(i))
    return list(SnapExportJob.objects.none()) or None


def _job(**kw):
    defaults = dict(app_label="demo", model="Product", export_format="csv")
    defaults.update(kw)
    return SnapExportJob.objects.create(**defaults)


# ── model progress / ETA ─────────────────────────────────────────────────────

@pytest.mark.django_db
class TestJobModel:
    def test_progress_percent(self):
        job = _job(total_rows=200, processed_rows=50)
        assert job.progress_percent == 25

    def test_progress_zero_total(self):
        assert _job(total_rows=0).progress_percent == 0
        assert _job(total_rows=0, status="completed").progress_percent == 100

    def test_eta_none_until_processing(self):
        assert _job(status="pending").eta_seconds is None

    def test_eta_completed_is_zero(self):
        assert _job(status="completed").eta_seconds == 0

    def test_eta_estimated_while_processing(self):
        job = _job(status="processing", total_rows=100, processed_rows=25,
                   started_at=timezone.now() - timezone.timedelta(seconds=10))
        # 25 rows in 10s → 2.5 rows/s → 75 remaining ≈ 30s
        assert job.eta_seconds == 30

    def test_target_model(self):
        from demo.apps.shop.models import Product
        assert _job().target_model() is Product

    def test_is_finished(self):
        assert _job(status="completed").is_finished is True
        assert _job(status="processing").is_finished is False

    def test_str(self):
        assert "demo.Product" in str(_job(total_rows=3, processed_rows=1))

    def test_eta_none_when_no_elapsed(self):
        # started_at in the future → elapsed <= 0 → rate 0 → ETA not computable.
        job = _job(status="processing", total_rows=100, processed_rows=10,
                   started_at=timezone.now() + timezone.timedelta(seconds=60))
        assert job.eta_seconds is None


# ── chunk writer ─────────────────────────────────────────────────────────────

@pytest.mark.django_db
class TestRunExportJob:
    def test_csv_export(self, products):
        job = _job(export_format="csv")
        exporting.run_export_job(job.pk)
        job.refresh_from_db()
        assert job.status == "completed"
        assert job.total_rows == 5 and job.processed_rows == 5
        text = open(exporting.output_path(job)).read()
        assert text.startswith("id,")  # header
        assert text.count("\n") == 6   # header + 5 rows

    @pytest.mark.parametrize("hostile", ["=HYPERLINK(\"http://x\",\"y\")", "+1+1", "-2+3", "@SUM(A1)", "\t=1+1"])
    def test_csv_cell_opening_with_a_formula_trigger_is_neutralised(self, db, hostile):
        """Regression (#QA1d, CWE-1236): the CSV writer wrote user text raw, so a
        value like ``=HYPERLINK(…)`` became a live formula in whichever
        spreadsheet opened the export. The XLSX writer already pinned such cells
        to text; the CSV writer now prefixes a ``'``, the OWASP neutralisation."""
        import csv
        import io

        from demo.apps.shop.models import AuditLog

        AuditLog.objects.create(action=hostile, user_email="a@example.com")
        job = _job(model="AuditLog", export_format="csv")

        exporting.run_export_job(job.pk)

        records = list(csv.reader(io.StringIO(open(exporting.output_path(job), newline="").read())))
        assert records[1][records[0].index("action")] == "'" + hostile

    def test_json_export_keeps_formula_shaped_text_verbatim(self, db):
        from demo.apps.shop.models import AuditLog

        AuditLog.objects.create(action="=1+1", user_email="a@example.com")
        job = _job(model="AuditLog", export_format="json")

        exporting.run_export_job(job.pk)

        line = open(exporting.output_path(job)).read().splitlines()[0]
        assert json.loads(line)["action"] == "=1+1"

    def test_json_export(self, products):
        job = _job(export_format="json")
        exporting.run_export_job(job.pk)
        job.refresh_from_db()
        lines = open(exporting.output_path(job)).read().strip().splitlines()
        assert len(lines) == 5
        assert json.loads(lines[0])["name"] == "P0"

    @override_settings(SNAPADMIN_EXPORT_CHUNK_SIZE=2)
    def test_chunked_still_complete(self, products):
        job = _job()
        exporting.run_export_job(job.pk)
        job.refresh_from_db()
        assert job.processed_rows == 5 and job.status == "completed"

    def test_filters_applied(self, products):
        job = _job(filters={"name": "P1"})
        exporting.run_export_job(job.pk)
        job.refresh_from_db()
        assert job.total_rows == 1
        assert open(exporting.output_path(job)).read().count("\n") == 2  # header + 1

    def test_precancelled_job_noop(self, products):
        job = _job(status="cancelled")
        exporting.run_export_job(job.pk)
        job.refresh_from_db()
        assert job.status == "cancelled"
        assert not os.path.exists(exporting.output_path(job))

    @override_settings(SNAPADMIN_EXPORT_CHUNK_SIZE=2)
    def test_cancel_between_chunks_stops(self, products, monkeypatch):
        job = _job()
        real_refresh = SnapExportJob.refresh_from_db
        state = {"n": 0}

        def refresh(self, *a, **k):
            real_refresh(self, *a, **k)
            state["n"] += 1
            if state["n"] == 2:  # flip to cancelled before the 2nd chunk
                SnapExportJob.objects.filter(pk=self.pk).update(status="cancelled")
                real_refresh(self, *a, **k)

        monkeypatch.setattr(SnapExportJob, "refresh_from_db", refresh)
        exporting.run_export_job(job.pk)
        job.refresh_from_db()
        assert job.status == "cancelled"
        assert job.processed_rows < 5  # stopped early

    @override_settings(SNAPADMIN_EXPORT_CHUNK_SIZE=2)
    def test_resume_appends_from_cursor(self, products):
        # A clean resume: a fresh partial run is interrupted, then re-dispatched.
        # It must continue from cursor_pk (append), not rewrite the header.
        job = _job(export_format="csv")
        real_refresh = SnapExportJob.refresh_from_db
        state = {"n": 0}

        def refresh(self, *a, **k):
            real_refresh(self, *a, **k)
            state["n"] += 1
            if state["n"] == 2:  # cancel just before the 2nd chunk
                SnapExportJob.objects.filter(pk=self.pk).update(status="cancelled")
                real_refresh(self, *a, **k)

        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(SnapExportJob, "refresh_from_db", refresh)
            exporting.run_export_job(job.pk)   # writes chunk 1, then stops
        job.refresh_from_db()
        assert job.status == "cancelled" and job.processed_rows == 2
        assert job.cursor_pk and int(job.cursor_pk) > 0

        # Operator retry: reset to pending and re-run — it resumes, not restarts.
        SnapExportJob.objects.filter(pk=job.pk).update(status="pending")
        exporting.run_export_job(job.pk)
        job.refresh_from_db()
        assert job.status == "completed" and job.processed_rows == 5
        lines = open(exporting.output_path(job)).read().strip().splitlines()
        assert len(lines) == 6                          # header + 5 data rows
        assert lines[0].startswith("id,")               # header written once…
        assert not any(l.startswith("id,category") for l in lines[1:])  # …not repeated

    @override_settings(SNAPADMIN_EXPORT_CHUNK_SIZE=2)
    def test_crash_between_flush_and_checkpoint_no_duplicate(self, products):
        # Torn write: bytes for the 2nd chunk are flushed to the file but the
        # (cursor_pk, cursor_bytes) checkpoint save never lands. On resume the
        # uncheckpointed tail must be discarded — no duplicated rows.
        job = _job(export_format="csv")
        real_save = SnapExportJob.save
        state = {"checkpoints": 0}

        def failing_save(self, *a, **k):
            fields = k.get("update_fields") or []
            if "cursor_pk" in fields:
                state["checkpoints"] += 1
                if state["checkpoints"] == 2:  # crash on the 2nd chunk's checkpoint
                    raise RuntimeError("crash after fsync, before checkpoint")
            return real_save(self, *a, **k)

        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(SnapExportJob, "save", failing_save)
            exporting.run_export_job(job.pk)   # crashes inside _run → marked failed
        job.refresh_from_db()
        assert job.status == "failed"
        # File holds header + 4 flushed rows, but cursor only reached row 2.
        assert job.processed_rows == 2

        # Operator retry (failed is claimable): resume must not duplicate.
        exporting.run_export_job(job.pk)
        job.refresh_from_db()
        assert job.status == "completed" and job.processed_rows == 5
        lines = open(exporting.output_path(job)).read().strip().splitlines()
        data_rows = lines[1:]
        assert len(data_rows) == 5                       # exactly 5, no dups
        assert len(set(data_rows)) == 5

    @override_settings(SNAPADMIN_EXPORT_CHUNK_SIZE=2)
    def test_json_crash_between_flush_and_checkpoint_resumes_without_duplicates(self, products):
        """#EXT2j — the ``json`` format (NDJSON, one object per line) resumes
        too: after a torn write and a retry every line must still parse on its
        own — a half-written line surviving the truncation would not — and
        every row must be there exactly once."""
        import json

        job = _job(export_format="json")
        real_save = SnapExportJob.save
        state = {"checkpoints": 0}

        def failing_save(self, *a, **k):
            fields = k.get("update_fields") or []
            if "cursor_pk" in fields:
                state["checkpoints"] += 1
                if state["checkpoints"] == 2:
                    raise RuntimeError("crash after fsync, before checkpoint")
            return real_save(self, *a, **k)

        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(SnapExportJob, "save", failing_save)
            exporting.run_export_job(job.pk)
        job.refresh_from_db()
        assert job.status == "failed"
        assert job.processed_rows == 2

        exporting.run_export_job(job.pk)
        job.refresh_from_db()
        assert job.status == "completed" and job.processed_rows == 5
        with open(exporting.output_path(job)) as handle:
            rows = [json.loads(line) for line in handle.read().splitlines()]
        assert len(rows) == 5
        assert len({row["id"] for row in rows}) == 5

    @override_settings(SNAPADMIN_EXPORT_CHUNK_SIZE=2)
    def test_crash_before_first_checkpoint_discards_stale_partial(self, products):
        # Crash before *any* checkpoint ever lands: the local working file has
        # a header (and maybe a first chunk) flushed to it, but cursor_pk is
        # still blank in the DB. On retry there is nothing to resume from, so
        # the stale partial must be discarded and the export restarted clean.
        job = _job(export_format="csv")
        real_save = SnapExportJob.save

        def failing_save(self, *a, **k):
            fields = k.get("update_fields") or []
            if "cursor_pk" in fields:
                raise RuntimeError("crash before the very first checkpoint")
            return real_save(self, *a, **k)

        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(SnapExportJob, "save", failing_save)
            exporting.run_export_job(job.pk)
        job.refresh_from_db()
        assert job.status == "failed" and job.cursor_pk == ""
        assert os.path.exists(exporting.output_path(job))  # stale header on disk

        exporting.run_export_job(job.pk)  # retry: must discard the stale file
        job.refresh_from_db()
        assert job.status == "completed" and job.processed_rows == 5
        lines = open(exporting.output_path(job)).read().strip().splitlines()
        assert len(lines) == 6 and len(set(lines[1:])) == 5

    def test_resume_with_missing_local_file_restarts_clean(self, products):
        # Cross-node / ephemeral-storage retry: cursor_pk is set in the DB from
        # a prior attempt, but the local working file it refers to does not
        # exist on *this* worker (different node, wiped ephemeral volume, ...).
        # Blindly trusting the stale cursor while opening a fresh ("wb") file
        # would silently skip every row up to that cursor — a corrupted export
        # reported as "completed". It must instead restart from scratch.
        job = _job(export_format="csv")
        exporting.run_export_job(job.pk)
        job.refresh_from_db()
        assert job.status == "completed" and job.processed_rows == 5
        stale_cursor = job.cursor_pk
        assert stale_cursor and int(stale_cursor) > 0

        # Simulate landing on a worker with no local copy of the working file,
        # while the DB still remembers a cursor from the "other" worker.
        os.remove(exporting.output_path(job))
        SnapExportJob.objects.filter(pk=job.pk).update(status="pending")

        exporting.run_export_job(job.pk)
        job.refresh_from_db()
        assert job.status == "completed"
        lines = open(exporting.output_path(job)).read().strip().splitlines()
        data_rows = lines[1:]
        # All 5 rows present exactly once — nothing skipped because of the
        # stale cursor, nothing duplicated.
        assert len(data_rows) == 5
        names = sorted(r.split(",")[2] for r in data_rows)
        assert names == ["P0", "P1", "P2", "P3", "P4"]

    @override_settings(SNAPADMIN_EXPORT_STORAGE="tests.test_export.AltExportStorage")
    def test_republish_overwrites_stale_copy_in_storage(self, products):
        # A job re-dispatched after already completing (e.g. an operator retry
        # racing a late redelivery) republishes into the configured storage,
        # which already holds the file from the first run — it must overwrite
        # the stale copy rather than erroring or leaving two versions behind.
        job = _job(export_format="csv")
        exporting.run_export_job(job.pk)
        job.refresh_from_db()
        assert job.status == "completed"

        SnapExportJob.objects.filter(pk=job.pk).update(status="pending")
        exporting.run_export_job(job.pk)  # re-publishes over the existing copy
        job.refresh_from_db()
        assert job.status == "completed"
        storage = exporting.get_export_storage()
        with storage.open(exporting.export_file_name(job), "rb") as fh:
            assert fh.read().count(b"\n") == 6

    def test_already_processing_job_is_not_double_run(self, products):
        # Single-flight: a job another worker already holds (processing) is left
        # untouched — no file written, no progress.
        job = _job(status="processing")
        exporting.run_export_job(job.pk)
        job.refresh_from_db()
        assert job.status == "processing" and job.processed_rows == 0
        assert not os.path.exists(exporting.output_path(job))

    def test_completed_job_is_not_rerun(self, products):
        job = _job(status="completed", processed_rows=5, total_rows=5)
        exporting.run_export_job(job.pk)
        job.refresh_from_db()
        assert job.status == "completed" and job.processed_rows == 5

    def test_missing_job_is_a_noop(self, db):
        from structlog.testing import capture_logs

        from snapadmin.models import SnapExportJob

        missing = uuid.uuid4()
        with capture_logs() as emitted:
            exporting.run_export_job(missing)

        assert [(e["event"], e["job"]) for e in emitted] == [("snapadmin.export.skipped", str(missing))]
        assert not SnapExportJob.objects.exists()  # no such job → returns quietly

    @override_settings(SNAPADMIN_EXPORT_CHUNK_SIZE=2)
    def test_concurrent_second_call_is_rejected(self, products):
        # A second dispatch fires mid-run (job already processing). Its atomic
        # claim loses, so it bails without interleaving writes into the file.
        job = _job()
        real_refresh = SnapExportJob.refresh_from_db
        state = {"reentered": False}

        def refresh(self, *a, **k):
            real_refresh(self, *a, **k)
            if not state["reentered"]:
                state["reentered"] = True
                exporting.run_export_job(self.pk)  # rejected: status is processing

        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(SnapExportJob, "refresh_from_db", refresh)
            exporting.run_export_job(job.pk)
        job.refresh_from_db()
        assert state["reentered"] and job.status == "completed"
        lines = open(exporting.output_path(job)).read().strip().splitlines()
        assert len(lines) == 6  # header + 5 rows, not corrupted/duplicated

    @override_settings(SNAPADMIN_EXPORT_CHUNK_SIZE=2)
    def test_pk_cursor_survives_concurrent_delete(self, products):
        # Delete an already-exported row (pk below the cursor) between chunks.
        # A pk__gt cursor must not let the OFFSET drift and skip a later row.
        from demo.apps.shop.models import Product
        job = _job()
        exported_names: set[str] = set()
        real_refresh = SnapExportJob.refresh_from_db
        state = {"n": 0}

        def refresh(self, *a, **k):
            real_refresh(self, *a, **k)
            state["n"] += 1
            if state["n"] == 2:  # after chunk 1 (P0, P1) is written
                Product.objects.filter(name="P0").delete()

        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(SnapExportJob, "refresh_from_db", refresh)
            exporting.run_export_job(job.pk)
        job.refresh_from_db()
        assert job.status == "completed"
        rows = open(exporting.output_path(job)).read().strip().splitlines()[1:]
        names = sorted(r.split(",")[2] for r in rows)
        # Every remaining row exported exactly once — nothing skipped by the
        # delete of P0 (which an OFFSET slice would have dropped P2 for).
        assert names == ["P0", "P1", "P2", "P3", "P4"]

    @override_settings(SNAPADMIN_EXPORT_STORAGE="tests.test_export.AltExportStorage")
    def test_export_publishes_to_configured_storage(self, products):
        # The finished file is published into the configured storage, not just
        # left on the worker's local disk.
        job = _job(export_format="csv")
        exporting.run_export_job(job.pk)
        job.refresh_from_db()
        assert job.status == "completed"
        storage = exporting.get_export_storage()
        name = exporting.export_file_name(job)
        assert storage.exists(name)
        with storage.open(name, "rb") as fh:
            body = fh.read()
        assert body.startswith(b"id,") and body.count(b"\n") == 6

    @override_settings(SNAPADMIN_EXPORT_STORAGE="tests.test_export.NoPathExportStorage")
    def test_export_publishes_to_pathless_storage(self, products):
        # A backend without a local path (S3/GCS-like) still round-trips.
        job = _job(export_format="csv")
        exporting.run_export_job(job.pk)
        job.refresh_from_db()
        assert job.status == "completed"
        storage = exporting.get_export_storage()
        with storage.open(exporting.export_file_name(job), "rb") as fh:
            assert fh.read().startswith(b"id,")

    @override_settings(SNAPADMIN_EXPORT_CHUNK_SIZE=2)
    def test_rows_deleted_mid_run_stops_cleanly(self, products, monkeypatch):
        # Concurrent deletion after the row count: the next slice comes back
        # empty and the writer breaks out rather than looping forever.
        from demo.apps.shop.models import Product
        job = _job()
        real_refresh = SnapExportJob.refresh_from_db

        def refresh(self, *a, **k):
            real_refresh(self, *a, **k)
            Product.objects.exclude(name__in=["P0", "P1"]).delete()

        monkeypatch.setattr(SnapExportJob, "refresh_from_db", refresh)
        exporting.run_export_job(job.pk)
        job.refresh_from_db()
        assert job.status == "completed"
        assert job.processed_rows == 2  # only the first chunk survived

    def test_failure_marks_failed(self, products, monkeypatch):
        job = _job()

        def boom(self):
            raise RuntimeError("disk full")
        monkeypatch.setattr("snapadmin.exporting._run", boom)
        exporting.run_export_job(job.pk)
        job.refresh_from_db()
        assert job.status == "failed"
        assert "disk full" in job.error


# ── XLSX export (#PROP2) ─────────────────────────────────────────────────────

def _load_sheet(job):
    """Read the workbook an XLSX job produced back as a list of row tuples."""
    from openpyxl import load_workbook

    workbook = load_workbook(exporting.output_path(job))
    return list(workbook["Export"].iter_rows(values_only=True))


@pytest.mark.django_db
class TestXlsxWriter:
    """The container-format writer: round-trip, value coercion, no resume."""

    def test_xlsx_export_round_trips(self, products):
        from demo.apps.shop.models import Product

        job = _job(export_format="xlsx")
        exporting.run_export_job(job.pk)
        job.refresh_from_db()
        assert job.status == "completed"
        assert job.total_rows == 5 and job.processed_rows == 5

        rows = _load_sheet(job)
        assert rows[0] == tuple(f.name for f in Product._meta.fields)  # header
        assert len(rows) == 6                                          # header + 5 rows
        assert [r[rows[0].index("name")] for r in rows[1:]] == ["P0", "P1", "P2", "P3", "P4"]

    def test_typed_values_stay_typed(self, products):
        """A spreadsheet's whole point: numbers arrive as numbers, not strings."""
        job = _job(export_format="xlsx")
        exporting.run_export_job(job.pk)
        rows = _load_sheet(job)
        header = rows[0]
        first = rows[1]
        assert first[header.index("price")] == 0            # a number Excel can sum
        assert first[header.index("available")] is True     # a boolean, not "True"
        assert isinstance(first[header.index("id")], int)

    def test_aware_datetime_is_written_as_a_date(self, db):
        # Excel has no timezones; an aware datetime must be localised and stripped
        # rather than exported as a string (or blowing up the whole sheet).
        from demo.apps.shop.models import AuditLog

        entry = AuditLog.objects.create(action="login", user_email="a@example.com")
        job = _job(model="AuditLog", export_format="xlsx")
        exporting.run_export_job(job.pk)
        job.refresh_from_db()
        assert job.status == "completed"

        entry.refresh_from_db()
        rows = _load_sheet(job)
        written = rows[1][rows[0].index("created_at")]
        assert isinstance(written, datetime.datetime) and written.tzinfo is None
        # Excel stores a datetime as a float serial, so compare to the second.
        expected = timezone.localtime(entry.created_at).replace(tzinfo=None, microsecond=0)
        assert written.replace(microsecond=0) == expected

    def test_leading_equals_is_text_not_a_formula(self, db):
        # Formula injection: a row whose text starts with "=" must land in the
        # sheet as characters, not as something Excel evaluates when opened.
        from demo.apps.shop.models import AuditLog
        from openpyxl import load_workbook

        AuditLog.objects.create(action="=1+1", user_email="a@example.com")
        job = _job(model="AuditLog", export_format="xlsx")
        exporting.run_export_job(job.pk)

        sheet = load_workbook(exporting.output_path(job))["Export"]
        header = [c.value for c in next(sheet.iter_rows())]
        cell = list(sheet.iter_rows())[1][header.index("action")]
        assert cell.value == "=1+1"
        assert cell.data_type == "s"   # string, not "f" (formula)

    @override_settings(SNAPADMIN_EXPORT_CHUNK_SIZE=2)
    def test_chunked_workbook_is_complete(self, products):
        job = _job(export_format="xlsx")
        exporting.run_export_job(job.pk)
        job.refresh_from_db()
        assert job.status == "completed" and job.processed_rows == 5
        assert len(_load_sheet(job)) == 6

    @override_settings(SNAPADMIN_EXPORT_CHUNK_SIZE=2)
    def test_cancelled_xlsx_leaves_no_partial_file(self, products):
        # A half-written workbook is a corrupt zip, not a shorter export — so a
        # cancelled XLSX job publishes nothing at all (a cancelled CSV keeps its
        # rows). openpyxl's spool must not be left behind either.
        job = _job(export_format="xlsx")
        real_refresh = SnapExportJob.refresh_from_db
        state = {"n": 0}

        def refresh(self, *a, **k):
            real_refresh(self, *a, **k)
            state["n"] += 1
            if state["n"] == 2:
                SnapExportJob.objects.filter(pk=self.pk).update(status="cancelled")
                real_refresh(self, *a, **k)

        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(SnapExportJob, "refresh_from_db", refresh)
            spools = _capture_spools(mp)
            exporting.run_export_job(job.pk)

        job.refresh_from_db()
        assert job.status == "cancelled"
        assert not os.path.exists(exporting.output_path(job))
        assert spools and not any(os.path.exists(p) for p in spools)

    @override_settings(SNAPADMIN_EXPORT_CHUNK_SIZE=2)
    def test_retry_restarts_instead_of_resuming(self, products):
        # cursor_pk is still checkpointed for progress, but a container format
        # cannot be appended to: the retry must re-export from the first row and
        # produce exactly five rows, not nine.
        job = _job(export_format="xlsx")
        real_save = SnapExportJob.save
        state = {"checkpoints": 0}

        def failing_save(self, *a, **k):
            fields = k.get("update_fields") or []
            if "cursor_pk" in fields:
                state["checkpoints"] += 1
                if state["checkpoints"] == 2:
                    raise RuntimeError("crash mid-workbook")
            return real_save(self, *a, **k)

        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(SnapExportJob, "save", failing_save)
            exporting.run_export_job(job.pk)
        job.refresh_from_db()
        assert job.status == "failed" and job.cursor_pk

        exporting.run_export_job(job.pk)          # claimable again (failed)
        job.refresh_from_db()
        assert job.status == "completed" and job.processed_rows == 5
        rows = _load_sheet(job)
        assert len(rows) == 6
        assert len({r[rows[0].index("name")] for r in rows[1:]}) == 5   # no duplicates

    def test_stale_workbook_is_replaced_on_rerun(self, products):
        # os.replace() finalisation: a re-dispatched job overwrites the previous
        # workbook in place rather than appending to or erroring on it.
        job = _job(export_format="xlsx")
        exporting.run_export_job(job.pk)
        SnapExportJob.objects.filter(pk=job.pk).update(status="pending")
        exporting.run_export_job(job.pk)
        job.refresh_from_db()
        assert job.status == "completed"
        assert len(_load_sheet(job)) == 6

    def test_missing_openpyxl_fails_the_job_with_a_pointed_error(self, products, monkeypatch):
        # The optional extra is absent: the job must fail with an instruction,
        # not a raw ModuleNotFoundError out of a Celery worker.
        monkeypatch.setitem(sys.modules, "openpyxl", None)
        job = _job(export_format="xlsx")
        exporting.run_export_job(job.pk)
        job.refresh_from_db()
        assert job.status == "failed"
        assert "django-snapadmin[xlsx]" in job.error

    def test_xlsx_available_reflects_the_extra(self, monkeypatch):
        assert exporting.xlsx_available() is True
        monkeypatch.setitem(sys.modules, "openpyxl", None)
        assert exporting.xlsx_available() is False


def _capture_spools(mp):
    """Record every temp file openpyxl's write-only worksheet opens for a spool."""
    from openpyxl.worksheet import _writer as openpyxl_writer

    seen: list[str] = []
    real_create = openpyxl_writer.create_temporary_file

    def spy(*args, **kwargs):
        path = real_create(*args, **kwargs)
        seen.append(path)
        return path

    mp.setattr(openpyxl_writer, "create_temporary_file", spy)
    return seen


class TestXlsxValueCoercion:
    """Unit coverage of the cell coercion — openpyxl accepts very little."""

    def test_native_scalars_pass_through(self):
        for value in (None, 3, 4.5, True, Decimal("1.25"), datetime.date(2026, 1, 2),
                      datetime.timedelta(seconds=90)):
            assert exporting._xlsx_value(value) is value

    def test_naive_datetime_and_time_pass_through(self):
        naive_dt = datetime.datetime(2026, 1, 2, 3, 4)
        naive_time = datetime.time(3, 4)
        assert exporting._xlsx_value(naive_dt) is naive_dt
        assert exporting._xlsx_value(naive_time) is naive_time

    def test_aware_datetime_is_localised_and_stripped(self):
        aware = datetime.datetime(2026, 1, 2, 3, 4, tzinfo=datetime.timezone.utc)
        converted = exporting._xlsx_value(aware)
        assert converted.tzinfo is None
        assert converted == timezone.localtime(aware).replace(tzinfo=None)

    def test_aware_time_only_loses_its_tzinfo(self):
        # A bare time has no date to convert against, so there is nothing to
        # localise — but Excel still rejects the tzinfo.
        aware = datetime.time(3, 4, tzinfo=datetime.timezone.utc)
        assert exporting._xlsx_value(aware) == datetime.time(3, 4)

    def test_unsupported_types_become_text(self):
        value = uuid.uuid4()
        assert exporting._xlsx_value(value) == str(value)
        assert exporting._xlsx_value({"a": 1}) == "{'a': 1}"

    def test_control_characters_are_stripped(self):
        # openpyxl raises IllegalCharacterError on these, which would kill the
        # sheet's row generator — one bad byte must not fail the whole export.
        assert exporting._xlsx_value("we\x07ird\x00") == "weird"

    def test_overlong_text_is_clamped_to_excels_limit(self):
        assert len(exporting._xlsx_value("x" * 50000)) == exporting.XLSX_MAX_CELL_CHARS

    def test_cell_wraps_only_formula_text(self):
        from openpyxl import Workbook
        from openpyxl.cell import WriteOnlyCell

        sheet = Workbook(write_only=True).create_sheet(title="Export")
        assert exporting._xlsx_cell(sheet, WriteOnlyCell, "plain") == "plain"
        assert exporting._xlsx_cell(sheet, WriteOnlyCell, 7) == 7
        cell = exporting._xlsx_cell(sheet, WriteOnlyCell, "=1+1")
        assert cell.value == "=1+1" and cell.data_type == "s"


@pytest.mark.django_db
class TestXlsxExportApi:
    def test_create_and_download_xlsx(self, auth_client, products):
        r = auth_client.post("/api/exports/", {"app_label": "demo", "model": "Product",
                                               "export_format": "xlsx"}, format="json")
        assert r.status_code == 201, r.content
        data = r.json()
        assert data["status"] == "completed" and data["processed_rows"] == 5

        download = auth_client.get(f"/api/exports/{data['id']}/download/")
        assert download.status_code == 200
        assert download["Content-Type"] == (
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        )
        body = b"".join(download.streaming_content)
        assert body.startswith(b"PK")  # a workbook is a zip archive

    def test_xlsx_rejected_without_the_extra(self, auth_client, products, monkeypatch):
        # Better a 400 naming the extra than a 201 for a job that can only fail.
        monkeypatch.setitem(sys.modules, "openpyxl", None)
        r = auth_client.post("/api/exports/", {"app_label": "demo", "model": "Product",
                                               "export_format": "xlsx"}, format="json")
        assert r.status_code == 400
        assert "django-snapadmin[xlsx]" in str(r.json())
        assert not SnapExportJob.objects.exists()

    def test_unknown_format_downloads_as_binary(self, auth_client, products):
        # A row whose format this build no longer knows (written by an older
        # release) must not be served mislabelled as text.
        job = _job(status="completed", file_name="legacy.bin")
        SnapExportJob.objects.filter(pk=job.pk).update(export_format="parquet")
        path = exporting.output_path(job)
        with open(path, "wb") as fh:
            fh.write(b"whatever")
        try:
            r = auth_client.get(f"/api/exports/{job.pk}/download/")
            assert r.status_code == 200
            assert r["Content-Type"] == "application/octet-stream"
        finally:
            os.remove(path)


# ── PII masking (#SEC6) ──────────────────────────────────────────────────────

@pytest.mark.django_db
class TestExportMasksPii:
    CUST = {"demo.Customer": ["email", "first_name"]}

    @staticmethod
    def _seed_customer():
        from demo.apps.shop.models import Customer
        Customer.objects.create(
            first_name="Alice", last_name="Smith", email="alice@example.com",
            origin="status_a", active=True,
        )

    @staticmethod
    def _first_row(job):
        line = open(exporting.output_path(job)).read().strip().splitlines()[0]
        return json.loads(line)

    @override_settings(SNAPADMIN_MASKED_FIELDS=CUST)
    def test_masks_for_unprivileged_requester(self, regular_user):
        self._seed_customer()
        job = SnapExportJob.objects.create(
            app_label="demo", model="Customer", export_format="json", requested_by=regular_user,
        )
        exporting.run_export_job(job.pk)
        job.refresh_from_db()
        assert job.status == "completed"
        row = self._first_row(job)
        assert row["email"] == "a***@example.com"
        assert row["first_name"] == "*****"  # "Alice" (5 chars) fully starred
        assert row["last_name"] == "Smith"  # not masked

    @override_settings(SNAPADMIN_MASKED_FIELDS=CUST)
    def test_raw_for_privileged_requester(self, admin_user):
        self._seed_customer()
        job = SnapExportJob.objects.create(
            app_label="demo", model="Customer", export_format="json", requested_by=admin_user,
        )
        exporting.run_export_job(job.pk)
        row = self._first_row(job)
        assert row["email"] == "alice@example.com"
        assert row["first_name"] == "Alice"

    @override_settings(SNAPADMIN_MASKED_FIELDS=CUST)
    def test_no_requester_masks_fail_closed(self):
        # requested_by can be None (never set, or SET_NULL after the user was
        # deleted) — must default to masked, not raw.
        self._seed_customer()
        job = SnapExportJob.objects.create(
            app_label="demo", model="Customer", export_format="json", requested_by=None,
        )
        exporting.run_export_job(job.pk)
        row = self._first_row(job)
        assert row["email"] == "a***@example.com"

    def test_unconfigured_model_untouched(self, regular_user):
        self._seed_customer()
        job = SnapExportJob.objects.create(
            app_label="demo", model="Customer", export_format="json", requested_by=regular_user,
        )
        exporting.run_export_job(job.pk)
        row = self._first_row(job)
        assert row["email"] == "alice@example.com"  # no SNAPADMIN_MASKED_FIELDS set


# ── config helpers ───────────────────────────────────────────────────────────

class TestConfig:
    def test_enabled_default(self):
        assert exporting.export_enabled() is True

    @override_settings(SNAPADMIN_EXPORT_ENABLED=False)
    def test_disabled(self):
        assert exporting.export_enabled() is False

    @override_settings(SNAPADMIN_EXPORT_CHUNK_SIZE=0)
    def test_chunk_size_min_one(self):
        assert exporting.export_chunk_size() == 1

    def test_export_dir_defaults_under_base_dir_never_media_root(self, tmp_path):
        with override_settings(
            SNAPADMIN_EXPORT_DIR="", BASE_DIR=tmp_path, MEDIA_ROOT=str(tmp_path / "media")
        ):
            path = exporting.export_dir()
        assert path == str(tmp_path / "snapadmin_exports")
        assert os.stat(path).st_mode & 0o777 == 0o700

    def test_default_storage_is_local_filesystem(self):
        storage = exporting.get_export_storage()
        assert isinstance(storage, FileSystemStorage)
        assert os.path.abspath(storage.location) == os.path.abspath(exporting.export_dir())

    @override_settings(SNAPADMIN_EXPORT_STORAGE="tests.test_export.AltExportStorage")
    def test_configured_storage_class_is_used(self):
        assert isinstance(exporting.get_export_storage(), AltExportStorage)

    def test_configured_storage_accepts_a_class_object(self):
        with override_settings(SNAPADMIN_EXPORT_STORAGE=AltExportStorage):
            assert isinstance(exporting.get_export_storage(), AltExportStorage)


# ── model-view permission gate ───────────────────────────────────────────────

@pytest.mark.django_db
class TestCanView:
    def test_denied_for_user_without_permission(self, db, regular_user):
        from rest_framework.test import APIClient
        from snapadmin.models import APIToken
        token = APIToken.create_for_user(regular_user, "Reg")
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Token {token.token_key}")
        r = client.post("/api/exports/", {"app_label": "demo", "model": "Product"}, format="json")
        assert r.status_code == 400  # no demo.view_product permission

    def test_can_view_session_user(self, admin_user, regular_user):
        from types import SimpleNamespace
        from snapadmin.api.exports import _can_view
        # Non-token request (session/JWT): falls back to Django model perms.
        assert _can_view(SimpleNamespace(auth=None, user=admin_user), "demo", "Product") is True
        assert _can_view(SimpleNamespace(auth=None, user=regular_user), "demo", "Product") is False

    def test_can_view_anonymous(self):
        from types import SimpleNamespace
        from django.contrib.auth.models import AnonymousUser
        from snapadmin.api.exports import _can_view
        assert _can_view(SimpleNamespace(auth=None, user=AnonymousUser()), "demo", "Product") is False


# ── API ──────────────────────────────────────────────────────────────────────

@pytest.mark.django_db
class TestExportApi:
    def test_create_runs_and_completes_eagerly(self, auth_client, products):
        r = auth_client.post("/api/exports/", {"app_label": "demo", "model": "Product",
                                               "export_format": "csv"}, format="json")
        assert r.status_code == 201, r.content
        data = r.json()
        assert data["status"] == "completed"       # eager Celery ran it inline
        assert data["processed_rows"] == 5
        assert data["progress_percent"] == 100
        assert data["download_url"].endswith(f"/api/exports/{data['id']}/download/")

    def test_retrieve_progress(self, auth_client, products):
        create = auth_client.post("/api/exports/", {"app_label": "demo", "model": "Product"},
                                  format="json").json()
        r = auth_client.get(f"/api/exports/{create['id']}/")
        assert r.status_code == 200
        assert r.json()["status"] == "completed"

    def test_download_finished(self, auth_client, products):
        job_id = auth_client.post("/api/exports/", {"app_label": "demo", "model": "Product"},
                                  format="json").json()["id"]
        r = auth_client.get(f"/api/exports/{job_id}/download/")
        assert r.status_code == 200
        body = b"".join(r.streaming_content)
        assert body.startswith(b"id,")

    @override_settings(SNAPADMIN_EXPORT_STORAGE="tests.test_export.AltExportStorage")
    def test_download_reads_through_configured_storage(self, auth_client, products):
        # Round-trip: the worker publishes to the configured storage and the
        # download endpoint serves it back through the same abstraction.
        job_id = auth_client.post("/api/exports/", {"app_label": "demo", "model": "Product"},
                                  format="json").json()["id"]
        r = auth_client.get(f"/api/exports/{job_id}/download/")
        assert r.status_code == 200
        assert b"".join(r.streaming_content).startswith(b"id,")

    def test_download_not_ready(self, auth_client, products):
        job = _job(status="processing")
        r = auth_client.get(f"/api/exports/{job.pk}/download/")
        assert r.status_code == 409

    def test_download_file_gone(self, auth_client, products):
        job = _job(status="completed", file_name="missing.csv")
        r = auth_client.get(f"/api/exports/{job.pk}/download/")
        assert r.status_code == 410

    def test_cancel_pending(self, auth_client, products):
        job = _job(status="pending")
        r = auth_client.post(f"/api/exports/{job.pk}/cancel/")
        assert r.status_code == 200
        job.refresh_from_db()
        assert job.status == "cancelled"

    def test_cancel_finished_conflict(self, auth_client, products):
        job = _job(status="completed")
        r = auth_client.post(f"/api/exports/{job.pk}/cancel/")
        assert r.status_code == 409

    def test_unknown_model_rejected(self, auth_client):
        r = auth_client.post("/api/exports/", {"app_label": "demo", "model": "Nope"}, format="json")
        assert r.status_code == 400

    def test_non_snapmodel_rejected(self, auth_client):
        r = auth_client.post("/api/exports/", {"app_label": "auth", "model": "User"}, format="json")
        assert r.status_code == 400

    @override_settings(SNAPADMIN_EXPORT_ENABLED=False)
    def test_disabled_returns_403(self, auth_client, products):
        r = auth_client.post("/api/exports/", {"app_label": "demo", "model": "Product"}, format="json")
        assert r.status_code == 403

    def test_jobs_are_private(self, db, regular_user):
        # A non-superuser only sees their own jobs. (auth_client's token belongs
        # to a superuser, who sees all — so use a regular user's token here.)
        from rest_framework.test import APIClient
        from snapadmin.models import APIToken
        token = APIToken.create_for_user(regular_user, "Reg")
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Token {token.token_key}")
        other = _job(status="completed")  # requested_by=None → not theirs
        assert client.get(f"/api/exports/{other.pk}/").status_code == 404

    def test_anon_denied(self, anon_client):
        r = anon_client.post("/api/exports/", {"app_label": "demo", "model": "Product"}, format="json")
        assert r.status_code in (401, 403)


# ── filters allowlist (#SEC5) ────────────────────────────────────────────────

class TestAllowedFiltersForModel:
    """Unit coverage of the own-field/lookup allowlist dispatch."""

    def test_own_fields_only(self):
        from demo.apps.shop.models import Product
        from snapadmin.api.exports import _allowed_filters_for_model
        allowed = _allowed_filters_for_model(Product)
        # Relations requiring a join are never allowlisted.
        assert "tags" not in allowed
        assert "orderitem" not in allowed
        # FK is only reachable via its "<name>_id" column, not the relation name.
        assert "category" not in allowed
        assert allowed["category_id"] == {"exact", "in"}

    def test_text_field_lookups(self):
        from demo.apps.shop.models import Product
        from snapadmin.api.exports import _allowed_filters_for_model
        assert _allowed_filters_for_model(Product)["name"] == {"exact", "in", "icontains"}

    def test_boolean_field_lookups(self):
        from demo.apps.shop.models import Product
        from snapadmin.api.exports import _allowed_filters_for_model
        assert _allowed_filters_for_model(Product)["available"] == {"exact"}

    def test_numeric_field_lookups(self):
        from demo.apps.shop.models import Product
        from snapadmin.api.exports import _allowed_filters_for_model
        assert _allowed_filters_for_model(Product)["price"] == {"exact", "in", "gte", "lte"}

    def test_datetime_field_lookups(self):
        from demo.apps.shop.models import Order
        from snapadmin.api.exports import _allowed_filters_for_model
        assert _allowed_filters_for_model(Order)["created_at"] == {"exact", "in", "gte", "lte"}

    def test_uuid_field_lookups(self):
        from demo.apps.shop.models import Showcase
        from snapadmin.api.exports import _allowed_filters_for_model
        assert _allowed_filters_for_model(Showcase)["uuid_field"] == {"exact", "in"}


class TestValidateExportFilters:
    """Unit coverage of the key/lookup rejection logic."""

    def test_relation_traversal_rejected(self):
        from demo.apps.shop.models import Order
        from snapadmin.api.exports import _validate_export_filters
        with pytest.raises(serializers.ValidationError) as exc:
            _validate_export_filters(Order, {"customer__email": "x"})
        assert "customer__email" in str(exc.value)

    def test_unknown_field_rejected(self):
        from demo.apps.shop.models import Product
        from snapadmin.api.exports import _validate_export_filters
        with pytest.raises(serializers.ValidationError) as exc:
            _validate_export_filters(Product, {"nonexistent_field": "x"})
        assert "nonexistent_field" in str(exc.value)

    def test_disallowed_lookup_rejected(self):
        from demo.apps.shop.models import Product
        from snapadmin.api.exports import _validate_export_filters
        with pytest.raises(serializers.ValidationError) as exc:
            _validate_export_filters(Product, {"name__gte": "x"})
        assert "name__gte" in str(exc.value)

    def test_valid_filters_pass(self):
        from demo.apps.shop.models import Product
        from snapadmin.api.exports import _validate_export_filters
        _validate_export_filters(
            Product, {"name__icontains": "P", "price__gte": "1", "available": True,
                      "category_id": 1},
        )  # must not raise

    def test_masked_field_rejected(self):
        # #SEC6: an otherwise-allowed filter on a masked field is still an
        # oracle (job.total_rows leaks a match/no-match) — reject it too.
        from demo.apps.shop.models import Product
        from snapadmin.api.exports import _validate_export_filters
        with pytest.raises(serializers.ValidationError) as exc:
            _validate_export_filters(Product, {"name": "x"}, {"name"})
        assert "name" in str(exc.value)

    def test_masked_field_empty_set_is_a_noop(self):
        from demo.apps.shop.models import Product
        from snapadmin.api.exports import _validate_export_filters
        _validate_export_filters(Product, {"name": "x"})  # default masked_fields=frozenset()


@pytest.mark.django_db
class TestExportFilterValidationApi:
    """POST /api/exports/ end-to-end filter allowlist enforcement."""

    @pytest.mark.parametrize(
        "hostile_filters, expected_message",
        [
            # Regression (#QA1d fuzzing): a list passed the key allowlist — its
            # elements were read as keys — and the job then failed in the worker.
            (["name"], "must be a JSON object"),
            # Regression: non-string keys crashed validation with a 500.
            ([1, 2], "must be a JSON object"),
            ("name", "must be a JSON object"),
            (5, "must be a JSON object"),
            # A nested object is not a value any allowed lookup takes.
            ({"name": {"$ne": "x"}}, "filters['name'] must be a string, number, boolean or null"),
            ({"price__gte": [1, 2]}, "filters['price__gte'] must be a string, number, boolean or null"),
            # "__in" takes a list; a string would silently match its characters.
            ({"name__in": "abc"}, "filters['name__in'] must be a list"),
            ({"name__in": ["a", {"b": 1}]}, "filters['name__in'] must be a list of strings, numbers, booleans or nulls"),
        ],
    )
    def test_a_malformed_filters_payload_is_a_400_naming_the_problem(
        self, auth_client, products, hostile_filters, expected_message
    ):
        r = auth_client.post(
            "/api/exports/",
            {"app_label": "demo", "model": "Product", "filters": hostile_filters},
            format="json",
        )

        assert r.status_code == 400
        [message] = r.json()["filters"]
        assert expected_message in message
        assert SnapExportJob.objects.count() == 0

    def test_an_in_lookup_with_a_list_of_scalars_is_accepted(self, auth_client, products):
        r = auth_client.post(
            "/api/exports/",
            {"app_label": "demo", "model": "Product", "filters": {"name__in": ["P1", "P2"]}},
            format="json",
        )

        assert r.status_code == 201

    def test_relation_traversal_rejected(self, auth_client, products):
        from demo.apps.shop.models import Category
        Category.objects.create(name="C1", slug="c1")
        r = auth_client.post(
            "/api/exports/",
            {"app_label": "demo", "model": "Product", "filters": {"category__name": "C1"}},
            format="json",
        )
        assert r.status_code == 400
        assert "category__name" in str(r.json())

    def test_a_rejected_key_is_reported_against_filters_by_its_repr(self, auth_client, products):
        """Regression (#QA1d fuzzing): the allowlist error came back under
        ``non_field_errors`` while every other filters error named ``filters``,
        and an empty key rendered as "Invalid filter key(s): ." — nothing."""
        r = auth_client.post(
            "/api/exports/",
            {"app_label": "demo", "model": "Product", "filters": {"": 1, "tags__name": "x"}},
            format="json",
        )

        assert r.status_code == 400
        [message] = r.json()["filters"]
        assert message.startswith("Invalid filter key(s): '', 'tags__name'.")

    def test_m2m_relation_rejected(self, auth_client, products):
        r = auth_client.post(
            "/api/exports/",
            {"app_label": "demo", "model": "Product", "filters": {"tags__name": "x"}},
            format="json",
        )
        assert r.status_code == 400
        assert "tags__name" in str(r.json())

    @override_settings(SNAPADMIN_MASKED_FIELDS={"demo.Product": ["name"]})
    def test_masked_field_rejected_for_unprivileged(self, regular_user, products):
        from django.contrib.auth.models import Permission
        from django.contrib.auth import get_user_model
        from snapadmin.models import APIToken
        from rest_framework.test import APIClient
        regular_user.user_permissions.add(Permission.objects.get(codename="view_product"))
        fresh = get_user_model().objects.get(pk=regular_user.pk)
        client = APIClient()
        client.credentials(
            HTTP_AUTHORIZATION=f"Token {APIToken.create_for_user(fresh, 'Reg').token_key}"
        )
        r = client.post(
            "/api/exports/",
            {"app_label": "demo", "model": "Product", "filters": {"name": "P1"}},
            format="json",
        )
        assert r.status_code == 400
        assert "name" in str(r.json())

    @override_settings(SNAPADMIN_MASKED_FIELDS={"demo.Product": ["name"]})
    def test_masked_field_still_applies_for_privileged(self, auth_client, products):
        # auth_client's token belongs to a superuser (PII-privileged).
        r = auth_client.post(
            "/api/exports/",
            {"app_label": "demo", "model": "Product", "filters": {"name": "P1"}},
            format="json",
        )
        assert r.status_code == 201

    def test_unknown_field_rejected(self, auth_client, products):
        r = auth_client.post(
            "/api/exports/",
            {"app_label": "demo", "model": "Product", "filters": {"nonexistent_field": "x"}},
            format="json",
        )
        assert r.status_code == 400
        assert "nonexistent_field" in str(r.json())

    def test_disallowed_lookup_rejected(self, auth_client, products):
        r = auth_client.post(
            "/api/exports/",
            {"app_label": "demo", "model": "Product", "filters": {"price__icontains": "1"}},
            format="json",
        )
        assert r.status_code == 400
        assert "price__icontains" in str(r.json())

    def test_valid_char_filter_applied(self, auth_client, products):
        r = auth_client.post(
            "/api/exports/",
            {"app_label": "demo", "model": "Product", "filters": {"name__icontains": "P1"}},
            format="json",
        )
        assert r.status_code == 201, r.content
        assert r.json()["processed_rows"] == 1

    def test_valid_number_filter_applied(self, auth_client, products):
        r = auth_client.post(
            "/api/exports/",
            {"app_label": "demo", "model": "Product", "filters": {"price__gte": "3"}},
            format="json",
        )
        assert r.status_code == 201, r.content
        assert r.json()["processed_rows"] == 2  # price 3 and 4

    def test_valid_boolean_filter_applied(self, auth_client, products):
        r = auth_client.post(
            "/api/exports/",
            {"app_label": "demo", "model": "Product", "filters": {"available": True}},
            format="json",
        )
        assert r.status_code == 201, r.content
        assert r.json()["processed_rows"] == 5  # all products default available=True

    def test_valid_fk_id_filter_applied(self, auth_client):
        from demo.apps.shop.models import Customer, Order
        from tests.conftest import DEFAULT_TEST_TENANT
        # Order is tenant-scoped (#FUT1) — auth_client authenticates as
        # admin_user, which demo/core/tenancy.py's resolver maps to
        # DEFAULT_TEST_TENANT via its email domain; the export job only
        # sees rows stamped with that same tenant.
        c1 = Customer.objects.create(first_name="A", last_name="A", email="a@example.com")
        c2 = Customer.objects.create(first_name="B", last_name="B", email="b@example.com")
        Order.objects.create(customer=c1, total="10.00", tenant_id=DEFAULT_TEST_TENANT)
        Order.objects.create(customer=c1, total="20.00", tenant_id=DEFAULT_TEST_TENANT)
        Order.objects.create(customer=c2, total="30.00", tenant_id=DEFAULT_TEST_TENANT)
        r = auth_client.post(
            "/api/exports/",
            {"app_label": "demo", "model": "Order", "filters": {"customer_id": c1.pk}},
            format="json",
        )
        assert r.status_code == 201, r.content
        assert r.json()["processed_rows"] == 2

    def test_valid_date_filter_applied(self, auth_client):
        from demo.apps.shop.models import Customer, Order
        from tests.conftest import DEFAULT_TEST_TENANT
        customer = Customer.objects.create(first_name="A", last_name="A", email="a@example.com")
        Order.objects.create(customer=customer, total="10.00", tenant_id=DEFAULT_TEST_TENANT)
        cutoff = (timezone.now() - timezone.timedelta(days=1)).isoformat()
        r = auth_client.post(
            "/api/exports/",
            {"app_label": "demo", "model": "Order", "filters": {"created_at__gte": cutoff}},
            format="json",
        )
        assert r.status_code == 201, r.content
        assert r.json()["processed_rows"] == 1


# ── tenant assignment on export job creation (#FUT1b) ────────────────────────

@pytest.mark.django_db
class TestExportJobTenantAssignment:
    def test_create_with_no_tenant_bound_is_refused(self, customer):
        from django.contrib.auth import get_user_model
        from django.contrib.auth.models import Permission
        from rest_framework.test import APIClient
        from snapadmin.models import APIToken

        # No email -> demo/core/tenancy.py's resolver resolves no tenant.
        # Granted view_order so the request reaches ExportJobViewSet.create()
        # far enough to hit its own tenant check, not an unrelated 403.
        from demo.apps.shop.models import Order
        Order.objects.create(customer=customer, total="1.00", tenant_id="acme")
        user = get_user_model().objects.create_user(username="notenant2", password="x")
        user.user_permissions.add(Permission.objects.get(codename="view_order"))
        token = APIToken.create_for_user(user, "NoTenant")
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Token {token.token_key}")

        r = client.post(
            "/api/exports/", {"app_label": "demo", "model": "Order"}, format="json",
        )
        assert r.status_code == 403
        assert "tenant-scoped" in str(r.json())


# ── #FEAT10: pluggable export row sources ────────────────────────────────────

@pytest.mark.django_db
class TestPluggableExportSources:
    def _products(self, n=5):
        from demo.apps.shop.models import Product
        return [Product.objects.create(name=f"P{i}", price=Decimal(i)) for i in range(n)]

    def test_blank_source_uses_default_orm_source(self):
        from snapadmin.exporting import _DefaultOrmSource, get_export_source
        job = _job(source="")
        assert isinstance(get_export_source(job), _DefaultOrmSource)

    def test_registered_source_is_resolved(self):
        from demo.apps.shop.export_sources import ProductCatalogSource
        from snapadmin.exporting import get_export_source
        job = _job(source="product_catalog")
        assert isinstance(get_export_source(job), ProductCatalogSource)

    def test_unknown_source_fails_the_job_not_the_worker(self):
        job = _job(source="does_not_exist")
        exporting.run_export_job(job.pk)          # must not raise
        job.refresh_from_db()
        assert job.status == "failed"
        assert "does_not_exist" in job.error

    def test_custom_source_csv_document_shape(self):
        self._products(5)
        job = _job(source="product_catalog", export_format="csv")
        exporting.run_export_job(job.pk)
        job.refresh_from_db()
        assert job.status == "completed"
        assert job.total_rows == 5
        lines = open(exporting.output_path(job)).read().strip().splitlines()
        assert lines[0] == "id,catalog_line"          # custom header, not the model columns
        assert any("P0 ($0.00)" in line for line in lines[1:])
        assert len(lines) == 6                         # header + 5 catalogue rows

    def test_custom_source_json_document_shape(self):
        self._products(3)
        job = _job(source="product_catalog", export_format="json")
        exporting.run_export_job(job.pk)
        rows = [json.loads(line) for line in
                open(exporting.output_path(job)).read().strip().splitlines()]
        assert len(rows) == 3
        assert set(rows[0]) == {"id", "catalog_line"}

    def test_custom_source_honours_filters(self):
        products = self._products(5)
        job = _job(source="product_catalog", export_format="json",
                   filters={"pk": products[2].pk})
        exporting.run_export_job(job.pk)
        rows = [json.loads(line) for line in
                open(exporting.output_path(job)).read().strip().splitlines()]
        assert len(rows) == 1
        assert rows[0]["id"] == products[2].pk

    @override_settings(SNAPADMIN_EXPORT_CHUNK_SIZE=2)
    def test_custom_source_resumes_from_cursor(self, monkeypatch):
        self._products(5)
        job = _job(source="product_catalog", export_format="csv")

        # Interrupt after the first checkpoint save (chunk of 2 written).
        real_save = SnapExportJob.save
        calls = {"n": 0}

        def stop_after_first_checkpoint(self, *a, **kw):
            fields = kw.get("update_fields") or []
            real_save(self, *a, **kw)
            if "cursor_pk" in fields:
                calls["n"] += 1
                if calls["n"] == 1:
                    raise RuntimeError("boom")

        monkeypatch.setattr(SnapExportJob, "save", stop_after_first_checkpoint)
        exporting.run_export_job(job.pk)             # crashes → failed
        job.refresh_from_db()
        assert job.status == "failed"
        assert int(job.cursor_pk) > 0

        monkeypatch.setattr(SnapExportJob, "save", real_save)
        exporting.run_export_job(job.pk)             # resumes, does not restart
        job.refresh_from_db()
        assert job.status == "completed"
        lines = open(exporting.output_path(job)).read().strip().splitlines()
        assert lines[0] == "id,catalog_line"         # header written exactly once
        assert len(lines) == 6                        # no duplicated rows on resume


# ── retention purge (#RET2b) ─────────────────────────────────────────────────

class _FailingDeleteStorage:
    """Wraps a real storage but fails on ``delete()`` of a named file — used to
    exercise the "storage failure is reported, row kept" branch of the export
    retention purge without touching a real filesystem's permissions."""

    def __init__(self, inner, *, fails_on: str):
        self._inner = inner
        self._fails_on = fails_on

    def exists(self, name):
        return self._inner.exists(name)

    def delete(self, name):
        if name == self._fails_on:
            raise OSError("disk full")
        self._inner.delete(name)

    def listdir(self, path):
        return self._inner.listdir(path)

    def get_modified_time(self, name):
        return self._inner.get_modified_time(name)

    def path(self, name):
        return self._inner.path(name)


class _OrphanSweepStorage:
    """Wraps a real storage, overriding just the calls the orphan sweep makes
    — used to exercise its defensive branches (an unsupported listdir/
    get_modified_time, a naive modified time, a delete failure) without a
    real filesystem/backend that actually misbehaves that way.

    Every override is scoped to a single ``target`` filename and falls
    through to the real storage for everything else — the export dir is a
    session-wide shared directory (see settings_test.py), so an unscoped
    override would also misreport every leftover file another test in the
    session happened to leave behind.
    """

    def __init__(self, inner, *, target=None, listdir_error=None, modified_time=None,
                 modified_time_error=None, fails_on=None):
        self._inner = inner
        self._target = target
        self._listdir_error = listdir_error
        self._modified_time = modified_time
        self._modified_time_error = modified_time_error
        self._fails_on = fails_on

    def exists(self, name):
        return self._inner.exists(name)

    def delete(self, name):
        if name == self._fails_on:
            raise OSError("disk full")
        self._inner.delete(name)

    def listdir(self, path):
        if self._listdir_error:
            raise self._listdir_error
        return self._inner.listdir(path)

    def get_modified_time(self, name):
        if name == self._target:
            if self._modified_time_error:
                raise self._modified_time_error
            if self._modified_time is not None:
                return self._modified_time
        return self._inner.get_modified_time(name)

    def path(self, name):
        return self._inner.path(name)


@pytest.mark.django_db
class TestExportRetentionConfig:
    def test_disabled_by_default(self):
        assert exporting.export_retention_days() is None

    @override_settings(SNAPADMIN_EXPORT_RETENTION_DAYS=30)
    def test_enabled_when_set(self):
        assert exporting.export_retention_days() == 30

    @override_settings(SNAPADMIN_EXPORT_RETENTION_DAYS=0)
    def test_zero_is_disabled(self):
        assert exporting.export_retention_days() is None

    @override_settings(SNAPADMIN_EXPORT_RETENTION_DAYS="")
    def test_blank_is_disabled(self):
        assert exporting.export_retention_days() is None


@pytest.mark.django_db
class TestPurgeExpiredExportJobs:
    @pytest.fixture(autouse=True)
    def _clean_export_dir(self):
        """SNAPADMIN_EXPORT_DIR is one session-wide directory (settings_test.py)
        shared by every export test — a plain-file leftover from an unrelated
        test elsewhere in the file (its owning SnapExportJob row rolled back
        with the test transaction, but the file itself is not transactional)
        would otherwise read as a false orphan here. Start every test in this
        class from an empty directory rather than relying on cleanup elsewhere.
        """
        storage = exporting.get_export_storage()
        _, files = storage.listdir("")
        for name in files:
            storage.delete(name)
        yield

    def _old_job(self, days_old, **kw):
        defaults = dict(status=SnapExportJob.Status.COMPLETED)
        defaults.update(kw)
        job = _job(**defaults)
        SnapExportJob.objects.filter(pk=job.pk).update(
            finished_at=timezone.now() - datetime.timedelta(days=days_old)
        )
        job.refresh_from_db()
        return job

    def test_disabled_returns_not_enabled(self):
        result = exporting.purge_expired_export_jobs()
        assert result == {
            "enabled": False, "jobs_deleted": {}, "files_deleted": 0,
            "orphan_files_deleted": 0, "failed": [],
        }

    @override_settings(SNAPADMIN_EXPORT_RETENTION_DAYS=30)
    def test_deletes_finished_job_and_its_file(self):
        job = self._old_job(31, file_name="old_export.csv")
        storage = exporting.get_export_storage()
        storage.save("old_export.csv", ContentFile(b"a,b\n1,2\n"))

        result = exporting.purge_expired_export_jobs()

        assert result["enabled"] is True
        assert result["jobs_deleted"]["SnapExportJob"] == 1
        assert result["files_deleted"] == 1
        assert result["failed"] == []
        assert not SnapExportJob.objects.filter(pk=job.pk).exists()
        assert not storage.exists("old_export.csv")

    @override_settings(SNAPADMIN_EXPORT_RETENTION_DAYS=30)
    def test_keeps_recent_job(self):
        job = _job(status=SnapExportJob.Status.COMPLETED, file_name="recent.csv")
        exporting.purge_expired_export_jobs()
        assert SnapExportJob.objects.filter(pk=job.pk).exists()

    @override_settings(SNAPADMIN_EXPORT_RETENTION_DAYS=30)
    def test_pending_job_is_never_swept(self):
        job = _job(status=SnapExportJob.Status.PENDING)
        exporting.purge_expired_export_jobs()
        assert SnapExportJob.objects.filter(pk=job.pk).exists()

    @override_settings(SNAPADMIN_EXPORT_RETENTION_DAYS=30)
    def test_missing_file_is_not_a_failure(self):
        # A completed job whose file was already removed some other way
        # must not block the row purge — "already gone" is success, not error.
        job = self._old_job(31, file_name="already_gone.csv")
        result = exporting.purge_expired_export_jobs()
        assert result["failed"] == []
        assert not SnapExportJob.objects.filter(pk=job.pk).exists()

    @override_settings(SNAPADMIN_EXPORT_RETENTION_DAYS=30)
    def test_cancelled_job_with_partial_file_is_purged(self):
        job = self._old_job(31, status=SnapExportJob.Status.CANCELLED, file_name="partial.csv")
        storage = exporting.get_export_storage()
        storage.save("partial.csv", ContentFile(b"partial rows\n"))

        result = exporting.purge_expired_export_jobs()

        assert result["jobs_deleted"]["SnapExportJob"] == 1
        assert not storage.exists("partial.csv")
        assert not SnapExportJob.objects.filter(pk=job.pk).exists()

    @override_settings(SNAPADMIN_EXPORT_RETENTION_DAYS=30)
    def test_storage_failure_is_reported_and_row_kept(self, monkeypatch):
        job = self._old_job(31, file_name="boom.csv")
        real_storage = exporting.get_export_storage()
        real_storage.save("boom.csv", ContentFile(b"x"))
        failing = _FailingDeleteStorage(real_storage, fails_on="boom.csv")
        monkeypatch.setattr(exporting, "get_export_storage", lambda: failing)

        result = exporting.purge_expired_export_jobs()

        assert result["failed"]
        assert "boom.csv" in result["failed"][0]
        # Kept intact — files-before-rows means a file failure must not
        # orphan the row from the file name it still needs on the retry.
        assert SnapExportJob.objects.filter(pk=job.pk).exists()

    @override_settings(SNAPADMIN_EXPORT_RETENTION_DAYS=30)
    def test_dry_run_touches_nothing(self):
        job = self._old_job(31, file_name="preview.csv")
        storage = exporting.get_export_storage()
        storage.save("preview.csv", ContentFile(b"x"))

        result = exporting.purge_expired_export_jobs(dry_run=True)

        assert result["jobs_deleted"]["SnapExportJob"] == 1
        assert SnapExportJob.objects.filter(pk=job.pk).exists()
        assert storage.exists("preview.csv")

    @override_settings(SNAPADMIN_EXPORT_RETENTION_DAYS=30)
    def test_deletes_finished_reindex_jobs(self):
        from snapadmin.models import SnapReindexJob
        job = SnapReindexJob.objects.create(
            app_label="demo", model="Product", status=SnapReindexJob.Status.COMPLETED,
        )
        SnapReindexJob.objects.filter(pk=job.pk).update(
            finished_at=timezone.now() - datetime.timedelta(days=31)
        )

        result = exporting.purge_expired_export_jobs()

        assert result["jobs_deleted"]["SnapReindexJob"] == 1
        assert not SnapReindexJob.objects.filter(pk=job.pk).exists()

    @override_settings(SNAPADMIN_EXPORT_RETENTION_DAYS=30)
    def test_keeps_recent_reindex_job(self):
        from snapadmin.models import SnapReindexJob
        job = SnapReindexJob.objects.create(
            app_label="demo", model="Product", status=SnapReindexJob.Status.COMPLETED,
        )
        exporting.purge_expired_export_jobs()
        assert SnapReindexJob.objects.filter(pk=job.pk).exists()

    @override_settings(SNAPADMIN_EXPORT_RETENTION_DAYS=30)
    def test_orphan_file_with_no_job_row_is_swept(self):
        storage = exporting.get_export_storage()
        storage.save("orphan.csv", ContentFile(b"x"))
        old_time = (timezone.now() - datetime.timedelta(days=31)).timestamp()
        os.utime(storage.path("orphan.csv"), (old_time, old_time))

        result = exporting.purge_expired_export_jobs()

        assert result["orphan_files_deleted"] == 1
        assert not storage.exists("orphan.csv")

    @override_settings(SNAPADMIN_EXPORT_RETENTION_DAYS=30)
    def test_recent_orphan_file_is_kept(self):
        storage = exporting.get_export_storage()
        storage.save("recent_orphan.csv", ContentFile(b"x"))

        result = exporting.purge_expired_export_jobs()

        assert result["orphan_files_deleted"] == 0
        assert storage.exists("recent_orphan.csv")

    @override_settings(SNAPADMIN_EXPORT_RETENTION_DAYS=30)
    def test_file_named_by_a_kept_job_is_not_an_orphan(self):
        # A recent job's file must never be swept by the orphan pass just
        # because that job isn't old enough for the row-retention pass.
        job = _job(status=SnapExportJob.Status.COMPLETED, file_name="kept.csv")
        storage = exporting.get_export_storage()
        storage.save("kept.csv", ContentFile(b"x"))
        old_time = (timezone.now() - datetime.timedelta(days=31)).timestamp()
        os.utime(storage.path("kept.csv"), (old_time, old_time))

        result = exporting.purge_expired_export_jobs()

        assert result["orphan_files_deleted"] == 0
        assert storage.exists("kept.csv")
        assert SnapExportJob.objects.filter(pk=job.pk).exists()

    @override_settings(SNAPADMIN_EXPORT_RETENTION_DAYS=30)
    def test_orphan_dry_run_counts_without_deleting(self, monkeypatch):
        storage = exporting.get_export_storage()
        storage.save("orphan_preview.csv", ContentFile(b"x"))
        old_time = (timezone.now() - datetime.timedelta(days=31)).timestamp()
        os.utime(storage.path("orphan_preview.csv"), (old_time, old_time))

        result = exporting.purge_expired_export_jobs(dry_run=True)

        assert result["orphan_files_deleted"] == 1
        assert storage.exists("orphan_preview.csv")

    @override_settings(SNAPADMIN_EXPORT_RETENTION_DAYS=30)
    def test_listdir_not_implemented_is_not_fatal(self, monkeypatch):
        real_storage = exporting.get_export_storage()
        wrapped = _OrphanSweepStorage(real_storage, listdir_error=NotImplementedError())
        # (listdir_error is not per-file, so no target is needed here.)
        monkeypatch.setattr(exporting, "get_export_storage", lambda: wrapped)

        result = exporting.purge_expired_export_jobs()  # must not raise

        assert result["orphan_files_deleted"] == 0

    @override_settings(SNAPADMIN_EXPORT_RETENTION_DAYS=30)
    def test_unreadable_modified_time_skips_the_file(self, monkeypatch):
        real_storage = exporting.get_export_storage()
        real_storage.save("weird.csv", ContentFile(b"x"))
        wrapped = _OrphanSweepStorage(real_storage, target="weird.csv",
                                       modified_time_error=OSError("no stat"))
        monkeypatch.setattr(exporting, "get_export_storage", lambda: wrapped)

        result = exporting.purge_expired_export_jobs()  # must not raise

        assert result["orphan_files_deleted"] == 0
        assert real_storage.exists("weird.csv")

    @override_settings(SNAPADMIN_EXPORT_RETENTION_DAYS=30)
    def test_naive_modified_time_is_made_aware(self, monkeypatch):
        real_storage = exporting.get_export_storage()
        real_storage.save("naive.csv", ContentFile(b"x"))
        naive_old = datetime.datetime.now() - datetime.timedelta(days=31)
        assert timezone.is_naive(naive_old)
        wrapped = _OrphanSweepStorage(real_storage, target="naive.csv", modified_time=naive_old)
        monkeypatch.setattr(exporting, "get_export_storage", lambda: wrapped)

        result = exporting.purge_expired_export_jobs()

        assert result["orphan_files_deleted"] == 1
        assert not real_storage.exists("naive.csv")

    @override_settings(SNAPADMIN_EXPORT_RETENTION_DAYS=30)
    def test_orphan_delete_failure_is_reported(self, monkeypatch):
        real_storage = exporting.get_export_storage()
        real_storage.save("orphan_boom.csv", ContentFile(b"x"))
        old_time = (timezone.now() - datetime.timedelta(days=31)).timestamp()
        os.utime(real_storage.path("orphan_boom.csv"), (old_time, old_time))
        wrapped = _OrphanSweepStorage(real_storage, fails_on="orphan_boom.csv")
        monkeypatch.setattr(exporting, "get_export_storage", lambda: wrapped)

        result = exporting.purge_expired_export_jobs()

        assert result["orphan_files_deleted"] == 0
        assert result["failed"]
        assert "orphan_boom.csv" in result["failed"][0]
        assert real_storage.exists("orphan_boom.csv")


@pytest.mark.django_db
class TestExportCancelStampsFinishedAt:
    """The cancel action must stamp finished_at so a cancelled job (which can
    leave a real partial file on disk) is reachable by the retention purge."""

    def test_cancel_sets_finished_at(self, auth_client):
        job = _job(status=SnapExportJob.Status.PENDING)
        r = auth_client.post(f"/api/exports/{job.pk}/cancel/")
        assert r.status_code == 200
        job.refresh_from_db()
        assert job.status == SnapExportJob.Status.CANCELLED
        assert job.finished_at is not None
