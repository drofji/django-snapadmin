"""
tests/test_admin_field_permissions.py — ``api_field_permissions`` holds in the admin

A field the viewer may not read is left out of the list, form, search, filters,
lookups, ordering, date drill-down and history; one they may read but not write is
read-only. The same applies to a hand-written ``ModelAdmin`` that takes
``PIIMaskingAdminMixin``. Run under both themes (``SNAPADMIN_TEST_ADMIN_THEME``).
"""

from __future__ import annotations

from decimal import Decimal
from unittest.mock import patch

import pytest
from django.contrib import admin
from django.contrib.admin.models import CHANGE, LogEntry
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.contrib.messages.storage.cookie import CookieStorage
from django.db.models import F
from django.test import RequestFactory, override_settings

from demo.apps.shop.models import Customer, LegacyStockLevel, OrderItemInline
from snapadmin import admin_gen
from snapadmin.admin import SnapStackedInline, SnapTabularInline
from snapadmin.models import PIIMaskingAdminMixin, SnapadminAuditLog

READ = {"read": "demo.view_stock_cost"}
WRITE = {"write": "demo.view_stock_cost"}


def _user(name, *codenames):
    user = get_user_model().objects.create_user(username=name, password="x", is_staff=True)
    user.user_permissions.set(Permission.objects.filter(codename__in=codenames))
    return get_user_model().objects.get(pk=user.pk)


@pytest.fixture
def clerk(db):
    return _user(
        "clerk",
        "view_legacystocklevel",
        "add_legacystocklevel",
        "change_legacystocklevel",
        "view_customer",
        "change_customer",
        "view_snapadminauditlog",
    )


@pytest.fixture
def boss(db):
    return get_user_model().objects.create_superuser("boss", password="x")


@pytest.fixture
def row(db):
    return LegacyStockLevel.objects.create(sku="A-1", warehouse="north", reorder_cost=Decimal("77"))


def _hand_written(model=LegacyStockLevel, **attrs):
    """A project's own admin: the mixin in front of the theme's ModelAdmin."""
    defaults = {
        "list_display": ("sku", "warehouse", "reorder_cost", "cost_label"),
        "search_fields": ("sku", "reorder_cost"),
        "list_filter": ("warehouse", "reorder_cost"),
        "ordering": (F("reorder_cost").desc(), "sku"),
    }

    @admin.display(ordering="reorder_cost")
    def cost_label(self, obj):
        return f"cost {obj.reorder_cost}"

    cls = type(
        "StockAdmin",
        (PIIMaskingAdminMixin, admin_gen.ModelAdmin),
        {**defaults, "cost_label": cost_label, **attrs},
    )
    return cls(model, admin.site)


def _request(user, data=None, method="get", **query):
    factory = RequestFactory()
    path = "/admin/demo/legacystocklevel/"
    if method == "post":
        request = factory.post(path, data or {})
    else:
        request = factory.get(path, query)
    request.user = user
    request._dont_enforce_csrf_checks = True
    request._messages = CookieStorage(request)
    return request


def _form_names(model_admin, request, obj=None):
    fieldsets = model_admin.get_fieldsets(request, obj)
    return set(admin_gen._flat_names([n for _t, o in fieldsets for n in o["fields"]]))


