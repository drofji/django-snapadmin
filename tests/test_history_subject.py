"""
tests/test_history_subject.py — the object history in the GDPR subject request.
"""

import json
from io import StringIO

import pytest
from django.contrib.auth.models import Permission
from django.core.management import call_command
from django.core.management.base import CommandError

from demo.apps.shop.models import Customer, Order
from snapadmin import history
from snapadmin.exporting import get_export_storage
from snapadmin.history import SnapObjectVersion
from snapadmin.models import SnapadminAuditLog
from snapadmin.tenancy import use_tenant
from tests.history_support import buyer, make_order, versions  # noqa: F401

pytestmark = pytest.mark.django_db


@pytest.fixture
def operator(regular_user):
    regular_user.user_permissions.add(
        Permission.objects.get(content_type__app_label="snapadmin", codename="view_raw_pii")
    )
    return regular_user


def run(action, identifier, operator, **options):
    out = StringIO()
    call_command(
        "snapadmin_subject_request",
        action,
        model="demo.Customer",
        identifier=identifier,
        user=operator.username,
        stdout=out,
        stderr=StringIO(),
        **options,
    )
    return out.getvalue()


def test_erasure_reaches_rows_deleted_earlier_and_under_old_identifiers(operator, buyer):
    early = make_order(buyer)
    with use_tenant("example.com"):
        early.delete()  # only the history knows it, under the first address
    buyer.email = "new@example.com"
    buyer.save()
    late = make_order(buyer, "other.test")
    with use_tenant("other.test"):
        late.delete()
    bystander = Customer.objects.create(email="bystander@example.com")
    total = SnapObjectVersion.objects.count()

    dry = run("delete", "new@example.com", operator)
    assert f"DRY RUN history versions: {total - 1}" in dry
    assert SnapObjectVersion.objects.count() == total

    out = run("delete", "new@example.com", operator, confirm=True)
    assert "DELETED history versions" in out
    assert [v.object_id for v in SnapObjectVersion.objects.all()] == [str(bystander.pk)]
    entry = SnapadminAuditLog.objects.get(model="subject_access_deletion")
    assert entry.changes["history_versions_deleted"]["new"] > 0


def test_a_subject_deleted_earlier_is_still_erased(operator, buyer):
    pk = buyer.pk
    buyer.email = "new@example.com"
    buyer.save()
    buyer.delete()
    out = run("delete", "new@example.com", operator, confirm=True)
    assert "DELETED history versions: 3" in out
    assert versions(Customer, pk) == []
    assert "No rows matched" in run("delete", "new@example.com", operator)


def test_an_identifier_another_subject_uses_is_not_followed(operator, buyer):
    other = Customer.objects.create(email="shared@example.com")
    buyer.email = "shared@example.com"
    buyer.save()
    buyer.email = "mine@example.com"
    buyer.save()
    refs = history.subject_refs("mine@example.com", {Customer: [buyer]})
    assert history.subject_ref("alice@example.com") in refs
    assert history.subject_ref("shared@example.com") not in refs
    # Held by a live row that has no history.
    SnapObjectVersion.objects.filter(object_id=str(other.pk)).delete()
    refs = history.subject_refs("mine@example.com", {Customer: [buyer]})
    assert history.subject_ref("shared@example.com") not in refs


def test_a_protected_refusal_keeps_the_history(operator, buyer):
    make_order(buyer)  # demo: Order.customer is PROTECT
    total = SnapObjectVersion.objects.count()
    assert "REFUSED" in run("delete", "alice@example.com", operator, confirm=True)
    assert SnapObjectVersion.objects.count() == total


def test_export_includes_the_subjects_versions_only(operator, buyer):
    make_order(buyer)
    Customer.objects.create(email="bystander@example.com")
    SnapObjectVersion.objects.create(
        app_label="demo",
        model="ghost",
        object_id="1",
        action="created",
        subject_ref=history.subject_ref("alice@example.com"),
    )
    out = run("export", "alice@example.com", operator)
    assert "EXPORTED object history: 2" in out and "demo.ghost" in out
    storage = get_export_storage()
    manifest_name = out.split("Manifest: ")[1].strip()
    with storage.open(manifest_name, "rb") as handle:
        manifest = json.loads(handle.read())
    assert manifest["history_omitted"] == ["demo.ghost"]
    name = next(
        f["file"] for f in manifest["files"] if f["model"] == "snapadmin.SnapObjectVersion"
    )
    with storage.open(name, "rb") as handle:
        text = handle.read().decode()
    assert "alice@example.com" in text and "bystander" not in text


def test_export_refuses_a_column_the_operator_may_not_read(monkeypatch, operator, buyer):
    monkeypatch.setattr(
        Customer, "api_field_permissions", {"origin": {"read": "demo.no"}}, raising=False
    )
    with pytest.raises(CommandError, match="origin"):
        run("export", "alice@example.com", operator)


def test_export_redacts_what_is_encrypted_today(operator, buyer):
    from demo.apps.shop.models import CustomerProfile

    for value in ("OLD", None):
        SnapObjectVersion.objects.create(
            app_label="demo",
            model="customerprofile",
            object_id="1",
            action="created",
            snapshot={"tax_id": value, "tax_id_bi": "h"},
            subject_ref="r",
        )
    entries, unknown = history.export_subject_history({"r"}, operator)
    assert [e["snapshot"] for e in entries] == [{"tax_id": "<encrypted>"}, {"tax_id": None}]
    assert unknown == [] and CustomerProfile


def test_cascaded_rows_are_counted_too(operator, buyer):
    from demo.apps.shop.models import CustomerProfile

    CustomerProfile.objects.create(customer=buyer)
    assert "DRY RUN history versions: 1" in run("delete", "alice@example.com", operator)


def test_export_without_any_history(operator, buyer):
    SnapObjectVersion.objects.all().delete()
    out = run("export", "alice@example.com", operator)
    assert "EXPORTED demo.Customer" in out and "object history" not in out
