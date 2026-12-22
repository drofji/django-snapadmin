"""The audit export has no viewer: a field with a read guard is never exported
without ``--reveal-pii``."""

from __future__ import annotations

import csv
import json

import pytest
from django.core.management import call_command

from demo.apps.shop.models import Order, Product
from snapadmin.models import SnapadminAuditLog

SECRET = "guarded-value-4711"
LABEL = "label-with-guarded-value"


@pytest.fixture
def guard(monkeypatch):
    monkeypatch.setattr(
        Product, "api_field_permissions", {"name": {"read": "demo.x"}}, raising=False
    )


def _row(app_label="demo", model="product", changes=None):
    SnapadminAuditLog.objects.create(
        action=SnapadminAuditLog.Action.UPDATE,
        app_label=app_label,
        model=model,
        object_id="7",
        object_repr=LABEL,
        changes=changes,
    )


def _export(tmp_path, *args):
    out = tmp_path / "out"
    call_command("snapadmin_audit_export", "--output", str(out), *args)
    return out.read_text()


@pytest.mark.django_db
class TestReadGuardedExport:
    CHANGES = {"name": {"old": SECRET, "new": SECRET + "x"}, "price": {"old": 1, "new": 2}}

    def test_json_redacts_both_sides_and_the_label(self, tmp_path, guard):
        _row(changes=self.CHANGES)

        text = _export(tmp_path)

        row = json.loads(text)
        assert row["changes"]["name"] == {"old": "<encrypted>", "new": "<encrypted>"}
        assert row["changes"]["price"] == {"old": 1, "new": 2}
        assert row["object_repr"].endswith("#7")
        assert SECRET not in text and LABEL not in text

    def test_csv(self, tmp_path, guard):
        _row(changes=self.CHANGES)

        text = _export(tmp_path, "--format", "csv")

        assert SECRET not in text and LABEL not in text
        [row] = csv.DictReader(text.splitlines())
        assert json.loads(row["changes"])["name"]["old"] == "<encrypted>"

    def test_reveal_pii_reveals_both(self, tmp_path, guard):
        _row(changes=self.CHANGES)

        row = json.loads(_export(tmp_path, "--reveal-pii"))

        assert row["changes"] == self.CHANGES
        assert row["object_repr"] == LABEL

    def test_a_row_without_changes_still_hides_the_label(self, tmp_path, guard):
        _row()

        row = json.loads(_export(tmp_path))

        assert row["changes"] is None
        assert LABEL not in row["object_repr"]

    def test_a_diff_of_unknown_shape_is_redacted(self, tmp_path, guard):
        _row(changes={"name": SECRET})

        assert SECRET not in _export(tmp_path)

    def test_a_guard_on_the_column_name_covers_the_field(self, tmp_path, monkeypatch):
        monkeypatch.setattr(
            Order, "api_field_permissions", {"customer_id": {"read": "demo.x"}}, raising=False
        )
        _row(model="order", changes={"customer": {"old": SECRET, "new": SECRET}})

        assert SECRET not in _export(tmp_path)

    def test_a_write_guard_hides_nothing(self, tmp_path, monkeypatch):
        monkeypatch.setattr(
            Product, "api_field_permissions", {"name": {"write": "demo.x"}}, raising=False
        )
        _row(changes=self.CHANGES)

        row = json.loads(_export(tmp_path))

        assert row["changes"] == self.CHANGES
        assert row["object_repr"] == LABEL

    def test_a_masked_and_guarded_field_keeps_the_marker(self, tmp_path, guard, settings):
        settings.SNAPADMIN_MASKED_FIELDS = {"demo.product": ["name"]}
        _row(changes=self.CHANGES)

        row = json.loads(_export(tmp_path))

        assert row["changes"]["name"] == {"old": "<encrypted>", "new": "<encrypted>"}

    def test_a_model_no_longer_installed_is_exported_as_before(self, tmp_path):
        _row(app_label="gone", model="thing", changes=self.CHANGES)

        row = json.loads(_export(tmp_path))

        assert row["changes"] == self.CHANGES
        assert row["object_repr"] == LABEL
