"""``register_inline()``: an inline added to another app's admin, and its checks."""

from __future__ import annotations

from decimal import Decimal

import pytest
from django.contrib import admin
from django.contrib.contenttypes.admin import GenericTabularInline
from django.test import RequestFactory
from django.urls import reverse

from demo.apps.shop.admin import ProductOrderItemInline
from demo.apps.shop.models import Category, Order, OrderItem, Product
from snapadmin import checks, registry
from snapadmin.admin import register_inline
from snapadmin.models import SnapadminAuditLog, SnapSaveMixin


@pytest.fixture
def clean_registry(monkeypatch):
    monkeypatch.setattr(registry, "_EXTRA_INLINES", {})


class ItemInline(admin.TabularInline):
    model = OrderItem
    extra = 0
    fields = ("quantity",)


def _request(user):
    request = RequestFactory().get("/")
    request.user = user
    return request


class TestRegistration:
    def test_class_and_string_targets_share_one_entry(self, clean_registry):
        assert register_inline(Product, ItemInline) is ItemInline
        register_inline("demo.Product", ItemInline)

        assert registry.extra_inlines(Product) == [ItemInline]
        assert registry.inline_registrations() == {"demo.product": [ItemInline]}

    @pytest.mark.parametrize("target", ["shop", "shop.", ".Product", "a.b.c", 3, int])
    def test_wrong_target(self, clean_registry, target):
        with pytest.raises(TypeError):
            register_inline(target, ItemInline)

    @pytest.mark.parametrize("inline", [OrderItem, "ItemInline", ItemInline.__mro__[-1]])
    def test_wrong_inline(self, clean_registry, inline):
        with pytest.raises(TypeError):
            register_inline(Product, inline)

    def test_added_to_an_admin_built_before_the_registration(self, clean_registry, admin_user):
        model_admin = admin.site._registry[Category]
        request = _request(admin_user)
        before = list(model_admin.get_inlines(request, None))

        register_inline(Category, ItemInline)

        assert list(model_admin.get_inlines(request, None)) == [*before, ItemInline]

    def test_an_inline_already_declared_is_not_repeated(self, clean_registry, admin_user):
        model_admin = admin.site._registry[Order]
        declared = list(model_admin.inlines)
        register_inline(Order, declared[0])

        assert list(model_admin.get_inlines(_request(admin_user), None)) == declared


class TestDemoProductPage:
    def test_rows_are_listed_view_only(self, admin_client, admin_user):
        product = Product.objects.create(name="Desk", price=Decimal("5.00"))
        OrderItem.objects.create(product=product, quantity=7, price=Decimal("5.00"))

        response = admin_client.get(reverse("admin:demo_product_change", args=[product.pk]))

        assert response.status_code == 200
        (inline,) = response.context["inline_admin_formsets"]
        assert isinstance(inline.opts, ProductOrderItemInline)
        assert not inline.has_change_permission and not inline.has_add_permission
        assert not inline.has_delete_permission

    def test_no_box_without_sales(self, admin_client):
        product = Product.objects.create(name="Desk", price=Decimal("5.00"))
        url = reverse("admin:demo_product_change", args=[product.pk])

        assert admin_client.get(url).context["inline_admin_formsets"] == []

    def test_child_permissions_decide_who_sees_it(self, django_user_model):
        user = django_user_model.objects.create_user("clerk", password="x", is_staff=True)
        model_admin = admin.site._registry[Product]

        assert model_admin.get_inline_instances(_request(user)) == []


class TestChecks:
    def test_the_demo_is_clean(self):
        assert checks.check_registered_inlines(None) == []
        assert checks.check_save_rows_is_called(None) == []

    def test_unknown_target_is_e045(self, clean_registry):
        register_inline("demo.Nothing", ItemInline)

        [message] = checks.check_registered_inlines(None)
        assert message.id == "snapadmin.E045"

    def test_no_foreign_key_is_e045(self, clean_registry):
        register_inline(Category, ItemInline)

        [message] = checks.check_registered_inlines(None)
        assert message.id == "snapadmin.E045"

    def test_an_inline_without_a_model_is_e045(self, clean_registry):
        register_inline(Product, type("Empty", (admin.TabularInline,), {}))

        [message] = checks.check_registered_inlines(None)
        assert message.id == "snapadmin.E045"

    def test_a_generic_inline_needs_no_foreign_key(self, clean_registry):
        register_inline(
            Product,
            type("Generic", (GenericTabularInline,), {"model": SnapadminAuditLog}),
        )

        assert checks.check_registered_inlines(None) == []

    def test_no_admin_is_w056(self, clean_registry, monkeypatch):
        monkeypatch.delitem(admin.site._registry, Product)
        register_inline(Product, ItemInline)

        [message] = checks.check_registered_inlines(None)
        assert message.id == "snapadmin.W056"

    def test_an_admin_without_the_mixin_is_w056(self, clean_registry, monkeypatch):
        monkeypatch.setitem(admin.site._registry, Product, admin.ModelAdmin(Product, admin.site))
        register_inline(Product, ItemInline)

        [message] = checks.check_registered_inlines(None)
        assert message.id == "snapadmin.W056"

    def test_w045_sees_registered_inlines(self, clean_registry, settings):
        settings.SNAPADMIN_MASKED_FIELDS = {"demo.orderitem": ["quantity"]}
        register_inline(Product, ItemInline)

        assert any("ItemInline" in m.msg for m in checks.check_inlines_use_field_guards(None))

    def test_save_rows_without_the_mixin_is_w057(self, monkeypatch):
        hooked = type("Hooked", (ItemInline,), {"save_rows": lambda *a: None})

        class Plain(admin.ModelAdmin):
            inlines = [hooked]

        class Guarded(SnapSaveMixin, Plain):
            pass

        monkeypatch.setitem(admin.site._registry, Product, Guarded(Product, admin.site))
        assert checks.check_save_rows_is_called(None) == []
        monkeypatch.setitem(admin.site._registry, Product, Plain(Product, admin.site))

        [message] = checks.check_save_rows_is_called(None)
        assert message.id == "snapadmin.W057"
        assert "Hooked" in message.msg

    def test_both_are_registered(self):
        assert checks.check_registered_inlines in checks.ALL_CHECKS
        assert checks.check_save_rows_is_called in checks.ALL_CHECKS
