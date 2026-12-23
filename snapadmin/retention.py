"""
snapadmin/retention.py

The GDPR retention purge, as functions taking a model. **It deletes data
permanently**, so every rule here errs towards keeping a row.

Two kinds of model reach it:

* a :class:`~snapadmin.models.SnapModel` subclass, whose classmethods are thin,
  overridable delegates to these functions (the steps call each other through
  the class, so an override of any step is honoured);
* a plain model registered with ``@snap_model(data_retention_days=...)`` or
  ``@snap_model(data_retention_date_field=...)``. Its configuration is read from
  its **own** registry entry only — never from a parent class, a class attribute
  or a ``SNAPADMIN_DATA_RETENTION_*`` setting — and its rows are read and
  deleted through an unfiltered Django ``QuerySet``, so rows a custom manager
  hides (soft-deleted ones) are purged too, and no custom ``delete()`` can keep
  a row whose files were removed.

``snapadmin.models`` is imported inside the functions: it imports this module.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta
from functools import partial
from typing import TYPE_CHECKING, Any, cast

from django.conf import settings
from django.core.exceptions import FieldDoesNotExist
from django.db import models, router
from django.db.models.deletion import Collector, ProtectedError, RestrictedError
from django.utils import timezone

from snapadmin import fields as snapfields
from snapadmin.registry import get_model_meta, is_es_mirrored, is_snap_model, meta_for

if TYPE_CHECKING:
    from snapadmin.models import SnapPurgeResult

#: The ``@snap_model`` retention keywords and what a plain model gets for each
#: one it did not pass.
RETENTION_DEFAULTS: dict[str, Any] = {
    "data_retention_days": None,
    "data_retention_field": "created_at",
    "data_retention_files": None,
    "data_retention_date_field": None,
}


def _is_count(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def validate_keywords(given: dict[str, Any]) -> None:
    """Reject a retention keyword whose value could be misread as a purge rule."""
    if "data_retention_days" in given:
        days = given["data_retention_days"]
        if days is not None and not _is_count(days):
            raise TypeError(f"data_retention_days must be an int or None, got {days!r}.")
        if days is not None and days < 0:
            raise ValueError(f"data_retention_days must not be negative, got {days!r}.")
    for name, optional in (("data_retention_field", False), ("data_retention_date_field", True)):
        if name in given:
            value = given[name]
            if not (optional and value is None) and not (isinstance(value, str) and value):
                raise TypeError(f"{name} must be a field name, got {value!r}.")
    files = given.get("data_retention_files")
    if files is not None and not (
        isinstance(files, (list, tuple)) and all(isinstance(f, str) and f for f in files)
    ):
        raise TypeError(f"data_retention_files must be a list of field names, got {files!r}.")


def attached_purge_expired(
    cls: type[models.Model], *, now=None, dry_run: bool = False
) -> SnapPurgeResult:
    """Delete this model's expired rows permanently — see :func:`purge_expired`."""
    return purge_expired(cls, now=now, dry_run=dry_run)


def is_configured(model: type) -> bool:
    """Whether the purge sweep has anything to do for ``model``.

    A plain model needs a ``purge_expired`` and its own registry entry naming a
    window or a date field. An invalid value counts as configured, so that the
    sweep calls the purge and the refusal is reported instead of skipped.
    """
    if is_snap_model(model):
        days = get_model_meta(model, "data_retention_days", None)
        date_field = get_model_meta(model, "data_retention_date_field", None)
        if date_field or not days:
            return bool(date_field)
        return not _is_count(days) or days > 0
    if not hasattr(model, "purge_expired"):
        return False
    meta = meta_for(model)
    days = meta.get("data_retention_days")
    if meta.get("data_retention_date_field"):
        return True
    return days is not None and (not _is_count(days) or days > 0)


def retention_setting(model: type, name: str) -> Any:
    """The retention value in force for ``model``, for reports; ``None`` when unused."""
    if is_snap_model(model):
        return get_model_meta(model, name, None)
    if not is_configured(model) or configuration_problems(cast("type[models.Model]", model)):
        return None
    return meta_for(model).get(name)


def _overridden(model: type, hook: str) -> bool:
    """Whether a ``SnapModel`` replaces one of the purge steps with its own."""
    from snapadmin.models import SnapModel

    # SnapModel defines every hook, so the search always ends.
    owner = next(klass for klass in model.__mro__ if hook in vars(klass))
    return owner is not SnapModel


