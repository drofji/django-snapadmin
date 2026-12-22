"""
tests/test_es_bulk_upsert.py — ``bulk_upsert()`` of ``ES_ONLY`` models (#39).
"""

from unittest.mock import MagicMock, patch

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.db import models as django_models
from django.test import override_settings
from django.test.utils import isolate_apps

from demo.apps.shop.models import Product, SearchLog
from snapadmin import tenancy
from snapadmin.es import SnapEsBulkError, SnapEsUnavailable
from snapadmin.models import EsStorageMode, SnapModel


def missing_index():
    error = type("NotFoundError", (Exception,), {"__module__": "elasticsearch"})
    return error("no such index")


class Cluster:
    """A mocked client plus the bulk helper that records what was sent."""

    def __init__(self):
        self.es = MagicMock()
        self.es.mget.return_value = {"docs": []}
        self.es.indices.exists.return_value = True
        self.actions = []
        self.options = {}
        self.errors = []
        self.exc = None

    def bulk(self, es, actions, **options):
        if self.exc:
            raise self.exc
        self.options = options
        written = list(actions)
        self.actions.extend(written)
        return len(written) - len(self.errors), self.errors


@pytest.fixture
def cluster():
    fake = Cluster()
    with (
        override_settings(ELASTICSEARCH_ENABLED=True),
        patch("snapadmin.es.mirror.bulk_helpers", return_value=fake),
        patch("snapadmin.es.mirror.EsMirrorMixin.get_es_client", return_value=fake.es),
    ):
        yield fake


@isolate_apps("snapadmin")
def _tenant_model(**mapping):
    class BulkTenantWidget(SnapModel):
        name = django_models.CharField(max_length=50)
        tenant_id = tenancy.tenant_field()
        tenant_scoped = True
        es_storage_mode = EsStorageMode.ES_ONLY
        es_auto_mapping = not mapping
        es_mapping = mapping or None
        subject_path = None

        class Meta:
            app_label = "snapadmin"
            managed = False

    return BulkTenantWidget


@pytest.fixture
def Widget():
    return _tenant_model()


class TestWrites:
    def test_own_ids_are_indexed_and_new_objects_are_created(self, cluster):
        given, new = SearchLog(pk=7, query="a"), SearchLog(query="b")

        assert SearchLog.bulk_upsert([given, new]) == 2

        first, second = cluster.actions
        assert (first["_op_type"], first["_id"]) == ("index", 7)
        assert second["_op_type"] == "create"
        assert 0 < new.pk == second["_id"] == second["_source"]["id"]
        assert first["_source"]["query"] == "a"
        assert "refresh" not in cluster.options
        assert cluster.options["chunk_size"] == 500

    def test_refresh_and_chunk_size_are_passed_on(self, cluster):
        SearchLog.bulk_upsert([SearchLog(pk=1)], chunk_size=2, refresh="wait_for")
        assert cluster.options == {
            "chunk_size": 2,
            "raise_on_error": False,
            "refresh": "wait_for",
        }

    def test_nothing_to_write(self, cluster):
        assert SearchLog.bulk_upsert([]) == 0
        assert cluster.actions == []

    def test_elasticsearch_off_stores_nothing(self):
        log = SearchLog(query="off")
        with override_settings(ELASTICSEARCH_ENABLED=False):
            assert SearchLog.bulk_upsert(iter([log])) == 0
        assert log.pk is None


class TestRefusals:
    def test_a_model_with_a_table(self):
        with pytest.raises(ImproperlyConfigured, match="index_pks_in_es"):
            Product.bulk_upsert([])

    def test_another_class(self):
        with pytest.raises(TypeError):
            SearchLog.bulk_upsert([Product()])

    def test_chunk_size(self):
        with pytest.raises(ValueError):
            SearchLog.bulk_upsert([], chunk_size=0)


