"""
tests/test_es_search_hidden_fields.py — Elasticsearch search never matches a hidden field

The database ``?search=`` path drops masked and read-guarded fields, because a
match/no-match on one reveals the value. A ``DUAL`` or ``ES_ONLY`` model routed
to Elasticsearch used to send every mapped text field to ``multi_match`` (and
every admin search field to the database fallback) whoever was asking.
"""

from __future__ import annotations

import ast
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import override_settings
from rest_framework.test import APIClient

from demo.apps.shop.models import ExchangeRate, SearchLog

RATES_URL = "/api/models/demo/ExchangeRate/"
LOGS_URL = "/api/models/demo/SearchLog/"
API_DIR = Path(__file__).resolve().parent.parent / "snapadmin" / "api"


@pytest.fixture
def restricted_user(regular_user):
    for codename in ("view_exchangerate", "view_searchlog"):
        regular_user.user_permissions.add(Permission.objects.get(codename=codename))
    return get_user_model().objects.get(pk=regular_user.pk)


@pytest.fixture
def rates(db):
    # "SEK" sits in the hidden ``base`` of the first row only.
    return [
        ExchangeRate.objects.create(code="USD", base="SEK", rate=1),
        ExchangeRate.objects.create(code="SEK", base="EUR", rate=2),
    ]


def _client(user):
    client = APIClient()
    client.force_authenticate(user=user)
    return client


def _es(*sources):
    es = MagicMock()
    es.search.return_value = {"hits": {"hits": [{"_source": s} for s in sources]}}
    return es


@contextmanager
def _routed(model, es, **settings):
    with (
        override_settings(ELASTICSEARCH_ENABLED=True, **settings),
        patch.object(model, "get_es_client", return_value=es),
    ):
        yield


def _sent_fields(es):
    return es.search.call_args.kwargs["body"]["query"]["multi_match"]["fields"]


def _graphql(query, user):
    from snapadmin.api.graphql import schema

    return schema.execute(query, context_value=SimpleNamespace(user=user, auth=None))


def _masked(**models):
    return override_settings(
        SNAPADMIN_MASKED_FIELDS={f"demo.{name}": fields for name, fields in models.items()}
    )


def _guarded(model, field):
    return patch.object(
        model, "api_field_permissions", {field: {"read": "demo.not_granted"}}, create=True
    )


