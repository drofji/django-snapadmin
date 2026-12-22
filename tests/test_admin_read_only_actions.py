"""
tests/test_admin_read_only_actions.py — ``admin_read_only`` per action (#38).

``True`` blocks add, change and delete; a collection names the blocked ones.
Run under both admin themes (``SNAPADMIN_TEST_ADMIN_THEME``).
"""

from __future__ import annotations

import sys
from types import ModuleType

import pytest
from django.contrib import admin
from django.test import RequestFactory
from django.test.utils import isolate_apps
from django.urls import path

from snapadmin import checks
from snapadmin import fields as snap_fields
from snapadmin.admin_gen import _blocked_actions, _validate_admin_keywords
from snapadmin.models import SnapModel, snap_model

ALL = {"add", "change", "delete"}
SUBSETS = [set(), {"add"}, {"change"}, {"delete"}, {"add", "change"}, {"add", "delete"},
           {"change", "delete"}, ALL]


def _model(read_only, *, flagged=True, **attrs):
    with isolate_apps("snapadmin"):
        return type(f"PerAction{next(_COUNTER)}", (SnapModel,), {
            "__module__": __name__,
            "name": snap_fields.SnapCharField(max_length=20, show_in_form=flagged),
            "admin_read_only": read_only,
            "Meta": type("Meta", (), {"app_label": "snapadmin"}),
            **attrs,
        })


_COUNTER = iter(range(10_000))


@pytest.fixture
def site(monkeypatch):
    fresh = admin.AdminSite(name="per-action")
    monkeypatch.setattr(admin, "site", fresh)
    yield fresh
    fresh._registry.clear()


@pytest.fixture
def request_(admin_user):
    request = RequestFactory().get("/")
    request.user = admin_user
    return request


def _admin(site, model):
    model.register_admin()
    return site._registry[model]


@pytest.mark.django_db
class TestPermissions:
    @pytest.mark.parametrize("blocked", SUBSETS, ids=lambda s: "+".join(sorted(s)) or "none")
    def test_exactly_the_named_actions_are_refused(self, site, request_, blocked):
        model_admin = _admin(site, _model(frozenset(blocked)))
        assert model_admin.has_add_permission(request_) is ("add" not in blocked)
        assert model_admin.has_change_permission(request_) is ("change" not in blocked)
        assert model_admin.has_delete_permission(request_) is ("delete" not in blocked)
        assert model_admin.has_view_permission(request_) is True

    @pytest.mark.parametrize("blocked", SUBSETS[:-1])
    def test_nothing_is_widened_for_a_user_without_permissions(self, site, blocked):
        from django.contrib.auth.models import User

        request = RequestFactory().get("/")
        request.user = User.objects.create_user("nobody", is_staff=True)
        model_admin = _admin(site, _model(blocked))
        assert not model_admin.has_add_permission(request)
        assert not model_admin.has_change_permission(request)
        assert not model_admin.has_delete_permission(request)


@pytest.mark.django_db
class TestForms:
    @pytest.mark.parametrize("flagged", [True, False])
    def test_change_blocked_leaves_the_add_form_editable(self, site, request_, flagged):
        model = _model({"change"}, flagged=flagged)
        model_admin = _admin(site, model)
        row = model(pk=1)

        assert list(model_admin.get_form(request_, None).base_fields) == ["name"]
        assert "name" not in model_admin.get_readonly_fields(request_, None)
        assert "name" in model_admin.get_readonly_fields(request_, row)
        assert list(model_admin.get_form(request_, row, change=True).base_fields) == []

    def test_blocking_add_or_delete_keeps_the_change_form(self, site, request_):
        model = _model({"add", "delete"})
        model_admin = _admin(site, model)
        assert list(model_admin.get_form(request_, model(pk=1), change=True).base_fields) == ["name"]

    def test_no_form_at_all_shows_the_whole_row(self, site, request_):
        model = _model({"add", "change"}, flagged=False)
        assert _admin(site, model).get_readonly_fields(request_, model(pk=1)) == ["name"]


@pytest.fixture
def table(transactional_db, monkeypatch, settings):
    """Serve the demo ``AuditLog`` with another ``admin_read_only`` from a site of its
    own: the real URL patterns hold the admin built at start-up."""
    from demo.apps.shop.models import AuditLog
    from demo.core import urls

    site = admin.site.__class__(name="admin")
    # The other admins too: the theme's sidebar links to them.
    site._registry.update(admin.site._registry)
    del site._registry[AuditLog]
    monkeypatch.setattr(admin, "site", site)

    def setup(value):
        monkeypatch.setattr(AuditLog, "admin_read_only", value)
        AuditLog.register_admin()
        module = ModuleType("per_action_urls")
        module.urlpatterns = [path("admin/", site.urls), *urls.urlpatterns]
        monkeypatch.setitem(sys.modules, module.__name__, module)
        settings.ROOT_URLCONF = module.__name__
        return site._registry[AuditLog]

    return setup


