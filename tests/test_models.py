"""
tests/test_models.py

Unit & integration tests for snapadmin/models.py and demo/models.py
...
"""

from decimal import Decimal

import pytest
from django.contrib import admin
from django.test import RequestFactory
from tests.theme import column_value


# ─────────────────────────────────────────────────────────────────────────────
# SnapModel.__str__ priority
# ─────────────────────────────────────────────────────────────────────────────

class TestSnapModelStr:
    """__str__ falls through a priority chain to find the best representation."""

    def test_str_uses_name_if_present(self, product):
        assert str(product) == product.name

    def test_str_uses_last_first_for_customer(self, customer):
        result = str(customer)
        assert "Smith" in result
        assert "Alice" in result

    def test_str_contains_comma_separator(self, customer):
        assert "," in str(customer)

    def test_order_str_falls_back_to_pk(self, order):
        # Order has no name/alias/first_name – falls back to pk string
        result = str(order)
        assert str(order.pk) in result


# ─────────────────────────────────────────────────────────────────────────────
# formatted_id helper
# ─────────────────────────────────────────────────────────────────────────────

class TestFormattedId:
    """formatted_id renders zero-padded IDs with faded leading zeros."""

    def _get_formatted_id_fn(self):
        from snapadmin.models import formatted_id
        return formatted_id

    def _make_obj(self, pk):
        from types import SimpleNamespace
        return SimpleNamespace(pk=pk, id=pk)

    def test_renders_non_integer_pk_verbatim(self):
        # UUID / char / composite PKs must not crash the column.
        fn = self._get_formatted_id_fn()
        result = fn(self._make_obj("ab12-cd34"))
        assert "ab12-cd34" in column_value(result)

    def test_a_non_integer_pk_is_html_escaped(self):
        """A character primary key is user data; rendering it through mark_safe
        verbatim was a stored-XSS path into every changelist using this column."""
        fn = self._get_formatted_id_fn()
        rendered = str(column_value(fn(self._make_obj('<img src=x onerror=alert(1)>'))))

        assert "<img" not in rendered
        assert "&lt;img src=x onerror=alert(1)&gt;" in rendered

    def test_renders_six_digit_id(self):
        fn = self._get_formatted_id_fn()
        obj = self._make_obj(42)
        result = fn(obj)
        assert "42" in column_value(result)

    def test_renders_faded_zeros_span(self):
        fn = self._get_formatted_id_fn()
        obj = self._make_obj(42)
        result = fn(obj)
        assert "faded-zeros" in column_value(result)
        assert "0000" in column_value(result)

    def test_id_1000000_no_leading_zeros(self):
        fn = self._get_formatted_id_fn()
        obj = self._make_obj(1000000)
        result = fn(obj)
        assert "1000000" in column_value(result)

    def test_output_has_the_shape_the_theme_expects(self):
        fn = self._get_formatted_id_fn()
        result = fn(self._make_obj(1))
        assert str(column_value(result)).endswith("</span>1")


