"""
snapadmin/reports.py

Declared aggregate reports: rows of one model grouped by a field (or a forward
relation path) with counts, sums and other metrics. Shown on an admin page
(``snapadmin.admin_reports``) and served as JSON (``snapadmin.api.reports``).

Declared as ``snap_reports = [Report(...)]`` on a ``SnapModel``, or with
``@snap_model(snap_reports=[...])``. Every column a report touches is named, so
it can be checked: a report that reaches a field the caller may not see, or a
model the caller may not view, is refused as a whole.

No model is imported at module level.
"""

from __future__ import annotations

import datetime
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from django.core.exceptions import FieldDoesNotExist, PermissionDenied
from django.db import models
from django.db.models import Avg, Count, F, Max, Min, Q, Sum
from django.db.models.functions import Trunc
from django.utils import timezone
from django.utils.translation import gettext as _

PERIODS = ("day", "week", "month", "quarter", "year")
CHARTS = ("bar", "line", None)
MAX_LIMIT = 1000
_AGGREGATES: dict[str, Any] = {
    "sum": Sum,
    "avg": Avg,
    "min": Min,
    "max": Max,
    "count_distinct": Count,
}
_SLUG = re.compile(r"[-a-zA-Z0-9_]+")
_NUMERIC = (models.IntegerField, models.DecimalField, models.FloatField, models.DurationField)


@dataclass(frozen=True)
class Report:
    """One aggregate report of a model.

    :param name: Slug, unique per model; part of the URL.
    :param title: Heading; defaults to the name made readable.
    :param group_by: Field or forward relation path (``"customer__origin"``);
        ``None`` gives one row of totals.
    :param period: ``day``, ``week``, ``month``, ``quarter`` or ``year`` for a
        date ``group_by``.
    :param metrics: ``{name: "count"}`` or ``{name: (function, path)}`` with
        ``sum``, ``avg``, ``min``, ``max`` or ``count_distinct``.
    :param filters: Queryset filters, a mapping or a callable returning one.
        Values are plain values, never expressions.
    :param order_by: ``""`` (the group), ``"group"`` or a metric name, with an
        optional leading ``-``.
    :param limit: Most rows returned, 1 to 1000.
    :param chart: ``"bar"``, ``"line"`` or ``None``.
    :param permission: An extra permission the user must hold.
    """

    name: str
    title: str = ""
    group_by: str | None = None
    period: str | None = None
    metrics: Mapping[str, str | tuple[str, str]] = field(default_factory=lambda: {"count": "count"})
    filters: Mapping[str, Any] | Callable[[], Mapping[str, Any]] = field(default_factory=dict)
    order_by: str = ""
    limit: int = 50
    chart: str | None = "bar"
    permission: str | None = None


@dataclass(frozen=True)
class _Path:
    """A resolved path: each column it reads with the model owning it, and each
    related model it enters with the relation prefix leading there."""

    steps: tuple[tuple[Any, Any], ...]
    crossed: tuple[tuple[str, Any], ...]

    @property
    def terminal(self) -> Any:
        return self.steps[-1][1]


def _is_lookup(target: Any, parts: list[str]) -> bool:
    if len(parts) == 1 and target.get_lookup(parts[0]) is not None:
        return True
    return target.get_transform(parts[0]) is not None


def _resolve(model: Any, path: str, *, lookups: bool = False) -> _Path:
    """``path`` on ``model``; ``ValueError`` when a report may not use it."""
    from snapadmin.fields import SnapEncryptedField

    parts = path.split("__")
    current = model
    steps: list[tuple[Any, Any]] = []
    crossed: list[tuple[str, Any]] = []
    for index, part in enumerate(parts):
        name = current._meta.pk.name if part == "pk" else part
        try:
            column = current._meta.get_field(name)
        except FieldDoesNotExist:
            if lookups and steps and _is_lookup(steps[-1][1], parts[index:]):
                break
            raise ValueError(f"unknown path {path!r}") from None
        if column.is_relation and (
            column.many_to_many
            or column.one_to_many
            or not column.concrete
            or column.related_model is None
        ):
            raise ValueError(f"{path!r} follows a to-many or reverse relation")
        if isinstance(column, SnapEncryptedField) or getattr(column, "is_snap_blind_index", False):
            raise ValueError(f"{path!r} reads an encrypted or blind-index field")
        if index:
            crossed.append(("__".join(parts[:index]), current))
        steps.append((current, column))
        # A relation named by its column (``customer_id``) is just that column.
        if not column.is_relation or name != column.name:
            rest = parts[index + 1 :]
            if rest and not (lookups and _is_lookup(column, rest)):
                raise ValueError(f"unknown path {path!r}")
            break
        current = column.related_model
    owner, last = steps[-1]
    # A foreign key to another column than the primary key *is* that column.
    if last.is_relation and not last.target_field.primary_key:
        target = last.related_model
        crossed.append(("__".join(parts[: len(steps)]), target))
        steps.append((target, last.target_field))
    return _Path(tuple(steps), tuple(crossed))