class TestHandWrittenAdmin:
    def test_read_guarded_field_is_gone_from_every_surface(self, clerk, row):
        model_admin = _hand_written()
        request = _request(clerk)
        assert model_admin.get_list_display(request) == ["sku", "warehouse"]
        assert model_admin.get_search_fields(request) == ["sku"]
        assert model_admin.get_list_filter(request) == ["warehouse"]
        assert model_admin.get_ordering(request) == ["sku"]
        assert "reorder_cost" not in _form_names(model_admin, request, row)
        assert "reorder_cost" not in model_admin.get_form(request, row).base_fields
        assert not model_admin.lookup_allowed("reorder_cost__gt", "1", request)
        assert "cost_label" not in model_admin.get_sortable_by(request)

    def test_a_viewer_with_the_permission_sees_everything(self, boss, row):
        model_admin = _hand_written()
        request = _request(boss)
        assert model_admin.get_list_display(request) == list(model_admin.list_display)
        assert "reorder_cost" in _form_names(model_admin, request, row)
        assert model_admin.get_ordering(request) == model_admin.ordering
        assert model_admin.lookup_allowed("reorder_cost__gt", "1", request)

    def test_the_rendered_pages_do_not_contain_the_value(self, clerk, row):
        model_admin = _hand_written()
        for response in (
            model_admin.changelist_view(_request(clerk)),
            model_admin.changeform_view(_request(clerk), str(row.pk)),
        ):
            assert response.status_code == 200
            html = response.render().content.decode()
            assert "A-1" in html
            assert "77.00" not in html
            assert "reorder_cost" not in html

    def test_saving_keeps_the_stored_value(self, clerk, row):
        data = {"sku": "A-2", "warehouse": "north", "on_hand": "3", "reorder_cost": "1"}
        response = _hand_written().changeform_view(_request(clerk, data, "post"), str(row.pk))
        assert response.status_code == 302
        row.refresh_from_db()
        assert (row.sku, row.reorder_cost) == ("A-2", Decimal("77"))

    def test_a_declared_form_field_is_removed_too(self, clerk, row):
        from django import forms

        class Declared(forms.ModelForm):
            reorder_cost = forms.DecimalField()

        model_admin = _hand_written(form=Declared)
        assert "reorder_cost" not in model_admin.get_form(_request(clerk), row).base_fields

    def test_write_guard_makes_the_field_read_only(self, clerk, row):
        model_admin = _hand_written()
        with patch.object(LegacyStockLevel, "api_field_permissions", {"sku": WRITE}):
            request = _request(clerk)
            assert "sku" in model_admin.get_readonly_fields(request, row)
            assert "sku" in _form_names(model_admin, request, row)
            assert "sku" not in model_admin.get_form(request, row).base_fields
            data = {"sku": "HACK", "warehouse": "south", "on_hand": "1", "reorder_cost": "77"}
            model_admin.changeform_view(_request(clerk, data, "post"), str(row.pk))
        row.refresh_from_db()
        assert (row.sku, row.warehouse) == ("A-1", "south")

    def test_an_override_without_super_still_does_not_render_a_locked_field_as_input(
        self, clerk, row
    ):
        model_admin = _hand_written(get_readonly_fields=lambda self, request, obj=None: [])
        with patch.object(LegacyStockLevel, "api_field_permissions", {"sku": WRITE}):
            assert "sku" not in _form_names(model_admin, _request(clerk), row)

    def test_list_editable_cannot_clear_a_guarded_value(self, clerk, row):
        model_admin = _hand_written(
            list_display=("sku", "warehouse", "reorder_cost"),
            list_editable=("warehouse", "reorder_cost"),
        )
        formset = model_admin.get_changelist_formset(_request(clerk))
        assert list(formset.form.base_fields) == ["warehouse"]

    def test_prepopulated_fields_do_not_name_a_guarded_field(self, clerk):
        model_admin = _hand_written(prepopulated_fields={"warehouse": ("reorder_cost",), "sku": ("warehouse",)})
        assert model_admin.get_prepopulated_fields(_request(clerk)) == {"sku": ("warehouse",)}

    @pytest.mark.parametrize("declared", [(), (F("sku").asc(),)])
    def test_meta_ordering_by_a_guarded_field_is_replaced(self, clerk, declared):
        model_admin = _hand_written(ordering=declared)
        with patch.object(LegacyStockLevel._meta, "ordering", ["reorder_cost"]):
            expected = declared if declared else ["-pk"]
            assert model_admin.get_ordering(_request(clerk)) == expected

    def test_masked_fields_leave_the_change_form(self, clerk):
        model_admin = _hand_written(Customer, list_display=("first_name",), ordering=(),
                                    search_fields=(), list_filter=())
        with override_settings(SNAPADMIN_MASKED_FIELDS={"demo.Customer": ["email"]}):
            assert "email" not in _form_names(model_admin, _request(clerk))


