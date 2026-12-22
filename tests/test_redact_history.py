"""``snapadmin_redact_history``: old admin history rows stop carrying hidden values."""

from __future__ import annotations

import json
from datetime import timedelta
from io import StringIO

import pytest
from django.contrib.admin.models import CHANGE, LogEntry
from django.contrib.auth.models import User
from django.contrib.contenttypes.models import ContentType
from django.core.management import CommandError, call_command
from django.test import override_settings
from django.utils import timezone, translation

from demo.apps.shop.models import Customer, CustomerProfile, Product
from snapadmin.models import SnapadminAuditLog

SECRET = "secret-4711@example.com"
MARK = "[redacted by snapadmin_redact_history]"

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def masked_email():
    with override_settings(
        SNAPADMIN_MASKED_FIELDS={"auth.user": ["email"]}, SNAPADMIN_MASKING_RULES={}
    ):
        yield


@pytest.fixture
def author():
    return User.objects.create(username="author")


def _entry(author, message, model=User, object_repr="Jane Doe", when=None):
    entry = LogEntry.objects.create(
        user=author,
        content_type=ContentType.objects.get_for_model(model, for_concrete_model=False),
        object_id="1",
        object_repr=object_repr,
        action_flag=CHANGE,
        change_message=message,
    )
    if when:
        LogEntry.objects.filter(pk=entry.pk).update(action_time=when)
    return entry


def _label(name, model=User, language="en"):
    with translation.override(language):
        return str(model._meta.get_field(name).verbose_name)


def _run(*args, confirm=True):
    out = StringIO()
    if confirm:
        args = ("--confirm", "--before", "2999-01-01", *args)
    call_command("snapadmin_redact_history", *args, stdout=out, stderr=out)
    return out.getvalue()


def _message(entry):
    entry.refresh_from_db()
    return entry.change_message


class TestMessages:
    def test_a_hidden_field_redacts_the_whole_message(self, author):
        entry = _entry(
            author,
            f"{_label('first_name')}: 'a' -> 'b'\n{_label('email')}: '{SECRET}' -> 'x'",
        )

        out = _run()

        assert _message(entry) == MARK
        assert SECRET not in out

    def test_visible_fields_only_are_kept(self, author):
        message = f"{_label('first_name')}: 'a' -> 'b'\n{_label('last_name')}: 'c' -> 'd'"
        entry = _entry(author, message)

        _run()

        assert _message(entry) == message

    def test_a_multiline_value_imitating_a_safe_line(self, author):
        safe = f"{_label('first_name')}: 'a' -> 'b'"
        entry = _entry(author, f"{_label('email')}: 'x' -> 'y\n{safe}")

        _run()

        assert _message(entry) == MARK

    def test_a_line_that_is_not_a_history_line(self, author):
        entry = _entry(author, f"{_label('first_name')}: 'a' -> 'multi\nline'")

        _run()

        assert _message(entry) == MARK

    def test_an_unknown_label(self, author):
        entry = _entry(author, "Renamed field: 'a' -> 'b'")

        _run()

        assert _message(entry) == MARK

    def test_a_shared_label_counts_as_hidden(self, author, monkeypatch):
        monkeypatch.setattr(
            User._meta.get_field("first_name"), "verbose_name", _label("email")
        )
        entry = _entry(author, f"{_label('email')}: 'a' -> 'b'")

        _run()

        assert _message(entry) == MARK

    @override_settings(LANGUAGES=[("en", "English"), ("ru", "Russian")])
    def test_translated_labels(self, author):
        visible = f"{_label('first_name', language='ru')}: 'a' -> 'b'"
        assert _label("first_name", language="ru") != _label("first_name")
        kept = _entry(author, visible)
        hidden = _entry(author, f"{_label('email', language='ru')}: '{SECRET}' -> 'b'")

        _run()

        assert _message(kept) == visible
        assert _message(hidden) == MARK

    def test_encrypted_field(self, author):
        label = _label("tax_id", CustomerProfile)
        entry = _entry(author, f"{label}: '{SECRET}' -> 'x'", model=CustomerProfile)

        _run()

        assert _message(entry) == MARK

    def test_read_guarded_field(self, author, monkeypatch):
        monkeypatch.setattr(
            Product, "api_field_permissions", {"name": {"read": "demo.x"}}, raising=False
        )
        entry = _entry(author, f"{_label('name', Product)}: '{SECRET}' -> 'x'", model=Product)

        _run()

        assert _message(entry) == MARK

    def test_a_proxy_inherits_the_concrete_models_rules(self, author):
        class UserProxy(User):
            class Meta:
                proxy = True
                app_label = "auth"

        try:
            entry = _entry(author, f"{_label('email')}: '{SECRET}' -> 'x'", model=UserProxy)

            _run()

            assert _message(entry) == MARK
        finally:
            from django.apps import apps

            del apps.all_models["auth"]["userproxy"]
            apps.clear_cache()

    def test_empty_message_stays(self, author):
        entry = _entry(author, "")

        _run()

        assert _message(entry) == ""


