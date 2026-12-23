"""
tests/test_history_restore.py — restore_version() rules.
"""

from decimal import Decimal

import pytest
from django.contrib.auth.models import Permission, User
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError
from django.test import RequestFactory, override_settings

from demo.apps.shop.models import Customer, CustomerProfile, LegacyStockLevel, Order, Product, Tag
from snapadmin import history
from snapadmin.history import SnapObjectVersion, restore_version
from snapadmin.models import SnapadminAuditLog
from snapadmin.registry import _REGISTRY
from snapadmin.tenancy import use_all_tenants, use_tenant
from tests.history_support import buyer, make_order, tracked, versions  # noqa: F401

pytestmark = pytest.mark.django_db

MASK_EMAIL = override_settings(SNAPADMIN_MASKED_FIELDS={"demo.Customer": ["email"]})


@pytest.fixture
def stock(monkeypatch):
    """History on the plain (decorated) demo model."""

    def switch(**keywords):
        entry = {**_REGISTRY[LegacyStockLevel], "track_history": True, **keywords}
        monkeypatch.setitem(_REGISTRY, LegacyStockLevel, entry)
        history.connect_history_receivers()

    yield switch
    history.disconnect_history_receivers(LegacyStockLevel)


def request_for(user):
    request = RequestFactory().post("/")
    request.user = user
    return request


def edited(buyer, **changes):
    """The first version of ``buyer``, after changing it."""
    first = versions(Customer, buyer.pk)[0]
    for name, value in changes.items():
        setattr(buyer, name, value)
    buyer.save()
    return first


class TestExistingRow:
    def test_values_come_back_and_one_restored_version_and_audit_row_are_written(
        self, buyer, admin_user
    ):
        first = edited(buyer, first_name="Changed", email="new@example.com")
        result = restore_version(first, user=admin_user, request=request_for(admin_user))
        buyer.refresh_from_db()
        assert (buyer.first_name, buyer.email) == ("Alice", "alice@example.com")
        assert not result.created and "first_name" in result.restored
        assert [v.action for v in versions(Customer, buyer.pk)] == ["created", "updated", "restored"]
        entry = SnapadminAuditLog.objects.get(model="customer", action="update")
        assert entry.changes["first_name"] == {"old": "Changed", "new": "Alice"}

    def test_a_masked_field_is_not_restored(self, buyer):
        first = edited(buyer, first_name="Changed", email="new@example.com")
        editor = User.objects.create_user("editor")
        with MASK_EMAIL:
            result = restore_version(first, user=editor)
        buyer.refresh_from_db()
        assert buyer.email == "new@example.com" and buyer.first_name == "Alice"
        assert "email" in result.skipped

    @pytest.mark.parametrize("side", ["read", "write"])
    def test_a_guarded_field_is_not_restored(self, monkeypatch, buyer, side):
        first = edited(buyer, first_name="Changed")
        monkeypatch.setattr(
            Customer, "api_field_permissions", {"first_name": {side: "demo.nope"}}, raising=False
        )
        result = restore_version(first, user=User.objects.create_user("editor"))
        buyer.refresh_from_db()
        assert buyer.first_name == "Changed" and "first_name" in result.skipped
        # Trusted code has no field limits.
        assert "first_name" in restore_version(first).restored

    def test_api_lists_apply(self, monkeypatch, buyer, admin_user):
        first = edited(buyer, first_name="Changed", last_name="Changed")
        monkeypatch.setattr(Customer, "api_write_fields", ["last_name"])
        monkeypatch.setattr(Customer, "api_exclude_fields", ["origin"], raising=False)
        result = restore_version(first, user=admin_user, api=True)
        assert result.restored == ["last_name"]
        assert {"first_name", "origin"} <= set(result.skipped)

    def test_nothing_to_restore_saves_nothing(self, monkeypatch, buyer, admin_user):
        first = edited(buyer, first_name="Changed")
        monkeypatch.setattr(Customer, "api_write_fields", [])
        assert restore_version(first, user=admin_user, api=True).restored == []
        buyer.refresh_from_db()
        assert buyer.first_name == "Changed"

    def test_the_tenant_of_a_row_never_changes(self, buyer):
        order = make_order(buyer, "acme.test")
        first = versions(Order, order.pk)[0]
        with use_all_tenants():
            Order.objects.filter(pk=order.pk).update(tenant_id="other.test")
            with pytest.raises(SnapObjectVersion.DoesNotExist):
                restore_version(first)
        with use_tenant("acme.test"), pytest.raises(SnapObjectVersion.DoesNotExist):
            restore_version(first)
        with use_tenant("other.test"), pytest.raises(SnapObjectVersion.DoesNotExist):
            restore_version(first)

    def test_invalid_state_is_a_validation_error(self, buyer):
        first = versions(Customer, buyer.pk)[0]
        SnapObjectVersion.objects.filter(pk=first.pk).update(
            snapshot={**first.snapshot, "origin": "nonsense"}
        )
        with pytest.raises(ValidationError):
            restore_version(SnapObjectVersion.objects.get(pk=first.pk))

    def test_a_database_conflict_is_a_validation_error(self, monkeypatch, buyer):
        first = edited(buyer, first_name="Changed")

        def clash(self, *args, **kwargs):
            raise IntegrityError("duplicate")

        monkeypatch.setattr(Customer, "save", clash)
        with pytest.raises(ValidationError, match="conflicts"):
            restore_version(first)

    def test_untracked_models_are_refused(self, monkeypatch, buyer):
        first = versions(Customer, buyer.pk)[0]
        monkeypatch.setattr(Customer, "track_history", False)
        with pytest.raises(ValidationError):
            restore_version(first)
        with pytest.raises(ValidationError):
            restore_version(SnapObjectVersion(app_label="demo", model="ghost", object_id="1"))


