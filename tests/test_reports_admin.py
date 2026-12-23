"""
tests/test_reports_admin.py — the generated admin's reports page, in both themes.
"""

from decimal import Decimal

import pytest
from django.contrib.admin import site
from django.contrib.auth.models import Permission, User
from django.urls import reverse

from demo.apps.shop.models import Category, Customer, Order, Product, Tag
from snapadmin.admin_reports import SnapReportsAdminMixin
from tests.history_support import make_order

pytestmark = pytest.mark.django_db


def url(model="product"):
    return reverse(f"admin:demo_{model}_reports")


def staff(*codenames):
    user = User.objects.create_user("clerk", email="clerk@example.com", is_staff=True)
    user.user_permissions.add(*Permission.objects.filter(codename__in=codenames))
    return user


@pytest.fixture
def stock(db):
    tools = Category.objects.create(name="Tools")
    Product.objects.create(name="a", price=Decimal("3.00"), category=tools)
    Product.objects.create(name="b", price=Decimal("1.00"))


def test_only_models_with_reports_get_the_mixin():
    assert isinstance(site._registry[Order], SnapReportsAdminMixin)
    assert not isinstance(site._registry[Tag], SnapReportsAdminMixin)


def test_page_table_chart_data_and_no_inline_code(client, admin_user, stock):
    client.force_login(admin_user)
    page = client.get(url()).content.decode()
    assert "Stock value per category" in page
    assert "<td>Tools</td>" in page and "<td>3.00</td>" in page and "<td>—</td>" in page
    assert 'data-snap-chart="snap-report-stock-value"' in page
    assert 'id="snap-report-stock-value" type="application/json"' in page
    ours = page[page.index('id="snapadmin-reports"') :]
    ours = ours[: ours.index("charts.js")]
    assert " style=" not in ours and " onclick=" not in ours
    assert "<script>" not in ours


def test_empty_and_truncated(client, admin_user, db, monkeypatch):
    from dataclasses import replace

    client.force_login(admin_user)
    page = client.get(url()).content.decode()
    assert "No data." in page and "charts.js" not in page
    Product.objects.create(name="a", category=Category.objects.create(name="x"))
    Product.objects.create(name="b")
    monkeypatch.setattr(Product, "snap_reports", [replace(Product.snap_reports[0], limit=1)])
    assert "Only the first rows are shown." in client.get(url()).content.decode()


def test_the_changelist_links_to_the_page(client, admin_user):
    client.force_login(admin_user)
    page = client.get(reverse("admin:demo_product_changelist")).content.decode()
    assert f'href="{url()}"' in page


def test_refused(client, stock):
    client.force_login(staff("view_product"))
    assert client.get(url()).status_code == 403
    page = client.get(reverse("admin:demo_product_changelist")).content.decode()
    assert url() not in page


def test_only_the_permitted_reports_are_shown(client, db):
    client.force_login(staff("view_order"))
    page = client.get(url("order")).content.decode()
    assert "Orders per month" in page and "Orders per customer origin" not in page


def test_masked_field_is_not_on_the_page(client, settings, db):
    settings.SNAPADMIN_MASKED_FIELDS = {"demo.Customer": ["origin"]}
    make_order(Customer.objects.create(email="a@example.com", origin="status_b"))
    client.force_login(staff("view_order", "view_customer"))
    assert "Status B" not in client.get(url("order")).content.decode()


def test_only_get(client, admin_user):
    client.force_login(admin_user)
    assert client.post(url()).status_code == 405


def test_anonymous_is_sent_to_login(client, db):
    assert client.get(url()).status_code == 302


def test_a_projects_row_rule_narrows_the_report(rf, admin_user, stock, monkeypatch):
    model_admin = site._registry[Product]

    def get_queryset(self, request):
        return Product.objects.filter(name="b")

    # Defined in a project module: the admin counts as narrowing its rows.
    monkeypatch.setattr(type(model_admin), "get_queryset", get_queryset, raising=False)
    # Called directly: the URLconf may still hold an admin another test replaced.
    request = rf.get(url())
    request.user = admin_user
    page = model_admin.reports_view(request).render().content.decode()
    assert "<td>1.00</td>" in page and "Tools" not in page
