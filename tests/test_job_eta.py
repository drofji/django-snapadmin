"""
tests/test_job_eta.py — the ETA from the recent progress window (#41).
"""

from datetime import timedelta
from io import StringIO

import pytest
from django.utils import timezone

from snapadmin import exporting
from snapadmin.api.exports import ExportJobSerializer
from snapadmin.models import SnapExportJob

pytestmark = pytest.mark.django_db


@pytest.fixture
def clock(monkeypatch):
    moment = [timezone.now()]
    monkeypatch.setattr(timezone, "now", lambda: moment[0])

    def tick(seconds):
        moment[0] += timedelta(seconds=seconds)

    return tick


def job(**values):
    values = {"total_rows": 1000, "status": "processing", **values}
    return SnapExportJob.objects.create(app_label="demo", model="product", **values)


def report(running, rows):
    running.processed_rows = rows
    running.save(update_fields=["processed_rows"])


def start(running):
    running.started_at = timezone.now()
    running.save(update_fields=["started_at"])


def test_two_reports_are_needed(clock):
    running = job()
    start(running)
    clock(2)
    report(running, 10)
    assert running.eta_seconds is None and running.eta_at is None
    clock(2)
    report(running, 20)
    assert running.eta_seconds == 196
    assert running.eta_at == timezone.now() + timedelta(seconds=196)


def test_the_window_slides_and_a_stall_grows_the_eta(clock, monkeypatch):
    monkeypatch.setattr(SnapExportJob, "eta_window_samples", 3)
    running = job()
    start(running)
    for rows in (10, 20, 30, 130, 230):
        clock(10)
        report(running, rows)
    assert len(running.progress_samples) == 3
    assert running.eta_seconds == 77  # 10 rows/s now, not the 4.6 of the whole run
    clock(20)
    assert running.eta_seconds == 154


def test_fast_chunks_are_merged(clock):
    running = job()
    start(running)
    for rows in range(1, 31):
        clock(0.1)
        report(running, rows)
    assert len(running.progress_samples) <= 5


def test_resume_and_counter_reset_start_over(clock):
    running = job(processed_rows=500)
    clock(1000)
    start(running)
    assert running.progress_samples == [[timezone.now().timestamp(), 500]]
    clock(5)
    report(running, 100)
    assert [s[1] for s in running.progress_samples] == [100]
    running.refresh_from_db()
    assert len(running.progress_samples) == 1


def test_a_plain_save_changes_no_samples_and_no_progress_means_no_eta(clock):
    running = job()
    running.save()
    assert running.progress_samples == []
    assert running.eta_seconds is None
    start(running)
    for _ in range(3):
        clock(2)
        report(running, 0)
    assert running.eta_seconds is None


def test_finished_and_idle_jobs(clock):
    done = job(status="completed", finished_at=timezone.now())
    assert (done.eta_seconds, done.eta_at) == (0, done.finished_at)
    assert job(status="pending").eta_at is None


def test_a_real_export_reports_samples_and_rest_has_eta_at(many_products, settings):
    settings.SNAPADMIN_EXPORT_CHUNK_SIZE = 5
    running = job(export_format="csv", status="pending")
    exporting.run_export_job(running.pk)
    running.refresh_from_db()
    assert running.progress_samples[-1][1] == 30
    data = ExportJobSerializer(running).data
    assert data["eta_seconds"] == 0 and data["eta_at"]


def test_reindex_progress_prints_the_finish_time(clock):
    from snapadmin.management.commands.snapadmin_reindex import Command

    running = job(started_at=timezone.now() - timedelta(seconds=10), processed_rows=500)
    out = StringIO()
    Command(stdout=out)._progress_for("demo.Product", 0)(running)
    assert "ETA 10s (at " in out.getvalue()