def _snap_values(model: type) -> dict[str, Any]:
    """The values the purge of a ``SnapModel`` reads that are worth validating.

    Unused ones are dropped: a falsy date field or file list, the age column
    without a window, and whatever a project's own hook interprets itself.
    """
    values = {
        name: get_model_meta(model, name, default) for name, default in RETENTION_DEFAULTS.items()
    }
    if not values["data_retention_days"]:
        del values["data_retention_field"]
    for name in ("data_retention_date_field", "data_retention_files"):
        if not values[name]:
            del values[name]
    if _overridden(model, "_retention_rules"):
        for name in ("data_retention_days", "data_retention_field", "data_retention_date_field"):
            values.pop(name, None)
    return values


def _find_field(model: type[models.Model], name: str, *, follow: bool) -> Any:
    """The model field ``name``, or ``None``. ``follow`` walks ``relation__field``."""
    *hops, last = name.split("__") if follow else [name]
    try:
        for hop in hops:
            related = model._meta.get_field(hop).related_model
            if not isinstance(related, type):
                return None
            model = related
        return model._meta.get_field(last)
    except FieldDoesNotExist:
        return None


def _is_es_only(model: type) -> bool:
    from snapadmin.models import EsStorageMode

    return cast(Any, model).es_storage_mode == EsStorageMode.ES_ONLY


def configuration_problems(model: type[models.Model], *, purging: bool = False) -> list[str]:
    """Why a model's retention configuration cannot be applied; empty when it can.

    Shared by ``snapadmin.E030`` (plain models), ``snapadmin.E031``
    (``SnapModel`` subclasses) and the purge itself, which refuses to delete
    anything while this is not empty.

    An ``ES_ONLY`` model is queried in the index, where a key may exist without
    a model field: a name its mapping carries is accepted, and ``purging=True``
    does not stop a purge for a name the model lacks — such a query deletes
    nothing, so the check alone reports it.
    """
    snap = is_snap_model(model)
    if snap:
        meta = _snap_values(model)
        # The age and deadline columns are filtered on, so a SnapModel may reach
        # them over a relation; hooks that build their own query name what they like.
        own_query = _overridden(model, "_retention_filter") or _overridden(
            model, "_retention_es_query"
        )
        own_files = _overridden(model, "_purge_expired_files")
    else:
        meta = meta_for(model)
        own_query = own_files = False
    try:
        validate_keywords({k: meta[k] for k in RETENTION_DEFAULTS if k in meta})
    except (TypeError, ValueError) as exc:
        return [str(exc)]

    wanted: list[tuple[str, str, type[models.Field]]] = []
    if meta.get("data_retention_days") and not own_query:
        field = meta.get("data_retention_field", RETENTION_DEFAULTS["data_retention_field"])
        wanted.append(("data_retention_field", field, models.DateField))
    if meta.get("data_retention_date_field") and not own_query:
        wanted.append(
            ("data_retention_date_field", meta["data_retention_date_field"], models.DateField)
        )
    if not own_files:
        for name in meta.get("data_retention_files") or []:
            wanted.append(("data_retention_files", name, models.FileField))

    es_only = snap and _is_es_only(model)
    index_keys = (cast(Any, model).get_es_mapping() or {}) if es_only else {}
    problems = []
    for option, name, kind in wanted:
        found = _find_field(model, name, follow=snap and kind is models.DateField)
        if found is None and es_only and (purging or name in index_keys):
            continue
        if not isinstance(found, kind):
            expected = "FileField" if kind is models.FileField else "Date/DateTimeField"
            problems.append(f"{option} names {name!r}, which is not a {expected} of this model.")
    return problems


def _step(model: type, name: str, func: Callable[..., Any]) -> Callable[..., Any]:
    """A purge step: the SnapModel's (overridable) classmethod, else ``func``."""
    if is_snap_model(model):
        return getattr(model, name)
    return partial(func, model)


def _rows(model: type[models.Model]) -> Any:
    """The manager or queryset the purge reads and deletes through."""
    if is_snap_model(model):
        return cast(Any, model).objects
    # Deliberately not a manager of the model's, not even ``_base_manager``
    # (``Meta.base_manager_name`` can make that one filter or soft-delete).
    return models.QuerySet(model=model, using=router.db_for_write(model))