def _declared(model: Any) -> Any:
    from snapadmin.registry import meta_for

    return meta_for(model).get("snap_reports", getattr(model, "snap_reports", None)) or []


def _metric(spec: Any) -> tuple[str, str | None]:
    """``(function, path)`` of a metric value; ``ValueError`` when malformed."""
    if spec == "count":
        return "count", None
    if (
        isinstance(spec, (tuple, list))
        and len(spec) == 2
        and spec[0] in _AGGREGATES
        and isinstance(spec[1], str)
    ):
        return spec[0], spec[1]
    raise ValueError(f"bad metric {spec!r}")


def _expression(value: Any) -> bool:
    if isinstance(value, (list, tuple, set)):
        return any(_expression(item) for item in value)
    return hasattr(value, "resolve_expression")


def _filter_paths(model: Any, filters: Any) -> list[_Path]:
    if not isinstance(filters, Mapping):
        raise ValueError("filters must be a mapping")
    paths = []
    for key, value in filters.items():
        if _expression(value):
            raise ValueError(f"filter {key!r} must be a plain value, not an expression")
        paths.append(_resolve(model, str(key), lookups=True))
    return paths


def _try(found: list[str], call: Callable[..., Any], *args: Any) -> Any:
    """``call(*args)``; a ``ValueError`` becomes one of the problems ``found``."""
    try:
        return call(*args)
    except ValueError as exc:
        found.append(str(exc))
        return None


def _metric_problems(model: Any, metrics: Mapping[str, Any]) -> list[str]:
    found: list[str] = []
    if not metrics:
        found.append("metrics must be a non-empty mapping")
    for name, spec in metrics.items():
        if not isinstance(name, str) or not name.isidentifier() or name == "group":
            found.append(f"bad metric name {name!r}")
        parsed = _try(found, _metric, spec)
        if parsed is None or parsed[1] is None:
            continue
        function, path = parsed
        target = _try(found, _resolve, model, path)
        if (
            function in ("sum", "avg")
            and target is not None
            and not isinstance(target.terminal, _NUMERIC)
        ):
            found.append(f"{function} needs a numeric field, not {path!r}")
        if (
            function in ("min", "max")
            and target is not None
            and isinstance(target.terminal, models.JSONField)
        ):
            found.append(f"{function} cannot read the JSON field {path!r}")
    return found


def _problems(report: Report, model: Any) -> list[str]:
    """What is wrong with one declaration. Callable filters are not evaluated."""
    found: list[str] = []
    if not isinstance(report.name, str) or not _SLUG.fullmatch(report.name):
        found.append("the name must be a slug")
    group = None
    if report.group_by is not None:
        group = _try(found, _resolve, model, str(report.group_by))
    # A JSON value is masked key by key; a report would print it whole.
    if group is not None and isinstance(group.terminal, models.JSONField):
        found.append(f"group_by cannot be a JSON field: {report.group_by!r}")
    if report.period is not None:
        if report.period not in PERIODS:
            found.append(f"period must be one of {', '.join(PERIODS)}")
        if report.group_by is None or (
            group is not None and not isinstance(group.terminal, models.DateField)
        ):
            found.append("period needs a date field in group_by")
    metrics = report.metrics if isinstance(report.metrics, Mapping) else {}
    found += _metric_problems(model, metrics)
    if not callable(report.filters):
        _try(found, _filter_paths, model, report.filters)
    order = report.order_by
    if not isinstance(order, str) or order.removeprefix("-") not in ("", "group", *metrics):
        found.append(f"order_by {order!r} is neither the group nor a metric")
    if type(report.limit) is not int or not 1 <= report.limit <= MAX_LIMIT:
        found.append(f"limit must be an int from 1 to {MAX_LIMIT}")
    if report.chart not in CHARTS:
        found.append("chart must be 'bar', 'line' or None")
    return found


