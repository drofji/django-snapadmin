"""
tests/test_search_backend.py

The two search backends (#43): the adapter in ``snapadmin.es.backend``, check
``E036``, and contract tests that run the package's calls through the **real**
``elasticsearch`` and ``opensearch`` clients with a recording transport. A mock
accepts any argument, which is how an incompatible call (``document=`` on
OpenSearch) would ship; the real client raises on it, and the recorded method,
path and body are asserted to be the same on both.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qsl, unquote, urlsplit

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.test import override_settings
from elastic_transport import ApiResponseMeta, BaseNode, HttpHeaders
from elastic_transport._node._base import NodeApiResponse
from opensearchpy import OpenSearch, Urllib3HttpConnection

import snapadmin
from demo.apps.shop.models import Product, SearchLog
from snapadmin import checks
from snapadmin.es import backend
from snapadmin.es.errors import is_not_found
from snapadmin.es.mirror import _forget_es_state
from tests.module_patch import replaced_module

BACKENDS = ["elasticsearch", "opensearch"]
INDEX = "snap_demo_searchlog"
PRODUCTS = "snap_demo_product"


class Cluster:
    """Records every request and answers like a small, healthy cluster."""

    def __init__(self):
        self.requests: list[tuple[str, str, dict, object]] = []

    def reply(self, method, target, params, body):
        parts = urlsplit(target)
        path = unquote(parts.path)
        query = {**dict(parse_qsl(parts.query)), **(params or {})}
        text = body.decode() if isinstance(body, bytes) else body
        if text and path.endswith("_bulk"):
            payload = [json.loads(line) for line in text.splitlines()]
        else:
            payload = json.loads(text) if text else None
        self.requests.append((method, path, query, payload))

        if path.endswith("_bulk"):
            items = [{"index": {"status": 201}} for line in payload if "index" in line]
            return 200, {"errors": False, "items": items}
        if "/_doc/404" in path:
            return 404, {"found": False}
        if method == "HEAD":
            return (404 if path in (f"/{INDEX}", f"/{PRODUCTS}") else 200), None
        if path.endswith("_search"):
            hit = {"_id": "7", "_source": {"query": "tea"}, "sort": [7]}
            hits = [] if payload and "search_after" in payload else [hit]
            return 200, {"hits": {"total": {"value": len(hits)}, "hits": hits}}
        if path.endswith("_count"):
            return 200, {"count": 3}
        if path.endswith("_settings") and method == "GET":
            return 200, {PRODUCTS: {"settings": {"index": {"number_of_replicas": "1"}}}}
        if "/_doc/" in path and method == "GET":
            return 200, {"_id": "7", "found": True, "_source": {"query": "tea"}}
        return 200, {"result": "ok", "acknowledged": True, "deleted": 1, "failures": []}

    def calls(self):
        return [(method, path) for method, path, _query, _body in self.requests]

    def client(self, name):
        cluster = self

        class Node(BaseNode):
            def perform_request(self, method, target, body=None, headers=None, request_timeout=None):
                status, data = cluster.reply(method, target, None, body)
                meta = ApiResponseMeta(
                    status=status,
                    http_version="1.1",
                    headers=HttpHeaders(
                        {"x-elastic-product": "Elasticsearch", "content-type": "application/json"}
                    ),
                    duration=0.0,
                    node=self.config,
                )
                return NodeApiResponse(meta, b"" if data is None else json.dumps(data).encode())

        class Connection(Urllib3HttpConnection):
            def perform_request(
                self, method, url, params=None, body=None, timeout=None, ignore=(), headers=None
            ):
                status, data = cluster.reply(method, url, params, body)
                raw = "" if data is None else json.dumps(data)
                if not 200 <= status < 300 and status not in ignore:
                    self._raise_error(status, raw)
                return status, {"content-type": "application/json"}, raw

        if name == "opensearch":
            return OpenSearch(["http://cluster:9200"], connection_class=Connection)
        from elasticsearch import Elasticsearch

        return Elasticsearch("http://cluster:9200", node_class=Node)


@pytest.fixture(params=BACKENDS)
def cluster(request):
    """A recording cluster behind the real client of one backend, via the factory."""
    recorder = Cluster()
    client = recorder.client(request.param)
    _forget_es_state()
    with override_settings(
        ELASTICSEARCH_ENABLED=True,
        SNAPADMIN_SEARCH_BACKEND=request.param,
        SNAPADMIN_ES_CLIENT_FACTORY=lambda: client,
    ):
        recorder.name = request.param
        yield recorder
    _forget_es_state()


class TestContract:
    def test_save_sends_the_document_as_the_body(self, cluster):
        log = SearchLog(pk=7, query="tea", results_count=2)
        log.index_in_es()
        method, path, _query, body = cluster.requests[-1]
        assert (method, path) == ("PUT", f"/{INDEX}/_doc/7")
        assert body["query"] == "tea"
        assert ("PUT", f"/{INDEX}") in cluster.calls()

    def test_delete_one_document(self, cluster):
        SearchLog(pk=7).delete_from_es()
        assert cluster.calls() == [("DELETE", f"/{INDEX}/_doc/7")]

    def test_search_filter_count_and_scan(self, cluster):
        assert SearchLog.es_search("tea")
        SearchLog.es_filter(results_count=2)
        assert SearchLog.es_count() == 3
        assert list(SearchLog.es_scan())
        assert ("POST", f"/{INDEX}/_count") in cluster.calls()
        searches = [r for r in cluster.requests if r[1] == f"/{INDEX}/_search"]
        assert len(searches) >= 3
        assert all("query" in body for *_rest, body in searches)

    def test_reindex_all_uses_the_bulk_api(self, cluster, db):
        product = Product.objects.create(name="Tea", price=1)
        cluster.requests.clear()
        assert Product.es_reindex_all()["indexed"] == 1
        method, path, _query, body = cluster.requests[-1]
        assert (method, path) == (bulk_method(cluster.name), "/_bulk")
        assert body[0] == {"index": {"_index": PRODUCTS, "_id": product.pk}}
        assert body[1]["name"] == "Tea"

    @pytest.mark.parametrize("parallel", [1, 2])
    def test_job_bulk_index(self, cluster, parallel):
        from snapadmin.reindexing import _bulk_index

        actions = [{"_index": PRODUCTS, "_id": 1, "_source": {"name": "Tea"}}]
        client = Product.get_es_client()
        assert _bulk_index(client, actions, parallel=parallel, chunk_size=10) == (1, [])
        assert cluster.calls() == [(bulk_method(cluster.name), "/_bulk")]

    def test_delete_pks(self, cluster):
        assert SearchLog.delete_pks_from_es([1, 2]) is True
        method, path, _query, body = cluster.requests[-1]
        assert (method, path) == ("POST", f"/{INDEX}/_delete_by_query")
        assert body == {"query": {"ids": {"values": [1, 2]}}}

    def test_index_tuner(self, cluster):
        from snapadmin.reindexing import _IndexTuner

        tuner = _IndexTuner(Product.get_es_client(), PRODUCTS)
        tuner.relax()
        tuner.restore()
        path = f"/{PRODUCTS}/_settings"
        assert cluster.calls() == [("GET", path), ("PUT", path), ("PUT", path)]

    def test_verify_index(self, cluster):
        from snapadmin.reindexing import verify_index

        job = SimpleNamespace(pk=1, total_rows=3, target_model=lambda: Product)
        assert verify_index(job)["match"] is True
        assert cluster.requests[-1][1] == f"/{PRODUCTS}/_count"

    def test_get_and_missing_document(self, cluster):
        assert SearchLog.objects.get(pk=7).query == "tea"
        with pytest.raises(SearchLog.DoesNotExist):
            SearchLog.objects.get(pk=404)

    def test_the_404_of_either_client_is_recognised(self, cluster):
        with pytest.raises(Exception) as caught:
            Product.get_es_client().get(index=PRODUCTS, id=404)
        assert is_not_found(caught.value)

    def test_es_only_retention_purge(self, cluster):
        from django.utils import timezone

        from snapadmin.retention import purge_expired_es_only

        args = (SearchLog, timezone.now(), 30, "timestamp", None)
        assert purge_expired_es_only(*args, dry_run=True) == 3
        assert purge_expired_es_only(*args, dry_run=False) == 1
        assert cluster.calls() == [
            ("POST", f"/{INDEX}/_count"),
            ("POST", f"/{INDEX}/_delete_by_query"),
        ]
        assert all("query" in body for *_rest, body in cluster.requests)


def bulk_method(name):
    """The two clients send ``_bulk`` with different methods; both servers take both."""
    return "POST" if name == "opensearch" else "PUT"


class TestSettings:
    def test_default(self):
        assert backend.search_backend() == "elasticsearch"
        assert backend.backend_label() == "Elasticsearch"

    @override_settings(SNAPADMIN_SEARCH_BACKEND="opensearch")
    def test_opensearch(self):
        assert backend.client_class() is OpenSearch
        assert backend.backend_label() == "OpenSearch"

    @override_settings(SNAPADMIN_SEARCH_BACKEND="solr")
    def test_unknown(self):
        with pytest.raises(ImproperlyConfigured, match="'solr'"):
            backend.search_backend()
        assert backend.backend_label() == "Elasticsearch"

    @override_settings(SNAPADMIN_SEARCH_BACKEND="opensearch")
    def test_missing_package_names_the_extra(self):
        with replaced_module("opensearchpy"), pytest.raises(ImproperlyConfigured) as caught:
            backend.client_class()
        assert "django-snapadmin[opensearch]" in str(caught.value)


class TestClientKwargs:
    def test_elasticsearch_is_untouched(self):
        kwargs = {"request_timeout": 3, "api_key": "k"}
        assert backend.client_kwargs(kwargs) == kwargs

    @override_settings(SNAPADMIN_SEARCH_BACKEND="opensearch")
    def test_names_are_translated(self):
        assert backend.client_kwargs(
            {"request_timeout": 3, "basic_auth": ("u", "p"), "verify_certs": False}
        ) == {"timeout": 3, "http_auth": ("u", "p"), "verify_certs": False}

    @override_settings(SNAPADMIN_SEARCH_BACKEND="opensearch")
    def test_a_native_name_wins(self):
        assert backend.client_kwargs({"request_timeout": 5, "timeout": 30}) == {"timeout": 30}

    @override_settings(SNAPADMIN_SEARCH_BACKEND="opensearch")
    @pytest.mark.parametrize("key", ["api_key", "bearer_auth", "cloud_id"])
    def test_ignored_credentials_are_refused_without_the_value(self, key):
        with pytest.raises(ImproperlyConfigured) as caught:
            backend.client_kwargs({key: "s3cret-value"})
        assert key in str(caught.value)
        assert "s3cret-value" not in str(caught.value)


class TestClients:
    @pytest.mark.parametrize(
        ("name", "expected"),
        [("elasticsearch", {"request_timeout": 2}), ("opensearch", {"timeout": 2})],
    )
    def test_probe_carries_the_credentials_and_its_own_timeout(self, name, expected):
        seen = []

        def build(hosts, **kwargs):
            seen.append((hosts, kwargs))

        kwargs = {"request_timeout": 30, "basic_auth": ("u", "p")}
        auth = "http_auth" if name == "opensearch" else "basic_auth"
        with (
            override_settings(
                SNAPADMIN_SEARCH_BACKEND=name,
                ELASTICSEARCH_URL="http://h:9200",
                ELASTICSEARCH_KWARGS=kwargs,
            ),
            pytest.MonkeyPatch.context() as patch,
        ):
            patch.setattr(backend, "client_class", lambda: build)
            backend.probe_client(request_timeout=2)
        assert seen == [(["http://h:9200"], {**expected, auth: ("u", "p")})]

    def test_probe_uses_the_factory(self):
        sentinel = object()
        with override_settings(SNAPADMIN_ES_CLIENT_FACTORY=lambda: sentinel):
            assert backend.probe_client(1) is sentinel

    def test_factory_may_be_a_dotted_path(self):
        with override_settings(SNAPADMIN_ES_CLIENT_FACTORY="builtins.object"):
            assert type(backend.probe_client(1)) is object

    def test_model_client_is_opensearch(self):
        _forget_es_state()
        with override_settings(SNAPADMIN_SEARCH_BACKEND="opensearch"):
            client = Product.get_es_client()
            assert isinstance(client, OpenSearch)
            assert Product.get_es_client() is client
        _forget_es_state()

    def test_a_factory_client_needs_no_setting(self):
        recorder = Cluster()
        client = recorder.client("opensearch")
        assert backend.is_opensearch_client(client)
        backend.index_document(client, index="i", id=1, document={"a": 1})
        assert recorder.requests[-1][3] == {"a": 1}
        assert backend.bulk_helpers(client).__name__.startswith("opensearchpy")

    @override_settings(SNAPADMIN_SEARCH_BACKEND="opensearch")
    def test_the_client_class_beats_the_setting(self):
        client = Cluster().client("elasticsearch")
        assert not backend.is_opensearch_client(client)
        assert backend.bulk_helpers(client).__name__.startswith("elasticsearch")

    @pytest.mark.parametrize("name", BACKENDS)
    def test_a_wrapper_follows_the_setting(self, name):
        with override_settings(SNAPADMIN_SEARCH_BACKEND=name):
            assert backend.is_opensearch_client(object()) is (name == "opensearch")


class TestE036:
    def run(self):
        return [error.id for error in checks.check_search_backend(None)]

    def test_registered(self):
        assert checks.check_search_backend in checks.ALL_CHECKS

    def test_default_is_fine(self):
        assert self.run() == []

    @override_settings(SNAPADMIN_SEARCH_BACKEND="solr")
    def test_unknown_value(self):
        assert self.run() == ["snapadmin.E036"]

    @override_settings(SNAPADMIN_SEARCH_BACKEND="opensearch", ELASTICSEARCH_ENABLED=True)
    def test_missing_package(self):
        assert self.run() == []
        with replaced_module("opensearchpy"):
            assert self.run() == ["snapadmin.E036"]
            with override_settings(SNAPADMIN_ES_CLIENT_FACTORY="builtins.object"):
                assert self.run() == []
            with override_settings(ELASTICSEARCH_ENABLED=False):
                assert self.run() == []


def test_only_the_backend_module_imports_a_search_client():
    """The guard against the next call that works on one backend only."""
    root = Path(snapadmin.__file__).parent
    offenders = []
    for path in root.rglob("*.py"):
        if path == root / "es" / "backend.py" or "templates" in path.parts:
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                names = [node.module or ""]
            else:
                continue
            if any(name.split(".")[0] in ("elasticsearch", "opensearchpy") for name in names):
                offenders.append(f"{path.relative_to(root)}:{node.lineno}")
    assert offenders == []
