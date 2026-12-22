"""
tests/test_es_only_write_failures.py  –  an ES_ONLY model never loses data quietly

An ``ES_ONLY`` row has no second copy: a write or delete Elasticsearch refused
must raise, reach REST as a 503 and the admin as an error, and a failed query
must not read as "no data".
"""

import ast
import inspect
from unittest.mock import MagicMock, patch

import pytest
from django.contrib.admin.models import LogEntry
from django.test import override_settings
from django.urls import reverse

from demo.apps.shop.models import Product, SearchLog
from snapadmin import models as snap_models
from snapadmin import reindexing
from snapadmin.api.exceptions import snap_exception_handler
from snapadmin.es import EsQuerySet, SnapEsUnavailable
from snapadmin.es import mirror as es_mirror
from snapadmin.importing import _process_row

pytestmark = pytest.mark.django_db

MISSING_INDEX = {"error": {"type": "index_not_found_exception"}, "status": 404}


def _es(**failing):
    """A mock client; each keyword names a method that raises."""
    es = MagicMock()
    es.exists.return_value = False
    es.indices.exists.return_value = True
    es.search.return_value = {"hits": {"hits": []}}
    es.get.return_value = {"_source": {"id": 5, "query": "q", "results_count": 1}}
    es.delete.return_value = {"result": "deleted"}
    for method in failing:
        getattr(es, method).side_effect = ConnectionError("10.0.0.7:9200 refused")
    return es


@pytest.fixture
def cluster():
    """Elasticsearch on, with a client the test can break."""

    def _use(es, model=SearchLog):
        patcher = patch.object(model, "get_es_client", return_value=es)
        patcher.start()
        patchers.append(patcher)
        return es

    patchers: list = []
    with override_settings(ELASTICSEARCH_ENABLED=True):
        yield _use
    for patcher in patchers:
        patcher.stop()


class TestIdMapping:
    def test_a_new_index_maps_id_as_long(self, cluster):
        es = cluster(_es())
        es.indices.exists.return_value = False

        SearchLog._ensure_es_index_and_mapping()

        body = es.indices.create.call_args.kwargs["body"]
        assert body["mappings"]["properties"]["id"] == {"type": "long"}

    def test_an_existing_index_is_not_asked_to_change_its_id_type(self, cluster):
        es = cluster(_es())

        assert SearchLog._ensure_es_index_and_mapping() is True

        assert "id" not in es.indices.put_mapping.call_args.kwargs["body"]["properties"]

    def test_the_project_s_own_id_mapping_wins(self, cluster):
        es = cluster(_es())
        with patch.object(SearchLog, "es_mapping", {"id": {"type": "keyword"}}):
            SearchLog._ensure_es_index_and_mapping()
            es.indices.exists.return_value = False
            SearchLog._ensure_es_index_and_mapping()

        sent = es.indices.put_mapping.call_args.kwargs["body"]["properties"]
        created = es.indices.create.call_args.kwargs["body"]["mappings"]["properties"]
        assert sent["id"] == created["id"] == {"type": "keyword"}


class TestWrites:
    def test_a_refused_document_raises(self, cluster):
        cluster(_es(index=True))

        with pytest.raises(SnapEsUnavailable, match="nothing was saved"):
            SearchLog(query="x").save()

    def test_objects_create_stores_the_document(self, cluster):
        es = cluster(_es())

        row = SearchLog.objects.create(query="x")

        assert es.index.call_args.kwargs["id"] == row.pk

    def test_objects_create_of_a_database_model_still_inserts_a_row(self):
        product = Product.objects.create(name="a", price=1)

        assert Product.objects.get(pk=product.pk).name == "a"

    def test_a_failed_delete_raises(self, cluster):
        cluster(_es(delete=True))

        with pytest.raises(SnapEsUnavailable, match="may still be stored"):
            SearchLog(pk=5).delete()

    @pytest.mark.parametrize("delete", [
        lambda: SearchLog(pk=5).delete(),
        lambda: EsQuerySet(SearchLog, [SearchLog(pk=5)]).delete(),
    ], ids=["instance", "queryset"])
    def test_a_delete_against_a_missing_index_raises(self, cluster, delete):
        cluster(_es()).delete.return_value = MISSING_INDEX

        with pytest.raises(SnapEsUnavailable):
            delete()

    def test_deleting_an_already_absent_document_succeeds(self, cluster):
        es = cluster(_es())
        es.delete.return_value = {"result": "not_found"}

        SearchLog(pk=5).delete()

        assert es.delete.call_count == 1

    def test_a_dual_model_still_only_logs(self, cluster):
        cluster(_es(index=True, delete=True), Product)

        product = Product.objects.create(name="a", price=1)
        product.delete()

        assert not Product.objects.filter(name="a").exists()