def es_delete_failures(response: object) -> int:
    """How many documents a ``delete_by_query`` response says it could not delete.

    ES answers ``200`` with a ``failures`` list when some documents were
    not deleted (version conflicts, shard errors), so a call that did not
    raise is not yet a cleared index (#EXT2j). The 8.x client wraps the
    body in an ``ObjectApiResponse``; a plain ``dict`` is read as-is.
    """
    body = getattr(response, "body", response)
    if not isinstance(body, dict):
        return 0
    return len(body.get("failures") or [])


def retention_rules(model: type[models.Model]) -> tuple[int | None, str, str | None]:
    """``(retention_days, retention_field, retention_date_field)`` for ``model``.

    A ``SnapModel`` is read through :func:`~snapadmin.registry.get_model_meta`
    (#RFC1b); a plain model from its own registry entry and nothing else.
    """
    if is_snap_model(model):
        return (
            get_model_meta(model, "data_retention_days", None),
            get_model_meta(model, "data_retention_field", "created_at"),
            get_model_meta(model, "data_retention_date_field", None),
        )
    meta = meta_for(model)
    return (
        meta.get("data_retention_days"),
        meta.get("data_retention_field", "created_at"),
        meta.get("data_retention_date_field"),
    )


def retention_filter(now, retention_days, retention_field, date_field) -> models.Q:
    """The rows considered expired, as one ``Q``.

    With no ``data_retention_date_field`` this is the historical rule and
    nothing else: everything older than ``now - data_retention_days``
    measured on ``data_retention_field``.

    With one, that column is a deadline rather than an age. A row past its
    own deadline goes; a row with a deadline still ahead of it stays, even
    when it is older than the model-wide window — an expiry set per record
    is the more specific instruction and overrides the house rule rather
    than racing it. Only a row that declares no deadline at all (``NULL``)
    falls back to the window, and when there is no window either it is
    simply never purged: "no expiry declared" has to mean "keep", never
    "delete now".
    """
    if not date_field:
        cutoff = now - timedelta(days=retention_days)
        return models.Q(**{f"{retention_field}__lt": cutoff})

    expired = models.Q(**{f"{date_field}__lt": now})
    if retention_days and retention_days > 0:
        cutoff = now - timedelta(days=retention_days)
        expired |= models.Q(
            **{
                f"{date_field}__isnull": True,
                f"{retention_field}__lt": cutoff,
            }
        )
    return expired


def retention_es_query(now, retention_days, retention_field, date_field) -> dict:
    """:func:`retention_filter` expressed as an Elasticsearch query.

    The same three-way rule, since an ``ES_ONLY`` model has no table to run
    the ``Q`` against: a ``range`` on the deadline, OR — when a model-wide
    window is also configured — an age range restricted to documents that
    carry no deadline at all (``must_not exists``, which is how a ``NULL``
    reaches an index).
    """
    if not date_field:
        cutoff = now - timedelta(days=retention_days)
        return {"range": {retention_field: {"lt": cutoff.isoformat()}}}

    past_deadline = {"range": {date_field: {"lt": now.isoformat()}}}
    if not (retention_days and retention_days > 0):
        return past_deadline

    cutoff = now - timedelta(days=retention_days)
    return {
        "bool": {
            "should": [
                past_deadline,
                {
                    "bool": {
                        "must_not": [{"exists": {"field": date_field}}],
                        "filter": [{"range": {retention_field: {"lt": cutoff.isoformat()}}}],
                    }
                },
            ],
            "minimum_should_match": 1,
        }
    }


def purge_expired_es_only(
    model: Any, now, retention_days, retention_field, date_field, dry_run: bool
) -> int:
    """Purge expired ES_ONLY documents via a query on the retention fields.

    ES_ONLY models have no DB table, so retention must run against the index
    directly. Requires the retention field (and the per-row
    ``data_retention_date_field``, when set) to be mapped as a date in ES.
    A failed query, or a response listing documents it could not delete,
    raises :class:`SnapPurgeError` — never a silent ``0``.
    """
    from snapadmin import models as snap_models

    if not getattr(settings, "ELASTICSEARCH_ENABLED", False):
        return 0
    try:
        es = model.get_es_client()
        index_name = model.get_es_index_name()
        body = {
            "query": model._retention_es_query(now, retention_days, retention_field, date_field)
        }
        if dry_run:
            resp = es.count(index=index_name, body=body)
            return resp.get("count", 0)
        resp = es.delete_by_query(index=index_name, body=body, ignore=[404])
    except Exception as exc:
        # The index is this model's only copy, so a failed query is not
        # "nothing was due" — raise, and the task/command report the model
        # as failed instead of cleanly purged (#EXT2j).
        snap_models.logger.warning(
            "es_purge_query_failed",
            model=model.__name__,
            retention_field=retention_field,
            error=str(exc),
        )
        raise snap_models.SnapPurgeError(
            f"{model.__name__}: the Elasticsearch retention purge failed ({exc}); "
            "expired documents may still be live and searchable."
        ) from exc
    failed = model._es_delete_failures(resp)
    if failed:
        raise snap_models.SnapPurgeError(
            f"{model.__name__}: Elasticsearch could not delete {failed} document(s) "
            "due for retention; they are still live and searchable."
        )
    return resp.get("deleted", 0)