class TestDjangoJsonMessages:
    MESSAGE = json.dumps(
        [
            {"changed": {"fields": ["Email address"]}},
            {"added": {"name": "user", "object": SECRET}},
        ]
    )

    def test_left_alone_and_said_so(self, author):
        entry = _entry(author, self.MESSAGE)

        out = _run()

        assert _message(entry) == self.MESSAGE
        assert "--object-repr" in out
        assert SECRET not in out

    def test_object_labels_are_replaced_with_object_repr(self, author):
        entry = _entry(author, self.MESSAGE)

        _run("--object-repr")

        changed, added = json.loads(_message(entry))
        assert changed == {"changed": {"fields": ["Email address"]}}
        assert added == {"added": {"name": "user", "object": "[redacted]"}}

    @pytest.mark.parametrize(
        "message",
        [
            json.dumps([SECRET]),
            json.dumps([{"note": SECRET}]),
            json.dumps([{"added": SECRET}]),
            json.dumps([{"added": {"value": SECRET}}]),
            json.dumps({"added": SECRET}),
            f"[{SECRET}",
        ],
    )
    def test_anything_else_is_free_text(self, author, message):
        entry = _entry(author, message)

        _run()

        assert _message(entry) == MARK


class TestOptions:
    def test_object_repr(self, author):
        entry = _entry(author, "", object_repr=SECRET)

        _run()
        entry.refresh_from_db()
        assert entry.object_repr == SECRET

        _run("--object-repr")
        entry.refresh_from_db()
        assert entry.object_repr == "User #1"

    def test_dry_run_writes_nothing(self, author):
        message = f"{_label('email')}: '{SECRET}' -> 'x'"
        entry = _entry(author, message, object_repr=SECRET)

        out = _run("--object-repr", confirm=False)

        entry.refresh_from_db()
        assert (entry.change_message, entry.object_repr) == (message, SECRET)
        assert "auth.User: 1" in out
        assert SECRET not in out
        assert not SnapadminAuditLog.objects.exists()

    def test_confirm_requires_before(self):
        with pytest.raises(CommandError, match="--before"):
            call_command("snapadmin_redact_history", "--confirm")

    @pytest.mark.parametrize(
        "args", [["--before", "yesterday"], ["--before", "2026-13-01"], ["--batch-size", "0"]]
    )
    def test_bad_options(self, args):
        with pytest.raises(CommandError):
            call_command("snapadmin_redact_history", *args)

    def test_before_is_exclusive(self, author):
        midnight = timezone.localtime().replace(hour=0, minute=0, second=0, microsecond=0)
        message = f"{_label('email')}: '{SECRET}' -> 'x'"
        old = _entry(author, message, when=midnight - timedelta(seconds=1))
        new = _entry(author, message, when=midnight)

        call_command(
            "snapadmin_redact_history",
            "--confirm",
            "--before",
            midnight.date().isoformat(),
            stdout=StringIO(),
        )

        assert _message(old) == MARK
        assert _message(new) == message

    def test_batches_idempotence_and_one_audit_row(self, author):
        entries = [_entry(author, f"{_label('email')}: '{SECRET}' -> 'x'") for _ in range(3)]

        _run("--batch-size", "2")
        out = _run("--batch-size", "2")

        assert [_message(e) for e in entries] == [MARK] * 3
        assert "0 row(s)" in out
        [row] = SnapadminAuditLog.objects.all()
        assert row.changes == {"rows_redacted": {"old": None, "new": {"auth.User": 3}}}

    def test_app_and_model_filters(self, author):
        message = f"{_label('email')}: '{SECRET}' -> 'x'"
        entry = _entry(author, message)

        _run("--app", "demo")
        _run("--model", "group")
        assert _message(entry) == message

        _run("--app", "auth", "--model", "User")
        assert _message(entry) == MARK

    def test_a_model_without_hidden_fields_is_left_alone(self, author):
        entry = _entry(author, "anything at all", model=Customer)

        _run("--object-repr")

        assert _message(entry) == "anything at all"

    def test_an_uninstalled_model_is_skipped(self, author):
        gone = ContentType.objects.create(app_label="gone", model="thing")
        entry = LogEntry.objects.create(
            user=author,
            content_type=gone,
            object_id="1",
            object_repr="x",
            action_flag=CHANGE,
            change_message="anything",
        )
        orphan = LogEntry.objects.create(
            user=author, object_id="1", object_repr="x", action_flag=CHANGE, change_message="m"
        )

        _run("--object-repr")

        assert _message(entry) == "anything"
        assert _message(orphan) == "m"


class TestOddDeclarations:
    def test_a_model_whose_every_field_is_hidden(self, author):
        names = [f.name for f in User._meta.get_fields() if hasattr(f, "verbose_name")]
        entry = _entry(author, f"{_label('first_name')}: 'a' -> 'b'")

        with override_settings(SNAPADMIN_MASKED_FIELDS={"auth.user": names}):
            _run()

        assert _message(entry) == MARK

    def test_a_guard_naming_no_field(self, author, monkeypatch):
        monkeypatch.setattr(
            Product, "api_field_permissions", {"computed": {"read": "demo.x"}}, raising=False
        )
        message = f"{_label('name', Product)}: 'a' -> 'b'"
        entry = _entry(author, message, model=Product)

        _run()

        assert _message(entry) == message

    def test_guards_that_are_no_mapping(self, author, monkeypatch):
        monkeypatch.setattr(Product, "api_field_permissions", ["name"], raising=False)
        entry = _entry(author, "anything", model=Product)

        _run()

        assert _message(entry) == "anything"


def test_a_json_message_without_object_labels(author):
    message = json.dumps([{"changed": {"fields": ["Email address"]}}])
    entry = _entry(author, message)

    out = _run()

    assert _message(entry) == message
    assert "--object-repr" not in out