class TestDeletedRow:
    def test_recreated_with_its_key_and_creation_date(self, buyer, admin_user):
        order = make_order(buyer)
        pk, created_at = order.pk, order.created_at
        first = versions(Order, pk)[0]
        with use_tenant("example.com"):
            order.delete()
            result = restore_version(first, user=admin_user, request=request_for(admin_user))
            restored = Order.objects.get(pk=pk)
        assert result.created
        assert (restored.tenant_id, restored.created_at) == ("example.com", created_at)
        assert restored.total == Decimal("10.00") and restored.customer_id == buyer.pk
        assert versions(Order, pk)[-1].action == "restored"
        assert SnapadminAuditLog.objects.filter(model="order", action="create").exists()

    def test_another_tenants_deleted_row_is_not_found(self, buyer):
        order = make_order(buyer, "acme.test")
        first = versions(Order, order.pk)[0]
        with use_tenant("acme.test"):
            order.delete()
        with use_tenant("other.test"), pytest.raises(SnapObjectVersion.DoesNotExist):
            restore_version(first)
        with use_all_tenants():
            assert restore_version(first).instance.tenant_id == "acme.test"

    def test_a_field_the_user_may_not_set_refuses_the_whole_restore(self, buyer):
        first = versions(Customer, buyer.pk)[0]
        pk = buyer.pk
        buyer.delete()
        with MASK_EMAIL, pytest.raises(ValidationError, match="email"):
            restore_version(first, user=User.objects.create_user("editor"))
        assert not Customer.objects.filter(pk=pk).exists()

    def test_api_restore_keeps_server_managed_fields(self, buyer, admin_user):
        order = make_order(buyer)
        first = versions(Order, order.pk)[0]
        with use_tenant("example.com"):
            order.delete()
            assert restore_version(first, user=admin_user, api=True).created

    def test_encrypted_fields_stay_empty_and_are_reported(self, tracked, buyer, admin_user):
        tracked(CustomerProfile)
        profile = CustomerProfile.objects.create(customer=buyer, tax_id="SECRET", bio="b")
        first = versions(CustomerProfile, profile.pk)[0]
        profile.delete()
        result = restore_version(first, user=admin_user)
        assert "tax_id" in result.skipped
        assert not CustomerProfile.objects.get(pk=result.instance.pk).tax_id

    def test_a_required_field_that_is_not_stored_refuses(self, stock):
        stock(history_exclude_fields=["sku"])
        level = LegacyStockLevel.objects.create(sku="s", warehouse="w")
        pk = level.pk
        first = versions(LegacyStockLevel, pk)[0]
        level.delete()
        with pytest.raises(ValidationError, match="sku"):
            restore_version(first)

    def test_a_missing_file_is_skipped(self, tracked, settings, tmp_path):
        settings.MEDIA_ROOT = str(tmp_path)
        tracked(Product)
        from demo.apps.shop.models import Showcase

        tracked(Showcase)
        item = Showcase.objects.create(
            **_showcase_values(), file_field=SimpleUploadedFile("a.txt", b"x")
        )
        first = versions(Showcase, item.pk)[0]
        item.file_field.storage.delete(item.file_field.name)
        item.delete()
        result = restore_version(first)
        assert "file_field" in result.skipped

    def test_dual_models_are_reindexed_after_the_date_is_written_back(
        self, monkeypatch, buyer
    ):
        order = make_order(buyer)
        first = versions(Order, order.pk)[0]
        indexed = []
        monkeypatch.setattr(history, "is_es_mirrored", lambda model: True)
        monkeypatch.setattr(Order, "index_in_es", lambda self: indexed.append(self.created_at))
        with use_tenant("example.com"):
            order.delete()
            restore_version(first)
        assert indexed[-1] == order.created_at

    def test_an_unmirrored_model_is_not_reindexed(self, monkeypatch, buyer):
        order = make_order(buyer)
        first = versions(Order, order.pk)[0]
        monkeypatch.setattr(history, "is_es_mirrored", lambda model: False)
        with use_tenant("example.com"):
            order.delete()
            assert restore_version(first).created


def _showcase_values():
    from demo.apps.shop.models import Showcase

    values = {}
    for field in Showcase._meta.concrete_fields:
        if history._is_required(field) and not field.primary_key and field.name != "file_field":
            values[field.name] = "x"
    return values


class TestPlainAndInheritedModels:
    def test_plain_model(self, stock):
        stock()
        level = LegacyStockLevel.objects.create(sku="s", warehouse="w", on_hand=3)
        first = versions(LegacyStockLevel, level.pk)[0]
        level.on_hand = 9
        level.save()
        restore_version(first)
        level.refresh_from_db()
        assert level.on_hand == 3

    def test_key_fields_cover_parents(self):
        class Parent:
            class _meta:
                pk = type("F", (), {"name": "id"})
                parents = {}

        class Link:
            name = "parent_ptr"

        class Child:
            class _meta:
                pk = Link
                parents = {Parent: Link, type("Unlinked", (Parent,), {}): None}

        assert history._key_fields(Child) == {"parent_ptr", "id"}
