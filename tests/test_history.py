"""
tests/test_history.py — recording, reading, retention and configuration of the
object history (snapadmin.history).
"""

import asyncio
import datetime
from decimal import Decimal
from io import StringIO

import pytest
from django.contrib.auth.models import Permission, User
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.db import connection, models
from django.db.models.deletion import Collector
from django.db.models.signals import post_delete, pre_delete
from django.http import HttpResponse
from django.test import RequestFactory, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from demo.apps.shop.models import (
    Category,
    Customer,
    CustomerProfile,
    LegacyStockLevel,
    Order,
    Tag,
)
from snapadmin import checks, history, tasks
from snapadmin.history import SnapObjectVersion
from snapadmin.models import snap_model
from snapadmin.registry import _REGISTRY
from snapadmin.tenancy import use_all_tenants, use_tenant
from tests.history_support import buyer, make_order, tracked, versions  # noqa: F401

pytestmark = pytest.mark.django_db


class TestRecording:
    def test_create_update_delete(self, buyer):
        buyer.first_name = "Alicia"
        buyer.save()
        pk = buyer.pk
        buyer.delete()
        stored = versions(Customer, pk)
        assert [v.action for v in stored] == ["created", "updated", "deleted"]
        assert stored[1].changed_fields == ["first_name"]
        assert stored[2].snapshot["first_name"] == "Alicia"
        assert stored[0].subject_ref == history.subject_ref("alice@example.com")
        assert str(stored[0]) == f"demo.customer {pk} [created]"

    def test_an_identical_save_writes_nothing(self, buyer):
        buyer.save()
        assert len(versions(Customer, buyer.pk)) == 1

    def test_update_fields_and_expressions_are_read_back_from_the_database(self, buyer):
        order = make_order(buyer)
        order.total = models.F("total") + 5
        order.save(update_fields=["total"])
        assert versions(Order, order.pk)[-1].snapshot["total"] == "15.00"
        assert versions(Order, order.pk)[-1].tenant_id == "example.com"

    def test_queryset_delete_and_cascade_are_seen(self, tracked):
        tracked(Tag)
        tag = Tag.objects.create(name="a")
        Tag.objects.filter(pk=tag.pk).delete()
        assert [v.action for v in versions(Tag, tag.pk)] == ["created", "deleted"]

    def test_a_reused_key_starts_a_new_history(self, tracked):
        tracked(Tag)
        Tag.objects.create(pk=900, name="a").delete()
        Tag.objects.create(pk=900, name="a")
        assert [v.action for v in versions(Tag, 900)] == ["created", "deleted", "created"]

    def test_raw_saves_are_skipped(self, buyer):
        history._record_save(Customer, buyer, raw=True)
        assert len(versions(Customer, buyer.pk)) == 1

    def test_a_row_that_cannot_be_read_back_uses_the_instance(self, buyer):
        ghost = Customer(pk=999999, first_name="Ghost", email="g@example.com")
        history._record_save(Customer, ghost, created=True, using="default")
        assert versions(Customer, 999999)[0].snapshot["first_name"] == "Ghost"

    def test_delete_keeps_the_subject_when_it_can_no_longer_be_read(self, buyer):
        ghost = Customer(pk=buyer.pk, first_name="x")
        history._write(Customer, ghost, "deleted", ({}, "", "", False))
        assert versions(Customer, buyer.pk)[-1].subject_ref == history.subject_ref(buyer.email)

    def test_encrypted_blind_index_and_excluded_fields_are_never_stored(self, tracked, buyer):
        tracked(CustomerProfile, history_exclude_fields=["newsletter"])
        profile = CustomerProfile.objects.create(customer=buyer, tax_id="SECRET-1", bio="b")
        snapshot = versions(CustomerProfile, profile.pk)[0].snapshot
        assert "tax_id" not in snapshot and "newsletter" not in snapshot
        assert not any(name.endswith("_bi") for name in snapshot)
        assert snapshot["customer"] == buyer.pk
        assert "SECRET-1" not in str(snapshot)

    def test_recording_never_breaks_the_save(self, monkeypatch, buyer):
        def boom(*args):
            raise RuntimeError("disk full")

        monkeypatch.setattr(history, "_write", boom)
        buyer.first_name = "Still saved"
        buyer.save()
        assert Customer.objects.get(pk=buyer.pk).first_name == "Still saved"

    def test_query_cost_per_save(self, buyer):
        buyer.first_name = "Q"
        with CaptureQueriesContext(connection) as captured:
            buyer.save()
        statements = [q["sql"] for q in captured if "SAVEPOINT" not in q["sql"]]
        assert len(statements) == 4, statements  # the UPDATE, two SELECTs, one INSERT

    def test_untracked_models_keep_fast_delete(self):
        def connected(model):
            return history._record_delete in post_delete._live_receivers(model)[0]

        assert connected(Customer) and connected(Order)
        assert not connected(Category) and not connected(SnapObjectVersion)

    def test_receivers_ignore_a_model_switched_off_again(self, monkeypatch, buyer):
        monkeypatch.setattr(Customer, "track_history", False)
        buyer.first_name = "Quiet"
        buyer.save()
        buyer.delete()
        assert [v.action for v in history.SnapObjectVersion.objects.filter(model="customer")] == [
            "created"
        ]

    def test_versions_are_immutable(self, buyer):
        version = versions(Customer, buyer.pk)[0]
        with pytest.raises(ValidationError):
            version.save()
        with pytest.raises(ValidationError):
            version.delete()

    def test_record_versions_covers_bulk_writes(self, buyer):
        Customer.objects.filter(pk=buyer.pk).update(first_name="Bulk")
        assert history.record_versions([Customer(pk=buyer.pk)]) == 1
        assert versions(Customer, buyer.pk)[-1].action == "updated"
        assert history.record_versions([Customer(pk=buyer.pk)]) == 0
        SnapObjectVersion.objects.all().delete()
        assert history.record_versions([buyer]) == 1
        assert versions(Customer, buyer.pk)[0].action == "created"
        assert history.record_versions([Category(pk=1), Customer(), Customer(pk=424242)]) == 0

    def test_serialization_of_column_types(self):
        field = models.DateTimeField()
        field.set_attributes_from_name("at")
        moment = datetime.datetime(2026, 1, 2, 3, 4, tzinfo=datetime.timezone.utc)
        text = history._serialize(field, moment)
        assert history._deserialize(field, text) == moment
        document = models.JSONField()
        assert history._serialize(document, {"a": [1]}) == {"a": [1]}
        assert history._deserialize(document, {"a": 1}) == {"a": 1}
        assert history._serialize(models.FileField(), "a/b.txt") == "a/b.txt"
        assert history._serialize(models.FloatField(), 1.5) == 1.5
        assert history._serialize(models.ForeignKey(Tag, on_delete=models.CASCADE), Decimal(3)) == "3"
        assert history.subject_ref(None) == history.subject_ref("  ") == ""


