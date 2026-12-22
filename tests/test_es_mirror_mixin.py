"""
tests/test_es_mirror_mixin.py — the Elasticsearch mirror as a mixin, and two
defects found while splitting it out of ``SnapModel``:

* primary and foreign keys that are not integers were mapped as ``long``, so
  Elasticsearch rejected every such document;
* a subject erasure reported success when the Elasticsearch mirror could not be
  cleared.
"""

from __future__ import annotations

import uuid
from contextlib import contextmanager
from datetime import timedelta
from io import StringIO
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import ImproperlyConfigured
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection, models
from django.db.models.signals import post_delete
from django.test import override_settings
from django.test.utils import isolate_apps
from django.utils import timezone
from rest_framework.test import APIClient

from demo.apps.shop.models import Customer, CustomerProfile, LegacyStockLevel, Product
from snapadmin import models as snap_models
from snapadmin import registry
from snapadmin.checks import check_es_mirror_models
from snapadmin.es import mirror
from snapadmin.models import EsMirrorMixin, EsStorageMode, SnapModel, reindexable_snapmodels


def _cluster(**behaviour):
    es = MagicMock()
    es.search.return_value = {"hits": {"hits": []}}
    es.delete_by_query.return_value = {"deleted": 1, "failures": []}
    for name, value in behaviour.items():
        setattr(getattr(es, name), "side_effect", value)
    return es


def _keyed_models():
    with isolate_apps("snapadmin"):

        class UuidKeyed(SnapModel):
            id = models.UUIDField(primary_key=True, default=uuid.uuid4)
            title = models.CharField(max_length=40)
            es_storage_mode = EsStorageMode.DUAL
            es_auto_mapping = True

            class Meta:
                app_label = "snapadmin"

        class CharKeyed(SnapModel):
            code = models.CharField(max_length=12, primary_key=True)
            es_auto_mapping = True
            es_storage_mode = EsStorageMode.DUAL

            class Meta:
                app_label = "snapadmin"

        class Referring(SnapModel):
            to_uuid = models.ForeignKey(UuidKeyed, on_delete=models.CASCADE)
            to_char = models.OneToOneField(CharKeyed, on_delete=models.CASCADE)
            to_int = models.ForeignKey("self", null=True, on_delete=models.CASCADE)
            es_storage_mode = EsStorageMode.DUAL
            es_auto_mapping = True

            class Meta:
                app_label = "snapadmin"

        return UuidKeyed, CharKeyed, Referring


class TestKeyMapping:
    def test_foreign_keys_follow_the_target_key(self):
        *_, referring = _keyed_models()
        mapping = referring.get_es_mapping()
        assert mapping["to_uuid"] == {"type": "keyword"}
        assert mapping["to_char"] == {"type": "keyword"}
        assert mapping["to_int"] == {"type": "long"}

    @pytest.mark.parametrize("index, expected", [(0, "keyword"), (1, "keyword"), (2, "long")])
    def test_the_document_id_follows_the_primary_key(self, index, expected):
        model = _keyed_models()[index]
        es = _cluster()
        es.indices.exists.return_value = False
        with override_settings(ELASTICSEARCH_ENABLED=True), patch.object(
            model, "get_es_client", return_value=es
        ):
            assert model._ensure_es_index_and_mapping()
        properties = es.indices.create.call_args.kwargs["body"]["mappings"]["properties"]
        assert properties["id"] == {"type": expected}


@pytest.fixture
def uuid_model(transactional_db):
    model = _keyed_models()[0]
    with connection.schema_editor(atomic=False) as editor:
        editor.create_model(model)
    try:
        yield model
    finally:
        with connection.schema_editor(atomic=False) as editor:
            editor.delete_model(model)


class TestNonIntegerKeysLoadBack:
    """Elasticsearch answers with the key as a string."""

    @pytest.mark.parametrize("method", ["es_search", "es_filter", "es_scan"])
    def test_rows_are_found_again(self, uuid_model, method):
        row = uuid_model.objects.create(title="a")
        hit = {"_source": {"id": str(row.pk)}, "sort": [str(row.pk)]}
        es = _cluster()
        es.search.return_value = {"hits": {"hits": [hit]}}
        with override_settings(ELASTICSEARCH_ENABLED=True), patch.object(
            uuid_model, "get_es_client", return_value=es
        ):
            assert [found.pk for found in getattr(uuid_model, method)()] == [row.pk]


