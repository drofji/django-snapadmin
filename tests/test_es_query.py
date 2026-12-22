"""
tests/test_es_query.py — ``query=`` on ``es_filter``, ``es_count``, ``es_scan`` (#39).
"""

import ast
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from django.core.exceptions import PermissionDenied
from django.db import models as django_models
from django.test import override_settings
from django.test.utils import isolate_apps

import snapadmin
from demo.apps.shop.models import Product, SearchLog
from snapadmin import tenancy
from snapadmin.es import SnapEsUnavailable
from snapadmin.es.query import compile_es_query, guard_es_query
from snapadmin.models import EsStorageMode, SnapModel


@isolate_apps("snapadmin")
def _model(*, tenant=False):
    attrs = {
        "__module__": __name__,
        "name": django_models.CharField(max_length=50),
        "secret": django_models.CharField(max_length=50),
        "qty": django_models.IntegerField(),
        "es_storage_mode": EsStorageMode.ES_ONLY,
        "es_mapping": {
            "name": {"type": "text", "fields": {"raw": {"type": "keyword"}}},
            "secret": {"type": "keyword", "copy_to": "catch_all"},
            "qty": {"type": "long"},
            "catch_all": {"type": "text"},
            "computed": {"type": "keyword"},
            "payload": {"type": "object", "properties": {"status": {"type": "keyword"}}},
            "tenant_id": {"type": "keyword"},
        },
        "subject_path": None,
        "Meta": type("Meta", (), {"app_label": "snapadmin", "managed": False}),
    }
    if tenant:
        attrs["tenant_id"] = tenancy.tenant_field()
        attrs["tenant_scoped"] = True
    return type("QueryWidget", (SnapModel,), attrs)


@pytest.fixture
def Widget():
    return _model()


@pytest.fixture
def es():
    client = MagicMock()
    client.search.return_value = {"hits": {"hits": []}}
    client.count.return_value = {"count": 3}
    with (
        override_settings(ELASTICSEARCH_ENABLED=True),
        patch("snapadmin.es.mirror.EsMirrorMixin.get_es_client", return_value=client),
    ):
        yield client


@pytest.mark.parametrize(
    "query, compiled",
    [
        ({"term": {"name": "a"}}, {"term": {"name.raw": "a"}}),
        ({"term": {"qty": {"value": 1}}}, {"term": {"qty": 1}}),
        ({"term": {"pk": 1}}, {"term": {"id": 1}}),
        ({"terms": {"qty": (1, 2)}}, {"terms": {"qty": [1, 2]}}),
        (
            {"range": {"qty": {"gte": 1, "lt": Decimal("2"), "time_zone": "UTC"}}},
            {"range": {"qty": {"gte": 1, "lt": Decimal("2"), "time_zone": "UTC"}}},
        ),
        (
            {"range": {"qty": {"gt": date(2026, 1, 1)}}},
            {"range": {"qty": {"gt": date(2026, 1, 1)}}},
        ),
        ({"prefix": {"name": "ab"}}, {"prefix": {"name.raw": {"value": "ab"}}}),
        (
            {"prefix": {"name": {"value": "ab", "case_insensitive": True}}},
            {"prefix": {"name.raw": {"value": "ab", "case_insensitive": True}}},
        ),
        ({"exists": {"field": "name"}}, {"exists": {"field": "name"}}),
        ({"exists": {"field": "payload__status"}}, {"exists": {"field": "payload.status"}}),
        ({"exists": {"field": "id"}}, {"exists": {"field": "id"}}),
        ({"ids": {"values": [1, 2]}}, {"ids": {"values": [1, 2]}}),
        ({"match": {"name": "a b"}}, {"match": {"name": {"query": "a b"}}}),
        (
            {"match": {"name": {"query": "a", "operator": "and", "fuzziness": "AUTO"}}},
            {"match": {"name": {"query": "a", "operator": "and", "fuzziness": "AUTO"}}},
        ),
        ({"match_all": {}}, {"match_all": {}}),
        (
            {
                "bool": {
                    "must": {"match_all": {}},
                    "should": [{"term": {"qty": 1}}],
                    "must_not": [{"term": {"payload__status": "x"}}],
                    "filter": [],
                    "minimum_should_match": 1,
                }
            },
            {
                "bool": {
                    "must": [{"match_all": {}}],
                    "should": [{"term": {"qty": 1}}],
                    "must_not": [{"term": {"payload.status": "x"}}],
                    "filter": [],
                    "minimum_should_match": 1,
                }
            },
        ),
    ],
)
def test_each_clause(Widget, query, compiled):
    assert compile_es_query(Widget, query) == compiled


