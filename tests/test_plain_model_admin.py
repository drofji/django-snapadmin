"""The opt-in generated admin of a plain ``@snap_model`` model."""

from __future__ import annotations

from itertools import count

import pytest
from django.apps import apps as global_apps
from django.contrib import admin
from django.contrib.admin import AdminSite, ModelAdmin
from django.contrib.auth.models import Permission, User
from django.core.exceptions import ImproperlyConfigured
from django.db import models
from django.test import RequestFactory, override_settings
from django.test.utils import isolate_apps
from django.urls import reverse

from demo.apps.shop.models import LegacyStockLevel
from snapadmin import admin_gen, checks
from snapadmin.api.views import DynamicModelViewSet
from snapadmin.diagnostics import inventory
from snapadmin.fields import snap_field
from snapadmin.models import (
    PIIMaskingAdminMixin,
    SnapadminAuditLog,
    SnapModel,
    SnapSaveMixin,
    snap_model,
    snap_property,
)
from snapadmin.tenancy import tenant_field
from tests.theme import UNFOLD_ACTIVE, column_value

_counter = count()


def _plain(body=None, *, meta_attrs=None, base=models.Model, register=True, **keywords):
    """A freshly named plain model, opted in with ``keywords``."""
    name = f"PlainAdmin{next(_counter)}"
    with isolate_apps("snapadmin"):
        fields = {"name": models.CharField(max_length=20)} if body is None else body
        meta = {"app_label": "snapadmin", **(meta_attrs or {})}
        model = type(
            name, (base,), {"__module__": __name__, **fields, "Meta": type("Meta", (), meta)}
        )
    return snap_model(**keywords)(model) if register else model


@pytest.fixture
def site(monkeypatch):
    site = AdminSite(name="plain-admin")
    monkeypatch.setattr(admin, "site", site)
    return site


def _generate(monkeypatch, *found):
    monkeypatch.setattr(global_apps, "get_models", lambda: list(found))
    SnapModel.register_all_admins()


def _request(user=None):
    request = RequestFactory().get("/")
    request.user = user or User(is_superuser=True, is_active=True, is_staff=True)
    return request


def _form_names(model_admin, obj=None):
    names: list[str] = []
    for _title, options in model_admin.get_fieldsets(_request(), obj):
        for entry in options["fields"]:
            names.extend(entry if isinstance(entry, tuple) else [entry])
    return names


def _many_columns():
    return {
        "a": models.CharField(max_length=5),
        "notes": models.TextField(),
        "payload": models.JSONField(default=dict),
        "blob": models.BinaryField(editable=True),
        "attachment": models.FileField(upload_to="x/"),
        "owner": models.ForeignKey(User, on_delete=models.CASCADE, related_name="+", null=True),
        "b": models.IntegerField(default=0),
        "c": models.IntegerField(default=0),
        "d": models.IntegerField(default=0),
        "e": models.IntegerField(default=0),
        "f": models.IntegerField(default=0),
        "stamp": models.DateTimeField(auto_now_add=True),
    }


