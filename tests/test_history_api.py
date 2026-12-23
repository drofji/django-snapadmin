"""
tests/test_history_api.py — GET history/… and POST …/restore/.
"""

import pytest
from django.contrib.auth.models import Permission, User
from django.test import override_settings
from rest_framework.test import APIClient

from demo.apps.shop.models import Customer, CustomerProfile, Order, Tag
from snapadmin.models import APIToken
from snapadmin.tenancy import use_all_tenants, use_tenant
from tests.history_support import buyer, make_order, tracked, versions  # noqa: F401

pytestmark = pytest.mark.django_db


def client_for(user, **token_options):
    token = APIToken.create_for_user(user, "history", **token_options)
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Token {token.token_key}")
    return client


def member(*codenames, name="member"):
    user = User.objects.create_user(name, email=f"{name}@example.com")
    user.user_permissions.add(*Permission.objects.filter(codename__in=codenames))
    return User.objects.get(pk=user.pk)


def url(pk, model="Customer", version=None):
    base = f"/api/history/demo/{model}/{pk}/"
    return base if version is None else f"{base}{version}/restore/"


class TestList:
    def test_newest_first_with_changes_and_actor(self, buyer, admin_user):
        client = client_for(admin_user)
        response = client.patch(
            f"/api/models/demo/Customer/{buyer.pk}/", {"first_name": "Via API"}, format="json"
        )
        assert response.status_code == 200
        body = client.get(url(buyer.pk)).json()
        assert body["count"] == 2
        latest, first = body["results"]
        assert latest["action"] == "updated" and latest["actor"] == admin_user.username
        assert latest["changes"] == {"first_name": {"old": "Alice", "new": "Via API"}}
        assert latest["changed_fields"] == ["first_name"]
        assert first["snapshot"]["email"] == "alice@example.com"

    def test_paging(self, buyer, admin_user):
        buyer.first_name = "B"
        buyer.save()
        client = client_for(admin_user)
        page = client.get(url(buyer.pk) + "?limit=1").json()
        assert page["count"] == 2 and len(page["results"]) == 1
        assert page["results"][0]["changes"]["first_name"]["old"] == "Alice"
        assert client.get(url(buyer.pk) + "?offset=1&limit=999").json()["results"][0]["action"] == (
            "created"
        )
        for query in ("?limit=x", "?offset=-1"):
            assert client.get(url(buyer.pk) + query).status_code == 400

    def test_viewer_sees_no_actor_guarded_masked_or_excluded_values(
        self, tracked, monkeypatch, buyer
    ):
        tracked(CustomerProfile)
        profile = CustomerProfile.objects.create(customer=buyer, tax_id="SECRET", bio="private")
        monkeypatch.setattr(
            CustomerProfile, "api_field_permissions", {"newsletter": {"read": "demo.no"}},
            raising=False,
        )
        monkeypatch.setattr(CustomerProfile, "api_exclude_fields", ["customer"], raising=False)
        client = client_for(member("view_customerprofile"))
        with override_settings(SNAPADMIN_MASKING_RULES={
            "demo.CustomerProfile": {"bio": {"replacement": "[redacted]"}}
        }):
            response = client.get(url(profile.pk, "CustomerProfile"))
        item = response.json()["results"][0]
        assert "actor" not in item
        assert item["snapshot"] == {"id": profile.pk, "bio": "[redacted]"}
        assert "SECRET" not in response.content.decode()
        assert "private" not in response.content.decode()

    def test_permission_and_token_scope(self, buyer, admin_user):
        assert client_for(member(name="nobody")).get(url(buyer.pk)).status_code == 403
        scoped = client_for(admin_user, allowed_models=["demo.Product"])
        assert scoped.get(url(buyer.pk)).status_code == 403
        assert APIClient().get(url(buyer.pk)).status_code in (401, 403)

    def test_not_found(self, buyer, admin_user):
        client = client_for(admin_user)
        for path in (
            url(999999),
            url("abc"),
            url(1, "Ghost"),
            url(1, "Tag"),
            "/api/history/auth/User/1/",
        ):
            assert client.get(path).status_code == 404, path

    def test_tenants(self, buyer):
        order = make_order(buyer, "other.test")
        client = client_for(member("view_order", "change_order"))
        assert client.get(url(order.pk, "Order")).status_code == 404
        first = versions(Order, order.pk)[0]
        with use_tenant("other.test"):
            order.delete()
        assert client.get(url(first.object_id, "Order")).status_code == 404
        assert client.post(url(first.object_id, "Order", first.pk)).status_code == 404