def configuration_problems(model: Any) -> list[str]:
    """Every problem of ``model``'s ``snap_reports``, for ``snapadmin.E044``."""
    declared = _declared(model)
    if not declared:
        return []
    if not isinstance(declared, (list, tuple)):
        return ["snap_reports must be a list of Report objects"]
    from snapadmin.models import EsStorageMode
    from snapadmin.registry import get_model_meta

    if get_model_meta(model, "es_storage_mode", None) == EsStorageMode.ES_ONLY:
        return ["reports need database rows, this model is ES_ONLY"]
    found: list[str] = []
    seen: set[str] = set()
    for report in declared:
        if not isinstance(report, Report):
            found.append(f"snap_reports entry {report!r} is not a Report")
            continue
        found += [f"report {report.name!r}: {text}" for text in _problems(report, model)]
        if str(report.name) in seen:
            found.append(f"duplicate report name {report.name!r}")
        seen.add(str(report.name))
    return found


def reports_for(model: Any) -> list[Report]:
    """The usable reports of ``model``; a broken declaration is left out."""
    from snapadmin.models import EsStorageMode
    from snapadmin.registry import get_model_meta, is_registered

    declared = _declared(model)
    if (
        not is_registered(model)
        or not isinstance(declared, (list, tuple))
        or get_model_meta(model, "es_storage_mode", None) == EsStorageMode.ES_ONLY
    ):
        return []
    usable: dict[str, Report] = {}
    for report in declared:
        if isinstance(report, Report) and not _problems(report, model):
            usable.setdefault(report.name, report)
    return list(usable.values())


def _title(name: str) -> str:
    return name.replace("_", " ").replace("-", " ").capitalize()


def report_title(report: Report) -> str:
    """The heading of ``report``."""
    return str(report.title) if report.title else _title(report.name)


def _column_hidden(user: Any, owner: Any, column: Any, *, api: bool) -> bool:
    from snapadmin.masking import _hidden_fields
    from snapadmin.registry import get_model_meta

    names = {column.name, column.attname}
    # An inherited column is as hidden as on the model that declares it.
    for model in {owner, column.model}:
        if names & _hidden_fields(user, model, admin=not api):
            return True
        if api and names & set(get_model_meta(model, "api_exclude_fields", []) or []):
            return True
    return False


def _may_view(user: Any, model: Any, token: Any) -> bool:
    opts = model._meta
    if token is not None and not token.can_access_model(opts.app_label, opts.object_name):
        return False
    return user.has_perm(f"{opts.app_label}.view_{opts.model_name}")


def _authorised(
    report: Report, model: Any, user: Any, *, api: bool, token: Any
) -> tuple[dict[str, Any], list[_Path]] | None:
    """``(filters, paths)`` when ``user`` may run ``report``, else ``None``."""
    if report not in reports_for(model):
        return None
    if report.permission and not user.has_perm(report.permission):
        return None
    if not _may_view(user, model, token):
        return None
    filters = report.filters() if callable(report.filters) else report.filters
    try:
        paths = _filter_paths(model, filters)
    except ValueError:
        return None
    if report.group_by is not None:
        paths.append(_resolve(model, report.group_by))
    for spec in report.metrics.values():
        path = _metric(spec)[1]
        if path is not None:
            paths.append(_resolve(model, path))
    for path_ in paths:
        if not all(_may_view(user, owner, token) for _prefix, owner in path_.crossed):
            return None
        if any(_column_hidden(user, owner, column, api=api) for owner, column in path_.steps):
            return None
    return dict(filters), paths


def report_allowed(
    report: Report, model: Any, user: Any, *, api: bool = False, token: Any = None
) -> bool:
    """Whether ``user`` (through ``token``) may see ``report``. ``api=True`` also
    refuses paths through ``api_exclude_fields``."""
    return _authorised(report, model, user, api=api, token=token) is not None


def _rows_queryset(model: Any, paths: list[_Path]) -> Any:
    from snapadmin.tenancy import is_tenant_scoped, scope_queryset

    queryset = scope_queryset(model, model._default_manager.all()).order_by()
    for prefix, related in dict(pair for path in paths for pair in path.crossed).items():
        if is_tenant_scoped(related):
            visible = scope_queryset(related, related._default_manager.all())
            queryset = queryset.filter(
                Q(**{f"{prefix}__isnull": True}) | Q(**{f"{prefix}__in": visible})
            )
    return queryset