class TestOptIn:
    @pytest.mark.parametrize("keywords", [{}, {"admin_enabled": False}])
    def test_without_the_keyword_nothing_is_registered(self, monkeypatch, site, keywords):
        model = _plain(**keywords)

        _generate(monkeypatch, model)

        assert model not in site._registry

    @override_settings(SNAPADMIN_ADMIN_ENABLED=True)
    def test_neither_a_setting_nor_a_class_attribute_enables_it(self, monkeypatch, site):
        model = _plain({"admin_enabled": True, "name": models.CharField(max_length=5)})

        _generate(monkeypatch, model)

        assert model not in site._registry

    def test_a_proxy_or_child_does_not_inherit_it(self, monkeypatch, site):
        parent = _plain(admin_enabled=True)
        proxy = _plain({}, base=parent, meta_attrs={"proxy": True})
        child = _plain({"extra": models.IntegerField()}, base=parent)

        _generate(monkeypatch, proxy, child)

        assert not {proxy, child} & set(site._registry)

    @pytest.mark.parametrize("unfold", [True, False])
    def test_it_gets_the_snapmodel_bases_under_both_themes(self, monkeypatch, site, unfold):
        monkeypatch.setattr(admin_gen, "detect_unfold", lambda: (unfold, ""))
        for key, value in admin_gen._load_theme().items():
            monkeypatch.setattr(admin_gen, key, value, raising=False)
        model = _plain(admin_enabled=True)

        _generate(monkeypatch, model)

        model_admin = site._registry[model]
        assert isinstance(model_admin, PIIMaskingAdminMixin)
        assert isinstance(model_admin, SnapSaveMixin)
        assert isinstance(model_admin, admin_gen.ModelAdmin)
        assert model_admin.snapadmin_generated_admin is True
        assert hasattr(type(model_admin), "compressed_fields") is unfold
        assert type(model_admin).__module__ == __name__

    def test_no_method_is_attached_to_the_model(self, monkeypatch, site):
        model = _plain(admin_enabled=True, search_fields=["name"])
        before = set(vars(model))

        _generate(monkeypatch, model)

        assert set(vars(model)) == before
        assert not hasattr(model, "get_admin_fields")
        assert not hasattr(model, "register_admin")
        assert DynamicModelViewSet._db_search_fields(model) == ("name",)
        assert DynamicModelViewSet._db_search_fields(_plain(admin_enabled=True)) is None

    def test_a_hand_written_admin_registered_first_wins(self, monkeypatch, site):
        model = _plain(admin_enabled=True)
        site.register(model, ModelAdmin)

        _generate(monkeypatch, model)

        assert type(site._registry[model]) is ModelAdmin

    def test_registering_by_hand_afterwards_is_refused_by_django(self, monkeypatch, site):
        model = _plain(admin_enabled=True)
        _generate(monkeypatch, model)

        with pytest.raises(admin.exceptions.AlreadyRegistered):
            site.register(model, ModelAdmin)

    def test_the_app_label_filter_applies(self, monkeypatch, site):
        model = _plain(admin_enabled=True)
        monkeypatch.setattr(global_apps, "get_models", lambda: [model])

        SnapModel.register_all_admins("demo")

        assert model not in site._registry


class TestDefaults:
    def test_form_list_and_search(self, monkeypatch, site):
        model = _plain(_many_columns(), admin_enabled=True, search_fields=["a"])

        _generate(monkeypatch, model)

        model_admin = site._registry[model]
        assert _form_names(model_admin) == [
            "a", "notes", "payload", "blob", "attachment", "owner", "b", "c", "d", "e", "f",
        ]  # fmt: skip
        assert model_admin.list_display == ["id", "a", "b", "c", "d", "e"]
        assert model_admin.search_fields == ["a"]
        assert model_admin.autocomplete_fields == []
        assert model_admin.list_filter == []
        assert model_admin.list_per_page == 100

    def test_snap_field_flags_win_over_the_defaults(self, monkeypatch, site):
        body = {
            "title": snap_field(
                models.CharField(max_length=5), show_in_list=False, searchable=True
            ),
            "secret": snap_field(models.CharField(max_length=5), show_in_form=False),
            "notes": snap_field(models.TextField(), show_in_list=True, filterable=True),
            "owner": snap_field(
                models.ForeignKey(User, on_delete=models.CASCADE, related_name="+"),
                autocomplete=True,
            ),
        }
        model = _plain(body, admin_enabled=True)

        _generate(monkeypatch, model)

        model_admin = site._registry[model]
        assert model_admin.list_display == ["id", "secret", "notes"]
        assert _form_names(model_admin) == ["title", "notes", "owner"]
        assert model_admin.search_fields == ["title"]
        assert model_admin.list_filter == ["notes"]
        assert model_admin.autocomplete_fields == ["owner"]

    def test_every_keyword_reaches_the_admin(self, monkeypatch, site):
        class Mixin:
            marker = True

        class Inline(admin.TabularInline):
            model = Permission

        model = _plain(
            admin_enabled=True,
            admin_list_display_pk=False,
            admin_tabs=[{"title": "t"}],
            snap_inlines=[Inline],
            admin_mixins=[Mixin],
            js_admin_files="x.js",
            css_admin_files=["x.css"],
            compressed_fields=True,
            warn_unsaved_form=False,
            list_filter_submit=False,
            list_per_page=7,
            list_max_show_all=8,
            show_full_result_count=False,
            offline_mode=True,
        )

        _generate(monkeypatch, model)

        model_admin = site._registry[model]
        assert model_admin.list_display == ["name"]
        assert model_admin.inlines == [Inline]
        assert model_admin.marker is True
        assert "x.js" in model_admin.Media.js and "snapadmin/js/offline.js" in model_admin.Media.js
        assert "x.css" in model_admin.Media.css["all"]
        unfold_options = ("tabs", "compressed_fields", "warn_unsaved_form", "list_filter_submit")
        if UNFOLD_ACTIVE:
            assert [getattr(model_admin, name) for name in unfold_options] == [
                [{"title": "t"}], True, False, False,
            ]
        else:  # Django's ModelAdmin has no such options, and none are invented
            assert [name for name in unfold_options if hasattr(model_admin, name)] == []
        assert (model_admin.list_per_page, model_admin.list_max_show_all) == (7, 8)
        assert model_admin.show_full_result_count is False

    def test_a_list_with_no_column_falls_back_to_the_string(self, monkeypatch, site):
        model = _plain(
            {"notes": models.TextField()}, admin_enabled=True, admin_list_display_pk=False
        )

        _generate(monkeypatch, model)

        assert site._registry[model].list_display == ["__str__"]

    def test_read_only_shows_every_field_and_refuses_writes(self, monkeypatch, site):
        model = _plain(_many_columns(), admin_enabled=True, admin_read_only=True)

        _generate(monkeypatch, model)

        model_admin = site._registry[model]
        request = _request()
        assert not model_admin.has_add_permission(request)
        assert not model_admin.has_change_permission(request)
        assert not model_admin.has_delete_permission(request)
        assert "stamp" in model_admin.get_readonly_fields(request, model(pk=1))

    def test_a_snap_property_column_works(self, monkeypatch, site):
        body = {
            "quantity": models.IntegerField(default=2),
            "double": snap_property(show_in_form=True)(lambda obj: obj.quantity * 2),
        }
        model = _plain(body, admin_enabled=True)

        _generate(monkeypatch, model)

        model_admin = site._registry[model]
        column = "SnapFunctionFieldDouble"
        assert model_admin.list_display == ["id", "quantity", column]
        assert column_value(getattr(model_admin, column)(model(quantity=3))) == 6
        assert "snap_form_double" in _form_names(model_admin, model(pk=1))
        assert "snap_form_double" not in _form_names(model_admin)

    def test_a_snap_property_column_is_plain_text_on_the_stock_theme(self, monkeypatch, site):
        monkeypatch.setattr(admin_gen, "UNFOLD_INSTALLED", False, raising=False)
        model = _plain({"label": snap_property()(lambda obj: "x")}, admin_enabled=True)

        _generate(monkeypatch, model)

        assert site._registry[model].SnapFunctionFieldLabel(model()) == "x"