def _sar_delete(identifier, operator):
    out = StringIO()
    call_command(
        "snapadmin_subject_request",
        "delete",
        model="demo.Customer",
        identifier=identifier,
        user=operator.username,
        confirm=True,
        stdout=out,
        stderr=StringIO(),
    )
    return out.getvalue()


@pytest.fixture
def mirrored_subject(db, monkeypatch):
    """A customer and one profile, both mirrored (DUAL) for the length of a test."""
    for model in (Customer, CustomerProfile):
        monkeypatch.setattr(model, "es_storage_mode", EsStorageMode.DUAL)
    customer = Customer.objects.create(
        first_name="Alice", last_name="Subject", email="subject@example.com",
        origin="status_a", active=True,
    )
    profile = CustomerProfile.objects.create(customer=customer)
    return customer, profile


class TestSubjectErasureReportsTheMirror:
    def test_fast_deleted_rows_are_listed_too(self, mirrored_subject):
        from django.contrib.auth.models import User

        from snapadmin.management.commands.snapadmin_subject_request import _mirrored_keys

        _, profile = mirrored_subject
        rows = CustomerProfile.objects.all()
        collector = SimpleNamespace(
            data={CustomerProfile: [profile]},
            fast_deletes=[rows, rows.none(), User.objects.all()],
        )

        assert _mirrored_keys(collector) == {CustomerProfile: [profile.pk, profile.pk]}

    @pytest.mark.parametrize("connected", [True, False], ids=["receiver wired", "not wired"])
    def test_every_mirrored_row_is_cleared_in_bulk(self, mirrored_subject, admin_user, connected):
        from snapadmin.models import connect_es_delete_receivers

        customer, profile = mirrored_subject
        ids = {Customer: customer.pk, CustomerProfile: profile.pk}
        clusters = {model: _cluster() for model in ids}
        if connected:
            connect_es_delete_receivers()
        try:
            with override_settings(ELASTICSEARCH_ENABLED=True), patch.object(
                Customer, "get_es_client", return_value=clusters[Customer]
            ), patch.object(CustomerProfile, "get_es_client", return_value=clusters[CustomerProfile]):
                _sar_delete(customer.email, admin_user)
        finally:
            for model in ids:
                post_delete.disconnect(sender=model, dispatch_uid="snapadmin.es_mirror_delete")
        for model, pk in ids.items():
            body = clusters[model].delete_by_query.call_args.kwargs["body"]
            assert body == {"query": {"ids": {"values": [pk]}}}
            assert not clusters[model].delete.called

    def test_a_failed_clear_fails_the_request_and_names_the_keys(self, mirrored_subject, admin_user):
        customer, profile = mirrored_subject
        broken = _cluster(delete_by_query=ConnectionError("refused"))
        out = StringIO()
        with override_settings(ELASTICSEARCH_ENABLED=True), patch.object(
            Customer, "get_es_client", return_value=broken
        ), patch.object(CustomerProfile, "get_es_client", return_value=_cluster()):
            with pytest.raises(CommandError) as failure:
                call_command(
                    "snapadmin_subject_request", "delete", model="demo.Customer",
                    identifier=customer.email, user=admin_user.username, confirm=True,
                    stdout=out, stderr=StringIO(),
                )
        assert "demo.Customer" in str(failure.value)
        assert "reindex" not in str(failure.value).lower()
        assert "run it again" not in str(failure.value)
        assert f"Customer.delete_pks_from_es([{customer.pk}])" in out.getvalue()
        assert not Customer.objects.filter(pk=customer.pk).exists()

        from snapadmin.models import SnapadminAuditLog

        entry = SnapadminAuditLog.objects.get(model="subject_access_deletion")
        assert entry.changes["models_failed"]["new"] == ["demo.Customer"]


# ─────────────────────────────────────────────────────────────────────────────
# A plain model with the mixin — demo.LegacyStockLevel (DUAL)
# ─────────────────────────────────────────────────────────────────────────────

STOCK_URL = "/api/models/demo/LegacyStockLevel/"


