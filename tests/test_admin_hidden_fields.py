"""
tests/test_admin_hidden_fields.py — the admin never matches a field hidden from the viewer

REST and GraphQL drop masked fields from search, filtering and ordering, because a
match/no-match reveals the value. The admin's changelist search, autocomplete,
list filters, ``?field=value`` lookups and date drill-down must do the same.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest
from django.apps import apps
from django.contrib import admin
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import RequestFactory, override_settings

from demo.apps.shop.models import Customer, CustomerProfile
from snapadmin.models import APIToken, ErrorEvent

CUSTOMERS = "/admin/demo/customer/"
AUTOCOMPLETE = "/admin/autocomplete/"
MASKED = {"demo.Customer": ["email", "first_name", "origin", "active"]}


def _user(name, *codenames):
    user = get_user_model().objects.create_user(
        username=name, password="x", email=f"{name}@example.com", is_staff=True
    )
    user.user_permissions.set(Permission.objects.filter(codename__in=codenames))
    return get_user_model().objects.get(pk=user.pk)


@pytest.fixture
def staff(db):
    return _user("clerk", "view_customer", "view_customerprofile", "change_customerprofile")


@pytest.fixture
def privileged(db):
    return _user("officer", "view_customer", "view_raw_pii")


@pytest.fixture
def customers(db):
    return [
        Customer.objects.create(
            first_name="Zelda", last_name="Smith", email="zelda@secret.test", origin="status_a"
        ),
        Customer.objects.create(
            first_name="Bob", last_name="Jones", email="bob@other.test", origin="status_b"
        ),
    ]


@pytest.fixture(autouse=True)
def masking():
    """Masked fields, and a customer admin that searches them (the demo's flags none)."""
    search_fields = ["first_name", "last_name", "email", "id"]
    with (
        override_settings(SNAPADMIN_MASKED_FIELDS=MASKED),
        patch.object(admin.site.get_model_admin(Customer), "search_fields", search_fields),
    ):
        yield


def _admin(model=Customer):
    return admin.site.get_model_admin(model)


def _request(user, **params):
    request = RequestFactory().get(CUSTOMERS, params)
    request.user = user
    return request


def _listed(client, user, query):
    client.force_login(user)
    response = client.get(CUSTOMERS + query)
    assert response.status_code == 200, response.status_code
    return sorted(c.last_name for c in response.context["cl"].result_list)


@pytest.mark.parametrize("term", ["secret.test", "Zelda"])
def test_changelist_search_does_not_match_a_masked_value(client, staff, customers, term):
    assert _listed(client, staff, f"?q={term}") == []


def test_changelist_search_still_matches_visible_fields(client, staff, customers):
    assert _listed(client, staff, "?q=Smith") == ["Smith"]


def test_privileged_viewer_searches_as_before(client, privileged, customers):
    assert _listed(client, privileged, "?q=secret.test") == ["Smith"]


def test_field_permission_of_a_masking_rule_unlocks_that_field(staff, customers):
    rules = {"demo.Customer": {"email": {"permission": "demo.view_customer"}}}
    with override_settings(SNAPADMIN_MASKING_RULES=rules):
        fields = _admin().get_search_fields(_request(staff))
    assert "email" in fields
    assert "first_name" not in fields


@pytest.mark.parametrize(
    "search_field",
    ["customer__email", "^customer__email", "=customer__first_name", "@customer__email",
     "$customer__email", "customer__email__icontains"],
)
def test_prefixed_and_relation_search_paths_are_dropped(staff, search_field):
    profile_admin = _admin(CustomerProfile)
    with patch.object(profile_admin, "search_fields", [search_field, "newsletter"]):
        assert profile_admin.get_search_fields(_request(staff)) == ["newsletter"]


def test_pk_alias_of_a_masked_primary_key_is_hidden(staff):
    profile_admin = _admin(CustomerProfile)
    with (
        override_settings(SNAPADMIN_MASKED_FIELDS={"demo.Customer": ["id"]}),
        patch.object(profile_admin, "search_fields", ["customer__pk", "newsletter"]),
    ):
        assert profile_admin.get_search_fields(_request(staff)) == ["newsletter"]


def test_every_search_field_hidden_matches_no_rows(staff, customers):
    customer_admin = _admin()
    with patch.object(customer_admin, "search_fields", ["email"]):
        request = _request(staff)
        found, _ = customer_admin.get_search_results(request, Customer.objects.all(), "zelda")
        everything, _ = customer_admin.get_search_results(request, Customer.objects.all(), "")
    assert list(found) == []
    assert everything.count() == 2


def test_an_admin_declaring_no_search_fields_ignores_the_term(staff, customers):
    customer_admin = _admin()
    with patch.object(customer_admin, "search_fields", []):
        found, _ = customer_admin.get_search_results(
            _request(staff), Customer.objects.all(), "zelda"
        )
    assert found.count() == 2


def test_autocomplete_does_not_match_a_masked_value(client, staff, customers):
    client.force_login(staff)
    query = {"app_label": "demo", "model_name": "customerprofile", "field_name": "customer"}
    hidden = client.get(AUTOCOMPLETE, {**query, "term": "secret.test"})
    visible = client.get(AUTOCOMPLETE, {**query, "term": "Smith"})
    assert hidden.json()["results"] == []
    assert len(visible.json()["results"]) == 1


@pytest.mark.parametrize(
    "query",
    ["email__startswith=z", "email=zelda%40secret.test", "first_name__icontains=eld",
     "email__isnull=False", "origin__exact=status_a", "active__exact=1"],
)
def test_query_string_lookup_on_a_masked_field_is_refused(client, staff, customers, query):
    client.force_login(staff)
    assert client.get(f"{CUSTOMERS}?{query}").status_code == 400


def test_privileged_viewer_filters_as_before(client, privileged, customers):
    assert _listed(client, privileged, "?email__startswith=z") == ["Smith"]
    assert _listed(client, privileged, "?origin__exact=status_a") == ["Smith"]


def test_list_filters_of_masked_fields_are_not_offered(staff, privileged):
    def names(user):
        entries = _admin().get_list_filter(_request(user))
        return {e[0] if isinstance(e, (list, tuple)) else e for e in entries}

    assert {"origin", "active"} <= names(privileged)
    assert not {"origin", "active"} & names(staff)


def test_custom_filter_classes_are_kept(staff):
    class Custom(admin.SimpleListFilter):
        title = parameter_name = "custom"

        def lookups(self, request, model_admin):
            return []

        def queryset(self, request, queryset):
            return queryset

    with patch.object(_admin(), "list_filter", [Custom, "origin"]):
        assert _admin().get_list_filter(_request(staff)) == [Custom]


def test_limit_choices_to_popup_lookup_stays_allowed(staff):
    declared = [{"active": True}, lambda: {}]
    with patch.dict(Customer._meta.__dict__, {"related_fkey_lookups": declared}):
        assert _admin().lookup_allowed("active", "1", _request(staff)) is True
        assert _admin().lookup_allowed("active", "0", _request(staff)) is False


@pytest.fixture
def error_events(db):
    return ErrorEvent.objects.create(
        exception_class="ValueError", message="card 4111", path="/pay", status_code=500
    )


def test_snapadmin_own_admins_hide_masked_fields_too(client, error_events):
    viewer = _user("watcher", "view_errorevent")
    client.force_login(viewer)
    url = "/admin/snapadmin/errorevent/"
    with override_settings(
        SNAPADMIN_MASKED_FIELDS={"snapadmin.ErrorEvent": ["message", "created_at"]}
    ):
        searched = client.get(f"{url}?q=4111").context["cl"]
        assert list(searched.result_list) == []
        assert searched.date_hierarchy is None
        assert client.get(f"{url}?created_at__year=2000").status_code == 400
        assert client.get(f"{url}?message__startswith=card").status_code == 400
    assert client.get(url).context["cl"].date_hierarchy == "created_at"


def test_token_admin_does_not_search_a_masked_username(client, db):
    owner = _user("hidden-owner")
    APIToken.objects.create(token_name="ci", user=owner)
    client.force_login(_user("auditor", "view_apitoken"))
    url = "/admin/snapadmin/apitoken/?q=hidden-owner"
    with override_settings(SNAPADMIN_MASKED_FIELDS={"auth.User": ["username"]}):
        assert list(client.get(url).context["cl"].result_list) == []
    assert len(client.get(url).context["cl"].result_list) == 1


def test_every_registered_snapadmin_admin_ignores_every_hidden_field(staff):
    """Class guard: review a new admin that fails here — it must take
    ``_HiddenFieldsAdminMixin`` so masked fields cannot be probed through it."""
    own = [
        (model, model_admin)
        for model, model_admin in admin.site._registry.items()
        if type(model_admin).__module__ == "snapadmin.admin"
        or getattr(model_admin, "snapadmin_generated_admin", False)
    ]
    assert len(own) > 5
    everything = {
        model._meta.label: [f.name for f in model._meta.concrete_fields]
        for model in apps.get_models()
    }
    request = _request(staff)
    failures = []
    with override_settings(SNAPADMIN_MASKED_FIELDS=everything, SNAPADMIN_PII_ACCESS_CHECK=None):
        for model, model_admin in own:
            label = model._meta.label
            names = [f.name for f in model._meta.concrete_fields]
            if model_admin.get_search_fields(request):
                failures.append(f"{label}: search {model_admin.get_search_fields(request)}")
            offered = {
                e[0] if isinstance(e, (list, tuple)) else e
                for e in model_admin.get_list_filter(request)
            }
            if offered & set(names):
                failures.append(f"{label}: list_filter {offered & set(names)}")
            if any(model_admin.lookup_allowed(name, "x", request) for name in names):
                failures.append(f"{label}: query-string lookup")
    assert not failures, f"review: these admins match a hidden field: {failures}"


def test_ordering_by_a_masked_column_is_ignored(client, staff, customers):
    client.force_login(staff)
    customer_admin = _admin()
    display = list(customer_admin.get_list_display(_request(staff)))
    index = [getattr(c, "__name__", c) for c in display].index("masked_email")
    # +1 for the action checkbox column the changelist prepends.
    ordering = client.get(f"{CUSTOMERS}?o={index + 1}").context["cl"].queryset.query.order_by
    assert "email" not in ordering and "-email" not in ordering


def test_a_masked_reverse_relation_name_has_no_column_to_add(staff):
    customer_admin = _admin()
    with (
        override_settings(SNAPADMIN_MASKED_FIELDS={"demo.Customer": ["profile"]}),
        patch.object(customer_admin, "search_fields", ["profile__newsletter", "last_name"]),
    ):
        assert customer_admin.get_search_fields(_request(staff)) == ["last_name"]
