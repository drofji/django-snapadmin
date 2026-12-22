"""
snapadmin/es/query.py

The ``query=`` argument of ``es_filter``, ``es_count`` and ``es_scan``: an
allowlisted part of the Elasticsearch query DSL, rebuilt clause by clause, and
the field rules that decide what a user may ask about.

A query is written by application code. Nothing in the REST, GraphQL or admin
layers forwards one; a project that builds one from user input runs it through
:func:`guard_es_query` first.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

from django.core.exceptions import FieldDoesNotExist, PermissionDenied

_MAX_DEPTH = 10
_BOOL_CLAUSES = ("must", "should", "must_not", "filter")
_RANGE_KEYS = frozenset({"gt", "gte", "lt", "lte", "format", "time_zone"})
_SCALARS = (str, int, float, Decimal, date, UUID)  # bool and datetime are included


def compile_es_query(model: Any, query: Mapping) -> dict:
    """Validate ``query`` against ``model``'s mapping and rebuild it.

    Allowed: ``bool`` (``must``, ``should``, ``must_not``, ``filter``,
    ``minimum_should_match``), ``term``, ``terms`` (a list of values, never a
    terms lookup), ``range`` (``gt gte lt lte format time_zone``), ``prefix``
    (``value``, ``case_insensitive``), ``exists``, ``ids``, ``match``
    (``query``, ``operator``, ``fuzziness``) and ``match_all``. Field names are
    ``__`` paths of the mapping; ``id`` and ``pk`` name the document id. Anything
    else, scripts included, or more than 10 levels, raises ``ValueError``.

    ::

        compile_es_query(Product, {"bool": {"must_not": [{"term": {"available": False}}]}})
    """
    return _compile(model, query, 1, [])


def guard_es_query(user: Any, model: Any, query: Mapping) -> Mapping:
    """``query`` unchanged, or ``PermissionDenied`` when it asks about a hidden field.

    For a project that builds ``query=`` from user input. A match or no-match on
    a field ``user`` may not see reveals its value, so masked and read-guarded
    fields are refused, with their ``copy_to`` targets; a computed mapping key is
    refused when anything is hidden from ``user``. ``ids`` and ``match_all`` name
    no field and are allowed. Raises ``ValueError`` for a query
    :func:`compile_es_query` refuses. It checks fields only, not permissions on
    the model::

        Product.es_filter(query=guard_es_query(request.user, Product, data))
    """
    fields: list[str] = []
    _compile(model, query, 1, fields)
    hidden, hides_something = _es_hidden_mapping_keys(user, model)
    tops = {name.split(".")[0] for name in hidden}
    for name in fields:
        if name.split("__")[0] in tops or _es_key_hidden(user, model, name, hides_something):
            raise PermissionDenied("The query names a field that is not available to you.")
    return query


def _es_key_hidden(user, model_class, key: str, hides_something: bool) -> bool:
    """Whether the Elasticsearch mapping key ``key`` may carry a value hidden from ``user``.

    A key need not be a model field: it can be a property or computed column, a
    dotted path, or a name such as ``email_suggest``. What such a key holds cannot
    be read off the code, so it counts as hidden whenever the caller has anything
    hidden at all (``hides_something``).
    """
    from snapadmin.masking import _hidden_fields, _search_path_hidden

    path = key.replace(".", "__")
    try:
        field = model_class._meta.get_field(path.split("__")[0])
    except FieldDoesNotExist:
        return hides_something
    names = {field.name, getattr(field, "attname", field.name)}
    return bool(names & _hidden_fields(user, model_class)) or _search_path_hidden(
        user, model_class, path
    )


def _es_hidden_mapping_keys(user, model_class) -> tuple[set, bool]:
    """``(hidden mapping keys, whether anything is hidden)`` for ``user``."""
    from snapadmin.masking import _hidden_fields

    # A computed key can read a related object, so a hidden field one relation
    # away counts too.
    related = {
        field.related_model
        for field in model_class._meta.get_fields()
        if field.is_relation and field.related_model is not None
    }
    hides_something = any(_hidden_fields(user, model) for model in {model_class, *related})

    mapping = model_class.get_es_mapping() or {}
    hidden_keys = {
        name for name in mapping if _es_key_hidden(user, model_class, name, hides_something)
    }
    # ``copy_to`` moves a hidden value into another key.
    for name in list(hidden_keys):
        options = mapping[name]
        targets = options.get("copy_to", ()) if isinstance(options, dict) else ()
        hidden_keys.update([targets] if isinstance(targets, str) else targets)
    return hidden_keys, hides_something


def _refuse(model: Any, reason: str) -> ValueError:
    return ValueError(f"{model.__name__} query=: {reason}")


def _mapping_of(model: Any, value: Any, what: str, allowed: Any = None) -> Mapping:
    if not isinstance(value, Mapping):
        raise _refuse(model, f"{what} must be a mapping")
    if allowed is not None and not set(value) <= set(allowed):
        raise _refuse(model, f"{what} allows only {', '.join(sorted(allowed))}")
    return value


def _scalar(model: Any, value: Any) -> Any:
    if not isinstance(value, _SCALARS):
        raise _refuse(model, f"a value of type {type(value).__name__} is not allowed")
    return value


def _values(model: Any, value: Any, what: str) -> list:
    if not isinstance(value, (list, tuple, set)):
        raise _refuse(model, f"{what} needs a list of values")
    return [_scalar(model, item) for item in value]


def _single(model: Any, body: Any, what: str) -> tuple[str, Any]:
    """The one ``(field, argument)`` of a field clause."""
    body = _mapping_of(model, body, what)
    if len(body) != 1:
        raise _refuse(model, f"{what} takes exactly one field")
    ((field, argument),) = body.items()
    if not isinstance(field, str):
        raise _refuse(model, f"{what} needs a field name")
    return field, argument


def _exact_path(model: Any, name: str) -> str:
    return "id" if name in ("id", "pk") else model._resolve_es_term_field(name)


def _mapped_path(model: Any, name: str) -> str:
    """The path of a mapped field as it is, analysed ``text`` included."""
    if name in ("id", "pk"):
        return "id"
    node: Any = {"properties": model.get_es_mapping() or {}}
    for part in name.split("__"):
        properties = node.get("properties") if isinstance(node, Mapping) else None
        if not properties or part not in properties:
            raise _refuse(model, f"unknown ES field {name!r}")
        node = properties[part]
    return name.replace("__", ".")


def _compile(model: Any, query: Any, depth: int, fields: list[str]) -> dict:
    """One clause; every field name it asks about is appended to ``fields``."""
    if depth > _MAX_DEPTH:
        raise _refuse(model, f"nested more than {_MAX_DEPTH} levels")
    kind, body = _single(model, query, "a clause")

    if kind == "bool":
        return _compile_bool(model, body, depth, fields)
    if kind in ("match_all", "ids", "exists"):
        return _compile_fieldless(model, kind, body, fields)
    if kind not in ("term", "terms", "range", "prefix", "match"):
        raise _refuse(model, f"the clause {kind!r} is not allowed")

    name, argument = _single(model, body, kind)
    fields.append(name)
    if kind == "match":
        options = argument if isinstance(argument, Mapping) else {"query": argument}
        options = _mapping_of(model, options, "match", ("query", "operator", "fuzziness"))
        if "query" not in options:
            raise _refuse(model, "match needs a query")
        compiled = {key: _scalar(model, value) for key, value in options.items()}
        return {"match": {_mapped_path(model, name): compiled}}

    return _compile_exact(model, kind, _exact_path(model, name), argument)


def _compile_bool(model: Any, body: Any, depth: int, fields: list[str]) -> dict:
    body = _mapping_of(model, body, "bool", (*_BOOL_CLAUSES, "minimum_should_match"))
    result: dict[str, Any] = {}
    for key, value in body.items():
        if key == "minimum_should_match":
            if not isinstance(value, (int, str)) or isinstance(value, bool):
                raise _refuse(model, "minimum_should_match must be a number or a string")
            result[key] = value
            continue
        clauses = value if isinstance(value, (list, tuple)) else [value]
        result[key] = [_compile(model, item, depth + 1, fields) for item in clauses]
    return {"bool": result}


def _compile_fieldless(model: Any, kind: str, body: Any, fields: list[str]) -> dict:
    """``match_all``, ``ids`` and ``exists``: the clauses not keyed by a field name."""
    if kind == "match_all":
        _mapping_of(model, body, "match_all", ())
        return {"match_all": {}}
    if kind == "ids":
        body = _mapping_of(model, body, "ids", ("values",))
        return {"ids": {"values": _values(model, body.get("values"), "ids")}}
    name = _mapping_of(model, body, "exists", ("field",)).get("field")
    if not isinstance(name, str):
        raise _refuse(model, "exists needs a field name")
    fields.append(name)
    return {"exists": {"field": _mapped_path(model, name)}}


def _compile_exact(model: Any, kind: str, path: str, argument: Any) -> dict:
    """``term``, ``terms``, ``range`` and ``prefix`` on an exact-value path."""
    if kind == "term":
        if isinstance(argument, Mapping):
            argument = _mapping_of(model, argument, "term", ("value",)).get("value")
        return {"term": {path: _scalar(model, argument)}}
    if kind == "terms":
        return {"terms": {path: _values(model, argument, "terms")}}
    if kind == "range":
        options = _mapping_of(model, argument, "range", _RANGE_KEYS)
        return {"range": {path: {k: _scalar(model, v) for k, v in options.items()}}}
    options = argument if isinstance(argument, Mapping) else {"value": argument}
    options = _mapping_of(model, options, "prefix", ("value", "case_insensitive"))
    if not isinstance(options.get("value"), str):
        raise _refuse(model, "prefix needs a string value")
    return {"prefix": {path: {k: _scalar(model, v) for k, v in options.items()}}}