class TestQueries:
    @pytest.mark.parametrize("method, query", [
        ("search", lambda: SearchLog.es_filter(results_count=1)),
        ("search", lambda: SearchLog.es_aggregate("results_count")),
        ("count", lambda: SearchLog.es_count()),
        ("search", lambda: list(SearchLog.es_scan())),
        ("mget", lambda: SearchLog.es_mget([1])),
    ], ids=["es_filter", "es_aggregate", "es_count", "es_scan", "es_mget"])
    def test_a_failed_query_raises(self, cluster, method, query):
        cluster(_es(**{method: True}))

        with pytest.raises(SnapEsUnavailable, match="could not answer"):
            query()

    def test_a_scan_failing_mid_stream_raises(self, cluster):
        es = cluster(_es())
        hit = {"_source": {"id": 1, "query": "q"}, "sort": [1]}
        es.search.side_effect = [{"hits": {"hits": [hit]}}, ConnectionError("gone")]
        stream = SearchLog.es_scan(page_size=1)

        assert next(stream).pk == 1
        with pytest.raises(SnapEsUnavailable):
            next(stream)

    def test_an_empty_answer_stays_empty(self, cluster):
        es = cluster(_es())
        es.count.return_value = {"count": 0}

        assert SearchLog.es_count() == 0
        assert list(SearchLog.es_scan()) == []

    def test_es_search_and_the_manager_raise(self, cluster):
        cluster(_es(search=True))

        with pytest.raises(SnapEsUnavailable):
            SearchLog.es_search("x")
        with pytest.raises(SnapEsUnavailable):
            SearchLog.objects.all()

    def test_a_search_before_the_index_exists_is_empty(self, cluster):
        missing = type("NotFoundError", (Exception,), {"__module__": "elasticsearch"})
        es = _es()
        es.search.side_effect = missing("no such index")
        cluster(es)

        assert list(SearchLog.es_search("x")) == []

    @pytest.mark.parametrize("path", ["", "count/", "?search=x"])
    def test_rest_reads_answer_503(self, cluster, auth_client, path):
        cluster(_es(search=True))

        assert auth_client.get(f"/api/models/demo/SearchLog/{path}").status_code == 503

    def test_every_es_only_branch_of_a_query_is_covered_above(self):
        """Class guard: a new ``es_*`` query method must say what a failure does."""
        classes = {es_mirror: "EsMirrorMixin", snap_models: "SnapModel"}
        bodies = [
            next(n for n in ast.parse(inspect.getsource(module)).body
                 if getattr(n, "name", "") == name).body
            for module, name in classes.items()
        ]
        queries = {
            n.name for body in bodies for n in body
            if isinstance(n, ast.FunctionDef) and n.name.startswith("es_")
        }
        assert queries == {
            "es_search", "es_filter", "es_aggregate", "es_count", "es_scan",
            "es_reindex_all", "es_reindex_only_fields", "es_mget",
        }, "review: an ES_ONLY failure must raise SnapEsUnavailable, not return empty"


class TestBulkRewrite:
    @pytest.mark.parametrize("outcome", [
        {"side_effect": ConnectionError("gone")},
        {"return_value": (0, [{"index": {"error": "mapper"}}])},
    ], ids=["failed", "rejected"])
    def test_es_reindex_all_raises(self, cluster, outcome):
        cluster(_es())
        with patch("elasticsearch.helpers.bulk", **outcome), pytest.raises(SnapEsUnavailable):
            SearchLog.es_reindex_all()

    @pytest.mark.parametrize("outcome, errors", [
        ({"side_effect": ConnectionError("gone")}, ["gone"]),
        ({"return_value": (0, [{"index": {}}])}, [{"index": {}}]),
    ], ids=["failed", "rejected"])
    def test_a_dual_model_still_reports_instead_of_raising(self, cluster, outcome, errors):
        cluster(_es(), Product)

        with patch("elasticsearch.helpers.bulk", **outcome):
            assert Product.es_reindex_all() == {"indexed": 0, "errors": errors}

    def test_a_reindex_job_with_rejected_documents_fails(self, cluster):
        es = cluster(_es())
        es.search.return_value = {"hits": {"hits": [{"_source": {"id": 1, "query": "q"}}]}}
        job = reindexing.start_reindex(SearchLog)

        with patch("elasticsearch.helpers.bulk", return_value=(0, [{"index": {}}])):
            result = reindexing.run_reindex_job(job)

        job.refresh_from_db()
        assert job.status == job.Status.FAILED
        assert result["errors"] == ["1 document(s) rejected by Elasticsearch."]


class TestSurfaces:
    API = "/api/models/demo/searchlog/"

    @pytest.mark.parametrize("call, failing", [
        (lambda c, url: c.post(url, {"query": "a"}, content_type="application/json"), "index"),
        (lambda c, url: c.patch(f"{url}5/", {"query": "b"}, content_type="application/json"), "index"),
        (lambda c, url: c.delete(f"{url}5/"), "delete"),
    ], ids=["create", "update", "delete"])
    def test_rest_writes_answer_503_without_internals(self, cluster, admin_client, call, failing):
        cluster(_es(**{failing: True}))

        response = call(admin_client, self.API)

        assert response.status_code == 503
        assert response.json() == {
            "detail": "The storage backend is unavailable; the request was not completed."
        }

    def test_the_project_wide_exception_handler_answers_503_too(self):
        response = snap_exception_handler(SnapEsUnavailable("secret host"), {})

        assert response.status_code == 503
        assert "secret" not in str(response.data)

    @pytest.mark.parametrize("name, args, data, failing", [
        ("add", [], {"query": "a", "results_count": 1}, "index"),
        ("change", [5], {"query": "b", "results_count": 1}, "index"),
        ("delete", [5], {"post": "yes"}, "delete"),
    ], ids=["add", "change", "delete"])
    def test_the_admin_shows_an_error_and_no_success(
        self, cluster, admin_client, name, args, data, failing
    ):
        cluster(_es(**{failing: True}))
        url = reverse(f"admin:demo_searchlog_{name}", args=args)

        response = admin_client.post(url, data, follow=True)

        assert [str(m) for m in response.context["messages"]] == [
            "The storage backend is unavailable. The change was not saved."
        ]
        assert not LogEntry.objects.exists()

    def test_an_import_reports_the_row_as_failed(self, cluster):
        cluster(_es(index=True))

        entry = _process_row(SearchLog, {"query": "query"}, None, "skip", 1, {"query": "a"})

        assert entry["action"] == "failed"
        assert "nothing was saved" in entry["errors"]["__all__"][0]