class TestTheRealAdmin:
    """The demo ``AuditLog`` re-registered with each value, driven over HTTP."""

    URL = "/admin/demo/auditlog/"

    def row(self):
        from demo.apps.shop.models import AuditLog

        return AuditLog.objects.create(action="login", user_email="a@example.com")

    def test_change_blocked(self, table, admin_client):
        table({"change"})
        row = self.row()

        page = admin_client.get(f"{self.URL}{row.pk}/change/").content.decode()
        assert 'name="action"' not in page
        assert 'name="action"' in admin_client.get(f"{self.URL}add/").content.decode()
        assert admin_client.post(f"{self.URL}{row.pk}/change/", {"action": "x"}).status_code == 403
        assert 'value="delete_selected"' in admin_client.get(self.URL).content.decode()

    def test_delete_blocked(self, table, admin_client):
        table({"delete"})
        row = self.row()

        assert 'value="delete_selected"' not in admin_client.get(self.URL).content.decode()
        assert admin_client.get(f"{self.URL}{row.pk}/delete/").status_code == 403

    def test_a_projects_list_editable_is_not_rendered(self, table, admin_client):
        model_admin = table({"change"})
        type(model_admin).list_display = ["id", "action"]
        type(model_admin).list_editable = ["action"]
        self.row()

        assert 'name="form-0-action"' not in admin_client.get(self.URL).content.decode()


class TestValues:
    @pytest.mark.parametrize(
        ("value", "blocked"),
        [
            (True, ALL), (False, set()), (None, set()), ((), set()), (set(), set()),
            (["add"], {"add"}), (("change", "delete"), {"change", "delete"}),
            (frozenset(ALL), ALL),
            # invalid: fully read-only
            ("add", ALL), ({"view"}, ALL), (["add", 1], ALL), ([["add"]], ALL),
            (1, ALL), (0, ALL), ({}, ALL), ("", ALL),
        ],
    )
    def test_blocked_actions(self, value, blocked):
        assert _blocked_actions(value) == blocked

    @pytest.mark.parametrize("value", ["add", {"view"}, 1, None, {"add": 1}])
    def test_the_keyword_refuses(self, value):
        with pytest.raises(TypeError):
            _validate_admin_keywords({"admin_read_only": value})

    def test_the_keyword_accepts_a_collection(self):
        with isolate_apps("snapadmin"):
            from django.db import models

            @snap_model(subject_path=None, admin_enabled=True, admin_read_only=["delete"])
            class Decorated(models.Model):
                name = models.CharField(max_length=5)

                class Meta:
                    app_label = "snapadmin"

        from snapadmin.admin_gen import _admin_option

        assert _blocked_actions(_admin_option(Decorated, "admin_read_only")) == {"delete"}


class TestChecks:
    def run(self, monkeypatch, model, check):
        monkeypatch.setattr(checks.apps, "get_models", lambda: [model])
        return [m.id for m in check(None)]

    @pytest.mark.parametrize("value", ["add", {"view"}, 0])
    def test_e035_reports_an_invalid_class_attribute(self, monkeypatch, value):
        model = _model(value)
        assert self.run(monkeypatch, model, checks.check_admin_read_only) == ["snapadmin.E035"]

    @pytest.mark.parametrize("value", [True, False, None, {"add"}])
    def test_e035_is_quiet_for_valid_values(self, monkeypatch, value):
        model = _model(value)
        assert self.run(monkeypatch, model, checks.check_admin_read_only) == []

    @pytest.mark.parametrize(
        ("value", "reported"),
        [(True, False), ({"add", "change"}, False), ({"change"}, True), ({"delete"}, True)],
    )
    def test_w015_skips_only_a_model_without_any_form(self, site, monkeypatch, value, reported):
        model = _model(value, flagged=False)
        model.register_admin()
        monkeypatch.setattr("django.contrib.admin.sites.all_sites", {site}, raising=False)
        ids = self.run(monkeypatch, model, checks.check_empty_admin_forms)
        assert ids == (["snapadmin.W015"] if reported else [])


@pytest.mark.parametrize(("value", "counted"), [({"delete"}, 1), (set(), 0), ("oops", 1)])
def test_features_count_partly_read_only_admins(value, counted):
    from snapadmin.admin_gen import _is_admin_restricted

    assert int(_is_admin_restricted(_model(value))) == counted
