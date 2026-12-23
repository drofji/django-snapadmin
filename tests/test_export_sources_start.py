"""Starting registered export sources (#33): registry, masking, permissions, REST, E038."""

from decimal import Decimal
from unittest.mock import patch

import pytest
from django.contrib.auth.models import Permission, User
from django.core.exceptions import ImproperlyConfigured, PermissionDenied
from django.test import override_settings
from rest_framework.test import APIClient

from snapadmin import exporting
from snapadmin.checks import check_export_sources
from snapadmin.models import APIToken, SnapExportJob
from snapadmin.tenancy import ALL_TENANTS, use_tenant

pytestmark = pytest.mark.django_db

MASKED = {"demo.Customer": ["email", "origin"]}


class Rows:
    """Source emitting the customers as they are: it does not mask."""

    resumable = False

    def __init__(self, job):
        from demo.apps.shop.models import Customer

        self._qs = Customer.objects.filter(**(job.filters or {})).order_by("pk")

    def field_names(self):
        return ["id", "email", "renamed"]

    def count(self):
        return self._qs.count()

    def iter_batches(self, *, cursor, chunk_size):
        rows = [{"id": c.pk, "email": c.email, "renamed": c.email} for c in self._qs]
        if rows:
            yield rows, "x"


def entry(**kw):
    return {
        "factory": Rows,
        "model": "demo.Customer",
        "permission": "demo.view_customer",
        **kw,
    }


SOURCES = {
    "cust": entry(),
    "selfmasked": entry(masks_pii=True),
    "plain": "tests.test_export_sources_start.Rows",
    "orders": entry(model="demo.Order", permission="demo.view_order"),
}


@pytest.fixture(autouse=True)
def registry(settings, tmp_path):
    settings.SNAPADMIN_EXPORT_SOURCES = SOURCES
    settings.SNAPADMIN_MASKED_FIELDS = MASKED
    settings.SNAPADMIN_EXPORT_DIR = str(tmp_path)


def grant(user, *codenames):
    for codename in codenames:
        user.user_permissions.add(Permission.objects.get(codename=codename))
    return User.objects.get(pk=user.pk)


@pytest.fixture
def staff(db):
    return User.objects.create_user("clerk", "clerk@example.com", "pw", is_staff=True)


def client_for(user):
    client = APIClient()
    client.force_authenticate(user)
    return client


def rows_of(job):
    exporting.run_export_job(job.pk)
    job.refresh_from_db()
    assert job.status == "completed", job.error
    with exporting.get_export_storage().open(exporting.export_file_name(job)) as fh:
        return fh.read().decode()


class TestSpec:
    def test_only_complete_dict_entries_have_a_spec(self):
        assert exporting.get_export_source_spec("plain") is None
        assert exporting.get_export_source_spec("nope") is None
        spec = exporting.get_export_source_spec("cust")
        assert (spec.label, spec.admin, spec.masks_pii) == ("cust", False, False)

    @pytest.mark.parametrize("broken", ["factory", "model", "permission"])
    def test_an_incomplete_dict_has_none_and_fails_its_job(self, broken, settings, customer):
        settings.SNAPADMIN_EXPORT_SOURCES = {"b": entry(**{broken: ""})}
        assert exporting.get_export_source_spec("b") is None
        job = SnapExportJob.objects.create(app_label="demo", model="Customer", source="b")
        with pytest.raises(ImproperlyConfigured):
            exporting.get_export_source(job)

    def test_a_non_string_permission_has_none(self, settings):
        settings.SNAPADMIN_EXPORT_SOURCES = {"b": entry(permission=["x.y"])}
        assert exporting.get_export_source_spec("b") is None

    def test_truthy_strings_do_not_lift_masking_or_open_the_admin(self, settings):
        settings.SNAPADMIN_EXPORT_SOURCES = {"b": entry(admin="False", masks_pii="False")}
        spec = exporting.get_export_source_spec("b")
        assert not spec.admin and not spec.masks_pii

    def test_an_unknown_model_fails_the_job_and_starts_for_nobody(self, settings, staff):
        settings.SNAPADMIN_EXPORT_SOURCES = {"b": entry(model="demo.Nope")}
        spec = exporting.get_export_source_spec("b")
        assert not exporting.user_can_start_export_source(staff, spec)
        job = SnapExportJob.objects.create(app_label="demo", model="Customer", source="b")
        with pytest.raises(ImproperlyConfigured):
            exporting.get_export_source(job)

    def test_both_permissions_are_needed(self, staff):
        spec = exporting.get_export_source_spec("cust")
        assert not exporting.user_can_start_export_source(None, spec)
        assert not exporting.user_can_start_export_source(staff, spec)
        settings_permission = grant(staff, "view_customer")
        assert exporting.user_can_start_export_source(settings_permission, spec)
        other = exporting.get_export_source_spec("orders")
        assert not exporting.user_can_start_export_source(settings_permission, other)