@pytest.mark.django_db
class TestRestrictedCaller:
    @pytest.mark.parametrize("hide", ["masked", "read_guarded"])
    def test_dual_search_sends_only_visible_fields(self, restricted_user, rates, hide):
        es = _es({"id": rates[1].pk})
        hidden = (
            _masked(ExchangeRate=["base"])
            if hide == "masked"
            else _guarded(ExchangeRate, "base")
        )
        with hidden, _routed(ExchangeRate, es):
            r = _client(restricted_user).get(RATES_URL + "?search=SEK")

        assert r.status_code == 200
        assert r["X-Snap-Query-Backend"] == "elasticsearch"
        assert _sent_fields(es) == ["code"]

    def test_es_only_search_sends_only_visible_fields(self, restricted_user):
        es = _es()
        with _masked(SearchLog=["user_agent"]), _routed(SearchLog, es):
            r = _client(restricted_user).get(LOGS_URL + "?search=firefox")

        assert r.status_code == 200
        assert _sent_fields(es) == ["query"]

    @pytest.mark.parametrize("name", ["allDemoExchangerates", "allDemoSearchlogs"])
    def test_graphql_search_sends_only_visible_fields(self, restricted_user, name):
        model, expected = (
            (ExchangeRate, ["code"]) if "rate" in name else (SearchLog, ["query"])
        )
        es = _es()
        with (
            _masked(ExchangeRate=["base"], SearchLog=["user_agent"]),
            _routed(model, es),
        ):
            result = _graphql(f'{{ {name}(search: "x") {{ id }} }}', restricted_user)

        assert result.errors is None
        assert _sent_fields(es) == expected

    def test_an_outage_falls_back_to_visible_database_fields(self, restricted_user, rates):
        es = MagicMock()
        es.search.side_effect = ConnectionError("down")
        # ``code`` is the one text field the database search would match on.
        with _masked(ExchangeRate=["code"]), _routed(ExchangeRate, es):
            r = _client(restricted_user).get(RATES_URL + "?search=SEK")

        assert r["X-Snap-Query-Backend"] == "database"
        assert r.json()["results"] == []

    @pytest.mark.parametrize("url", [RATES_URL, LOGS_URL])
    def test_every_field_hidden_is_refused(self, restricted_user, url):
        es = _es()
        model = ExchangeRate if url == RATES_URL else SearchLog
        with (
            _masked(ExchangeRate=["code", "base", "id"], SearchLog=["query", "user_agent", "id"]),
            _routed(model, es),
        ):
            r = _client(restricted_user).get(url + "?search=SEK")

        assert r.status_code == 400
        assert r.json() == {"search": ["?search= is not available on this model."]}
        es.search.assert_not_called()

    def test_every_field_hidden_returns_no_rows_without_strict_params(
        self, restricted_user, rates
    ):
        es = _es({"id": rates[0].pk})
        with (
            _masked(ExchangeRate=["code", "base", "id"]),
            _routed(ExchangeRate, es, SNAPADMIN_API_STRICT_QUERY_PARAMS=False),
        ):
            r = _client(restricted_user).get(RATES_URL + "?search=SEK")

        assert r.status_code == 200
        assert r.json()["results"] == []
        es.search.assert_not_called()

    def test_every_field_hidden_is_a_graphql_error(self, restricted_user):
        es = _es()
        with _masked(ExchangeRate=["code", "base", "id"]), _routed(ExchangeRate, es):
            result = _graphql('{ allDemoExchangerates(search: "SEK") { id } }', restricted_user)

        assert [e.message for e in result.errors] == ["search is not available on this model."]
        es.search.assert_not_called()

    def test_a_listing_without_a_term_is_unchanged(self, restricted_user):
        es = _es()
        with _masked(SearchLog=["user_agent"]), _routed(SearchLog, es):
            r = _client(restricted_user).get(LOGS_URL)

        assert r.status_code == 200
        assert es.search.call_args.kwargs["body"]["query"] == {"match_all": {}}

    def test_a_privileged_caller_searches_every_field(self, admin_user):
        es = _es()
        with _masked(ExchangeRate=["base"]), _routed(ExchangeRate, es):
            _client(admin_user).get(RATES_URL + "?search=SEK")

        assert _sent_fields(es) == ["code", "base"]

    def test_an_override_without_the_parameter_works_while_nothing_is_hidden(
        self, restricted_user
    ):
        calls = []

        def legacy(query_string=None, limit=None):
            calls.append(query_string)
            return ExchangeRate.objects.none()

        with _routed(ExchangeRate, _es()), patch.object(ExchangeRate, "es_search", legacy):
            r = _client(restricted_user).get(RATES_URL + "?search=SEK")

        assert r.status_code == 200
        assert calls == ["SEK"]


@pytest.mark.django_db
class TestMappingKeys:
    """A mapping key is not necessarily a model field name."""

    @pytest.mark.parametrize(
        "extra",
        [
            {"base_suggest": {"type": "text"}},  # derived by name
            {"summary": {"type": "text"}},  # computed: what it reads is unknown
            {"base.label": {"type": "text"}},  # a path into the hidden field
        ],
    )
    def test_a_key_that_may_carry_the_hidden_value_is_not_searched(
        self, restricted_user, extra
    ):
        es = _es()
        mapping = {"code": {"type": "text"}, **extra}
        with (
            _masked(ExchangeRate=["base"]),
            _routed(ExchangeRate, es),
            patch.object(ExchangeRate, "es_mapping", mapping),
            patch.object(ExchangeRate, "es_auto_mapping", False),
        ):
            _client(restricted_user).get(RATES_URL + "?search=SEK")

        assert _sent_fields(es) == ["code"]

    def test_the_copy_to_target_of_a_hidden_field_is_not_searched(self, restricted_user):
        es = _es()
        mapping = {
            "code": {"type": "text"},
            "base": {"type": "text", "copy_to": "rate"},
            "rate": {"type": "text"},
        }
        with (
            _masked(ExchangeRate=["base"]),
            _routed(ExchangeRate, es),
            patch.object(ExchangeRate, "es_mapping", mapping),
            patch.object(ExchangeRate, "es_auto_mapping", False),
        ):
            _client(restricted_user).get(RATES_URL + "?search=SEK")

        assert _sent_fields(es) == ["code"]

    def test_the_search_every_field_fallback_is_never_sent(self, restricted_user):
        es = _es()
        with (
            _masked(ExchangeRate=["base"]),
            _routed(ExchangeRate, es),
            patch.object(ExchangeRate, "es_mapping", {"rate": {"type": "float"}}),
            patch.object(ExchangeRate, "es_auto_mapping", False),
        ):
            r = _client(restricted_user).get(RATES_URL + "?search=SEK")

        assert r.status_code == 200
        assert r.json()["results"] == []
        es.search.assert_not_called()