def _nested(levels):
    query = {"match_all": {}}
    for _ in range(levels):
        query = {"bool": {"must": [query]}}
    return query


def test_ten_levels_are_the_limit(Widget):
    compile_es_query(Widget, _nested(9))
    with pytest.raises(ValueError, match="nested"):
        compile_es_query(Widget, _nested(10))


@pytest.mark.parametrize(
    "query",
    [
        {},
        {"term": {"qty": 1}, "match_all": {}},
        {"script": {"script": "1"}},
        {"query_string": {"query": "a"}},
        {"wrapper": {"query": "e30="}},
        {"nested": {"path": "payload"}},
        {"has_child": {"type": "x"}},
        {"bool": []},
        {"bool": {"boost": 2}},
        {"bool": {"minimum_should_match": True}},
        {"bool": {"must": ["x"]}},
        {"match_all": {"boost": 1}},
        {"ids": {"values": "1"}},
        {"exists": {"field": 1}},
        {"exists": {"field": "nope"}},
        {"exists": {"field": "name__nope"}},
        {"term": {"nope": 1}},
        {"term": {"qty": None}},
        {"term": {"qty": {"value": 1, "boost": 2}}},
        {"term": {"qty": 1, "name": "a"}},
        {"term": {1: 1}},
        {"terms": {"qty": {"index": "other", "id": "1", "path": "x"}}},
        {"range": {"qty": {"boost": 1}}},
        {"range": {"qty": 1}},
        {"prefix": {"name": 1}},
        {"match": {"name": {"operator": "and"}}},
        {"match": {"name": {"query": "a", "analyzer": "x"}}},
        {"match": {"name": ["a"]}},
    ],
)
def test_everything_else_is_refused(Widget, query):
    with pytest.raises(ValueError):
        compile_es_query(Widget, query)


class TestOnTheQueryMethods:
    def test_the_query_is_one_more_filter_clause(self, es, Widget):
        query = {"bool": {"must_not": [{"term": {"qty": 1}}]}}
        Widget.es_filter(query=query, qty=2)
        Widget.es_count(query=query)
        list(Widget.es_scan(query=query))

        compiled = {"bool": {"must_not": [{"term": {"qty": 1}}]}}
        assert es.search.call_args_list[0].kwargs["body"]["query"] == {
            "bool": {"filter": [{"term": {"qty": 2}}, compiled]}
        }
        assert es.count.call_args.kwargs["body"]["query"] == {"bool": {"filter": [compiled]}}
        assert es.search.call_args.kwargs["body"]["query"] == {"bool": {"filter": [compiled]}}

    @pytest.mark.parametrize("tenant, expected", [("a", ("tenant_id", "a")), (None, ("_id",))])
    def test_the_tenant_term_stays_outside_the_query(self, es, tenant, expected):
        model = _model(tenant=True)
        widen = {"bool": {"should": [{"match_all": {}}], "must_not": [{"term": {"qty": 1}}]}}
        with tenancy.use_tenant(tenant):
            model.es_count(query=widen)
        clauses = es.count.call_args.kwargs["body"]["query"]["bool"]["filter"]
        assert len(clauses) == 2
        assert next(iter(clauses[0]["term"])) == expected[0]
        assert "bool" in clauses[1]

    def test_all_tenants_adds_no_term(self, es):
        model = _model(tenant=True)
        with tenancy.use_all_tenants():
            model.es_count(query={"match_all": {}})
        assert es.count.call_args.kwargs["body"]["query"] == {
            "bool": {"filter": [{"match_all": {}}]}
        }

    def test_a_plain_value_is_still_a_term_on_the_field_query(self, es):
        SearchLog.es_filter(query="x")
        assert es.search.call_args.kwargs["body"]["query"] == {
            "bool": {"filter": [{"term": {"query.raw": "x"}}]}
        }

    def test_an_explicit_none(self, es, Widget):
        SearchLog.es_count(query=None)
        assert es.count.call_args.kwargs["body"]["query"] == {
            "bool": {"filter": [{"term": {"query.raw": None}}]}
        }
        Widget.es_count(query=None)
        assert es.count.call_args.kwargs["body"]["query"] == {"match_all": {}}

    def test_a_string_on_a_model_without_that_field_is_unknown(self, es, Widget):
        with pytest.raises(ValueError, match="unknown ES field"):
            Widget.es_count(query="x")

    def test_a_bad_query_raises_before_iteration(self, es, Widget):
        with pytest.raises(ValueError):
            Widget.es_scan(query={"script": {}})

    @pytest.mark.django_db
    @pytest.mark.parametrize(
        "call",
        [
            lambda q: Product.es_filter(query=q, db_fallback=True),
            lambda q: Product.es_count(query=q, db_fallback=True),
            lambda q: list(Product.es_scan(query=q, db_fallback=True)),
        ],
        ids=["es_filter", "es_count", "es_scan"],
    )
    def test_there_is_no_database_fallback(self, es, call):
        es.search.side_effect = es.count.side_effect = ConnectionError("gone")
        with pytest.raises(SnapEsUnavailable, match="no database"):
            call({"match_all": {}})
        with override_settings(ELASTICSEARCH_ENABLED=False):
            with pytest.raises(SnapEsUnavailable, match="no database"):
                call({"match_all": {}})

    def test_es_only_with_elasticsearch_off_stays_empty(self):
        with override_settings(ELASTICSEARCH_ENABLED=False):
            query = {"match_all": {}}
            assert list(SearchLog.es_filter(query=query)) == []
            assert SearchLog.es_count(query=query) == 0
            assert list(SearchLog.es_scan(query=query)) == []


