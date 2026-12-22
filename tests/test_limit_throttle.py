"""#29: throttles keyed per token, tenant or scope."""

import pytest
from django.core.cache import cache
from django.core.exceptions import ImproperlyConfigured
from rest_framework.test import APIClient, APIRequestFactory

from snapadmin import checks, limits
from snapadmin.api import throttling
from snapadmin.api.throttling import SnapLimitThrottle
from snapadmin.models import APIToken

PRODUCTS = "/api/models/demo/Product/"


@pytest.fixture(autouse=True)
def _clean_cache():
    cache.clear()
    yield
    cache.clear()


class TwoPerMinute(SnapLimitThrottle):
    scope = "t_default"
    windows = {60: 2}


class Sliding(TwoPerMinute):
    scope = "t_sliding"
    sliding = True


class PerTenant(TwoPerMinute):
    scope = "t_tenant"

    def limit_key(self, request, view):
        tenant = self.request_tenant(request)
        assert self.request_tenant(request) == tenant  # cached on the request
        return None if tenant is None else f"tenant:{tenant}"


class PerScope(SnapLimitThrottle):
    scope = "t_scope"

    def limit_windows(self, request, view):
        token = self.request_token(request)
        return {60: 1} if token and "bulk" in token.allowed_scopes else None


class Never(TwoPerMinute):
    def limit_key(self, request, view):
        return None


class Unlimited(SnapLimitThrottle):
    windows = {}


class NoWindows(SnapLimitThrottle):
    pass


NOT_A_THROTTLE = object


def client_for(user, name="t", **kwargs):
    token = APIToken.create_for_user(user, name, **kwargs)
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Token {token.token_key}")
    client.token = token
    return client


def statuses(client, count, url=PRODUCTS):
    return [client.get(url).status_code for _ in range(count)]


def use(settings, *classes):
    settings.SNAPADMIN_API_THROTTLE_CLASSES = list(classes)


@pytest.mark.django_db
class TestCounting:
    def test_default_setting_adds_nothing(self, auth_client):
        assert statuses(auth_client, 5) == [200] * 5

    def test_each_token_has_its_own_counter_and_retry_after(self, settings, admin_user):
        use(settings, TwoPerMinute)
        first, second = client_for(admin_user), client_for(admin_user)
        assert statuses(first, 2) == [200, 200]
        refused = first.get(PRODUCTS)
        assert refused.status_code == 429
        assert 0 < int(refused["Retry-After"]) <= 60
        assert statuses(second, 1) == [200]

    def test_dotted_path_and_sliding(self, settings, admin_user):
        use(settings, f"{__name__}.Sliding")
        assert statuses(client_for(admin_user), 3) == [200, 200, 429]

    def test_a_tenant_is_shared_across_tokens(self, settings, admin_user):
        use(settings, PerTenant)
        first, second = client_for(admin_user), client_for(admin_user)
        assert statuses(first, 1) + statuses(second, 2) == [200, 200, 429]

    def test_a_tenant_bound_token_counts_in_its_own_tenant(self, settings, admin_user):
        settings.SNAPADMIN_TOKEN_TENANT_RESOLVER = lambda user, tenant: tenant
        use(settings, PerTenant)
        statuses(client_for(admin_user), 2)  # the owner's tenant, example.com
        assert statuses(client_for(admin_user, tenant_id="other.test"), 3) == [200, 200, 429]

    def test_windows_per_scope_and_unlimited_otherwise(self, settings, admin_user):
        use(settings, PerScope)
        assert statuses(client_for(admin_user, allowed_scopes=["bulk"]), 2) == [200, 429]
        assert statuses(client_for(admin_user), 3) == [200] * 3

    def test_not_applicable_and_empty_windows(self, settings, admin_user):
        use(settings, Never, Unlimited)
        assert statuses(client_for(admin_user), 4) == [200] * 4

    def test_listed_twice_and_on_the_view_counts_once(self, settings, admin_user, monkeypatch):
        from snapadmin.api.views import DynamicModelViewSet

        monkeypatch.setattr(DynamicModelViewSet, "throttle_classes", [TwoPerMinute])
        use(settings, TwoPerMinute, f"{__name__}.TwoPerMinute")
        assert statuses(client_for(admin_user), 3) == [200, 200, 429]

    @pytest.mark.parametrize("url", ["/api/tokens/", "/api/exports/", "/api/models/schema/"])
    def test_other_endpoints_are_covered(self, settings, admin_user, url):
        use(settings, TwoPerMinute)
        assert statuses(client_for(admin_user), 3, url) == [200, 200, 429]

    def test_reset_through_counter_key(self, settings, admin_user):
        use(settings, TwoPerMinute)
        client = client_for(admin_user)
        statuses(client, 2)
        key = TwoPerMinute.counter_key(f"token:{client.token.pk}")
        assert str(client.token.pk) != key.rsplit(":", 1)[1]
        limits.reset(key, periods=[60])
        assert statuses(client, 1) == [200]