@contextmanager
def _routed(model, es):
    with override_settings(ELASTICSEARCH_ENABLED=True), patch.object(
        model, "get_es_client", return_value=es
    ):
        yield es


def _stock(**values):
    return LegacyStockLevel.objects.create(**{"sku": "bolt", "warehouse": "north", **values})


@pytest.mark.django_db
class TestPlainModelMirror:
    def test_a_db_only_mixin_is_inert(self, monkeypatch):
        monkeypatch.setattr(LegacyStockLevel, "es_storage_mode", EsStorageMode.DB_ONLY)
        with _routed(LegacyStockLevel, _cluster()) as es:
            row = _stock()
            total, _ = row.delete()
        assert total == 1
        assert not es.mock_calls

    def test_save_and_delete_mirror_the_row(self):
        with _routed(LegacyStockLevel, _cluster()) as es:
            row = _stock(on_hand=3)
            pk = row.pk
            assert es.index.call_args.kwargs["document"] == {
                "id": pk, "sku": "bolt", "warehouse": "north", "on_hand": 3,
            }
            total, _ = row.delete()
        assert total == 1
        assert es.delete.call_count == 1
        assert es.delete.call_args.kwargs["id"] == pk

    def test_a_queryset_delete_clears_the_documents(self):
        with _routed(LegacyStockLevel, _cluster()) as es:
            pk = _stock().pk
            LegacyStockLevel.objects.all().delete()
        assert es.delete.call_args.kwargs["id"] == pk

    def test_snapmodel_delete_still_returns_nothing(self):
        assert Product.objects.create(name="p", price=1).delete() is None

    def test_reindex(self):
        row = _stock()
        sent = []

        def bulk(es, actions, **kwargs):
            sent.extend(actions)
            return len(sent), []

        with _routed(LegacyStockLevel, _cluster()), patch("elasticsearch.helpers.bulk", bulk):
            assert LegacyStockLevel in reindexable_snapmodels()
            assert LegacyStockLevel.es_reindex_all() == {"indexed": 1}
            call_command("snapadmin_reindex", model="demo.LegacyStockLevel", stdout=StringIO())
        assert [action["_id"] for action in sent] == [row.pk, row.pk]

    def test_the_purge_clears_the_documents_with_the_rows(self):
        pk = _stock().pk
        LegacyStockLevel.objects.update(counted_at=timezone.now() - timedelta(days=4000))
        with _routed(LegacyStockLevel, _cluster()) as es:
            assert LegacyStockLevel.purge_expired() == 1
        assert es.delete_by_query.call_args.kwargs["body"] == {"query": {"ids": {"values": [pk]}}}
        assert not es.delete.called

    def test_the_search_fields_lose_their_prefixes(self, monkeypatch):
        monkeypatch.setitem(
            registry._REGISTRY[LegacyStockLevel], "search_fields", ["^sku", "=warehouse", "@sku"]
        )
        assert LegacyStockLevel._es_fallback_search_fields() == ["sku", "warehouse", "sku"]

    def test_rest_search_is_routed_and_falls_back(self, admin_client):
        row = _stock()
        with _routed(LegacyStockLevel, _cluster()) as es:
            es.search.return_value = {"hits": {"hits": [{"_source": {"id": row.pk}}]}}
            answered = admin_client.get(STOCK_URL, {"search": "bolt"})
            es.search.side_effect = ConnectionError("refused")
            fallback = admin_client.get(STOCK_URL, {"search": "nor"})
        assert answered["X-Snap-Query-Backend"] == "elasticsearch"
        assert fallback["X-Snap-Query-Backend"] == "database"
        for response in (answered, fallback):
            assert [item["id"] for item in response.json()["results"]] == [row.pk]

    @pytest.mark.parametrize("hide", ["masked", "guarded"])
    @pytest.mark.parametrize("surface", ["rest", "graphql"])
    def test_a_hidden_field_is_never_searched(self, stock_viewer, hide, surface):
        if hide == "masked":
            hidden = override_settings(
                SNAPADMIN_MASKED_FIELDS={"demo.LegacyStockLevel": ["warehouse"]}
            )
        else:
            hidden = patch.object(
                LegacyStockLevel,
                "api_field_permissions",
                {"warehouse": {"read": "demo.not_granted"}},
            )
        with hidden, _routed(LegacyStockLevel, _cluster()) as es:
            if surface == "rest":
                client = APIClient()
                client.force_authenticate(user=stock_viewer)
                assert client.get(STOCK_URL, {"search": "north"}).status_code == 200
            else:
                from snapadmin.api.graphql import schema

                result = schema.execute(
                    '{ allDemoLegacystocklevels(search: "north") { id } }',
                    context_value=SimpleNamespace(user=stock_viewer, auth=None),
                )
                assert not result.errors
        assert es.search.call_args.kwargs["body"]["query"]["multi_match"]["fields"] == ["sku"]


