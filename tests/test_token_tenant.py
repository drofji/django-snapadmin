"""
tests/test_token_tenant.py — an API token bound to one tenant (#28).

``APIToken.tenant_id`` decides the tenant of a request the token authenticates,
after ``SNAPADMIN_TOKEN_TENANT_RESOLVER`` confirms the owner may still work in
it. Everything refuses when that cannot be confirmed.
"""

from __future__ import annotations

import json
from decimal import Decimal

import pytest
from django.contrib import admin
from django.core.exceptions import PermissionDenied
from django.test import RequestFactory
from rest_framework.request import Request
from rest_framework.test import APIClient

from demo.apps.shop.models import Order
from snapadmin import checks, tenancy
from snapadmin.models import APIToken

MINE = "example.com"  # what the demo's default resolvers give admin_user
BOUND = "other.org"

#: user pk → tenants that user may work in; filled per test.
MEMBERS: dict[int, set[str]] = {}
CALLS: list[tuple] = []


def resolver(user, tenant_id):
    CALLS.append((user.pk, tenant_id))
    return tenant_id if tenant_id in MEMBERS.get(user.pk, set()) else None


def boom(user, tenant_id):
    raise RuntimeError("membership table is down")


@pytest.fixture(autouse=True)
def members(settings, admin_user):
    MEMBERS.clear()
    CALLS.clear()
    MEMBERS[admin_user.pk] = {BOUND}
    settings.SNAPADMIN_TOKEN_TENANT_RESOLVER = resolver
    yield MEMBERS
    MEMBERS.clear()


@pytest.fixture
def orders(db, customer):
    return {
        tenant: Order.objects.create(customer=customer, total=Decimal(total), tenant_id=tenant)
        for tenant, total in ((MINE, "11.00"), (BOUND, "22.00"))
    }


def client_for(token):
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Token {token.token_key}")
    return client


@pytest.fixture
def bound_token(admin_user):
    return APIToken.create_for_user(admin_user, "bound", tenant_id=BOUND)


def ids(response):
    body = response.json()
    rows = body["results"] if isinstance(body, dict) else body
    return {row["id"] for row in rows}


ORDERS = "/api/models/demo/Order/"
QUERY = "{ allDemoOrders { id } }"


def graphql(token):
    return client_for(token).post(
        "/api/graphql/", data=json.dumps({"query": QUERY}), content_type="application/json"
    )


class TestOtherTenantsRowsAreUnreachable:
    def test_list_shows_the_tokens_tenant_only(self, bound_token, orders):
        assert ids(client_for(bound_token).get(ORDERS)) == {orders[BOUND].pk}

    def test_search_and_detail(self, bound_token, orders):
        client = client_for(bound_token)
        assert ids(client.get(ORDERS, {"search": orders[MINE].pk})) <= {orders[BOUND].pk}
        assert client.get(f"{ORDERS}{orders[MINE].pk}/").status_code == 404
        assert client.get(f"{ORDERS}{orders[BOUND].pk}/").status_code == 200

    def test_streaming_export(self, bound_token, orders):
        response = client_for(bound_token).get(f"{ORDERS}export/")
        body = b"".join(response.streaming_content).decode()
        assert "22.00" in body and "11.00" not in body

    def test_graphql(self, bound_token, orders):
        rows = graphql(bound_token).json()["data"]["allDemoOrders"]
        assert [int(row["id"]) for row in rows] == [orders[BOUND].pk]

    def test_custom_action(self, bound_token, orders):
        client = client_for(bound_token)
        other = client.post(f"{ORDERS}{orders[MINE].pk}/recalculate_total/")
        assert other.status_code == 404

    def test_a_blank_token_keeps_the_request_tenant(self, admin_user, orders):
        token = APIToken.create_for_user(admin_user, "plain")
        assert ids(client_for(token).get(ORDERS)) == {orders[MINE].pk}
        assert CALLS == []


class TestExportJobs:
    def test_the_job_is_stamped_with_the_tokens_tenant(self, bound_token, orders):
        from snapadmin.jobs import SnapExportJob

        response = client_for(bound_token).post(
            "/api/exports/", {"app_label": "demo", "model": "Order"}, format="json"
        )
        assert response.status_code == 201, response.content
        assert SnapExportJob.objects.get(pk=response.json()["id"]).tenant_id == BOUND

    def test_the_owners_other_tenant_jobs_are_hidden(self, bound_token, admin_user):
        from snapadmin.jobs import SnapExportJob

        def job(tenant):
            return SnapExportJob.objects.create(
                requested_by=admin_user,
                app_label="demo",
                model="Order",
                tenant_id=tenant,
                status=SnapExportJob.Status.COMPLETED,
            )

        theirs, ours, unscoped = job(MINE), job(BOUND), job("")
        client = client_for(bound_token)

        assert ids(client.get("/api/exports/")) == {str(ours.pk), str(unscoped.pk)}
        for url in (f"/api/exports/{theirs.pk}/", f"/api/exports/{theirs.pk}/download/"):
            assert client.get(url).status_code == 404
        assert client.post(f"/api/exports/{theirs.pk}/cancel/").status_code == 404