class TestRestore:
    def test_existing_row(self, buyer, admin_user):
        first = versions(Customer, buyer.pk)[0]
        buyer.first_name = "Changed"
        buyer.save()
        response = client_for(admin_user).post(url(buyer.pk, version=first.pk))
        assert response.status_code == 200, response.content
        assert response.json()["created"] is False
        buyer.refresh_from_db()
        assert buyer.first_name == "Alice"

    def test_needs_change_permission(self, buyer):
        first = versions(Customer, buyer.pk)[0]
        client = client_for(member("view_customer"))
        assert client.post(url(buyer.pk, version=first.pk)).status_code == 403

    def test_a_version_of_another_object_is_not_found(self, buyer, admin_user):
        other = Customer.objects.create(email="o@example.com")
        version = versions(Customer, other.pk)[0]
        response = client_for(admin_user).post(url(buyer.pk, version=version.pk))
        assert response.status_code == 404

    def test_deleted_row_needs_add_permission(self, buyer, admin_user):
        first = versions(Customer, buyer.pk)[0]
        pk = buyer.pk
        buyer.delete()
        assert client_for(member("change_customer")).post(url(pk, version=first.pk)).status_code == 403
        session = APIClient()
        with override_settings(SNAPADMIN_API_AUTHENTICATION_CLASSES=[
            "rest_framework.authentication.SessionAuthentication"
        ]):
            session.force_login(member("change_customer", name="second"))
            assert session.post(url(pk, version=first.pk)).status_code == 403
        response = client_for(admin_user).post(url(pk, version=first.pk))
        assert response.json()["created"] is True
        assert Customer.objects.filter(pk=pk).exists()

    @pytest.mark.parametrize(
        "attribute,value,status",
        [
            ("api_read_only", True, 405),
            ("api_http_method_names", ["get", "post"], 405),
            ("api_http_method_names", ["get", "patch"], 200),
        ],
    )
    def test_the_models_method_policy(self, monkeypatch, buyer, admin_user, attribute, value, status):
        first = versions(Customer, buyer.pk)[0]
        monkeypatch.setattr(Customer, attribute, value, raising=False)
        response = client_for(admin_user).post(url(buyer.pk, version=first.pk))
        assert response.status_code == status

    def test_validation_error_is_400(self, monkeypatch, buyer, admin_user):
        first = versions(Customer, buyer.pk)[0]
        monkeypatch.setattr(Customer, "api_write_fields", [])
        buyer.delete()
        response = client_for(admin_user).post(url(first.object_id, version=first.pk))
        assert response.status_code == 400

    def test_a_row_moved_to_another_tenant_is_not_found(self, buyer):
        order = make_order(buyer)
        first = versions(Order, order.pk)[0]
        with use_all_tenants():
            Order.objects.filter(pk=order.pk).update(tenant_id="other.test")
        client = client_for(member("view_order", "change_order"))
        assert client.post(url(order.pk, "Order", first.pk)).status_code == 404

    def test_a_version_the_restore_refuses_to_see_is_404(self, monkeypatch, buyer, admin_user):
        from snapadmin import history

        first = versions(Customer, buyer.pk)[0]

        def hidden(*args, **kwargs):
            raise history.SnapObjectVersion.DoesNotExist

        monkeypatch.setattr(history, "restore_version", hidden)
        response = client_for(admin_user).post(url(buyer.pk, version=first.pk))
        assert response.status_code == 404
        assert Tag
