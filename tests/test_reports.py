"""
tests/test_reports.py — the declaration, the numbers and the fail-closed rules.
"""

import datetime
from decimal import Decimal

import pytest
from django.contrib.auth.models import Permission, User
from django.core.exceptions import PermissionDenied
from django.utils import timezone

from demo.apps.shop.models import Category, Customer, CustomerProfile, Order, Product, SearchLog, Tag
from snapadmin import Report, checks, registry, reports
from snapadmin.diagnostics import features
from snapadmin.tenancy import use_all_tenants, use_tenant
from tests.history_support import make_order

pytestmark = pytest.mark.django_db


def report(**kwargs):
    kwargs.setdefault("name", "r")
    return Report(**kwargs)


@pytest.fixture
def declare(monkeypatch):
    def set_reports(model, *declared):
        monkeypatch.setattr(model, "snap_reports", list(declared), raising=False)
        return declared[0] if declared else None

    return set_reports


def viewer(*codenames, name="viewer"):
    user = User.objects.create_user(name, email=f"{name}@example.com", is_staff=True)
    user.user_permissions.add(*Permission.objects.filter(codename__in=codenames))
    return user


def run(item, model, user, **kwargs):
    return reports.run_report(item, model, user, **kwargs)


@pytest.fixture
def orders(db):
    alice = Customer.objects.create(email="a@example.com", origin="status_a")
    bob = Customer.objects.create(email="b@example.com", origin="status_b")
    made = [
        make_order(alice, total="10.10"),
        make_order(alice, total="0.20"),
        make_order(bob, total="5.00"),
        make_order(bob, tenant="other.test", total="1000.00"),
    ]
    with use_all_tenants():
        for order, day in zip(made, ["2026-01-05", "2026-02-10", "2026-02-11", "2026-02-12"]):
            moment = timezone.make_aware(datetime.datetime.fromisoformat(f"{day}T12:00"))
            Order.objects.filter(pk=order.pk).update(created_at=moment)
    return made


