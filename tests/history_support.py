"""Shared fixtures for the object-history tests."""

from decimal import Decimal

import pytest

from snapadmin import history


@pytest.fixture
def tracked(monkeypatch):
    """Switch history on for a model for one test."""
    switched = []

    def switch(model, **attrs):
        original = history.tracked_model(model)
        for name, value in {"track_history": True, **attrs}.items():
            monkeypatch.setattr(model, name, value, raising=False)
        history.connect_history_receivers()
        if original is None:
            switched.append(model)
        return model

    yield switch
    for model in switched:
        history.disconnect_history_receivers(model)


@pytest.fixture
def buyer(db):
    from demo.apps.shop.models import Customer

    return Customer.objects.create(
        first_name="Alice", last_name="Smith", email="alice@example.com", active=True
    )


def make_order(customer, tenant="example.com", total="10.00"):
    from demo.apps.shop.models import Order
    from snapadmin.tenancy import use_tenant

    with use_tenant(tenant):
        return Order.objects.create(customer=customer, total=Decimal(total), tenant_id=tenant)


def versions(model, pk):
    """Every tenant's versions of one row, oldest first."""
    return list(history.versions_of_table(model).filter(object_id=str(pk)).order_by("id"))