class TestActor:
    def _run(self, user, work):
        request = RequestFactory().get("/")
        request.user = user

        def view(incoming):
            work()
            return HttpResponse()

        history.SnapHistoryMiddleware(view)(request)

    def test_the_request_user_is_named(self, admin_user, buyer):
        def edit():
            buyer.first_name = "B"
            buyer.save()

        self._run(admin_user, edit)
        latest = versions(Customer, buyer.pk)[-1]
        assert (latest.actor, latest.actor_repr) == (admin_user, admin_user.username)

    def test_async_requests(self, admin_user):
        seen = []

        async def view(incoming):
            seen.append(history._current_actor()[1])
            return HttpResponse()

        middleware = history.SnapHistoryMiddleware(view)
        request = RequestFactory().get("/")
        request.user = admin_user
        asyncio.run(middleware(request))
        assert seen == [admin_user.username]
        assert history._current_actor() == (None, "")

    def test_acting_as(self, regular_user):
        with history.acting_as(regular_user):
            assert history._current_actor() == (regular_user, "regular")

    def test_deleting_yourself(self):
        with pytest.MonkeyPatch.context() as patch:
            patch.setitem(_REGISTRY, User, {"track_history": True, "subject_path": None})
            history.connect_history_receivers()
            me = User.objects.create_user("leaving")
            pk = me.pk
            with history.acting_as(me):
                me.delete()
            latest = versions(User, pk)[-1]
            assert latest.action == "deleted" and latest.actor is None
            assert latest.actor_repr == "leaving"
            history.disconnect_history_receivers(User)