class TestFailures:
    def test_a_partial_failure_names_keys_and_types_only(self, cluster):
        given, new = SearchLog(pk=7, query="secret"), SearchLog(query="b")

        def bulk(es, actions, **options):
            sent = list(actions)
            return 0, [
                {"index": {"_id": "7", "error": {"type": "mapper", "reason": "secret"}}},
                {"create": {"_id": str(sent[1]["_id"]), "error": "secret"}},
            ]

        cluster.bulk = bulk
        with pytest.raises(SnapEsBulkError) as caught:
            SearchLog.bulk_upsert([given, new])

        error = caught.value
        assert isinstance(error, SnapEsUnavailable)
        assert error.stored == 0
        assert error.failed[0] == (7, "mapper")
        assert error.failed[1][1] == "unknown"
        assert "secret" not in str(error) + repr(error.failed)
        assert given.pk == 7
        assert new.pk is None  # a retry creates again instead of overwriting

    def test_the_request_itself_fails(self, cluster):
        cluster.exc = ConnectionError("gone")
        with pytest.raises(SnapEsUnavailable):
            SearchLog.bulk_upsert([SearchLog(pk=1)])

    def test_no_client(self, cluster):
        with patch("snapadmin.es.mirror.EsMirrorMixin.get_es_client", side_effect=OSError("bad")):
            with pytest.raises(SnapEsUnavailable):
                SearchLog.bulk_upsert([SearchLog(pk=1)])


class TestTenancy:
    def test_no_tenant_is_refused(self, cluster, Widget):
        with pytest.raises(ValueError, match="no tenant"):
            Widget.bulk_upsert([Widget(name="x")])
        assert cluster.actions == []

    def test_blank_is_stamped(self, cluster, Widget):
        with tenancy.use_tenant("a"):
            Widget.bulk_upsert([Widget(name="x"), Widget(name="y", tenant_id="a")])
        assert [a["_source"]["tenant_id"] for a in cluster.actions] == ["a", "a"]
        cluster.es.mget.assert_not_called()

    def test_another_tenants_value_is_refused_before_any_write(self, cluster, Widget):
        blank = Widget(name="x")
        with tenancy.use_tenant("a"), pytest.raises(ValueError, match="another tenant"):
            Widget.bulk_upsert([blank, Widget(name="y", tenant_id="b")])
        assert cluster.actions == []
        assert blank.tenant_id is None

    @pytest.mark.parametrize("source", [{"tenant_id": "b"}, {}])
    def test_an_id_held_by_someone_else_is_refused(self, cluster, Widget, source):
        cluster.es.mget.return_value = {"docs": [{"found": True, "_source": source}]}
        with tenancy.use_tenant("a"), pytest.raises(ValueError, match="another tenant"):
            Widget.bulk_upsert([Widget(pk=5, name="x")])
        assert cluster.actions == []
        assert cluster.es.mget.call_args.kwargs["body"] == {
            "docs": [{"_id": "5", "_source": ["tenant_id"]}]
        }

    @pytest.mark.parametrize(
        "answer",
        [
            {"docs": [{"found": True, "_source": {"tenant_id": "a"}}]},
            {"docs": [{"found": False}]},
            {"docs": [{"error": {"type": "index_not_found_exception"}}]},
        ],
    )
    def test_own_or_free_ids_are_written(self, cluster, Widget, answer):
        cluster.es.mget.return_value = answer
        with tenancy.use_tenant("a"):
            assert Widget.bulk_upsert([Widget(pk=5, name="x")]) == 1

    def test_a_missing_index_holds_no_ids(self, cluster, Widget):
        cluster.es.mget.side_effect = missing_index()
        with tenancy.use_tenant("a"):
            assert Widget.bulk_upsert([Widget(pk=5, name="x")]) == 1

    @pytest.mark.parametrize(
        "failure",
        [
            {"side_effect": ConnectionError("gone")},
            {"return_value": {"docs": [{"error": {"type": "shard_failure"}}]}},
        ],
    )
    def test_an_unreadable_owner_stops_the_write(self, cluster, Widget, failure):
        cluster.es.mget.configure_mock(**failure)
        with tenancy.use_tenant("a"), pytest.raises(SnapEsUnavailable):
            Widget.bulk_upsert([Widget(pk=5, name="x")])
        assert cluster.actions == []

    def test_all_tenants_needs_a_tenant_on_every_object(self, cluster, Widget):
        with tenancy.use_all_tenants():
            with pytest.raises(ValueError, match="must carry a tenant"):
                Widget.bulk_upsert([Widget(name="x")])
            assert Widget.bulk_upsert([Widget(pk=1, tenant_id="a"), Widget(tenant_id="b")]) == 2
        cluster.es.mget.assert_not_called()

    def test_an_unmapped_tenant_field_is_refused(self, cluster):
        model = _tenant_model(name={"type": "keyword"})
        with tenancy.use_tenant("a"), pytest.raises(ValueError, match="not ES-mapped"):
            model.bulk_upsert([model(name="x")])