class TestTenant:
    def test_a_tenant_scoped_model_without_scoping_is_refused(self, monkeypatch, site):
        body = {"tenant_id": tenant_field(), "tenant_scoped": True, "name": models.CharField()}
        model = _plain(body, admin_enabled=True)

        with pytest.raises(ImproperlyConfigured, match="snapadmin.E009"):
            _generate(monkeypatch, model)
        assert model not in site._registry

    def test_a_hand_written_admin_still_wins(self, monkeypatch, site):
        body = {"tenant_id": tenant_field(), "tenant_scoped": True}
        model = _plain(body, admin_enabled=True)
        site.register(model, ModelAdmin)

        _generate(monkeypatch, model)

        assert type(site._registry[model]) is ModelAdmin

    def test_with_the_scoping_manager_the_tenant_column_stays_out(self, monkeypatch, site):
        from snapadmin.es import EsManager

        body = {
            "tenant_id": tenant_field(),
            "tenant_scoped": True,
            "name": models.CharField(max_length=5),
            "objects": EsManager(),
        }
        model = _plain(body, admin_enabled=True)

        _generate(monkeypatch, model)

        model_admin = site._registry[model]
        assert model_admin.list_display == ["id", "name"]
        assert admin_gen._plain_form_fields(model) == ["name"]


class TestKeywordTypes:
    @pytest.mark.parametrize(
        ("name", "value"),
        [
            ("admin_enabled", "yes"),
            ("admin_read_only", None),
            ("admin_list_display_pk", 1),
            ("admin_tabs", ["x"]),
            ("snap_inlines", "x"),
            ("admin_mixins", [object()]),
            ("js_admin_files", [1]),
            ("list_per_page", "5"),
            ("list_max_show_all", True),
            ("list_per_page", -1),
        ],
    )
    def test_a_wrong_type_is_a_type_error(self, name, value):
        with pytest.raises(TypeError, match=name):
            snap_model(**{name: value})

    def test_none_is_a_value_for_the_pk_column(self):
        model = _plain(admin_list_display_pk=None)

        assert admin_gen._admin_option(model, "admin_list_display_pk") is None

    def test_a_keyword_wins_on_a_snapmodel_subclass(self, site):
        with isolate_apps("snapadmin"):

            class Gadget(SnapModel):
                list_per_page = 10

                class Meta:
                    app_label = "snapadmin"

        snap_model(list_per_page=3, admin_enabled=True)(Gadget)

        Gadget.register_admin()

        assert site._registry[Gadget].list_per_page == 3

    def test_disabling_by_keyword_wins_on_a_snapmodel_subclass(self, site):
        with isolate_apps("snapadmin"):

            class Hidden(SnapModel):
                class Meta:
                    app_label = "snapadmin"

        snap_model(admin_enabled=False)(Hidden)

        Hidden.register_admin()

        assert Hidden not in site._registry