class TestNumbers:
    def test_demo_reports_per_month_and_origin(self, orders, admin_user):
        by_month, by_origin = reports.reports_for(Order)
        with use_tenant("example.com"):
            month = run(by_month, Order, admin_user)
            origin = run(by_origin, Order, admin_user)
        assert month["rows"] == [
            {"group": "2026-01-01", "count": 1, "total": "10.10"},
            {"group": "2026-02-01", "count": 2, "total": "5.20"},
        ]
        assert [c["key"] for c in month["columns"]] == ["group", "count", "total"]
        assert origin["rows"] == [
            {"group": "Status A", "count": 2},
            {"group": "Status B", "count": 1},
        ]
        assert not month["truncated"]

    @pytest.mark.parametrize(
        "period,first",
        [
            ("day", "2026-01-05"),
            ("week", "2026-01-05"),
            ("quarter", "2026-01-01"),
            ("year", "2026-01-01"),
        ],
    )
    def test_periods(self, orders, admin_user, declare, period, first):
        item = declare(Order, report(group_by="created_at", period=period))
        with use_tenant("example.com"):
            assert run(item, Order, admin_user)["rows"][0]["group"] == first

    def test_every_metric_order_limit_and_totals(self, orders, admin_user, declare):
        metrics = {
            "low": ("min", "total"),
            "high": ("max", "total"),
            "mean": ("avg", "total"),
            "buyers": ("count_distinct", "customer"),
            "first": ("min", "created_at"),
        }
        totals, top = declare(Order, report(metrics=metrics)), report(
            name="top", group_by="customer", order_by="-count", limit=1
        )
        Order.snap_reports.append(top)
        with use_tenant("example.com"):
            row = run(totals, Order, admin_user)["rows"][0]
            ranked = run(top, Order, admin_user)
        assert (Decimal(row["low"]), Decimal(row["high"]), row["buyers"]) == (
            Decimal("0.2"),
            Decimal("10.1"),
            2,
        )
        assert row["first"].startswith("2026-01-05T")
        assert ranked["rows"] == [{"group": orders[0].customer_id, "count": 2}]
        assert ranked["truncated"]

    def test_missing_group_and_empty_totals(self, db, admin_user, declare):
        Product.objects.create(name="loose", price=Decimal("2.00"))
        item = declare(Product, report(group_by="category__name"), report(name="all"))
        assert run(item, Product, admin_user)["rows"] == [{"group": None, "count": 1}]
        Product.objects.all().delete()
        assert run(Product.snap_reports[1], Product, admin_user)["rows"] == []

    def test_filters_mapping_callable_and_lookups(self, orders, admin_user, declare):
        calls = []

        def recent():
            calls.append(1)
            return {"created_at__year__gte": 2026, "customer__isnull": False, "pk__gt": 0}

        item = declare(Order, report(filters=recent), report(name="m", filters={"total__gt": 5}))
        with use_tenant("example.com"):
            assert run(item, Order, admin_user)["rows"] == [{"count": 3}]
            assert run(Order.snap_reports[1], Order, admin_user)["rows"] == [{"count": 1}]
        assert calls
        assert not checks.check_reports(None)

    def test_titles_and_chart_data(self, orders, admin_user, declare):
        item = declare(
            Order,
            report(name="by-buyer", group_by="customer", metrics={"first": ("min", "created_at")}),
        )
        with use_tenant("example.com"):
            result = run(item, Order, admin_user)
        assert result["title"] == "By buyer"
        assert reports.chart_data(result) is None  # dates are not numbers
        assert reports.chart_data({**result, "chart": None}) is None
        assert reports.report_title(report(title="Own")) == "Own"

    def test_chart_labels_a_missing_group(self):
        result = {
            "chart": "bar",
            "group_by": "x",
            "columns": [{"key": "group", "label": "X"}, {"key": "n", "label": "N"}],
            "rows": [{"group": None, "n": None}, {"group": "a", "n": "1.5"}],
        }
        assert reports.chart_data(result) == {
            "type": "bar",
            "labels": ["—", "a"],
            "datasets": [{"label": "N", "data": [None, 1.5]}],
        }


class TestTenancy:
    def test_two_tenants_and_none(self, orders, admin_user):
        _, by_origin = reports.reports_for(Order)
        with use_tenant("other.test"):
            assert run(by_origin, Order, admin_user)["rows"] == [{"group": "Status B", "count": 1}]
        assert run(by_origin, Order, admin_user)["rows"] == []

    def test_a_crossed_tenant_model_hides_other_tenants_rows(
        self, orders, admin_user, declare, monkeypatch
    ):
        # A row of this tenant pointing at a related row of another one.
        item = declare(CustomerProfile, report(group_by="customer__email"))
        CustomerProfile.objects.create(customer=orders[0].customer)
        CustomerProfile.objects.create(customer=orders[2].customer)
        CustomerProfile.objects.create()
        monkeypatch.setattr(Customer, "tenant_scoped", True, raising=False)
        monkeypatch.setattr(Customer, "tenant_field", "origin", raising=False)
        with use_tenant("status_a"):
            rows = run(item, CustomerProfile, admin_user)["rows"]
        assert sorted(rows, key=str) == [
            {"group": "a@example.com", "count": 1},
            {"group": None, "count": 1},
        ]


def assert_refused(item, model, user, **kwargs):
    assert not reports.report_allowed(item, model, user, **kwargs)
    with pytest.raises(PermissionDenied):
        run(item, model, user, **kwargs)