class TestDefaults:
    def request(self, **meta):
        request = APIRequestFactory().get("/", **meta)
        request.auth, request.user = None, None
        return request

    def test_user_then_address_key(self):
        throttle = TwoPerMinute()
        request = self.request(REMOTE_ADDR="192.0.2.1")
        assert throttle.limit_key(request, None) == "ip:192.0.2.1"
        request.user = type("U", (), {"is_authenticated": True, "pk": 7})()
        assert throttle.limit_key(request, None) == "user:7"
        assert throttle.limit_key(self.request(REMOTE_ADDR=""), None) == "ip:unknown"

    def test_no_windows_is_a_configuration_error(self):
        with pytest.raises(ImproperlyConfigured):
            NoWindows().limit_windows(self.request(), None)


class TestCheck:
    @pytest.mark.parametrize(
        "entry",
        ["no.such.Throttle", f"{__name__}.NOT_A_THROTTLE", NOT_A_THROTTLE, 5, NoWindows],
    )
    def test_bad_entry_is_e037(self, settings, entry):
        use(settings, entry)
        assert [e.id for e in checks.check_api_throttle_classes(None)] == ["snapadmin.E037"]

    def test_a_string_instead_of_a_list_is_e037(self, settings):
        settings.SNAPADMIN_API_THROTTLE_CLASSES = f"{__name__}.TwoPerMinute"
        assert [e.id for e in checks.check_api_throttle_classes(None)] == ["snapadmin.E037"]

    def test_good_entries_and_default(self, settings):
        assert checks.check_api_throttle_classes(None) == []
        use(settings, TwoPerMinute, PerScope, "rest_framework.throttling.AnonRateThrottle")
        assert checks.check_api_throttle_classes(None) == []

    def test_without_rest_framework_there_is_nothing_to_check(self, settings, monkeypatch):
        import sys

        use(settings, "no.such.Throttle")
        monkeypatch.setitem(sys.modules, "rest_framework.throttling", None)
        assert checks.check_api_throttle_classes(None) == []

    def test_registered(self):
        assert checks.check_api_throttle_classes in checks.ALL_CHECKS


@pytest.mark.django_db
class TestDemoThrottles:
    def test_demo_classes_are_valid_and_count(self, settings, admin_user):
        use(
            settings,
            "demo.core.throttles.DemoTenantThrottle",
            "demo.core.throttles.DemoScopeThrottle",
        )
        assert checks.check_api_throttle_classes(None) == []
        assert statuses(client_for(admin_user), 1) == [200]
        assert statuses(client_for(admin_user, allowed_scopes=["orders:discount"]), 1) == [200]
        client = APIClient()
        client.force_authenticate(user=admin_user)
        assert statuses(client, 1) == [200]
        assert throttling.get_api_throttle_classes()[0].scope == "demo_tenant"