class TestReading:
    def test_tenants_see_only_their_own_versions(self, buyer):
        order = make_order(buyer, "acme.test")
        with use_tenant("acme.test"):
            assert history.versions_for(Order, order.pk).count() == 1
        with use_tenant("other.test"):
            assert history.versions_for(Order, order.pk).count() == 0
        assert history.versions_for(Order, order.pk).count() == 0
        with use_all_tenants():
            assert history.versions_for(Order, order.pk).count() == 1

    @override_settings(SNAPADMIN_MASKED_FIELDS={"demo.CustomerProfile": ["bio"]},
                       SNAPADMIN_MASKING_RULES={"demo.CustomerProfile": {"bio": {"replacement": "[redacted]"}}})
    def test_masked_guarded_encrypted_and_excluded_on_read(self, tracked, monkeypatch, buyer):
        tracked(CustomerProfile)
        profile = CustomerProfile.objects.create(customer=buyer, bio="private", newsletter=True)
        profile.bio = "more private"
        profile.save()
        viewer = User.objects.create_user("viewer")
        monkeypatch.setattr(
            CustomerProfile,
            "api_field_permissions",
            {"newsletter": {"read": "demo.nope"}},
            raising=False,
        )
        latest = history.versions_for(CustomerProfile, profile.pk).first()
        changes = history.version_changes(latest, viewer)
        assert changes == {"bio": {"old": "[redacted]", "new": "[redacted]"}}
        shown = history.visible_snapshot(latest, viewer)
        assert "newsletter" not in shown and shown["bio"] == "[redacted]"
        admin = User.objects.create_superuser("root")
        assert history.visible_snapshot(latest, admin)["bio"] == "more private"
        # Encrypted or excluded only since the snapshot was taken.
        latest.snapshot.update({"tax_id": "OLD", "gone": 1})
        assert history.visible_snapshot(latest, admin)["tax_id"] == "<encrypted>"
        assert "gone" not in history.visible_snapshot(latest, admin)
        latest.snapshot["tax_id"] = None
        assert history.visible_snapshot(latest, admin)["tax_id"] is None
        monkeypatch.setattr(CustomerProfile, "history_exclude_fields", ["bio"])
        assert "bio" not in history.visible_snapshot(latest, admin)

    def test_api_excluded_fields_are_left_out_of_api_reads(self, monkeypatch, buyer):
        monkeypatch.setattr(Customer, "api_exclude_fields", ["email"], raising=False)
        version = history.versions_for(Customer, buyer.pk).first()
        assert "email" in history.visible_snapshot(version, None)
        assert "email" not in history.visible_snapshot(version, None, api=True)

    def test_blind_index_names_in_old_snapshots_are_dropped(self, tracked, buyer):
        blind = [
            f for f in CustomerProfile._meta.concrete_fields
            if getattr(f, "is_snap_blind_index", False)
        ]
        version = SnapObjectVersion(
            app_label="demo", model="customerprofile", object_id="1",
            snapshot={f.name: "x" for f in blind},
        )
        assert history.visible_snapshot(version, None) == {}

    def test_a_removed_model_shows_nothing(self):
        version = SnapObjectVersion(app_label="demo", model="ghost", object_id="1", snapshot={"a": 1})
        assert history.visible_snapshot(version, None) == {}
        assert history.diff_versions(version, None, None) == {}
        assert history.version_changes(version, None) == {}