class TestRequiredGuardedField:
    @pytest.mark.parametrize("side", [READ, WRITE])
    def test_adding_is_refused_with_a_message(self, clerk, side):
        model_admin = _hand_written()
        data = {"sku": "N", "on_hand": "1"}
        with patch.object(LegacyStockLevel, "api_field_permissions", {"warehouse": side}):
            request = _request(clerk, data, "post")
            response = model_admin.add_view(request)
        assert response.status_code == 302
        assert "Warehouse" in [str(m) for m in request._messages][0]
        assert not LegacyStockLevel.objects.exists()

    def test_save_as_new_is_refused_too(self, clerk, row):
        model_admin = _hand_written(save_as=True)
        with patch.object(LegacyStockLevel, "api_field_permissions", {"warehouse": READ}):
            request = _request(clerk, {"_saveasnew": "1", "sku": "N"}, "post")
            response = model_admin.changeform_view(request, str(row.pk))
        assert response.status_code == 302
        assert LegacyStockLevel.objects.count() == 1

    def test_a_field_the_add_form_never_asks_for_does_not_block(self, clerk):
        model_admin = _hand_written(fields=("sku", "on_hand"))
        with patch.object(LegacyStockLevel, "api_field_permissions", {"warehouse": READ}):
            assert model_admin._snap_unfillable(_request(clerk)) == []

    def test_a_guarded_field_with_a_default_does_not_block(self, clerk):
        response = _hand_written().add_view(_request(clerk))
        assert response.status_code == 200

    @pytest.mark.parametrize("base", [SnapTabularInline, SnapStackedInline])
    def test_inline_guards(self, clerk, base):
        inline_class = type("I", (base,), {"model": LegacyStockLevel, "fk_name": None})
        inline = inline_class.__new__(inline_class)
        inline.model, inline.admin_site = LegacyStockLevel, admin.site
        with patch.object(LegacyStockLevel, "api_field_permissions", {"warehouse": READ}):
            assert inline._snap_blocked(_request(clerk))[0] == {"warehouse"}

    def test_a_real_inline_hides_the_field_and_refuses_the_add(self, boss, db):
        from demo.apps.shop.models import Order

        clerk = _user("stock", "add_orderitem", "change_orderitem", "view_orderitem")
        inline = OrderItemInline(Order, admin.site)
        model = OrderItemInline.model
        request = _request(clerk)
        assert inline.has_add_permission(request, None)
        rules = {"quantity": READ, "product": READ}
        with patch.object(model, "api_field_permissions", rules, create=True), patch.object(
            model._meta.get_field("product"), "blank", False
        ):
            formset = inline.get_formset(_request(clerk), None)
            assert "quantity" not in formset.form.base_fields
            assert not inline.has_add_permission(_request(clerk), None)


class TestGeneratedAdmin:
    def test_read_and_write_guards(self, clerk):
        model_admin = admin.site.get_model_admin(Customer)
        customer = Customer.objects.create(first_name="Zed", last_name="Q", email="z@secret.test")
        rules = {"email": READ, "first_name": WRITE}
        with patch.object(Customer, "api_field_permissions", rules, create=True):
            request = _request(clerk)
            names = _form_names(model_admin, request, customer)
            assert "email" not in names and "first_name" in names
            assert "first_name" in model_admin.get_readonly_fields(request, customer)
            assert "email" not in model_admin.get_list_display(request)
            html = model_admin.changeform_view(request, str(customer.pk)).render().content.decode()
        assert "z@secret.test" not in html
        assert "Zed" in html

    def test_wysiwyg_and_computed_columns_follow_their_field(self, clerk):
        from demo.apps.shop.models import Product

        model_admin = admin.site.get_model_admin(Product)
        with patch.object(Product, "api_field_permissions", {"description": READ}, create=True):
            display = model_admin.get_list_display(_request(clerk))
        assert "safe_html_description" not in display

    def test_every_registered_generated_admin_takes_the_guards(self):
        """Class guard: a new SnapAdmin-built admin must take the guard mixin."""
        from snapadmin.masking import _HiddenFieldsAdminMixin

        own = [
            type(a)
            for a in admin.site._registry.values()
            if type(a).__module__ == "snapadmin.admin"
            or getattr(a, "snapadmin_generated_admin", False)
        ]
        assert own and all(issubclass(cls, _HiddenFieldsAdminMixin) for cls in own)

    def test_the_old_import_name_stays(self):
        from snapadmin import masking

        assert admin_gen._HiddenFieldsAdminMixin is masking._HiddenFieldsAdminMixin