class TestRefusal:
    @pytest.mark.parametrize(
        "kwargs",
        [
            {"group_by": "customer__email"},
            {"metrics": {"n": ("count_distinct", "customer__email")}},
            {"filters": {"customer__email__startswith": "a"}},
            {"filters": lambda: {"customer__email": "a@example.com"}},
        ],
    )
    @pytest.mark.parametrize("hiding", ["masked", "guarded"])
    def test_hidden_field_anywhere(self, settings, monkeypatch, declare, hiding, kwargs):
        if hiding == "masked":
            settings.SNAPADMIN_MASKED_FIELDS = {"demo.Customer": ["email"]}
        else:
            monkeypatch.setattr(
                Customer,
                "api_field_permissions",
                {"email": {"read": "demo.delete_customer"}},
                raising=False,
            )
        item = declare(Order, report(**kwargs))
        assert_refused(item, Order, viewer("view_order", "view_customer"))
        assert reports.report_allowed(item, Order, User.objects.create_superuser("root", "r@e.com"))

    @pytest.mark.parametrize("path", ["customer", "customer_id"])
    def test_a_hidden_foreign_key(self, settings, declare, path):
        settings.SNAPADMIN_MASKED_FIELDS = {"demo.Order": ["customer"]}
        item = declare(Order, report(group_by=path))
        assert_refused(item, Order, viewer("view_order", "view_customer"))

    def test_a_masking_rules_permission_unlocks_the_admin_only(self, settings, declare):
        settings.SNAPADMIN_MASKING_RULES = {
            "demo.Customer": {"origin": {"permission": "demo.change_customer"}}
        }
        item = declare(Order, report(group_by="customer__origin"))
        user = viewer("view_order", "view_customer", "change_customer")
        assert reports.report_allowed(item, Order, user)
        assert_refused(item, Order, user, api=True)

    def test_api_excluded_field(self, monkeypatch, declare, admin_user):
        monkeypatch.setattr(Customer, "api_exclude_fields", ["origin"])
        item = declare(Order, report(group_by="customer__origin"))
        assert reports.report_allowed(item, Order, admin_user)
        assert_refused(item, Order, admin_user, api=True)

    def test_view_permission_on_every_model(self, declare):
        item = declare(Order, report(group_by="customer__origin"))
        assert_refused(item, Order, viewer("view_order", name="a"))
        assert_refused(item, Order, viewer("view_customer", name="b"))
        assert reports.report_allowed(item, Order, viewer("view_order", "view_customer"))

    def test_token_scope_covers_crossed_models(self, declare, admin_user):
        from snapadmin.models import APIToken

        item = declare(Order, report(group_by="customer__origin"))
        narrow = APIToken.create_for_user(admin_user, "n", allowed_models=["demo.Order"])
        wide = APIToken.create_for_user(
            admin_user, "w", allowed_models=["demo.Order", "demo.Customer"]
        )
        assert_refused(item, Order, admin_user, api=True, token=narrow)
        assert reports.report_allowed(item, Order, admin_user, api=True, token=wide)

    def test_extra_permission(self, declare):
        item = declare(Order, report(permission="demo.delete_order"))
        assert_refused(item, Order, viewer("view_order", name="a"))
        assert reports.report_allowed(item, Order, viewer("view_order", "delete_order"))

    @pytest.mark.parametrize(
        "filters",
        [
            lambda: {"nope": 1},
            lambda: [("total", 1)],
            lambda: {"total__gt": __import__("django").db.models.F("customer__email")},
            lambda: {"pk__in": [__import__("django").db.models.Value(1)]},
        ],
    )
    def test_a_callable_filter_that_cannot_be_checked(self, declare, admin_user, filters):
        item = declare(Order, report(filters=filters))
        assert_refused(item, Order, admin_user)

    def test_an_undeclared_report(self, admin_user):
        assert_refused(report(group_by="customer__email"), Order, admin_user)


