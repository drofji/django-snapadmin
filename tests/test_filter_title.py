"""``filter_title=``: the heading of one admin list filter."""

from __future__ import annotations

import pytest
from django.contrib import admin
from django.db import models
from django.test import RequestFactory
from django.urls import reverse
from django.utils.translation import gettext_lazy

from demo.apps.shop.models import Customer, Order, Product
from snapadmin import fields as snap
from snapadmin.masking import _HiddenFieldsAdminMixin


def test_default_is_none_and_no_migration_sees_it():
    plain = snap.SnapBooleanField()
    titled = snap.SnapBooleanField(filter_title="Stock")

    assert plain.filter_title is None
    assert titled.filter_title == "Stock"
    assert titled.deconstruct()[1:] == plain.deconstruct()[1:]


def test_snap_field_accepts_it():
    title = gettext_lazy("Stock")
    field = snap.snap_field(models.CharField(max_length=3), filter_title=title)

    assert field.filter_title is title
    assert "filter_title" not in field.deconstruct()[3]


@pytest.mark.parametrize(
    "model, name",
    [(Product, "available"), (Product, "name"), (Order, "customer"), (Order, "created_at")],
)
def test_every_kind_of_filter_takes_the_title(admin_user, monkeypatch, model, name):
    # A relation filter is left out while there is nothing to choose between.
    for email in ("a@example.com", "b@example.com"):
        Customer.objects.create(first_name="A", last_name="B", email=email)
    field = model._meta.get_field(name)
    monkeypatch.setattr(field, "filter_title", "Heading of its own", raising=False)

    class TitledAdmin(_HiddenFieldsAdminMixin, admin.ModelAdmin):
        list_filter = [name]

    request = RequestFactory().get("/")
    request.user = admin_user
    changelist = TitledAdmin(model, admin.site).get_changelist_instance(request)

    assert [spec.title for spec in changelist.filter_specs] == ["Heading of its own"]


def test_the_demo_page_shows_it(admin_client, db):
    Product.objects.create(name="Desk", price="1.00", available=True)
    Product.objects.create(name="Chair", price="1.00", available=False)

    html = admin_client.get(reverse("admin:demo_product_changelist")).content.decode()

    assert "In Stock" in html
