"""
tests/test_snap_field_nullability.py — ``snapadmin.I003`` (nullable without saying so).

A ``Snap*Field`` defaults to ``required=False``, i.e. ``null=True, blank=True``,
the opposite of plain Django. The default stays (changing it is a migration in
every project); the check names the fields that never said anything.
"""

from __future__ import annotations

import pytest
from django.core import checks as django_checks
from django.db import connection, models
from django.db.migrations.autodetector import MigrationAutodetector
from django.db.migrations.loader import MigrationLoader
from django.db.migrations.state import ProjectState
from django.apps import apps as global_apps
from django.test.utils import isolate_apps

from snapadmin import checks
from snapadmin import fields as snap
from snapadmin.models import SnapModel, snap_model


def _model(name, body, *, bases=(SnapModel,), abstract=False, app_label="demo"):
    meta = {"app_label": app_label, "abstract": abstract}
    return type(name, bases, {"__module__": __name__, **body, "Meta": type("Meta", (), meta)})


def _messages(monkeypatch, *models_):
    monkeypatch.setattr(checks.apps, "get_models", lambda: list(models_))
    return checks.check_snap_field_nullability(None)


def test_names_the_fields_that_said_nothing(monkeypatch):
    with isolate_apps("demo"):
        model = _model(
            "Silent",
            {
                "title": snap.SnapCharField(max_length=5),
                "active": snap.SnapBooleanField(default=True),
                "secret": snap.SnapEncryptedCharField(max_length=5),
                "a": snap.SnapCharField(max_length=5, required=True),
                "b": snap.SnapCharField(max_length=5, required=False),
                "c": snap.SnapCharField(max_length=5, null=True),
                "d": snap.SnapBooleanField(default=True, blank=True),
                "plain": models.CharField(max_length=5),
                "wrapped": snap.snap_field(models.CharField(max_length=5), required=False),
                "tightened": snap.snap_field(snap.SnapCharField(max_length=5), required=True),
                "noted": snap.snap_field(snap.SnapCharField(max_length=5), searchable=True),
                "tags": snap.SnapManyToManyField("self"),
            },
        )

        [message] = _messages(monkeypatch, model)

    assert (message.id, message.level, message.obj) == ("snapadmin.I003", django_checks.INFO, model)
    assert message.msg == (
        "demo.Silent: nullable (null=True, blank=True) without saying so: "
        "title, active, secret, noted."
    )
    assert "required=True" in message.hint and "blank=True" in message.hint


def test_abstract_base_fields_are_reported_once_on_the_concrete_model(monkeypatch):
    with isolate_apps("demo"):
        base = _model("Base", {"title": snap.SnapCharField(max_length=5)}, abstract=True)
        child = _model("Child", {}, bases=(base,))
        grandchild = _model("GrandChild", {}, bases=(child,))

        messages = _messages(monkeypatch, child, grandchild)

    assert [m.obj for m in messages] == [child]


def test_the_list_is_capped(monkeypatch):
    with isolate_apps("demo"):
        model = _model("Wide", {f"f{i}": snap.SnapIntegerField() for i in range(13)})

        [message] = _messages(monkeypatch, model)

    assert message.msg.endswith("f0, f1, f2, f3, f4, f5, f6, f7, f8, f9 and 3 more.")


def test_unregistered_and_snapadmin_models_are_left_alone(monkeypatch):
    with isolate_apps("demo", "snapadmin"):
        unregistered = _model(
            "Plain", {"title": snap.SnapCharField(max_length=5)}, bases=(models.Model,)
        )
        own = _model("Own", {"title": snap.SnapCharField(max_length=5)}, app_label="snapadmin")
        decorated = snap_model(subject_path=None)(
            _model("Decorated", {"title": snap.SnapCharField(max_length=5)}, bases=(models.Model,))
        )

        messages = _messages(monkeypatch, unregistered, own, decorated)

    assert [m.obj for m in messages] == [decorated]


def test_the_flag_never_reaches_migrations():
    field = snap.SnapCharField(max_length=5)

    assert field.deconstruct()[3] == {"max_length": 5, "null": True, "blank": True}


@pytest.mark.django_db
def test_the_demo_needs_no_new_migration_and_reports_nothing():
    loader = MigrationLoader(connection)
    changes = MigrationAutodetector(
        loader.project_state(), ProjectState.from_apps(global_apps)
    ).changes(graph=loader.graph, trim_to_apps={"demo"}, convert_apps={"demo"})

    assert changes == {}
    assert [m for m in checks.check_snap_field_nullability(None) if m.obj._meta.app_label == "demo"] == []


def test_the_check_is_registered():
    assert checks.check_snap_field_nullability in checks.ALL_CHECKS