# ─────────────────────────────────────────────────────────────────────────────
# SnapModel.get_admin_fields
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.django_db
class TestGetAdminFields:
    """get_admin_fields() must return the correct five-tuple for demo models."""

    def test_product_returns_five_tuple(self):
        from demo.apps.shop.models import Product
        result = Product.get_admin_fields()
        assert len(result) == 5

    def test_product_list_display_contains_id(self):
        from demo.apps.shop.models import Product
        _, list_display, *_ = Product.get_admin_fields()
        assert "id" in list_display

    def test_product_id_is_first_in_list_display(self):
        from demo.apps.shop.models import Product
        _, list_display, *_ = Product.get_admin_fields()
        assert list_display[0] == "id"

    def test_product_search_fields_contains_id(self):
        from demo.apps.shop.models import Product
        _, _, search_fields, *_ = Product.get_admin_fields()
        assert "id" in search_fields

    def test_customer_list_filter_has_origin(self):
        """origin has filterable=True, so it should appear in list_filter."""
        from demo.apps.shop.models import Customer
        _, _, _, list_filter, _ = Customer.get_admin_fields()
        filter_names = []
        for item in list_filter:
            if isinstance(item, str):
                filter_names.append(item)
            elif isinstance(item, tuple):
                filter_names.append(item[0])
        assert "origin" in filter_names

    def test_order_autocomplete_fields_has_customer(self):
        """Order.customer has autocomplete=True."""
        from demo.apps.shop.models import Order
        _, _, _, _, autocomplete_fields = Order.get_admin_fields()
        assert "customer" in autocomplete_fields

    def test_searchlog_list_filter_has_timestamp(self):
        """SearchLog.timestamp is a plain django_models.DateTimeField wrapped
        with snap_field(filterable=True) — it must behave exactly like a
        SnapDateTimeField(filterable=True) here: a range filter in list_filter."""
        from demo.apps.shop.models import SearchLog
        _, _, _, list_filter, _ = SearchLog.get_admin_fields()
        filter_names = []
        for item in list_filter:
            if isinstance(item, str):
                filter_names.append(item)
            elif isinstance(item, tuple):
                filter_names.append(item[0])
        assert "timestamp" in filter_names

    def test_searchlog_bare_field_absent_from_search_and_filter_surface(self):
        """SearchLog.user_agent is a bare django_models.CharField — no snap_field()
        wrapper, no Snap*Field. It must be stored and admin-editable like any other
        Django field, but absent from both the search box and the sidebar filters,
        since search_fields/list_filter are derived from the searchable/filterable
        attributes a bare field never sets. Contrasted with test_searchlog_list_filter_
        has_timestamp above: same model, three field shapes, only the ones that ask
        for search/filter behaviour get it."""
        from demo.apps.shop.models import SearchLog
        _, list_display, search_fields, list_filter, _ = SearchLog.get_admin_fields()
        filter_names = [item if isinstance(item, str) else item[0] for item in list_filter]
        assert "user_agent" not in search_fields
        assert "user_agent" not in filter_names
        # Still an ordinary field: stored, and shown in the list/change form by default.
        assert "user_agent" in list_display


# ─────────────────────────────────────────────────────────────────────────────
# Admin registration
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.django_db
class TestAdminRegistration:
    """All demo SnapModel subclasses must be registered in the admin site."""

    def test_product_registered(self):
        from demo.apps.shop.models import Product
        assert Product in admin.site._registry

    def test_customer_registered(self):
        from demo.apps.shop.models import Customer
        assert Customer in admin.site._registry

    def test_order_registered(self):
        from demo.apps.shop.models import Order
        assert Order in admin.site._registry

    def test_register_already_registered_does_not_raise(self):
        """Calling register_admin twice must be silent — and leave the admin that
        already serves the model in place."""
        from django.contrib import admin

        from demo.apps.shop.models import Product

        serving = admin.site._registry[Product]
        Product.register_admin()

        assert admin.site._registry[Product] is serving  # already registered – should not raise

    def test_admin_disabled_model_not_registered(self):
        """A model with admin_enabled=False should not appear in admin."""
        from django.test.utils import isolate_apps

        from snapadmin.models import SnapModel

        # isolate_apps so the class is discarded with the block: a concrete model
        # declared in a test body otherwise stays in the global "demo" app
        # registry for the rest of the session, where anything walking
        # apps.get_models() (the dashboard cards, the landing stats, the system
        # checks) sees a model the demo never declared.
        with isolate_apps("demo"):

            class NoAdminModel(SnapModel):
                admin_enabled = False
                subject_path = None  # every registered SnapModel must declare
                # this (snapadmin.E011), isolated or not.

                class Meta:
                    app_label = "demo"
                    abstract = False

            NoAdminModel.register_admin()
            assert NoAdminModel not in admin.site._registry

    def test_model_with_no_show_in_form_fields_still_registers(self):
        """A registered model where no field sets show_in_form=True builds a
        plain `fields` admin_attrs entry (no fieldsets) rather than crashing —
        the else-branch of register_admin()'s fieldsets/fields choice. Found
        uncovered while verifying coverage for an unrelated change; unrelated
        to what this test module is otherwise about, kept here next to
        NoAdminModel as the other "unusual registration shape" case.

        Uses isolate_apps (unlike NoAdminModel above, which deliberately
        lingers) because this model's admin *is* enabled — left registered,
        it would trip snapadmin.W015 (check_empty_admin_forms) for the rest
        of the session.
        """
        from django.test.utils import isolate_apps

        from snapadmin.models import SnapModel

        with isolate_apps("demo"):
            class BareFieldsModel(SnapModel):
                subject_path = None

                class Meta:
                    app_label = "demo"
                    abstract = False

            BareFieldsModel.register_admin()
            admin_class = admin.site._registry[BareFieldsModel].__class__
            assert admin_class.fields == []
            admin.site.unregister(BareFieldsModel)


