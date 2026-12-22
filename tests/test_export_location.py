"""
tests/test_export_location.py  –  where export files are written

Never under ``MEDIA_ROOT`` by default; files written there before 0.1.0b12 stay
downloadable and purgeable; ``snapadmin.W039`` reports a served directory.
"""

import datetime
import os

import pytest
from django.core.exceptions import SuspiciousFileOperation
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from snapadmin import exporting
from snapadmin.checks import check_export_dir_exposed
from snapadmin.models import SnapExportJob

LEGACY_NAME = "export_legacy.csv"


@pytest.fixture
def upgraded(tmp_path):
    """Default settings on a project that exported before the upgrade."""
    media = tmp_path / "media"
    legacy = media / "snapadmin_exports"
    legacy.mkdir(parents=True)
    (legacy / LEGACY_NAME).write_bytes(b"id\r\n1\r\n")
    with override_settings(
        SNAPADMIN_EXPORT_DIR="", BASE_DIR=tmp_path, MEDIA_ROOT=str(media), STATIC_ROOT=None
    ):
        yield legacy


def _finished_job(user):
    return SnapExportJob.objects.create(
        app_label="demo",
        model="product",
        export_format="csv",
        status=SnapExportJob.Status.COMPLETED,
        file_name=LEGACY_NAME,
        finished_at=timezone.now() - datetime.timedelta(days=10),
        requested_by=user,
    )


class TestDefaultLocation:
    def test_without_base_dir_it_is_the_working_directory(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        with override_settings(SNAPADMIN_EXPORT_DIR="", BASE_DIR=None):
            assert exporting.export_dir() == str(tmp_path / "snapadmin_exports")

    def test_a_configured_directory_uses_the_plain_storage(self, upgraded, tmp_path):
        with override_settings(SNAPADMIN_EXPORT_DIR=str(tmp_path / "own")):
            assert not exporting.get_export_storage().exists(LEGACY_NAME)

    def test_without_media_root_there_is_nothing_to_fall_back_to(self, upgraded):
        with override_settings(MEDIA_ROOT=""):
            assert not exporting.get_export_storage().exists(LEGACY_NAME)


@pytest.mark.django_db
class TestFilesFromBeforeTheUpgrade:
    def test_the_download_still_serves_one(self, upgraded, admin_client, admin_user):
        job = _finished_job(admin_user)

        response = admin_client.get(f"/api/exports/{job.pk}/download/")

        assert b"".join(response.streaming_content) == b"id\r\n1\r\n"

    def test_a_new_file_is_read_from_the_new_directory(self, upgraded, tmp_path):
        (tmp_path / "snapadmin_exports").mkdir()
        (tmp_path / "snapadmin_exports" / LEGACY_NAME).write_bytes(b"new")

        with exporting.get_export_storage().open(LEGACY_NAME) as handle:
            assert handle.read() == b"new"

    def test_export_retention_removes_it(self, upgraded, admin_user):
        _finished_job(admin_user)

        with override_settings(SNAPADMIN_EXPORT_RETENTION_DAYS=1):
            result = exporting.purge_expired_export_jobs()

        assert result["files_deleted"] == 1
        assert not (upgraded / LEGACY_NAME).exists()

    def test_export_retention_sweeps_an_old_orphan_there(self, upgraded):
        os.utime(upgraded / LEGACY_NAME, (0, 0))

        with override_settings(SNAPADMIN_EXPORT_RETENTION_DAYS=1):
            result = exporting.purge_expired_export_jobs()

        assert result["orphan_files_deleted"] == 1
        assert not (upgraded / LEGACY_NAME).exists()

    def test_output_path_finds_it(self, upgraded, admin_user):
        job = _finished_job(admin_user)

        assert exporting.output_path(job) == str(upgraded / LEGACY_NAME)

    def test_output_path_of_a_new_file_is_the_new_directory(self, upgraded, admin_user, tmp_path):
        job = _finished_job(admin_user)
        job.file_name = "export_new.csv"

        assert exporting.output_path(job) == str(tmp_path / "snapadmin_exports" / "export_new.csv")

    def test_a_missing_legacy_directory_lists_only_the_new_one(self, upgraded):
        (upgraded / LEGACY_NAME).unlink()
        upgraded.rmdir()

        assert exporting.get_export_storage().listdir("") == ([], [])

    @pytest.mark.parametrize("operation", ["exists", "open", "delete"])
    def test_a_name_cannot_climb_out(self, upgraded, operation):
        storage = exporting.get_export_storage()

        with pytest.raises(SuspiciousFileOperation):
            getattr(storage, operation)("../../secret.txt")


class TestServedDirectoryCheck:
    def _ids(self):
        return [message.id for message in check_export_dir_exposed(None)]

    @pytest.mark.parametrize("root", ["MEDIA_ROOT", "STATIC_ROOT"])
    def test_a_directory_inside_a_served_root_warns(self, tmp_path, root):
        with override_settings(
            **{root: str(tmp_path)}, SNAPADMIN_EXPORT_DIR=str(tmp_path / "exports")
        ):
            [message] = check_export_dir_exposed(None)

        assert message.id == "snapadmin.W039"
        assert root in message.msg and "SNAPADMIN_EXPORT_DIR" in message.hint

    def test_a_symlink_into_media_root_warns(self, tmp_path):
        (tmp_path / "media" / "x").mkdir(parents=True)
        (tmp_path / "link").symlink_to(tmp_path / "media" / "x")

        with override_settings(
            MEDIA_ROOT=str(tmp_path / "media"), SNAPADMIN_EXPORT_DIR=str(tmp_path / "link")
        ):
            assert self._ids() == ["snapadmin.W039"]

    def test_the_default_is_quiet_and_creates_nothing(self, upgraded, tmp_path):
        assert self._ids() == []
        assert not (tmp_path / "snapadmin_exports").exists()

    def test_exports_switched_off_are_quiet(self, tmp_path):
        with override_settings(
            MEDIA_ROOT=str(tmp_path),
            SNAPADMIN_EXPORT_DIR=str(tmp_path),
            SNAPADMIN_EXPORT_ENABLED=False,
        ):
            assert self._ids() == []
