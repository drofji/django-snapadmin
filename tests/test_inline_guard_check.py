"""snapadmin.W045 (unguarded inlines), W025 for field guards, E029 for the bind hook."""

from __future__ import annotations

import pytest
from django.contrib import admin
from django.test import override_settings

from demo.apps.shop.models import Category, LegacyStockLevel, Product
from snapadmin import checks
from snapadmin import admin as snap_admin
from snapadmin.models import PIIMaskingAdminMixin


def _install(monkeypatch, inline_cls):
    class ParentAdmin(admin.ModelAdmin):
        inlines = [inline_cls]

    monkeypatch.setitem(admin.site._registry, Category, ParentAdmin(Category, admin.site))


def _inline(model_, *bases):
    return type("ChildInline", bases or (admin.TabularInline,), {"model": model_})


def _named(messages, inline_name="ChildInline"):
    return [m for m in messages if inline_name in m.msg]


class TestUnguardedInlines:
    def test_read_guarded_model_behind_a_plain_inline_is_reported(self, monkeypatch):
        _install(monkeypatch, _inline(LegacyStockLevel))

        [message] = _named(checks.check_inlines_use_field_guards(None))

        assert message.id == "snapadmin.W045"
        assert "shop" in message.msg or "demo" in message.msg
        assert "SnapGuardedInlineMixin" in message.hint

    @override_settings(SNAPADMIN_MASKED_FIELDS={"demo.product": ["name"]})
    def test_masked_model_behind_a_plain_inline_is_reported(self, monkeypatch):
        _install(monkeypatch, _inline(Product))

        assert [m.id for m in _named(checks.check_inlines_use_field_guards(None))] == [
            "snapadmin.W045"
        ]

    @pytest.mark.parametrize(
        "bases",
        [
            (snap_admin.SnapGuardedInlineMixin, admin.TabularInline),
            (PIIMaskingAdminMixin, admin.StackedInline),
            (snap_admin.SnapTabularInline,),
        ],
    )
    def test_guarded_inlines_are_fine(self, monkeypatch, bases):
        _install(monkeypatch, _inline(LegacyStockLevel, *bases))

        assert _named(checks.check_inlines_use_field_guards(None)) == []

    @override_settings(SNAPADMIN_MASKED_FIELDS={}, SNAPADMIN_MASKING_RULES={})
    @pytest.mark.parametrize(
        "rules", [{}, {"name": {"write": "demo.x"}}, {"name": "hostile"}, ["name"]]
    )
    def test_nothing_to_hide_from_reading(self, monkeypatch, rules):
        monkeypatch.setattr(Product, "api_field_permissions", rules, raising=False)
        _install(monkeypatch, _inline(Product))

        assert _named(checks.check_inlines_use_field_guards(None)) == []

    def test_the_old_private_name_stays(self):
        assert snap_admin._GuardedInlineMixin is snap_admin.SnapGuardedInlineMixin

    def test_registered(self):
        assert checks.check_inlines_use_field_guards in checks.ALL_CHECKS


class TestHandWrittenAdminOfAGuardedModel:
    @override_settings(SNAPADMIN_MASKED_FIELDS={}, SNAPADMIN_MASKING_RULES={})
    @pytest.mark.parametrize("side", ["read", "write"])
    def test_is_reported_by_w025(self, monkeypatch, side):
        monkeypatch.setattr(Product, "api_field_permissions", {"name": {side: "demo.x"}}, False)
        monkeypatch.setitem(admin.site._registry, Product, admin.ModelAdmin(Product, admin.site))

        [message] = checks.check_masked_models_use_masking_admin(None)

        assert message.id == "snapadmin.W025"
        assert Product._meta.label in message.msg


def _good_hook(tenant, connection):
    return None


async def _async_hook(tenant, connection):
    return None


def _one_argument(tenant):
    return None


def _hook_errors():
    return [
        m
        for m in checks.check_setting_values(None)
        if "SNAPADMIN_TENANT_BIND_HOOK" in m.msg
    ]


class TestTenantBindHookSetting:
    @pytest.mark.parametrize("value", [None, "", _good_hook, f"{__name__}._good_hook", max])
    def test_usable_values_pass(self, value):
        with override_settings(SNAPADMIN_TENANT_BIND_HOOK=value):
            assert _hook_errors() == []

    @pytest.mark.parametrize(
        "value",
        [
            "no.such.module.hook",
            f"{__name__}.missing",
            "nodots",
            42,
            _async_hook,
            _one_argument,
        ],
    )
    def test_unusable_values_are_e029(self, value):
        with override_settings(SNAPADMIN_TENANT_BIND_HOOK=value):
            assert [m.id for m in _hook_errors()] == ["snapadmin.E029"]