class TestMasking:
    def job(self, source="cust", user=None):
        return SnapExportJob.objects.create(
            app_label="demo", model="Customer", source=source, requested_by=user
        )

    def test_the_runner_masks_named_columns_only(self, customer):
        content = rows_of(self.job())
        assert content.count("alice@example.com") == 1  # only the renamed column
        assert exporting.get_export_source(self.job()).resumable is False

    def test_masks_pii_leaves_the_rows_alone(self, customer):
        assert rows_of(self.job("selfmasked")).count("alice@example.com") == 2

    def test_a_pii_holder_sees_raw_values(self, customer, admin_user):
        assert rows_of(self.job(user=admin_user)).count("alice@example.com") == 2

    def test_a_masked_name_that_is_no_field_is_ignored(self, customer, settings):
        settings.SNAPADMIN_MASKED_FIELDS = {"demo.Customer": ["nothing", "profile", "email"]}
        assert rows_of(self.job()).count("alice@example.com") == 1

    def test_guarded_columns_follow_the_sources_model(self, customer, monkeypatch):
        from demo.apps.shop.models import Customer

        monkeypatch.setattr(
            Customer, "api_field_permissions", {"email": {"read": "demo.x"}}, raising=False
        )
        job = SnapExportJob.objects.create(app_label="", model="", source="cust")
        assert rows_of(job).splitlines()[0] == "id,renamed"


class TestCreateJob:
    def test_a_tenant_scoped_model_needs_exactly_one_tenant(self):
        from demo.apps.shop.models import Order

        for tenant in (None, ALL_TENANTS, ""):
            with pytest.raises(PermissionDenied):
                exporting.create_export_job(Order, tenant=tenant)
        assert exporting.create_export_job(Order, tenant="a.com").tenant_id == "a.com"

    def test_other_models_store_no_tenant(self):
        from demo.apps.shop.models import Customer

        job = exporting.create_export_job(Customer, tenant="a.com", source="plain")
        assert (job.tenant_id, job.model, job.filters) == ("", "Customer", {})

    def test_a_dict_source_is_bound_to_its_model(self):
        from demo.apps.shop.models import Product

        with pytest.raises(ValueError):
            exporting.create_export_job(Product, source="cust")


