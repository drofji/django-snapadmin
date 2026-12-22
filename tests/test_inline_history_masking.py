"""
tests/test_inline_history_masking.py  –  inline rows' admin history hides masked values

``SnapSaveMixin.save_related`` wrote an inline row's ``field: 'old' -> 'new'``
line with the stored values, so anyone allowed to view the row read a masked
field on its history page.
"""

import ast
from pathlib import Path

import pytest
from django.contrib import admin
from django.contrib.admin.models import LogEntry
from django.forms import inlineformset_factory
from django.test import override_settings

import snapadmin
from demo.apps.shop.models import Customer, CustomerProfile
from snapadmin.masking import mask_changes
from snapadmin.models import SnapadminAuditLog, SnapSaveMixin

pytestmark = pytest.mark.django_db

OLD = "old secret biography"
NEW = "new secret biography"


class _Admin(SnapSaveMixin, admin.ModelAdmin):
    pass


def _save(user, rf, customer, **data):
    """Post one inline row of ``customer``'s profile the way the admin does."""
    formset_class = inlineformset_factory(Customer, CustomerProfile, fields=["bio"])
    profile = CustomerProfile.objects.filter(customer=customer).first()
    post = {
        "profile-TOTAL_FORMS": "1",
        "profile-INITIAL_FORMS": "1" if profile else "0",
        "profile-0-id": str(profile.pk) if profile else "",
        "profile-0-customer": str(customer.pk),
        **{f"profile-0-{name}": value for name, value in data.items()},
    }
    formset = formset_class(post, instance=customer, prefix="profile")
    assert formset.is_valid(), formset.errors
    request = rf.post("/")
    request.user = user
    model_admin = _Admin(Customer, admin.site)
    form = type("Form", (), {"save_m2m": lambda self: None})()
    model_admin.save_related(request, form, [formset], change=True)


@pytest.fixture(autouse=True)
def masked_bio(settings):
    settings.SNAPADMIN_MASKED_FIELDS = {"demo.CustomerProfile": ["bio"]}


@pytest.fixture
def customer():
    return Customer.objects.create(first_name="A", last_name="B", email="a@example.com")


def _history():
    return "\n".join(LogEntry.objects.values_list("change_message", flat=True))


def test_a_changed_masked_value_is_masked_in_the_history(admin_user, rf, customer):
    CustomerProfile.objects.create(customer=customer, bio=OLD)

    _save(admin_user, rf, customer, bio=NEW)

    message = _history()
    assert " -> " in message
    assert OLD not in message and NEW not in message
    entry = SnapadminAuditLog.objects.get(model="customerprofile")
    shown = mask_changes("demo", "customerprofile", entry.changes)
    assert OLD not in str(shown) and NEW not in str(shown)


def test_an_added_and_a_deleted_row_put_no_value_in_the_history(admin_user, rf, customer):
    _save(admin_user, rf, customer, bio=OLD)
    _save(admin_user, rf, customer, bio=NEW, DELETE="on")

    assert not LogEntry.objects.filter(change_message__contains="secret").exists()
    assert not CustomerProfile.objects.exists()
    actions = SnapadminAuditLog.objects.filter(model="customerprofile")
    assert sorted(actions.values_list("action", flat=True)) == ["create", "delete"]


def test_an_unmasked_value_is_still_written(admin_user, rf, customer):
    CustomerProfile.objects.create(customer=customer, bio=OLD)

    with override_settings(SNAPADMIN_MASKED_FIELDS={}, SNAPADMIN_MASKING_RULES={}):
        _save(admin_user, rf, customer, bio=NEW)

    assert f"'{OLD}' -> '{NEW}'" in _history()


def test_an_encrypted_value_is_redacted():
    line = SnapSaveMixin._history_line(CustomerProfile, "tax_id", "CH-1", "CH-2")

    assert line.endswith("<encrypted> -> <encrypted>")


def test_every_history_line_is_built_by_the_masking_helper():
    """Class guard: review — build an "old -> new" text with
    ``SnapSaveMixin._history_line``, which masks and redacts."""
    offenders = []
    for path in Path(snapadmin.__file__).parent.rglob("*.py"):
        for function in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(function, ast.FunctionDef) or function.name == "_history_line":
                continue
            for node in ast.walk(function):
                if isinstance(node, ast.JoinedStr) and any(
                    isinstance(part, ast.Constant) and "' -> '" in str(part.value)
                    for part in node.values
                ):
                    offenders.append(f"{path.name}:{node.lineno}")

    assert not offenders, f"review: unmasked history line(s) at {offenders}"