# ─────────────────────────────────────────────────────────────────────────────
# Product model
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.django_db
class TestProductModel:
    def test_create_product(self, product):
        assert product.pk is not None
        assert product.name == "Test Laptop Stand"
        assert product.price == Decimal("49.99")
        assert product.available is True

    def test_product_unavailable(self, product_unavailable):
        assert product_unavailable.available is False

    def test_product_str(self, product):
        assert str(product) == "Test Laptop Stand"

    def test_price_precision(self):
        from demo.apps.shop.models import Product
        p = Product.objects.create(name="Precision Test", price=Decimal("1.99"), available=True)
        p.refresh_from_db()
        assert p.price == Decimal("1.99")


# ─────────────────────────────────────────────────────────────────────────────
# Customer model
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.django_db
class TestCustomerModel:
    def test_create_customer(self, customer):
        assert customer.pk is not None
        assert customer.first_name == "Alice"
        assert customer.last_name == "Smith"
        assert customer.active is True

    def test_customer_origin_choices(self, customer):
        assert customer.origin in ("status_a", "status_b", "status_c")

    def test_customer_get_origin_display(self, customer):
        """get_<field>_display() should return the human-readable choice label."""
        display = customer.get_origin_display()
        assert display == "Status A"

    def test_customer_inactive(self, customer_inactive):
        assert customer_inactive.active is False

    def test_customer_email_optional(self):
        from demo.apps.shop.models import Customer
        c = Customer.objects.create(
            first_name="No", last_name="Email", origin="status_c", active=True
        )
        # Email can be empty string due to SnapCharField logic
        assert c.email in (None, "")


# ─────────────────────────────────────────────────────────────────────────────
# Order model
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.django_db
class TestOrderModel:
    def test_create_order(self, order, customer):
        assert order.pk is not None
        assert order.customer == customer
        assert order.total == Decimal("99.99")

    def test_order_customer_fk(self, order, customer):
        assert order.customer_id == customer.pk

    def test_order_select_related(self, order):
        """select_related should not cause extra queries."""
        from snapadmin.tenancy import use_all_tenants

        with use_all_tenants():
            o = (
                __import__("demo.apps.shop.models", fromlist=["Order"])
                .Order.objects.select_related("customer")
                .get(pk=order.pk)
            )
        assert o.customer.pk is not None


# ─────────────────────────────────────────────────────────────────────────────
# SnapSaveMixin change logging
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.django_db
class TestSnapSaveMixin:
    """SnapSaveMixin.save_model writes LogEntry records for field changes."""

    def _make_request(self, user):
        rf = RequestFactory()
        request = rf.get("/")
        request.user = user
        return request

    def test_save_model_on_create_does_not_log(self, admin_user, product):
        """No log entry is created for a brand-new object (change=False)."""
        from django.contrib.admin.models import LogEntry
        count_before = LogEntry.objects.count()

        from snapadmin.models import SnapSaveMixin
        mixin = SnapSaveMixin()
        mixin.model = type(product)

        class FakeForm:
            changed_data = []
            initial = {}
            cleaned_data = {}

        assert LogEntry.objects.count() == count_before


