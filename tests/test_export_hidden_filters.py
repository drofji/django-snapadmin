"""
tests/test_export_hidden_filters.py — export filters never match a field hidden from the caller

``job.total_rows`` answers match/no-match for every ``filters`` key, so a field the
caller may not read (``api_field_permissions``) is refused like a masked one.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest
from django.apps import apps
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import override_settings
from rest_framework import serializers
from rest_framework.test import APIClient

from demo.apps.shop.models import Customer, CustomerProfile
from snapadmin.masking import _hidden_fields
from snapadmin.registry import is_registered

URL = "/api/exports/"
GUARD = {"read": "demo.not_granted"}


def _exporter(name, *codenames):
    user = get_user_model().objects.create_user(username=name, password="x")
    user.user_permissions.set(Permission.objects.filter(codename__in=codenames))
    return get_user_model().objects.get(pk=user.pk)


def _post(user, model, filters):
    client = APIClient()
    client.force_authenticate(user=user)
    payload = {"app_label": "demo", "model": model, "export_format": "csv", "filters": filters}
    return client.post(URL, payload, format="json")


def _guarded(model, field):
    return patch.object(model, "api_field_permissions", {field: GUARD}, create=True)


@pytest.mark.django_db
@pytest.mark.parametrize("extra", [(), ("view_raw_pii",)])
def test_a_read_guarded_field_is_refused_like_a_masked_one(extra):
    user = _exporter("u", "view_customer", *extra)
    with _guarded(Customer, "email"):
        response = _post(user, "Customer", {"email__icontains": "secret"})
    assert response.status_code == 400, response.data
    assert "Invalid filter key(s): 'email__icontains'" in str(response.data["filters"])


@pytest.mark.django_db
@pytest.mark.parametrize("masked", [True, False])
def test_the_column_name_of_a_hidden_foreign_key_is_refused(masked):
    user = _exporter("u", "view_customerprofile")
    fields = {"demo.CustomerProfile": ["customer"]} if masked else {}
    with override_settings(SNAPADMIN_MASKED_FIELDS=fields), _guarded(
        CustomerProfile, "newsletter" if masked else "customer"
    ):
        response = _post(user, "CustomerProfile", {"customer_id": 1})
    assert response.status_code == 400, response.data


@pytest.mark.django_db
def test_a_permitted_caller_filters_as_before():
    user = _exporter("u", "view_customer")
    with patch.object(
        Customer, "api_field_permissions", {"email": {"read": "demo.view_customer"}}, create=True
    ):
        response = _post(user, "Customer", {"email__icontains": "secret"})
    assert response.status_code == 201, response.data


@pytest.mark.django_db
def test_every_export_filter_refuses_a_hidden_field():
    """Class guard: review a new export filter key that fails here — it must go
    through ``masking._hidden_fields`` before it reaches the queryset."""
    from snapadmin.api import exports

    user = _exporter("u")
    checked, leaks = 0, []
    for model in apps.get_models():
        if not is_registered(model):
            continue
        keys = exports._allowed_filters_for_model(model)
        rules = {f.name: GUARD for f in model._meta.concrete_fields}
        with patch.object(model, "api_field_permissions", rules, create=True):
            for name in keys:
                checked += 1
                try:
                    exports._validate_export_filters(
                        model, {name: "x"}, _hidden_fields(user, model)
                    )
                except serializers.ValidationError:
                    continue
                leaks.append(f"{model._meta.label}.{name}")
    assert checked > 20
    assert not leaks, f"review: export filters accept hidden fields: {leaks}"
