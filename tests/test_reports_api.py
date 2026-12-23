"""
tests/test_reports_api.py — ``GET reports/<app>/<model>/[<name>/]``.
"""

from decimal import Decimal

import pytest
from django.contrib.auth.models import Permission, User
from rest_framework.test import APIClient

from demo.apps.shop.models import Customer, Order, Product
from snapadmin import Report
from snapadmin.models import APIToken
from tests.history_support import make_order

pytestmark = pytest.mark.django_db


def url(model="Order", name=None):
    base = f"/api/reports/demo/{model}/"
    return f"{base}{name}/" if name else base


def client_for(user, **options):
    token = APIToken.create_for_user(user, "t", **options)
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Token {token.token_key}")
    return client


def member(*codenames):
    user = User.objects.create_user("m", email="m@example.com")
    user.user_permissions.add(*Permission.objects.filter(codename__in=codenames))
    return user


def test_list_and_result(admin_user, db):
    buyer = Customer.objects.create(email="a@example.com", origin="status_a")
    make_order(buyer, total="12.50")
    make_order(buyer, tenant="other.test", total="99.00")
    client = client_for(admin_user, tenant_id="example.com")
    assert client.get(url()).json() == {
        "results": [
            {"name": "orders-per-month", "title": "Orders per month"},
            {"name": "orders-per-origin", "title": "Orders per customer origin"},
        ]
    }
    body = client.get(url(name="orders-per-month")).json()
    assert [(row["count"], row["total"]) for row in body["rows"]] == [(1, "12.50")]


def test_exact_decimals(admin_user):
    Product.objects.create(name="a", price=Decimal("0.10"))
    Product.objects.create(name="b", price=Decimal("0.20"))
    body = client_for(admin_user).get(url("Product", "stock-value")).json()
    assert body["rows"] == [{"group": None, "products": 2, "value": "0.30"}]


def test_refused_is_hidden(db):
    client = client_for(member("view_order"))
    assert client.get(url()).json()["results"] == [
        {"name": "orders-per-month", "title": "Orders per month"}
    ]
    assert client.get(url(name="orders-per-origin")).status_code == 404
    assert client.get(url(name="nope")).status_code == 404


def test_token_scope(admin_user):
    client = client_for(admin_user, allowed_models=["demo.Order"])
    assert client.get(url(name="orders-per-origin")).status_code == 404
    assert [r["name"] for r in client.get(url()).json()["results"]] == ["orders-per-month"]
    assert client.get(url("Product")).status_code == 403


def test_api_excluded_field(admin_user, monkeypatch):
    monkeypatch.setattr(Customer, "api_exclude_fields", ["origin"])
    client = client_for(admin_user)
    assert client.get(url(name="orders-per-origin")).status_code == 404


def test_masked_field(admin_user, settings):
    settings.SNAPADMIN_MASKED_FIELDS = {"demo.Customer": ["origin"]}
    client = client_for(member("view_order", "view_customer"))
    assert client.get(url(name="orders-per-origin")).status_code == 404


def test_session_authentication(admin_user, settings):
    settings.SNAPADMIN_API_AUTHENTICATION_CLASSES = [
        "rest_framework.authentication.SessionAuthentication"
    ]
    client = APIClient()
    client.force_login(admin_user)
    assert client.get(url(name="orders-per-origin")).status_code == 200


def test_permissions_and_unknown_models(admin_user):
    assert APIClient().get(url()).status_code in (401, 403)
    assert client_for(member("view_customer")).get(url()).status_code == 403
    client = client_for(admin_user)
    assert client.get("/api/reports/demo/Nope/").status_code == 404
    assert client.get("/api/reports/auth/User/").status_code == 404
    assert client.get(url("Tag")).json() == {"results": []}


def test_plain_model_has_the_endpoint_only(admin_user):
    from django.contrib.auth.models import Group

    from snapadmin import registry, snap_model

    before = registry.meta_for(Group)
    try:
        snap_model(subject_path=None, snap_reports=[Report("all")])(Group)
        Group.objects.create(name="g")
        body = client_for(admin_user).get("/api/reports/auth/Group/all/").json()
        assert body["rows"] == [{"count": 1}]
        assert Order in registry._REGISTRY
    finally:
        registry._REGISTRY.pop(Group, None)
        if before:
            registry.register(Group, **before)