class TestHistory:
    def _entries(self, row, user):
        LogEntry.objects.log_actions(
            user_id=user.pk, queryset=[row], action_flag=CHANGE,
            change_message="Reorder Cost: '77' -> '78'", single_object=True,
        )
        LogEntry.objects.log_actions(
            user_id=user.pk, queryset=[row], action_flag=CHANGE,
            change_message=[{"changed": {"fields": ["SKU"]}}], single_object=True,
        )

    @pytest.mark.parametrize("who, shown", [("clerk", False), ("boss", True)])
    def test_history_diffs(self, request, row, who, shown):
        viewer = request.getfixturevalue(who)
        self._entries(row, viewer)
        response = _hand_written().history_view(_request(viewer), str(row.pk))
        html = response.render().content.decode()
        assert ("78" in [e.change_message for e in response.context_data["action_list"]][0] or
                "78" in [e.change_message for e in response.context_data["action_list"]][1]) is shown
        assert ("&#x27;78&#x27;" in html) is shown
        assert "SKU" in html

    def test_audit_log_diff_and_timeline(self, clerk, boss, row):
        entry = SnapadminAuditLog.objects.create(
            action="update", app_label="demo", model="legacystocklevel", object_id=str(row.pk),
            changes={"reorder_cost": {"old": "old-cost", "new": "new-cost"}, "sku": {"old": "a", "new": "A-1"}},
        )
        model_admin = admin.site.get_model_admin(SnapadminAuditLog)
        for viewer, shown in ((clerk, False), (boss, True)):
            found = model_admin.get_object(_request(viewer), str(entry.pk))
            for diff in (model_admin.changes_diff(found), model_admin.masked_changes(found)):
                assert ("new-cost" in diff) is shown
                assert "A-1" in diff
            timeline = model_admin.timeline_view(
                _request(viewer), "demo", "legacystocklevel", str(row.pk)
            )
            assert ("new-cost" in timeline.render().content.decode()) is shown
        # With no viewer in hand a guarded field is left out.
        assert "new-cost" not in model_admin.changes_diff(entry)

    def test_audit_log_of_an_unknown_model_is_left_alone(self, boss):
        model_admin = admin.site.get_model_admin(SnapadminAuditLog)
        entry = SnapadminAuditLog(app_label="gone", model="thing")
        assert model_admin._readable_changes(entry, {"a": 1}, None) == {"a": 1}
        assert model_admin.get_object(_request(boss), "0") is None


def test_a_callable_column_that_orders_by_a_guarded_field_is_dropped(clerk):
    @admin.display(ordering="-reorder_cost")
    def by_cost(obj):
        return obj.sku

    model_admin = _hand_written(list_display=("sku", by_cost))
    assert model_admin.get_list_display(_request(clerk)) == ["sku"]


@pytest.mark.parametrize("installed", [True, False])
def test_the_display_decorator_follows_the_theme(monkeypatch, installed):
    monkeypatch.setattr(admin_gen, "UNFOLD_INSTALLED", installed)

    def column(obj):
        return obj

    assert admin_gen.unfold_display(description="Label")(column).short_description == "Label"
    assert admin_gen.unfold_display()(column) is column