class TestMembershipIsCheckedOnEveryRequest:
    @pytest.mark.parametrize("url", [ORDERS, "/api/tokens/", "/api/offline-data/demo/Customer/"])
    def test_withdrawn_membership_is_403_and_leaves_nothing_bound(
        self, bound_token, members, url
    ):
        members.clear()
        assert client_for(bound_token).get(url).status_code == 403
        assert tenancy.tenant_context_bound() is False

    def test_graphql_answers_403_not_500(self, bound_token, members, orders):
        members.clear()
        response = graphql(bound_token)
        assert response.status_code == 403
        assert response.json()["errors"]
        assert tenancy.tenant_context_bound() is False

    def test_a_member_reaches_the_offline_view(self, bound_token):
        response = client_for(bound_token).get("/api/offline-data/demo/Customer/")
        assert response.status_code == 200

    @pytest.mark.parametrize(
        "value",
        [None, "resolver_returns_none", "all_tenants", "empty", "true", "coroutine"],
    )
    def test_no_usable_answer_refuses(self, settings, bound_token, value):
        async def later():
            return BOUND

        answers = {
            "resolver_returns_none": None,
            "all_tenants": tenancy.ALL_TENANTS,
            "empty": "",
            "true": True,
        }
        if value is None:
            settings.SNAPADMIN_TOKEN_TENANT_RESOLVER = None
        elif value == "coroutine":
            settings.SNAPADMIN_TOKEN_TENANT_RESOLVER = lambda user, tid: later()
        else:
            settings.SNAPADMIN_TOKEN_TENANT_RESOLVER = lambda user, tid: answers[value]
        assert client_for(bound_token).get(ORDERS).status_code == 403

    def test_any_awaitable_refuses(self, settings, bound_token):
        class Later:
            def __await__(self):
                yield

        settings.SNAPADMIN_TOKEN_TENANT_RESOLVER = lambda user, tid: Later()
        assert client_for(bound_token).get(ORDERS).status_code == 403

    def test_a_failing_resolver_propagates(self, settings, bound_token):
        settings.SNAPADMIN_TOKEN_TENANT_RESOLVER = f"{__name__}.boom"
        with pytest.raises(RuntimeError):
            client_for(bound_token).get(ORDERS)
        assert tenancy.tenant_context_bound() is False

    def test_the_resolver_controls_the_bound_value(self, settings, bound_token):
        settings.SNAPADMIN_TOKEN_TENANT_RESOLVER = lambda user, tid: 7
        request = RequestFactory().get("/")
        request.auth = bound_token
        assert tenancy.resolve_tenant_for_request(request) == 7

    def test_other_authentication_objects_are_ignored(self, settings):
        request = RequestFactory().get("/")
        request.auth = {"tenant_id": BOUND}
        settings.SNAPADMIN_TENANT_RESOLVER = None
        assert tenancy.resolve_tenant_for_request(request) is None

    def test_an_unauthenticated_drf_request_is_not_authenticated_by_reading_it(self, settings):
        class Explodes:
            def authenticate(self, request):
                raise AssertionError("lazy authentication was triggered")

        settings.SNAPADMIN_TENANT_RESOLVER = None
        request = Request(RequestFactory().get("/"), authenticators=[Explodes()])
        assert tenancy.resolve_tenant_for_request(request) is None

    def test_refusal_raises_permission_denied(self, bound_token, members):
        members.clear()
        request = RequestFactory().get("/")
        request.auth = bound_token
        with pytest.raises(PermissionDenied):
            tenancy.resolve_tenant_for_request(request)


