"""The generated admin of every demo ``SnapModel`` against a recorded snapshot.

``admin_gen_snapshot.json`` was recorded before the builder was extracted from
``AdminGenMixin`` for opted-in plain models, so it proves that the extraction
changed nothing for a ``SnapModel``. Review a difference as a change every
project's admin would see; regenerate with ``SNAPADMIN_RECORD_ADMIN_SNAPSHOT=1``
only when that change is intended.
"""

import json
import os
from pathlib import Path

from django.apps import apps
from django.contrib import admin
from django.contrib.auth.models import User
from django.test import RequestFactory
from django.utils import translation

from snapadmin.models import SnapModel
from tests.theme import UNFOLD_ACTIVE

SNAPSHOT = Path(__file__).with_name("admin_gen_snapshot.json")

_ATTRIBUTES = (
    "list_display", "search_fields", "list_filter", "autocomplete_fields", "inlines",
    "ordering", "sortable_by", "list_select_related", "list_per_page", "list_max_show_all",
    "show_full_result_count", "paginator", "fields", "fieldsets", "compressed_fields",
    "warn_unsaved_form", "list_filter_submit", "tabs",
)  # fmt: skip


def _plain(value):
    if isinstance(value, dict):
        return {str(key): _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    if isinstance(value, type):
        return value.__name__
    if value is None or isinstance(value, (bool, int)):
        return value
    return str(value)


#: What the snapshot (recorded on Unfold) holds that only that theme decides.
_THEME_KEYS = (
    "mro", "media", "namespace", "base_namespace",
    "compressed_fields", "warn_unsaved_form", "list_filter_submit", "tabs",
)  # fmt: skip


def _without_theme(described):
    """The part of one admin's description that holds on either theme: filter
    *fields* stay, the widget classes drawing them are the theme's."""
    kept = {key: value for key, value in described.items() if key not in _THEME_KEYS}
    kept["list_filter"] = [
        entry[0] if isinstance(entry, list) else entry for entry in kept.get("list_filter", [])
    ]
    return kept


def _describe(model, model_admin, request):
    cls = type(model_admin)
    described = {name: _plain(cls.__dict__[name]) for name in _ATTRIBUTES if name in cls.__dict__}
    described["class"] = [cls.__name__, cls.__module__]
    # Unfold's own mixins are left out: their names differ between its releases, and
    # Python 3.10/3.11 get an older release than 3.12+.
    described["mro"] = [
        klass.__name__
        for klass in cls.__mro__
        if not (klass.__module__.startswith("unfold.") and klass.__name__.endswith("Mixin"))
    ]
    described["namespace"] = sorted(n for n in cls.__dict__ if not n.startswith("__"))
    described["base_namespace"] = sorted(
        {
            name
            for klass in cls.__mro__
            if "snapadmin_generated_base" in klass.__dict__
            for name in klass.__dict__
            if not name.startswith("__")
        }
    )
    described["media"] = [_plain(cls.Media.js), _plain(cls.Media.css)]
    for label, obj in (("readonly_add", None), ("readonly_change", model(pk=1))):
        described[label] = _plain(list(model_admin.get_readonly_fields(request, obj)))
    return described


def test_every_demo_snapmodel_admin_matches_the_snapshot(monkeypatch):
    site = admin.AdminSite()
    monkeypatch.setattr(admin, "site", site)
    request = RequestFactory().get("/")
    request.user = User(is_superuser=True, is_active=True, is_staff=True)

    with translation.override("en"):
        described = {}
        for model in apps.get_models():
            if issubclass(model, SnapModel) and model.__module__.startswith("demo."):
                model.register_admin()
                if model in site._registry:
                    described[model._meta.label] = _describe(model, site._registry[model], request)

    if os.environ.get("SNAPADMIN_RECORD_ADMIN_SNAPSHOT"):
        assert UNFOLD_ACTIVE, "the snapshot is recorded on the Unfold theme"
        SNAPSHOT.write_text(json.dumps(described, indent=1, sort_keys=True) + "\n")
    assert len(described) >= 5
    recorded = json.loads(SNAPSHOT.read_text())
    if not UNFOLD_ACTIVE:
        described = {label: _without_theme(entry) for label, entry in described.items()}
        recorded = {label: _without_theme(entry) for label, entry in recorded.items()}
    assert described == recorded