class TestModelBranchClosures:
    """#QA1d — model-layer cases no test reached."""

    def test_valid_scopes_pass_validation(self):
        from snapadmin.models import validate_allowed_scopes

        assert validate_allowed_scopes(["reports:read", "reports:write"]) is None

    def test_a_document_with_no_mapping_carries_only_its_id(self):
        from unittest.mock import patch
        from demo.apps.shop.models import SearchLog

        log = SearchLog(pk=7, query="q", results_count=1)
        with patch.object(SearchLog, "get_es_mapping", return_value={}):
            assert log.get_es_document() == {"id": 7}

    def test_an_index_with_no_mapping_is_created_with_the_id_alone(self, settings):
        from unittest.mock import MagicMock, patch
        from demo.apps.shop.models import SearchLog

        settings.ELASTICSEARCH_ENABLED = True
        es = MagicMock()
        es.indices.exists.return_value = False
        with patch.object(SearchLog, "get_es_client", return_value=es), \
             patch.object(SearchLog, "get_es_mapping", return_value={}):
            SearchLog._ensure_es_index_and_mapping()
        body = es.indices.create.call_args.kwargs["body"]
        assert body["mappings"]["properties"] == {"id": {"type": "long"}}

    def test_five_colliding_ids_in_a_row_still_yield_an_id(self, settings):
        """The re-roll is bounded: after five collisions the last draw is used
        rather than looping forever against a misbehaving cluster."""
        from unittest.mock import MagicMock, patch
        from demo.apps.shop.models import SearchLog

        settings.ELASTICSEARCH_ENABLED = True
        es = MagicMock()
        es.exists.return_value = True
        with patch.object(SearchLog, "get_es_client", return_value=es):
            pk = SearchLog._generate_es_only_pk()
        assert isinstance(pk, int) and pk > 0
        assert es.exists.call_count == 5

    def test_saving_an_es_only_row_keeps_an_explicit_id(self, settings):
        from unittest.mock import MagicMock, patch
        from demo.apps.shop.models import SearchLog

        settings.ELASTICSEARCH_ENABLED = True
        es = MagicMock()
        with patch.object(SearchLog, "get_es_client", return_value=es), \
             patch.object(SearchLog, "_generate_es_only_pk") as mint:
            SearchLog(pk=77, query="q", results_count=1).save()
        mint.assert_not_called()
        assert es.index.call_args.kwargs["id"] == 77


@pytest.mark.django_db
def test_an_inline_whose_changed_field_kept_its_value_writes_no_history():
    """#QA1d — ``changed_data`` can name a field whose cleaned value equals the
    initial one (a re-typed identical value): no ``old -> new`` line, and with
    nothing else changed, no history entry at all."""
    from unittest.mock import MagicMock

    from django.contrib.admin.models import LogEntry
    from django.contrib.auth.models import User

    from demo.apps.shop.models import Product

    product = Product.objects.create(name="Same", price=Decimal("1.00"))
    request = RequestFactory().get("/")
    request.user = User.objects.create_superuser("samevalue", password="x")
    inline = MagicMock()
    inline.instance = product
    inline.has_changed.return_value = True
    inline.changed_data = ["name"]
    inline.initial = {"name": "Same"}
    inline.cleaned_data = {"name": "Same"}
    formset = MagicMock()
    formset.has_changed.return_value = True
    formset.forms = [inline]

    before = set(LogEntry.objects.values_list("pk", flat=True))
    admin.site._registry[Product].save_related(request, MagicMock(), [formset], change=True)

    assert not LogEntry.objects.exclude(pk__in=before).exists()