def purge_expired_files(model: type[models.Model], qs, purging_pks: set) -> None:
    """Delete the ``data_retention_files`` storage objects for the rows in ``qs``.

    Called **before** ``qs.delete()`` (see :func:`purge_expired`)
    so a file-deletion failure leaves the row — and therefore the file's
    name — intact and the purge retryable on the next run. A missing file
    (already gone from storage) is treated as already-done, not a failure.

    A path still referenced by another **live** row is skipped — deleting it
    would orphan that other row's file — and only logged, never counted as a
    failure. ``purging_pks`` (every pk in this same purge batch) is excluded
    from that "still referenced" check: two expiring rows that happen to
    share one path must not skip each other forever just because each still
    sees the other one, not-yet-deleted, in the database.

    A genuine storage error raises :class:`SnapPurgeError`, mirroring the
    Elasticsearch-mirror failure, so it reaches the caller's error
    report (``purge_expired_data``'s ``errors`` dict) instead of only a log
    line — the same rule #OPS2 applies to a task summary.
    """
    from snapadmin import models as snap_models

    snap = is_snap_model(model)
    if snap:
        file_fields = get_model_meta(model, "data_retention_files", None) or []
    else:
        file_fields = meta_for(model).get("data_retention_files") or []
    if not file_fields:
        return
    # One "still referenced elsewhere" check per distinct (field, path) —
    # the shared-file rule (#RET2c) costs one extra query per distinct path,
    # not one per row.
    checked: dict[tuple[str, str], bool] = {}
    failures: list[str] = []
    for row in qs.iterator():
        for field_name in file_fields:
            field_file = getattr(row, field_name, None)
            path = getattr(field_file, "name", "") if field_file else ""
            if not path:
                continue
            key = (field_name, path)
            if key not in checked:
                if snap:
                    # The rule the replace/delete cleanup shares (#EXT3d): any row
                    # outside this batch, through the base manager, keeps the file.
                    checked[key] = snapfields._file_referenced(
                        model, field_name, path, exclude_pks=purging_pks
                    )
                else:
                    others = _rows(model).filter(**{field_name: path})
                    checked[key] = others.exclude(pk__in=list(purging_pks)).exists()
            if checked[key]:
                snap_models.logger.info(
                    "snapadmin.purge.file_shared_skip",
                    model=model.__name__,
                    field=field_name,
                    path=path,
                )
                continue
            try:
                # `path` is non-empty only when field_file is a real file.
                storage = cast(Any, field_file).storage
                if storage.exists(path):
                    storage.delete(path)
            except Exception as exc:
                snap_models.logger.error(
                    "snapadmin.purge.file_delete_failed",
                    model=model.__name__,
                    field=field_name,
                    path=path,
                    error=str(exc),
                )
                failures.append(f"{field_name}={path}: {exc}")
    if failures:
        raise snap_models.SnapPurgeError(
            f"{model.__name__}: {len(failures)} file(s) could not be deleted "
            "during retention purge (rows kept intact so the purge is "
            "retryable): " + "; ".join(failures)
        )


