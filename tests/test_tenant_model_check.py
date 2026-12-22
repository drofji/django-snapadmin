"""
tests/test_tenant_model_check.py — ``snapadmin.W040`` and ``SNAPADMIN_TENANT_MODEL``.
"""

from __future__ import annotations

import pytest
from django.core import checks as django_checks
from django.db import models
from django.test import override_settings
from django.test.utils import isolate_apps

from snapadmin import checks, registry
from snapadmin.models import SnapModel, snap_model


def _model(name, body, *, bases=(SnapModel,), abstract=False, proxy=False):
    meta = {"app_label": "demo", "abstract": abstract, "proxy": proxy}
    return type(name, bases, {"__module__": __name__, **body, "Meta": type("Meta", (), meta)})


def _fk(to, **kwargs):
    return models.ForeignKey(to, on_delete=models.CASCADE, related_name="+", **kwargs)


def _run(monkeypatch, *models_, setting="auth.Group"):
    monkeypatch.setattr(checks.apps, "get_models", lambda: list(models_))
    with override_settings(SNAPADMIN_TENANT_MODEL=setting):
        return checks.check_tenant_model_scoping(None)


@pytest.fixture
def group():
    from django.contrib.auth.models import Group

    return Group


def test_off_by_default(monkeypatch, group):
    with isolate_apps("demo"):
        model = _model("Leaky", {"org": _fk(group)})

        assert _run(monkeypatch, model, setting=None) == []


def test_reports_a_foreign_key_and_a_one_to_one_without_a_declaration(monkeypatch, group):
    with isolate_apps("demo"):
        fk = _model("Leaky", {"org": _fk(group), "other": _fk(group)})
        one = _model("Single", {"org": models.OneToOneField(group, models.CASCADE, related_name="+")})
        decorated = snap_model(subject_path=None)(
            _model("Decorated", {"org": _fk(group)}, bases=(models.Model,))
        )

        messages = _run(monkeypatch, fk, one, decorated)

    assert [(m.id, m.level, m.obj) for m in messages] == [
        ("snapadmin.W040", django_checks.WARNING, model) for model in (fk, one, decorated)
    ]
    assert "auth.Group (org, other)" in messages[0].msg


@pytest.mark.parametrize("value", [True, False])
def test_a_declaration_of_either_value_silences_it(monkeypatch, group, value):
    with isolate_apps("demo"):
        own = _model("Own", {"org": _fk(group), "tenant_scoped": value})
        base = _model("Base", {"tenant_scoped": value}, abstract=True)
        inherited = _model("Inherited", {"org": _fk(group)}, bases=(base,))
        mixin = type("Mixin", (), {"tenant_scoped": value})
        mixed = _model("Mixed", {"org": _fk(group)}, bases=(mixin, SnapModel))
        # @snap_model has no tenant_scoped keyword; a registry entry carries one.
        decorated = _model("Decorated", {"org": _fk(group)}, bases=(models.Model,))
        registry.register(decorated, tenant_scoped=value)

        assert _run(monkeypatch, own, inherited, mixed, decorated) == []


def test_unregistered_unrelated_and_the_tenant_model_are_not_reported(monkeypatch):
    with isolate_apps("demo"):
        tenant = _model("Org", {"parent": _fk("self", null=True)})
        child = _model("SubOrg", {}, bases=(tenant,))
        unregistered = _model("Plain", {"org": _fk(tenant)}, bases=(models.Model,))
        unrelated = _model("Free", {})
        leaky = _model("Member", {"org": _fk(tenant)})
        # An isolated model is not in the global registry the setting is resolved in.
        monkeypatch.setattr(checks, "_tenant_model", lambda: tenant)

        messages = _run(monkeypatch, tenant, child, unregistered, unrelated, leaky)

    assert [m.obj for m in messages] == [leaky]


@pytest.mark.parametrize("value", ["", "nope", "demo.Nope", 5])
def test_an_unusable_setting_is_e029_and_no_crash(monkeypatch, value):
    assert _run(monkeypatch, setting=value) == []
    with override_settings(SNAPADMIN_TENANT_MODEL=value):
        errors = [m for m in checks.check_setting_values(None) if "TENANT_MODEL" in m.msg]

    assert [m.id for m in errors] == ["snapadmin.E029"]


def test_the_check_is_registered():
    assert checks.check_tenant_model_scoping in checks.ALL_CHECKS
