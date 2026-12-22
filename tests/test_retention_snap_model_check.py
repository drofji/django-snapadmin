"""
tests/test_retention_snap_model_check.py — ``snapadmin.E031``.

``data_retention_*`` on a ``SnapModel`` subclass used to be validated nowhere:
``data_retention_files = True`` failed only inside the purge. Missed because the
type and field validation was written for ``@snap_model`` keywords only; the
guard here is that every retention name has a bad value in ``BAD``.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import timedelta
from io import StringIO

import pytest
from django.db import connection, models
from django.test.utils import isolate_apps
from django.utils import timezone

from snapadmin import checks, retention
from snapadmin import fields as snap
from snapadmin.models import EsStorageMode, SnapModel, SnapPurgeError


@contextmanager
def _model(body, *, bases=(SnapModel,), table=True):
    with isolate_apps("demo"):
        attrs = {
            "__module__": __name__,
            "name": models.CharField(max_length=20),
            "created_at": models.DateTimeField(default=timezone.now),
            "scan": models.FileField(blank=True),
            "Meta": type("Meta", (), {"app_label": "demo"}),
            **body,
        }
        model = type("Record", bases, attrs)
        if not table:
            yield model
            return
        with connection.schema_editor() as editor:
            editor.create_model(model)
        try:
            yield model
        finally:
            with connection.schema_editor() as editor:
                editor.delete_model(model)


def _ids(monkeypatch, model):
    monkeypatch.setattr(checks.apps, "get_models", lambda: [model])
    return [m.id for m in checks.check_snap_model_retention(None)]


BAD = [
    {"data_retention_days": "30"},
    {"data_retention_days": 1.5},
    {"data_retention_days": True},
    {"data_retention_days": -1},
    {"data_retention_days": 1, "data_retention_field": None},
    {"data_retention_days": 1, "data_retention_field": "missing"},
    {"data_retention_days": 1, "data_retention_field": "name"},
    {"data_retention_date_field": "missing"},
    {"data_retention_date_field": 3},
    {"data_retention_days": 1, "data_retention_files": True},
    {"data_retention_days": 1, "data_retention_files": "scan"},
    {"data_retention_days": 1, "data_retention_files": ["name"]},
    {"data_retention_days": 1, "data_retention_files": ["missing"]},
    {"data_retention_days": 1, "data_retention_files": ["scan__name"]},
]


def test_every_retention_name_has_a_bad_value():
    assert set(retention.RETENTION_DEFAULTS) == {name for case in BAD for name in case}, (
        "review: a new data_retention_* name needs validation and a case in BAD"
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("body", BAD)
def test_a_bad_value_is_e031_and_nothing_is_deleted(body, monkeypatch):
    with _model(body) as Record:
        Record.objects.create(name="old", created_at=timezone.now() - timedelta(days=999))

        assert _ids(monkeypatch, Record) == ["snapadmin.E031"]
        if retention.is_configured(Record):
            with pytest.raises(SnapPurgeError, match="nothing was deleted"):
                Record.purge_expired()
        else:
            assert Record.purge_expired() == 0
        assert Record.objects.count() == 1


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"data_retention_days": 0, "data_retention_field": None},
        {"data_retention_days": 1, "data_retention_files": ("scan",)},
        {"data_retention_days": 1, "data_retention_files": []},
        {"data_retention_date_field": ""},
        {"data_retention_days": 1, "data_retention_field": "when", "when": models.DateField()},
        {
            "data_retention_days": 1,
            "data_retention_files": ["doc"],
            "doc": snap.SnapImageField(required=True),
            "data_retention_date_field": "due",
            "due": snap.SnapDateField(required=True),
        },
        {
            "data_retention_days": 1,
            "data_retention_field": "parent__created_at",
            "parent": models.ForeignKey("self", models.CASCADE, null=True),
        },
        {"data_retention_days": 1, "es_storage_mode": EsStorageMode.ES_ONLY},
    ],
)
def test_a_valid_setup_is_not_reported(body, monkeypatch):
    with _model(body, table=False) as Record:
        assert _ids(monkeypatch, Record) == []


def test_inherited_fields_and_settings_are_seen(monkeypatch):
    with isolate_apps("demo"):
        base = type(
            "Base",
            (SnapModel,),
            {
                "__module__": __name__,
                "stamp": models.DateTimeField(),
                "data_retention_days": 1,
                "data_retention_field": "stamp",
                "Meta": type("Meta", (), {"abstract": True, "app_label": "demo"}),
            },
        )
        child = type("Child", (base,), {"__module__": __name__})

        assert _ids(monkeypatch, child) == []


@pytest.mark.parametrize(
    "path", ["name__created_at", "gone__created_at", "created_at__year"]
)
def test_a_path_that_leads_nowhere_is_reported(path, monkeypatch):
    with _model({"data_retention_days": 1, "data_retention_field": path}, table=False) as Record:
        assert _ids(monkeypatch, Record) == ["snapadmin.E031"]


@pytest.mark.parametrize(
    "hook, body",
    [
        ("_retention_filter", {"data_retention_days": 1, "data_retention_field": "virtual"}),
        ("_retention_es_query", {"data_retention_date_field": "virtual"}),
        ("_purge_expired_files", {"data_retention_days": 1, "data_retention_files": ["virtual"]}),
        ("_retention_rules", {"data_retention_days": "from-the-hook"}),
    ],
)
def test_names_a_project_hook_interprets_itself_are_not_judged(hook, body, monkeypatch):
    with _model({**body, hook: classmethod(lambda cls, *args: None)}, table=False) as Record:
        assert _ids(monkeypatch, Record) == []


@pytest.mark.django_db(transaction=True)
def test_a_rules_hook_does_not_bypass_the_file_validation():
    body = {
        "data_retention_files": True,
        "_retention_rules": classmethod(lambda cls: (1, "created_at", None)),
    }
    with _model(body) as Record:
        Record.objects.create(name="old", created_at=timezone.now() - timedelta(days=9))

        with pytest.raises(SnapPurgeError, match="data_retention_files"):
            Record.purge_expired()
        assert Record.objects.count() == 1


@pytest.mark.django_db
def test_one_broken_model_does_not_stop_the_others(monkeypatch):
    from django.apps import apps as global_apps
    from django.core.management import call_command

    from demo.apps.shop.models import AuditLog, Showcase

    AuditLog.objects.create(action="x", user_email="a@example.com")
    AuditLog.objects.update(created_at=timezone.now() - timedelta(days=999), delete_at=None)
    monkeypatch.setattr(Showcase, "data_retention_files", True)
    monkeypatch.setattr(global_apps, "get_models", lambda: [Showcase, AuditLog])

    out = StringIO()
    call_command("snapadmin_purge_expired_data", stdout=out, stderr=out)

    assert "retention is misconfigured" in out.getvalue()
    assert AuditLog.objects.count() == 0


ES_ONLY = {"data_retention_days": 1, "es_storage_mode": EsStorageMode.ES_ONLY}


@pytest.mark.parametrize(
    "extra, reported",
    [
        ({"data_retention_field": "typo"}, True),
        ({"data_retention_field": "name"}, True),
        ({"data_retention_field": "indexed", "es_mapping": {"indexed": {"type": "date"}}}, False),
        ({"data_retention_field": "created_at"}, False),
    ],
)
def test_es_only_names_are_checked_against_fields_and_mapping(extra, reported, monkeypatch):
    with _model({**ES_ONLY, **extra}, table=False) as Record:
        assert _ids(monkeypatch, Record) == (["snapadmin.E031"] if reported else [])
        # A name the model lacks deletes nothing, so it does not stop the purge.
        blocked = retention.configuration_problems(Record, purging=True)
        assert bool(blocked) == (extra["data_retention_field"] == "name")


def test_the_check_is_registered():
    assert checks.check_snap_model_retention in checks.ALL_CHECKS