def _plain(value: Any) -> Any:
    """A database value as JSON keeps it; decimals stay exact, as text."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, (datetime.date, datetime.time)):
        return value.isoformat()
    return str(value)  # Decimal (kept exact), UUID, timedelta, ...


def run_report(
    report: Report,
    model: Any,
    user: Any,
    *,
    api: bool = False,
    token: Any = None,
    within: Any = None,
) -> dict[str, Any]:
    """The result of ``report`` for ``user``; ``PermissionDenied`` when refused.

    Rows are those of the current tenant. ``within`` is a queryset of the same
    model that narrows them further (the admin passes its own).
    """
    authorised = _authorised(report, model, user, api=api, token=token)
    if authorised is None:
        raise PermissionDenied
    filters, paths = authorised
    queryset = _rows_queryset(model, paths)
    if within is not None:
        queryset = queryset.filter(pk__in=within.values("pk"))
    queryset = queryset.filter(**filters)

    aliases: dict[str, str] = {}
    # SQLite answers a decimal sum as a float: cut it back to the column's places.
    places: dict[str, Decimal] = {}
    aggregates: dict[str, Any] = {}
    for index, (name, spec) in enumerate(report.metrics.items()):
        function, path = _metric(spec)
        aliases[name] = alias = f"snap_m{index}"
        if path is None:
            aggregates[alias] = Count("pk")
        elif function == "count_distinct":
            aggregates[alias] = Count(path, distinct=True)
        else:
            aggregates[alias] = _AGGREGATES[function](path)
            column = _resolve(model, path).terminal
            if function != "avg" and isinstance(column, models.DecimalField):
                places[name] = Decimal(1).scaleb(-column.decimal_places)

    columns = [
        {"key": name, "label": _("Count") if name == "count" else _title(name)}
        for name in report.metrics
    ]

    choices: dict[Any, Any] = {}
    truncated = False
    if report.group_by is None:
        totals = queryset.aggregate(snap_rows=Count("pk"), **aggregates)
        records = [totals] if totals["snap_rows"] else []
    else:
        terminal = _resolve(model, report.group_by).terminal
        columns.insert(0, {"key": "group", "label": str(terminal.verbose_name).capitalize()})
        if report.period:
            expression: Any = Trunc(report.group_by, report.period)
        else:
            expression = F(report.group_by)
            choices = dict(terminal.flatchoices or ())
        order = report.order_by or "group"
        key = order.removeprefix("-")
        ordering = F("snap_group" if key == "group" else aliases[key])
        ordered = ordering.desc() if order.startswith("-") else ordering.asc()
        grouped = queryset.values(snap_group=expression).annotate(**aggregates)
        records = list(grouped.order_by(ordered, "snap_group")[: report.limit + 1])
        truncated = len(records) > report.limit
        records = records[: report.limit]

    rows = []
    for record in records:
        row: dict[str, Any] = {}
        if report.group_by is not None:
            value = record["snap_group"]
            if isinstance(value, datetime.datetime):
                value = (timezone.localtime(value) if timezone.is_aware(value) else value).date()
            row["group"] = str(choices[value]) if value in choices else _plain(value)
        for name, alias in aliases.items():
            value = record[alias]
            if name in places and value is not None:
                value = value.quantize(places[name])
            row[name] = _plain(value)
        rows.append(row)

    return {
        "name": report.name,
        "title": report_title(report),
        "group_by": report.group_by,
        "period": report.period,
        "columns": columns,
        "rows": rows,
        "truncated": truncated,
        "chart": report.chart,
    }


def chart_data(result: dict[str, Any]) -> dict[str, Any] | None:
    """What ``charts.js`` draws for a result (numbers only), or ``None``."""
    if not result["chart"] or result["group_by"] is None or not result["rows"]:
        return None
    datasets = []
    for column in result["columns"][1:]:
        values = []
        for row in result["rows"]:
            try:
                value = row[column["key"]]
                values.append(None if value is None else float(value))
            except ValueError:
                break
        else:
            datasets.append({"label": column["label"], "data": values})
    if not datasets:
        return None
    labels = ["—" if row["group"] is None else str(row["group"]) for row in result["rows"]]
    return {"type": result["chart"], "labels": labels, "datasets": datasets}
