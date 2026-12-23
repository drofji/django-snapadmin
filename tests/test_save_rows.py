"""An inline's ``save_rows`` hook: the domain function writes, SnapAdmin only audits."""

from __future__ import annotations

from decimal import Decimal

import pytest
from django.contrib import admin
from django.core.exceptions import ValidationError
from django.urls import reverse

from demo.apps.shop.models import Order, OrderItem, Product
from snapadmin import registry
from snapadmin.admin import register_inline
from snapadmin.models import SnapadminAuditLog
from tests.conftest import DEFAULT_TEST_TENANT

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def clean_registry(monkeypatch):
    monkeypatch.setattr(registry, "_EXTRA_INLINES", {})


def _hooked(monkeypatch, hook):
    """The demo's OrderItem inline on Order, with ``save_rows`` set to ``hook``."""
    inline = admin.site._registry[Order].inlines[0]
    monkeypatch.setattr(inline, "save_rows", hook, raising=False)


def _payload(order, customer, rows, initial):
    data = {
        "customer": customer.pk,
        "total": "12.00",
        "items-TOTAL_FORMS": str(len(rows)),
        "items-INITIAL_FORMS": str(initial),
        "items-MIN_NUM_FORMS": "0",
        "items-MAX_NUM_FORMS": "1000",
    }
    for index, row in enumerate(rows):
        data.update({f"items-{index}-{key}": value for key, value in row.items()})
        data[f"items-{index}-order"] = order.pk
    return data


def _rows(order, product):
    kept = OrderItem.objects.create(order=order, product=product, quantity=1, price=Decimal("1.00"))
    gone = OrderItem.objects.create(order=order, product=product, quantity=2, price=Decimal("2.00"))
    base = {"product": product.pk, "price": "1.00"}
    return (
        [
            {**base, "id": kept.pk, "quantity": "5"},
            {**base, "id": gone.pk, "quantity": "2", "price": "2.00", "DELETE": "on"},
            {**base, "quantity": "9"},
        ],
        kept,
        gone,
    )


@pytest.fixture
def product():
    return Product.objects.create(name="Desk", price=Decimal("1.00"))


def _post(client, order, customer, rows, initial=2):
    url = reverse("admin:demo_order_change", args=[order.pk])
    return client.post(url, _payload(order, customer, rows, initial))


def test_the_hook_gets_the_rows_and_nothing_else_writes_them(
    monkeypatch, admin_client, order, customer, product
):
    seen = {}

    def hook(self, request, parent, changed, deleted):
        seen.update(parent=parent, changed=changed, deleted=deleted)

    _hooked(monkeypatch, hook)
    rows, kept, gone = _rows(order, product)

    response = _post(admin_client, order, customer, rows)

    assert response.status_code == 302, response.context["errors"]
    assert seen["parent"] == order
    assert [(i.quantity, i._state.adding) for i in seen["changed"]] == [(5, False), (9, True)]
    assert seen["changed"][1].order_id == order.pk
    assert seen["changed"][1].snap_form_data["quantity"] == 9
    assert [i.pk for i in seen["deleted"]] == [gone.pk]
    # The hook saved nothing, so nothing changed.
    assert sorted(OrderItem.objects.values_list("quantity", flat=True)) == [1, 2]


def test_audit_rows_follow_a_successful_hook(monkeypatch, admin_client, order, customer, product):
    def hook(self, request, parent, changed, deleted):
        for item in changed:
            item.save()
        for item in deleted:
            item.delete()

    _hooked(monkeypatch, hook)
    rows, kept, gone = _rows(order, product)
    gone_pk = str(gone.pk)

    assert _post(admin_client, order, customer, rows).status_code == 302

    logged = SnapadminAuditLog.objects.filter(model="orderitem")
    assert sorted(logged.values_list("action", flat=True)) == ["create", "delete", "update"]
    assert logged.get(action="delete").object_id == gone_pk
    assert sorted(OrderItem.objects.values_list("quantity", flat=True)) == [5, 9]


def test_a_validation_error_rolls_the_parent_back(
    monkeypatch, admin_client, order, customer, product
):
    def hook(self, request, parent, changed, deleted):
        changed[0].save()
        raise ValidationError("Not enough stock.")

    _hooked(monkeypatch, hook)
    rows, kept, gone = _rows(order, product)

    response = _post(admin_client, order, customer, rows)

    url = reverse("admin:demo_order_change", args=[order.pk])
    assert (response.status_code, response.url) == (302, url)
    assert "Not enough stock." in admin_client.get(url).content.decode()
    order.refresh_from_db()
    kept.refresh_from_db()
    assert order.total == Decimal("99.99")
    assert kept.quantity == 1
    assert not SnapadminAuditLog.objects.filter(model__in=["order", "orderitem"]).exists()


def test_other_errors_propagate(monkeypatch, admin_client, order, customer, product):
    def hook(self, request, parent, changed, deleted):
        raise RuntimeError("boom")

    _hooked(monkeypatch, hook)
    rows, *_ = _rows(order, product)

    with pytest.raises(RuntimeError):
        _post(admin_client, order, customer, rows)


def test_not_called_when_no_row_changed(monkeypatch, admin_client, order, customer):
    calls = []
    _hooked(monkeypatch, lambda self, *args: calls.append(args))

    assert _post(admin_client, order, customer, [], initial=0).status_code == 302
    assert calls == []


def test_without_the_hook_the_orm_saves(admin_client, order, customer, product):
    rows, kept, gone = _rows(order, product)

    assert _post(admin_client, order, customer, rows).status_code == 302
    assert sorted(OrderItem.objects.values_list("quantity", flat=True)) == [5, 9]


def test_new_rows_are_stamped_with_the_tenant(monkeypatch, admin_client, customer):
    """A tenant-scoped child reaches the hook with the bound tenant set."""
    seen = []

    def hook(self, request, parent, changed, deleted):
        seen.extend(changed)

    inline = type(
        "OrderRows",
        (admin.TabularInline,),
        {"model": Order, "extra": 0, "fields": ("total",), "save_rows": hook},
    )
    register_inline(type(customer), inline)
    url = reverse("admin:demo_customer_change", args=[customer.pk])
    page = admin_client.get(url)
    forms = page.context["adminform"].form
    data = {
        name: forms[name].value() or ""
        for name in forms.fields
        if forms[name].value() not in (None, False)
    }
    prefix = page.context["inline_admin_formsets"][-1].formset.prefix
    data.update(
        {
            f"{prefix}-TOTAL_FORMS": "1",
            f"{prefix}-INITIAL_FORMS": "0",
            f"{prefix}-0-total": "3.00",
            f"{prefix}-0-customer": customer.pk,
        }
    )

    response = admin_client.post(url, data)

    assert response.status_code == 302, response.context["errors"]
    assert [o.tenant_id for o in seen] == [DEFAULT_TEST_TENANT]
    assert not Order.objects.filter(total=Decimal("3.00")).exists()