class TestTokenApi:
    URL = "/api/tokens/"

    @pytest.fixture
    def plain_token(self, admin_user):
        return APIToken.create_for_user(admin_user, "plain")

    def create(self, token, **body):
        return client_for(token).post(self.URL, {"token_name": "new", **body}, format="json")

    def test_a_member_may_bind_a_token(self, plain_token):
        response = self.create(plain_token, tenant_id=BOUND)
        assert response.status_code == 201
        assert response.json()["tenant_id"] == BOUND

    def test_without_tenant_id_the_token_is_unbound(self, plain_token):
        assert self.create(plain_token).json()["tenant_id"] == ""

    def test_unknown_and_not_allowed_read_the_same(self, plain_token, members):
        first = self.create(plain_token, tenant_id="no-such-tenant")
        members.clear()
        second = self.create(plain_token, tenant_id=BOUND)
        assert first.status_code == second.status_code == 400
        assert first.json()["tenant_id"] == second.json()["tenant_id"]

    def test_a_bound_token_hands_its_tenant_down(self, bound_token):
        assert self.create(bound_token).json()["tenant_id"] == BOUND
        assert self.create(bound_token, tenant_id=BOUND).status_code == 201

    @pytest.mark.parametrize("tenant", [MINE, "", "  "])
    def test_a_bound_token_cannot_escalate(self, bound_token, members, admin_user, tenant):
        members[admin_user.pk] = {BOUND, MINE}
        response = self.create(bound_token, tenant_id=tenant)
        assert response.status_code == 400
        assert "tenant_id" in response.json()
        assert APIToken.objects.count() == 1

    @pytest.mark.parametrize("tenant", [MINE, ""])
    def test_a_bound_token_cannot_touch_other_tokens(self, bound_token, admin_user, tenant):
        other = APIToken.create_for_user(admin_user, "other", tenant_id=tenant)
        client = client_for(bound_token)
        url = f"{self.URL}{other.pk}/"

        assert ids(client.get(self.URL)) == {bound_token.pk}
        assert client.get(url).status_code == 404
        assert client.patch(url, {"token_name": "x"}, format="json").status_code == 404
        assert client.post(f"{url}rotate/").status_code == 404
        assert client.post(f"{url}deactivate/").status_code == 404
        assert client.delete(url).status_code == 404

    def test_rotation_keeps_the_tenant_and_it_is_read_only(self, bound_token):
        response = client_for(bound_token).post(f"{self.URL}{bound_token.pk}/rotate/")
        assert response.json()["tenant_id"] == BOUND
        bound_token.refresh_from_db()
        assert bound_token.tenant_id == BOUND


class TestTokenAdmin:
    def data(self, user, **extra):
        return {"token_name": "t", "user": user.pk, "is_active": "on", **extra}

    def add(self, admin_client, data):
        return admin_client.post("/admin/snapadmin/apitoken/add/", data)

    def test_an_accepted_tenant_is_saved(self, admin_client, admin_user):
        response = self.add(admin_client, self.data(admin_user, tenant_id=BOUND))
        assert response.status_code == 302
        assert APIToken.objects.get().tenant_id == BOUND

    def test_a_refused_tenant_is_a_field_error(self, admin_client, admin_user):
        response = self.add(admin_client, self.data(admin_user, tenant_id=MINE))
        assert response.status_code == 200
        assert "tenant_id" in response.context["adminform"].form.errors
        assert not APIToken.objects.exists()

    def test_no_tenant_needs_no_resolver(self, admin_client, admin_user, settings):
        settings.SNAPADMIN_TOKEN_TENANT_RESOLVER = None
        assert self.add(admin_client, self.data(admin_user)).status_code == 302

    def test_a_token_can_be_disabled_after_membership_ended(
        self, admin_client, admin_user, bound_token, members
    ):
        members.clear()
        data = self.data(admin_user, tenant_id=BOUND)
        data.pop("is_active")
        url = f"/admin/snapadmin/apitoken/{bound_token.pk}/change/"
        assert admin_client.post(url, data).status_code == 302
        assert admin_client.post(url, {**data, "is_active": "on"}).status_code == 200

    def test_a_missing_owner_reports_only_the_owner(self, admin_client, admin_user):
        data = self.data(admin_user, tenant_id=BOUND)
        data["user"] = ""
        form = self.add(admin_client, data).context["adminform"].form
        assert list(form.errors) == ["user"]

    def test_listed_as_a_filter(self):
        assert "tenant_id" in admin.site._registry[APIToken].list_filter


class TestSettingCheck:
    @pytest.mark.parametrize(
        ("value", "bad"),
        [
            (None, False),
            (resolver, False),
            (f"{__name__}.resolver", False),
            ("no.such.resolver", True),
            (42, True),
            (dict, False),  # a builtin without a signature: nothing to check
            (lambda user: None, True),
        ],
    )
    def test_e029(self, settings, value, bad):
        settings.SNAPADMIN_TOKEN_TENANT_RESOLVER = value
        found = [
            m for m in checks.check_setting_values(None)
            if "SNAPADMIN_TOKEN_TENANT_RESOLVER" in m.msg
        ]
        assert [m.id for m in found] == (["snapadmin.E029"] if bad else [])

    def test_an_async_resolver_is_e029(self, settings):
        async def later(user, tenant_id):
            return tenant_id

        settings.SNAPADMIN_TOKEN_TENANT_RESOLVER = later
        assert any("is async" in m.msg for m in checks.check_setting_values(None))


class TestDemoResolver:
    def test_members_by_email_domain(self, admin_user):
        from demo.core.tenancy import resolve_demo_token_tenant

        assert resolve_demo_token_tenant(admin_user, MINE) == MINE
        assert resolve_demo_token_tenant(admin_user, BOUND) is None