def purge_expired(model: Any, *, now=None, dry_run: bool = False) -> SnapPurgeResult:
    """Delete ``model``'s records past its retention rules (GDPR). Permanent.

    See :meth:`snapadmin.models.SnapModel.purge_expired` for the contract. A
    plain model without its own retention keywords returns ``0``; a model whose
    retention configuration is invalid raises :class:`SnapPurgeError` and
    deletes nothing.
    """
    from snapadmin import models as snap_models

    snap = is_snap_model(model)
    configured = is_configured(model)
    if not snap and not configured:
        return snap_models.SnapPurgeResult(0)
    # A SnapModel whose own _retention_rules() supplies the window looks
    # unconfigured from its attributes, so it is validated too.
    if configured or _overridden(model, "_retention_rules"):
        problems = configuration_problems(model, purging=True)
        if problems:
            raise snap_models.SnapPurgeError(
                f"{model.__name__}: retention is misconfigured, nothing was deleted: "
                + " ".join(problems)
            )

    retention_days, retention_field, date_field = _step(
        model, "_retention_rules", retention_rules
    )()
    if not date_field and not (retention_days and retention_days > 0):
        return snap_models.SnapPurgeResult(0)

    now = now or timezone.now()

    storage_mode = (
        model.es_storage_mode if is_es_mirrored(model) else snap_models.EsStorageMode.DB_ONLY
    )
    if storage_mode == snap_models.EsStorageMode.ES_ONLY:
        model._require_es_only_support()
        return snap_models.SnapPurgeResult(
            model._purge_expired_es_only(now, retention_days, retention_field, date_field, dry_run)
        )

    # Retention is time-based, not tenant-based: an expired row is purged
    # regardless of which tenant it belongs to, so this sweep is one of
    # the few legitimately cross-tenant operations (#FUT1b) — it must see
    # every tenant's rows, never only the caller's (there usually is no
    # caller; this runs from a scheduled task with no request in hand).
    from snapadmin.history import erasing
    from snapadmin.tenancy import _background_context

    with _background_context(model, "retention"):
        build_filter = model._retention_filter if snap else retention_filter
        qs = _rows(model).filter(build_filter(now, retention_days, retention_field, date_field))
        if dry_run:
            return snap_models.SnapPurgeResult(qs.count())

        purging_pks = set(qs.values_list("pk", flat=True))
        delete_rows = _step(model, "_delete_expired_rows", delete_expired_rows)

        if storage_mode == snap_models.EsStorageMode.DUAL:
            # One bulk ES call below, not one per purged row: the purge
            # already holds every pk, and it needs the return value the
            # per-row receiver cannot give it.
            with snap_models.suppress_es_delete_receiver(), erasing():
                deleted_pks, kept_pks = delete_rows(qs, purging_pks)
            if deleted_pks and not model.delete_pks_from_es(list(deleted_pks)):
                raise snap_models.SnapPurgeError(
                    f"{model.__name__}: {len(deleted_pks)} row(s) deleted from the database, "
                    "but the Elasticsearch mirror could not be cleared; personal "
                    "data may still be live and searchable via ES."
                )
        else:
            with erasing():
                deleted_pks, kept_pks = delete_rows(qs, purging_pks)

        if kept_pks:
            snap_models.logger.warning(
                "retention_purge_skipped_protected",
                model=model._meta.label,
                skipped=len(kept_pks),
                purged=len(deleted_pks),
            )
        return snap_models.SnapPurgeResult(len(deleted_pks), len(kept_pks))


def delete_expired_rows(model: type[models.Model], qs, purging_pks: set) -> tuple[set, set]:
    """Delete the due rows in ``qs`` — files first — and return ``(deleted, kept)`` pks.

    The common case is one bulk delete, exactly as before. When a
    ``PROTECT``/``RESTRICT`` foreign key would refuse it (#EXT2a), one due
    row that is still referenced must not cost the model its whole run:
    rows are then deleted one at a time, in passes, so a due subtree loses
    its leaves first and its parents on a later pass, and a row still
    protected after a pass that deleted nothing is kept for the next run.

    Deletability is established with Django's own ``Collector`` *before*
    a row's files are touched — the file pass must never run for a row
    that then survives, or the row would point at a file that is gone.
    """
    using = router.db_for_write(model)
    purge_files = _step(model, "_purge_expired_files", purge_expired_files)

    def deletable(rows) -> bool:
        try:
            Collector(using=using, origin=rows).collect(rows)
        except (ProtectedError, RestrictedError):
            return False
        return True

    if deletable(qs):
        purge_files(qs, purging_pks)
        qs.delete()
        return set(purging_pks), set()

    remaining = set(purging_pks)
    deleted: set = set()
    progress = True
    while remaining and progress:
        progress = False
        for pk in sorted(remaining, key=str):
            row = _rows(model).filter(pk=pk)
            if not deletable(row):
                continue
            # Only this row is being purged now: a file it shares with a
            # row that stays must count as still referenced.
            purge_files(row, {pk})
            row.delete()
            remaining.discard(pk)
            deleted.add(pk)
            progress = True
    return deleted, remaining