@pytest.mark.django_db
class TestFieldsParameter:
    def test_without_fields_the_request_body_is_unchanged(self):
        es = _es()
        with _routed(ExchangeRate, es):
            ExchangeRate.es_search("SEK", limit=5)

        assert es.search.call_args.kwargs["body"] == {
            "query": {
                "multi_match": {
                    "query": "SEK",
                    "fields": ["code", "base"],
                    "fuzziness": "AUTO",
                    "lenient": True,
                }
            },
            "size": 5,
        }

    @pytest.mark.parametrize("method", ["es_search", "snap_search"])
    def test_fields_narrows_the_query(self, method):
        es = _es()
        with _routed(ExchangeRate, es):
            getattr(ExchangeRate, method)("SEK", fields=["code", "rate"])

        assert _sent_fields(es) == ["code"]

    @pytest.mark.parametrize("model", [ExchangeRate, SearchLog])
    def test_no_remaining_field_returns_nothing_without_a_query(self, model):
        es = _es({"id": 1})
        with _routed(model, es):
            result = model.es_search("SEK", fields=())

        assert list(result) == []
        es.search.assert_not_called()

    def test_the_database_search_honours_fields(self, rates):
        assert list(ExchangeRate.es_search("SEK", fields=["code"])) == [rates[1]]
        assert list(ExchangeRate.es_search("SEK", fields=())) == []

    def test_without_a_term_fields_has_no_effect(self, rates):
        assert len(ExchangeRate.es_search(fields=())) == 2


# ── Class guard ──────────────────────────────────────────────────────────────

_TERM_METHODS = {"es_search", "snap_search", "es_filter", "es_aggregate", "es_count", "es_scan"}


def _direct_es_uses(source: str) -> list[int]:
    """Lines that reach a term-taking ES method other than through ``_search_es``."""
    tree = ast.parse(source)
    through_helper = {
        id(argument)
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "_search_es"
        for argument in node.args
    }
    # A read of every row carries no term, so it cannot match a hidden field.
    without_term = {
        id(node.func)
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and getattr(node.func, "attr", None) in {"es_count", "es_scan"}
        and not node.args
        and all(keyword.arg == "limit" for keyword in node.keywords)
    }
    return [
        node.lineno
        for node in ast.walk(tree)
        if (
            isinstance(node, ast.Attribute)
            and node.attr in _TERM_METHODS
            and id(node) not in without_term
        )
        or (
            isinstance(node, ast.Constant)
            and node.value in _TERM_METHODS
            and id(node) not in through_helper
        )
    ]


def test_api_code_reaches_elasticsearch_search_only_through_the_shared_helper():
    offenders = [
        f"{path.name}:{line}"
        for path in sorted(API_DIR.glob("*.py"))
        for line in _direct_es_uses(path.read_text(encoding="utf-8"))
    ]

    assert offenders == [], (
        f"Direct Elasticsearch search from the API layer: {offenders}. review: call "
        "snapadmin.api.filters._search_es(), which drops the fields hidden from the caller."
    )


def test_the_guard_sees_a_direct_call():
    assert _direct_es_uses("model.es_search(term)\ngetattr(model, 'snap_search')(term)") == [1, 2]
    assert _direct_es_uses("_search_es(user, model, 'es_search', term, 5)") == []
    assert _direct_es_uses("model.es_scan(limit=5)\nmodel.es_count()") == []
    assert _direct_es_uses("model.es_scan(query_string=q)\nmodel.es_count(a=1)\nf(**{'x': model.es_scan})") == [1, 2, 3]
