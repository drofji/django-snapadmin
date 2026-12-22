"""
tests/test_removed_deprecations.py  –  what was announced for removal at 1.0 is gone
"""

import pytest

from demo.apps.shop.models import Product
from snapadmin import checks, importing
from snapadmin.models import SnapImportJob, SnapModel

pytestmark = pytest.mark.django_db


def test_an_unclaimed_import_job_has_no_skipped_key(tmp_path):
    job = SnapImportJob.objects.create(
        app_label="demo", model="product", status=SnapImportJob.Status.PROCESSING
    )

    summary = importing.run_import_job(job, file_path=str(tmp_path / "x.csv"))

    assert summary == {
        "outcome": "job_skipped",
        "job_skipped": True,
        "reason": "already processing or finished",
    }


@pytest.mark.parametrize("name", ["admin_sections", "_delete_pks_from_es"])
def test_the_removed_name_is_gone(name):
    assert not hasattr(SnapModel, name)


class TestAdminSectionsIsAnError:
    def test_a_model_still_setting_it_is_refused(self, monkeypatch):
        monkeypatch.setattr(Product, "admin_sections", ["General"], raising=False)

        [message] = checks.check_admin_sections_removed(None)

        assert (message.id, message.is_serious()) == ("snapadmin.E032", True)
        assert "demo.Product" in message.msg
        assert "admin_overrides" in message.hint

    def test_a_project_without_it_is_clean(self):
        assert checks.check_admin_sections_removed(None) == []