class TestDeclaration:
    @pytest.mark.parametrize(
        "model,kwargs,problem",
        [
            (Order, {"name": "a b"}, "slug"),
            (Order, {"name": 1}, "slug"),
            (Order, {"group_by": "nope"}, "unknown path"),
            (Order, {"group_by": "customer__nope"}, "unknown path"),
            (Order, {"group_by": "total__year"}, "unknown path"),
            (Order, {"group_by": "customer_id__email"}, "unknown path"),
            (Order, {"group_by": "items__price"}, "to-many"),
            (Product, {"group_by": "tags"}, "to-many"),
            (Customer, {"group_by": "profile__bio"}, "to-many"),
            (CustomerProfile, {"group_by": "tax_id"}, "encrypted"),
            (CustomerProfile, {"group_by": "tax_id_bi"}, "blind-index"),
            (Order, {"period": "hour", "group_by": "created_at"}, "period must be"),
            (Order, {"period": "day"}, "date field"),
            (Order, {"period": "day", "group_by": "total"}, "date field"),
            (Order, {"metrics": {}}, "non-empty"),
            (Order, {"metrics": []}, "non-empty"),
            (Order, {"metrics": {"group": "count"}}, "bad metric name"),
            (Order, {"metrics": {"a b": "count"}}, "bad metric name"),
            (Order, {"metrics": {"n": "median"}}, "bad metric"),
            (Order, {"metrics": {"n": ("sum", 1)}}, "bad metric"),
            (Order, {"metrics": {"n": ("sum", "customer__email")}}, "numeric"),
            (Order, {"metrics": {"n": ("sum", "nope")}}, "unknown path"),
            (Order, {"filters": {"total__nope": 1}}, "unknown path"),
            (Order, {"filters": {"total__gt__lt": 1}}, "unknown path"),
            (Order, {"filters": "x"}, "mapping"),
            (Order, {"order_by": "nope"}, "order_by"),
            (Order, {"order_by": None}, "order_by"),
            (Order, {"limit": 0}, "limit"),
            (Order, {"limit": 1001}, "limit"),
            (Order, {"limit": True}, "limit"),
            (Order, {"chart": "pie"}, "chart"),
        ],
    )
    def test_e044(self, declare, model, kwargs, problem):
        declare(model, report(**kwargs))
        messages = checks.check_reports(None)
        assert messages and all(m.id == "snapadmin.E044" for m in messages)
        assert any(problem in m.msg for m in messages)
        assert reports.reports_for(model) == []

    def test_wrong_types_duplicates_and_es_only(self, declare, monkeypatch):
        monkeypatch.setattr(Tag, "snap_reports", "x", raising=False)
        assert "must be a list" in reports.configuration_problems(Tag)[0]
        assert reports.reports_for(Tag) == []
        declare(Tag, "x")
        assert "is not a Report" in reports.configuration_problems(Tag)[0]
        declare(Tag, report(), report(title="again"))
        assert "duplicate" in reports.configuration_problems(Tag)[0]
        assert len(reports.reports_for(Tag)) == 1
        declare(SearchLog, report())
        assert "ES_ONLY" in reports.configuration_problems(SearchLog)[0]
        assert reports.reports_for(SearchLog) == []

    def test_a_non_pk_foreign_key_reads_the_target_column(self, monkeypatch, declare):
        column = CustomerProfile._meta.get_field("customer")
        target = Customer._meta.get_field("email")
        monkeypatch.setattr(type(column), "target_field", property(lambda self: target))
        path = reports._resolve(CustomerProfile, "customer")
        assert path.steps[-1] == (Customer, target)
        assert path.crossed == (("customer", Customer),)

    def test_plain_model_decorator(self, admin_user):
        from django.contrib.auth.models import Group

        Group.objects.create(name="g")
        before = registry.meta_for(Group)
        try:
            from snapadmin import snap_model

            snap_model(subject_path=None, snap_reports=(report(),))(Group)
            item = reports.reports_for(Group)[0]
            assert run(item, Group, admin_user)["rows"] == [{"count": 1}]
        finally:
            registry._REGISTRY.pop(Group, None)
            if before:
                registry.register(Group, **before)

    def test_unregistered_model(self):
        assert reports.reports_for(User) == []

    def test_capability(self, monkeypatch):
        assert features._reports() == (True, "3 reports")
        for model in (Order, Product, Category):
            monkeypatch.setattr(model, "snap_reports", [], raising=False)
        assert features._reports() == (False, "")