class TestRest:
    def post(self, user, **data):
        return client_for(user).post("/api/exports/", data, format="json")

    def test_a_source_fills_in_the_model(self, staff, customer):
        user = grant(staff, "view_customer")
        response = self.post(user, source="cust")
        assert response.status_code == 201, response.content
        assert (response.json()["source"], response.json()["model"]) == ("cust", "Customer")
        assert self.post(user, source="cust", app_label="demo", model="customer").status_code == 201

    def test_another_model_is_refused(self, staff):
        user = grant(staff, "view_customer")
        response = self.post(user, source="cust", app_label="shop", model="Product")
        assert response.status_code == 400
        assert set(response.json()) == {"app_label", "model"}

    def test_unknown_plain_and_forbidden_answer_alike(self, staff):
        for name in ("nope", "plain", "cust"):
            response = self.post(staff, source=name)
            assert response.status_code == 400
            assert response.json() == {"source": [f"Unknown export source '{name}'."]}
        assert not SnapExportJob.objects.exists()

    def test_without_a_source_the_model_stays_required(self, staff):
        response = self.post(staff)
        assert response.json() == {
            "app_label": ["This field is required."],
            "model": ["This field is required."],
        }

    def test_filters_are_still_validated(self, staff):
        user = grant(staff, "view_customer")
        response = self.post(user, source="cust", filters={"email": "a@b.c"})
        assert response.status_code == 400 and "filters" in response.json()

    def test_a_token_needs_the_model_in_its_scope(self, staff):
        user = grant(staff, "view_customer")
        for allowed, expected in ((["demo.Product"], 400), (["demo.Customer"], 201)):
            token = APIToken.create_for_user(user, f"t{expected}", allowed_models=allowed)
            client = APIClient()
            client.credentials(HTTP_AUTHORIZATION=f"Token {token.token_key}")
            response = client.post("/api/exports/", {"source": "cust"}, format="json")
            assert response.status_code == expected, response.content

    def test_tenant_is_stamped_or_the_request_refused(self, staff):
        user = grant(staff, "view_order")
        with override_settings(SNAPADMIN_TENANT_RESOLVER=None):
            response = self.post(user, source="orders")
        assert response.status_code == 403
        assert "No tenant is bound" in response.json()["detail"]
        response = self.post(user, source="selfmasked")
        assert response.status_code == 400  # no view_customer
        with override_settings(SNAPADMIN_TENANT_RESOLVER=lambda request: "a.com"):
            response = self.post(user, app_label="demo", model="Order")
        assert response.status_code == 201
        assert SnapExportJob.objects.get().tenant_id == "a.com"


class TestE038:
    def ids(self, registry):
        with override_settings(SNAPADMIN_EXPORT_SOURCES=registry):
            return [(m.id, m.msg) for m in check_export_sources(None)]

    def test_good_and_plain_entries_pass(self):
        assert self.ids(SOURCES) == []
        assert self.ids(None) == []

    def test_the_setting_must_be_a_dict(self):
        assert self.ids(["x"])[0][0] == "snapadmin.E038"

    @pytest.mark.parametrize(
        ("bad", "text"),
        [
            ({"factory": None}, "has no 'factory'"),
            ({"model": None}, "has no 'model'"),
            ({"permission": None}, "has no 'permission'"),
            ({"model": "demo.Nope"}, "unknown model"),
            ({"model": 5}, "unknown model"),
            ({"factory": "no.such.thing"}, "cannot be imported"),
            ({"factory": 5}, "not callable"),
            ({"permission": "view"}, "app_label.codename"),
            ({"masks_pi": True}, "unknown key 'masks_pi'"),
            ({"admin": "yes"}, "True or False for 'admin'"),
        ],
    )
    def test_bad_entries(self, bad, text):
        found = self.ids({"b": entry(**bad)})
        assert [i for i, _ in found] == ["snapadmin.E038"] and text in found[0][1]

    def test_a_long_name(self):
        assert "longer than 64" in self.ids({"n" * 65: entry()})[0][1]


@pytest.mark.django_db
def test_a_model_without_rest_reads_is_exported_only_through_its_source(monkeypatch, admin_user):
    """An allowlist without ``get`` closed the list but not the export of the same rows."""
    from demo.apps.shop.models import Customer

    monkeypatch.setattr(Customer, "api_http_method_names", ["post"], raising=False)
    client = APIClient()
    client.force_authenticate(admin_user)
    with patch("snapadmin.tasks.run_export.delay"):
        plain = client.post(
            "/api/exports/", {"app_label": "demo", "model": "Customer"}, format="json"
        )
        source = client.post("/api/exports/", {"source": "cust"}, format="json")
    assert plain.status_code == 400 and "permission to export" in str(plain.json())
    assert source.status_code in (201, 202)