@pytest.fixture
def stock_viewer(regular_user):
    regular_user.user_permissions.add(Permission.objects.get(codename="view_legacystocklevel"))
    return get_user_model().objects.get(pk=regular_user.pk)


def _plain_models(mode):
    with isolate_apps("snapadmin"):

        class Active(models.Manager):
            def get_queryset(self):
                return super().get_queryset().filter(hidden=False)

        class Box(EsMirrorMixin, models.Model):
            hidden = models.BooleanField(default=False)
            name = models.CharField(max_length=20)
            objects = Active()
            es_storage_mode = mode
            es_auto_mapping = True

            class Meta:
                app_label = "snapadmin"

    return Box


class TestProjectManager:
    def test_search_results_are_loaded_through_it(self, transactional_db):
        model = _plain_models(EsStorageMode.DUAL)
        with connection.schema_editor(atomic=False) as editor:
            editor.create_model(model)
        try:
            shown = model._base_manager.create(name="a")
            hidden = model._base_manager.create(name="a", hidden=True)
            es = _cluster()
            es.search.return_value = {
                "hits": {"hits": [{"_source": {"id": row.pk}} for row in (shown, hidden)]}
            }
            with _routed(model, es):
                assert [row.pk for row in model.es_search("a")] == [shown.pk]
        finally:
            with connection.schema_editor(atomic=False) as editor:
                editor.delete_model(model)


class TestEsOnlyNeedsSnapModel:
    @pytest.mark.parametrize("call", ["save", "delete", "es_reindex_all"])
    def test_it_is_refused_at_runtime(self, call):
        model = _plain_models(EsStorageMode.ES_ONLY)
        with override_settings(ELASTICSEARCH_ENABLED=True), pytest.raises(
            ImproperlyConfigured, match="E033"
        ):
            getattr(model(pk=1) if call != "es_reindex_all" else model, call)()

    @pytest.mark.django_db
    def test_the_purge_refuses_it(self, monkeypatch):
        monkeypatch.setattr(LegacyStockLevel, "es_storage_mode", EsStorageMode.ES_ONLY)
        with pytest.raises(ImproperlyConfigured, match="E033"):
            LegacyStockLevel.purge_expired()

    def test_a_snapmodel_is_not_refused(self):
        from demo.apps.shop.models import SearchLog

        assert SearchLog._require_es_only_support() is None


class TestChecks:
    def _ids(self, *found):
        with patch("snapadmin.checks.apps.get_models", return_value=list(found)):
            return sorted(message.id for message in check_es_mirror_models(None))

    def test_an_unregistered_es_only_mirror_is_reported_twice(self):
        assert self._ids(_plain_models(EsStorageMode.ES_ONLY)) == [
            "snapadmin.E033", "snapadmin.E034",
        ]

    def test_an_unregistered_dual_mirror_is_reported(self):
        assert self._ids(_plain_models(EsStorageMode.DUAL)) == ["snapadmin.E034"]

    def test_registered_and_snapmodels_and_other_models_pass(self):
        from django.contrib.auth.models import User

        assert self._ids(LegacyStockLevel, Product, User) == []


class TestReExports:
    def test_models_hands_out_the_same_objects(self):
        for name in (
            "EsMirrorMixin", "suppress_es_delete_receiver", "_forget_es_state", "_ES_CLIENTS",
            "_ES_ENSURED", "_ES_STATE_LOCK", "EsQuerySet", "EsStorageMode",
        ):
            assert getattr(snap_models, name) is getattr(mirror, name), name
        assert issubclass(snap_models.SnapModel, snap_models.EsMirrorMixin)