class TestConfiguration:
    def test_plain_models_read_only_their_own_keywords(self, monkeypatch):
        with override_settings(SNAPADMIN_TRACK_HISTORY=True):
            assert not history.is_tracked(LegacyStockLevel)
        entry = _REGISTRY[LegacyStockLevel]
        monkeypatch.setitem(
            _REGISTRY, LegacyStockLevel,
            {**entry, "track_history": True, "history_retention_days": 10},
        )
        assert history.is_tracked(LegacyStockLevel)
        assert history.retention_window(LegacyStockLevel) == 10

    def test_proxy_shares_the_history_of_its_table(self, monkeypatch):
        from django.apps import apps

        class HistoryProxy(Customer):
            class Meta:
                proxy = True
                app_label = "demo"

        try:
            assert history.tracked_model(HistoryProxy) is Customer
            monkeypatch.setattr(Customer, "track_history", False)
            monkeypatch.setattr(HistoryProxy, "track_history", True, raising=False)
            monkeypatch.setitem(_REGISTRY, HistoryProxy, {"track_history": True})
            assert history.tracked_model(Customer) is HistoryProxy
        finally:
            apps.all_models["demo"].pop("historyproxy", None)
            _REGISTRY.pop(HistoryProxy, None)
            apps.clear_cache()

    @pytest.mark.parametrize(
        "attrs",
        [
            {"track_history": "yes"},
            {"history_retention_days": "5"},
            {"history_retention_days": True},
            {"history_exclude_fields": "email"},
            {"history_exclude_fields": ["nope"]},
        ],
    )
    def test_invalid_values_record_nothing(self, monkeypatch, attrs):
        for name, value in attrs.items():
            monkeypatch.setattr(Customer, name, value)
        assert not history.is_tracked(Customer)
        assert [m.id for m in checks.check_history_configuration(None)] == ["snapadmin.E043"]

    def test_es_only_has_no_history(self, monkeypatch):
        from snapadmin.models import EsStorageMode

        monkeypatch.setattr(Customer, "es_storage_mode", EsStorageMode.ES_ONLY, raising=False)
        monkeypatch.setattr(history, "is_es_mirrored", lambda model: True)
        assert "ES_ONLY" in history.configuration_problems(Customer)[0]

    @pytest.mark.parametrize(
        "keywords",
        [
            {"track_history": 1},
            {"history_retention_days": "1"},
            {"history_retention_days": True},
            {"history_exclude_fields": "name"},
            {"history_exclude_fields": [1]},
        ],
    )
    def test_decorator_validates_types(self, keywords):
        with pytest.raises(TypeError):
            snap_model(**keywords)

    def test_decorator_accepts_the_keywords(self):
        keywords = {"track_history": True, "history_retention_days": None}
        assert callable(snap_model(history_exclude_fields=("a",), **keywords))

    def test_middleware_check(self):
        assert checks.check_history_middleware(None) == []
        with override_settings(MIDDLEWARE=["no.such.Middleware"]):
            assert [m.id for m in checks.check_history_middleware(None)] == ["snapadmin.W058"]
        with override_settings(MIDDLEWARE=[]), pytest.MonkeyPatch.context() as patch:
            patch.setattr(history, "tracked_models", dict)
            assert checks.check_history_middleware(None) == []

    @pytest.mark.parametrize(
        "path,expected",
        [
            ("customer__email", []),
            ("customer", []),
            ("items__order__customer__email", ["snapadmin.W059"]),
            ("nope__email", []),
            (None, []),
        ],
    )
    def test_subject_path_check(self, monkeypatch, path, expected):
        monkeypatch.setattr(Order, "subject_path", path)
        found = [m.id for m in checks.check_history_subject_path(None) if m.obj is Order]
        assert found == expected