class TestChecksAndDiagnostics:
    def test_w042_names_keywords_that_do_nothing(self, monkeypatch):
        idle = _plain(list_per_page=5, admin_read_only=True)
        used = _plain(admin_enabled=True, list_per_page=5)
        untouched = _plain()
        monkeypatch.setattr(global_apps, "get_models", lambda: [idle, used, untouched, User])

        (warning,) = checks.check_plain_model_admin_keywords(None)

        assert (warning.id, warning.obj) == ("snapadmin.W042", idle)
        assert "admin_read_only, list_per_page" in warning.msg

    def test_w015_judges_the_real_form(self, monkeypatch, site):
        editable = _plain(admin_enabled=True)
        empty = _plain({"stamp": models.DateTimeField(auto_now=True)}, admin_enabled=True)
        off = _plain({"stamp": models.DateTimeField(auto_now=True)})
        monkeypatch.setattr(global_apps, "get_models", lambda: [editable, empty, off])

        (warning,) = checks.check_empty_admin_forms(None)

        assert warning.msg.endswith(f"{empty._meta.label}.")

    @pytest.mark.parametrize(("enabled", "listed"), [(True, False), (False, True)])
    def test_the_inventory_lists_the_admin_as_inactive_only_when_off(self, enabled, listed):
        model = _plain(admin_enabled=enabled)

        assert ("generated_admin" in inventory._inactive_capabilities(model)) is listed


@pytest.mark.django_db
class TestTheDemoLegacyStockLevel:
    """The whole flow over the demo's opted-in plain model."""

    def test_add_change_delete_write_audit_rows(self, admin_client):
        data = {"sku": "A-1", "warehouse": "north", "on_hand": "4", "reorder_cost": "1.50"}

        added = admin_client.post(reverse("admin:demo_legacystocklevel_add"), data)
        row = LegacyStockLevel.objects.get()
        url = reverse("admin:demo_legacystocklevel_change", args=[row.pk])
        changed = admin_client.post(url, {**data, "on_hand": "9"})
        deleted = admin_client.post(
            reverse("admin:demo_legacystocklevel_delete", args=[row.pk]), {"post": "yes"}
        )

        assert [added.status_code, changed.status_code, deleted.status_code] == [302, 302, 302]
        actions = SnapadminAuditLog.objects.filter(object_id=str(row.pk)).order_by("pk")
        assert [entry.action for entry in actions] == ["create", "update", "delete"]

    def test_a_read_guarded_field_is_hidden_from_list_and_form(self, client):
        user = User.objects.create_user("clerk", password="x", is_staff=True)
        user.user_permissions.set(
            Permission.objects.filter(content_type__model="legacystocklevel").exclude(
                codename="view_stock_cost"
            )
        )
        client.force_login(user)
        row = LegacyStockLevel.objects.create(sku="A-1", warehouse="north", reorder_cost="7.77")

        listing = client.get(reverse("admin:demo_legacystocklevel_changelist"))
        form = client.get(reverse("admin:demo_legacystocklevel_change", args=[row.pk]))

        assert [listing.status_code, form.status_code] == [200, 200]
        assert b"7.77" not in listing.content + form.content
        assert b"reorder_cost" not in form.content

    @override_settings(SNAPADMIN_MASKED_FIELDS={"demo.LegacyStockLevel": ["warehouse"]})
    def test_a_masked_field_is_not_shown_or_searched(self, client):
        user = User.objects.create_user("viewer", password="x", is_staff=True)
        user.user_permissions.set(Permission.objects.filter(content_type__model="legacystocklevel"))
        client.force_login(user)
        row = LegacyStockLevel.objects.create(sku="A-1", warehouse="northwarehouse")
        url = reverse("admin:demo_legacystocklevel_changelist")

        listing = client.get(url)
        found = client.get(url, {"q": "northwarehouse"})
        form = client.get(reverse("admin:demo_legacystocklevel_change", args=[row.pk]))

        assert found.context["cl"].result_count == 0
        assert listing.context["cl"].filter_specs == []
        assert "masked_warehouse" in [
            getattr(column, "__name__", column) for column in listing.context["cl"].list_display
        ]
        assert b'name="warehouse"' not in form.content