@pytest.mark.django_db
class TestGuard:
    @pytest.fixture
    def hidden(self):
        """``secret`` is hidden from the caller."""

        def fields(user, model, **kwargs):
            return {"secret"} if model.__name__ == "QueryWidget" else set()

        with patch("snapadmin.masking._hidden_fields", side_effect=fields):
            yield

    @pytest.mark.parametrize(
        "query",
        [
            {"term": {"secret": "x"}},
            {"exists": {"field": "secret"}},
            {"match": {"catch_all": "x"}},
            {"term": {"computed": "x"}},
            {"bool": {"must_not": [{"prefix": {"secret": "x"}}]}},
        ],
    )
    def test_hidden_copied_and_computed_fields_are_refused(self, Widget, hidden, query):
        with pytest.raises(PermissionDenied):
            guard_es_query(None, Widget, query)

    def test_visible_fields_ids_and_match_all_pass(self, Widget, hidden):
        query = {
            "bool": {"must": [{"term": {"qty": 1}}, {"ids": {"values": [1]}}, {"match_all": {}}]}
        }
        assert guard_es_query(None, Widget, query) is query

    def test_nothing_hidden_allows_computed_keys(self, Widget):
        with patch("snapadmin.masking._hidden_fields", return_value=set()):
            query = {"term": {"computed": "x"}}
            assert guard_es_query(None, Widget, query) is query


def test_no_surface_forwards_a_query():
    """Only application code passes ``query=``: never REST, GraphQL or the admin."""
    root = Path(snapadmin.__file__).parent
    files = [*root.glob("api/*.py"), *root.glob("admin*.py"), root / "views.py"]
    assert len(files) > 5
    offenders = [
        f"{path.name}:{node.lineno}"
        for path in files
        for node in ast.walk(ast.parse(path.read_text()))
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr.startswith("es_")
        and any(keyword.arg in ("query", None) for keyword in node.keywords)
    ]
    assert offenders == []


@pytest.mark.django_db
def test_a_dual_scan_with_a_query_raises_when_it_fails_mid_stream():
    """A scan that stops early would pass for the complete answer."""
    first = Product.objects.create(name="A", price=1, available=True)
    client = MagicMock()
    client.search.side_effect = [
        {"hits": {"hits": [{"_source": {"id": first.pk}, "sort": [first.pk]}]}},
        RuntimeError("down"),
    ]
    with override_settings(ELASTICSEARCH_ENABLED=True), \
            patch.object(Product, "get_es_client", return_value=client):
        scan = Product.es_scan(page_size=1, query={"match_all": {}})
        assert next(scan).pk == first.pk
        with pytest.raises(SnapEsUnavailable):
            next(scan)
