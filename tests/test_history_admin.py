"""
tests/test_history_admin.py — the generated admin's versions page.
"""

import pytest
from django.contrib.admin import site
from django.contrib.auth.models import Permission, User
from django.http import Http404
from django.urls import reverse

from demo.apps.shop.models import Customer, Order, Tag
from snapadmin import history
from snapadmin.admin_history import SnapHistoryAdminMixin
from tests.history_support import buyer, make_order, versions  # noqa: F401

pytestmark = pytest.mark.django_db


def url(pk, model="customer"):
    return reverse(f"admin:demo_{model}_versions", args=[pk])


def staff(*codenames):
    user = User.objects.create_user("clerk", email="clerk@example.com", is_staff=True)
    user.user_permissions.add(*Permission.objects.filter(codename__in=codenames))
    return user


def edited(buyer):
    buyer.first_name = "Changed"
    buyer.save()
    return versions(Customer, buyer.pk)[0]


def test_only_tracked_models_get_the_mixin():
    assert isinstance(site._registry[Customer], SnapHistoryAdminMixin)
    assert not isinstance(site._registry[Tag], SnapHistoryAdminMixin)


def test_history_page_links_to_the_versions(client, admin_user, buyer):
    client.force_login(admin_user)
    page = client.get(reverse("admin:demo_customer_history", args=[buyer.pk]))
    assert url(buyer.pk) in page.content.decode()


def test_page_shows_diffs_and_restores(client, admin_user, buyer):
    first = edited(buyer)
    client.force_login(admin_user)
    page = client.get(url(buyer.pk)).content.decode()
    assert "Changed" in page and "Restore this version" in page
    response = client.post(url(buyer.pk), {"version": first.pk}, follow=True)
    buyer.refresh_from_db()
    assert buyer.first_name == "Alice"
    assert "The version was restored." in response.content.decode()


def test_deleted_object_is_shown_and_restored(client, admin_user, buyer):
    first = versions(Customer, buyer.pk)[0]
    pk = buyer.pk
    buyer.delete()
    client.force_login(admin_user)
    assert "alice@example.com" in client.get(url(pk)).content.decode()
    client.post(url(pk), {"version": first.pk})
    assert Customer.objects.filter(pk=pk).exists()


def test_skipped_fields_and_errors_are_reported(client, admin_user, monkeypatch, buyer):
    first = edited(buyer)
    client.force_login(admin_user)
    monkeypatch.setattr(Customer, "history_exclude_fields", ["origin"])
    page = client.post(url(buyer.pk), {"version": first.pk}, follow=True).content.decode()
    assert "Fields not restored: origin" in page
    monkeypatch.setattr(history, "restore_version", _refuse)
    page = client.post(url(buyer.pk), {"version": first.pk}, follow=True).content.decode()
    assert "not possible here" in page


def _refuse(*args, **kwargs):
    from django.core.exceptions import ValidationError

    raise ValidationError("Restore is not possible here")


def test_view_permission_reads_but_does_not_restore(client, buyer):
    first = edited(buyer)
    client.force_login(staff("view_customer"))
    page = client.get(url(buyer.pk))
    assert page.status_code == 200
    assert "Restore this version" not in page.content.decode()
    assert client.post(url(buyer.pk), {"version": first.pk}).status_code == 403


def test_deleted_object_needs_add_permission_too(client, buyer):
    first = versions(Customer, buyer.pk)[0]
    pk = buyer.pk
    buyer.delete()
    client.force_login(staff("view_customer", "change_customer"))
    assert client.post(url(pk), {"version": first.pk}).status_code == 403


def test_no_permission_no_page(client, buyer):
    client.force_login(staff())
    assert client.get(url(buyer.pk)).status_code == 403


def test_refused_requests(client, admin_user, buyer):
    client.force_login(admin_user)
    assert client.delete(url(buyer.pk)).status_code == 405
    assert client.get(url("abc")).status_code == 404
    assert client.get(url(999999)).status_code == 404
    assert client.post(url(buyer.pk), {"version": "x"}).status_code == 404
    assert client.post(url(buyer.pk), {}).status_code == 404


def test_another_tenants_rows_are_not_shown(client, buyer):
    order = make_order(buyer, "other.test")
    client.force_login(staff("view_order", "change_order"))
    assert client.get(url(order.pk, "order")).status_code == 404
    from snapadmin.tenancy import use_tenant

    pk = order.pk
    with use_tenant("other.test"):
        order.delete()
    assert client.get(url(pk, "order")).status_code == 404
    assert Order


def test_an_object_without_versions(client, admin_user, buyer):
    history.SnapObjectVersion.objects.all().delete()
    client.force_login(admin_user)
    assert "No versions" in client.get(url(buyer.pk)).content.decode()


def test_paging(client, admin_user, monkeypatch, buyer):
    edited(buyer)
    monkeypatch.setattr("snapadmin.admin_history.PER_PAGE", 1)
    client.force_login(admin_user)
    assert "?p=2" in client.get(url(buyer.pk)).content.decode()
    assert "?p=1" in client.get(url(buyer.pk) + "?p=2").content.decode()


def test_a_projects_own_row_rule_keeps_deleted_rows_from_staff(rf, admin_user, buyer):
    """The rule cannot be asked about a row that is gone, so only superusers see it."""
    pk = buyer.pk
    generated = type(site._registry[Customer])

    class Narrowed(generated):
        def get_queryset(self, request):
            return super().get_queryset(request)

    model_admin = Narrowed(Customer, site)

    def status(user):
        request = rf.get(url(pk))
        request.user = user
        return model_admin.versions_view(request, str(pk)).status_code

    clerk = staff("view_customer")
    assert status(clerk) == 200
    buyer.delete()
    with pytest.raises(Http404):
        status(clerk)
    assert status(admin_user) == 200