class TestRetention:
    def _age(self, days):
        SnapObjectVersion.objects.all().update(
            timestamp=timezone.now() - datetime.timedelta(days=days)
        )

    def test_window(self, monkeypatch):
        assert history.retention_window(Customer) == 365
        monkeypatch.setattr(Customer, "history_retention_days", 30)
        assert history.retention_window(Customer) == 30
        monkeypatch.setattr(Customer, "data_retention_days", 7)
        assert history.retention_window(Customer) == 7
        monkeypatch.setattr(Customer, "history_retention_days", 0)
        assert history.retention_window(Customer) == 7
        monkeypatch.setattr(Customer, "data_retention_days", None)
        assert history.retention_window(Customer) is None

    def test_purge(self, monkeypatch, buyer):
        orphan = SnapObjectVersion.objects.create(
            app_label="demo", model="ghost", object_id="1", action="created"
        )
        self._age(400)
        assert SnapObjectVersion.purge_expired(dry_run=True) == 2
        with override_settings(SNAPADMIN_HISTORY_RETENTION_DAYS=0):
            assert SnapObjectVersion.purge_expired() == 0
        monkeypatch.setattr(Customer, "history_retention_days", 500)
        assert SnapObjectVersion.purge_expired() == 1
        assert not SnapObjectVersion.objects.filter(pk=orphan.pk).exists()
        assert len(versions(Customer, buyer.pk)) == 1

    def test_task_and_command(self, buyer):
        self._age(400)
        out = StringIO()
        call_command("snapadmin_purge_expired_data", dry_run=True, stdout=out)
        assert "DRY RUN snapadmin.SnapObjectVersion: 1" in out.getvalue()
        out = StringIO()
        call_command("snapadmin_purge_expired_data", stdout=out)
        assert "DELETED snapadmin.SnapObjectVersion: 1" in out.getvalue()
        assert tasks.purge_expired_data()["purged"]["snapadmin.SnapObjectVersion"] == 0

    def test_task_and_command_report_a_failure(self, monkeypatch, buyer):
        def boom(cls, **kwargs):
            raise RuntimeError("nope")

        monkeypatch.setattr(SnapObjectVersion, "purge_expired", classmethod(boom))
        out = StringIO()
        call_command("snapadmin_purge_expired_data", stdout=out)
        assert "ERROR snapadmin.SnapObjectVersion: nope" in out.getvalue()
        assert "snapadmin.SnapObjectVersion" in tasks.purge_expired_data()["errors"]

    def test_history_in_use_counts_leftover_versions(self, monkeypatch, buyer):
        monkeypatch.setattr(history, "tracked_models", dict)
        assert history.history_in_use()
        SnapObjectVersion.objects.all().delete()
        assert not history.history_in_use()
        out = StringIO()
        call_command("snapadmin_purge_expired_data", stdout=out)
        assert "SnapObjectVersion" not in out.getvalue()
        assert "snapadmin.SnapObjectVersion" not in tasks.purge_expired_data()["purged"]

    def test_retention_purge_of_rows_takes_their_history(self, monkeypatch, buyer):
        monkeypatch.setattr(Customer, "data_retention_days", 1)
        monkeypatch.setattr(Customer, "data_retention_date_field", None)
        monkeypatch.setattr(Customer, "data_retention_field", "history_age")
        monkeypatch.setattr(Customer, "_retention_filter", classmethod(lambda cls, *a: models.Q()))
        monkeypatch.setattr(Customer, "_retention_rules", classmethod(lambda cls: (1, "id", None)))
        assert Customer.purge_expired() == 1
        assert versions(Customer, buyer.pk) == []

    def test_diagnostics(self, monkeypatch):
        from snapadmin.diagnostics import features

        assert features._object_history() == (True, "2 models")
        monkeypatch.setattr(history, "tracked_models", dict)
        assert features._object_history() == (False, "")


def test_an_invalid_retention_setting_does_not_crash_the_scheduling_check():
    with override_settings(SNAPADMIN_HISTORY_RETENTION_DAYS="a year"):
        assert checks.check_retention_purge_scheduled(None) == []


class TestRedaction:
    def _run(self, **options):
        out = StringIO()
        call_command("snapadmin_redact_history", versions=True, stdout=out, **options)
        return out.getvalue()

    def test_fields_now_excluded_are_removed(self, monkeypatch, buyer):
        SnapObjectVersion.objects.create(
            app_label="demo", model="ghost", object_id="1", action="created", snapshot={"a": 1}
        )
        monkeypatch.setattr(Customer, "history_exclude_fields", ["email"])
        assert "1 version(s) would be redacted" in self._run()
        assert "email" in versions(Customer, buyer.pk)[0].snapshot
        with pytest.raises(Exception, match="--before"):
            self._run(confirm=True)
        tomorrow = (timezone.now() + datetime.timedelta(days=1)).date().isoformat()
        out = self._run(confirm=True, before=tomorrow, app="demo", model="customer", batch_size=1)
        assert "demo.Customer: 1" in out and "Dry run" not in out
        stored = versions(Customer, buyer.pk)[0]
        assert "email" not in stored.snapshot and "email" not in stored.changed_fields
        assert "0 version(s) redacted" in self._run(confirm=True, before=tomorrow)


def test_the_seeded_demo_has_one_edited_customer():
    from django.core.management import call_command

    call_command("seed_demo", count=3, no_index=True, stdout=StringIO())
    edited_rows = SnapObjectVersion.objects.filter(model="customer", action="updated")
    assert edited_rows.count() == 1
    call_command("seed_demo", count=3, no_index=True, stdout=StringIO())
    assert edited_rows.count() == 1


def test_a_password_hash_is_never_stored():
    names = {field.name for field in history._stored_fields(User)}
    assert "username" in names and "password" not in names
