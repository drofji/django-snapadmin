"""
snapadmin/history.py

Object history: a snapshot of a row after every change, and restoring one.

A model opts in with ``track_history = True`` (a ``SnapModel`` attribute or a
``@snap_model`` keyword). Snapshots are written by ``post_save``,
``pre_delete`` and ``post_delete`` receivers, so ``save()``, the admin, REST,
``snapadmin_import``, ``delete()``, ``QuerySet.delete()`` and cascades are seen;
``update()``, ``bulk_create()``, ``bulk_update()``, ``loaddata`` and raw SQL are
not (call :func:`record_versions`).

Encrypted fields, blind indexes and ``history_exclude_fields`` are never stored.
Masked and read-guarded fields are stored raw and filtered on every read, as the
audit trail does. Recording is fail-safe: it never breaks the change itself.

``snapadmin.models`` imports this module, so nothing here imports it at module
level.
"""

from __future__ import annotations

import contextvars
import hashlib
import json
from collections.abc import Collection, Iterable, Iterator
from contextlib import contextmanager
from datetime import timedelta
from math import isfinite
from types import SimpleNamespace
from typing import Any, NamedTuple, cast

from asgiref.sync import iscoroutinefunction, markcoroutinefunction
from django.apps import apps
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.base_user import AbstractBaseUser
from django.core.exceptions import FieldDoesNotExist, ValidationError
from django.db import IntegrityError, models, router, transaction
from django.db.models import NOT_PROVIDED
from django.db.models.signals import post_delete, post_save, pre_delete
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from snapadmin import audit, tenancy
from snapadmin.conf import get_setting
from snapadmin.logging_config import get_logger
from snapadmin.masking import (
    _unreadable_fields,
    _with_attnames,
    get_masked_fields,
    mask_field,
    user_can_access_field,
    user_can_view_pii,
)
from snapadmin.registry import (
    get_model_meta,
    is_es_mirrored,
    is_registered,
    is_snap_model,
    meta_for,
)

logger = get_logger(__name__)

#: ``SNAPADMIN_HISTORY_RETENTION_DAYS`` when unset.
DEFAULT_RETENTION_DAYS = 365

_PENDING = "_snap_history_pending"
_UID = "snapadmin.history"
_CHUNK = 500

_erasing: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "snap_history_erasing", default=False
)
_suppressed: contextvars.ContextVar[tuple[Any, str] | None] = contextvars.ContextVar(
    "snap_history_suppressed", default=None
)
_acting: contextvars.ContextVar[Any] = contextvars.ContextVar("snap_history_actor", default=None)
_request: contextvars.ContextVar[Any] = contextvars.ContextVar("snap_history_request", default=None)


class SnapObjectVersion(models.Model):
    """One stored state of one row of a model with ``track_history``.

    Immutable: ``save`` refuses a stored row and ``delete`` refuses outright;
    retention and erasure remove rows with a queryset ``delete()``. Not a
    registered model, so it has no generated REST, GraphQL or export surface.
    """

    class Action(models.TextChoices):
        CREATED = "created", _("Created")
        UPDATED = "updated", _("Updated")
        DELETED = "deleted", _("Deleted")
        RESTORED = "restored", _("Restored")

    app_label = models.CharField(max_length=100, verbose_name=_("App Label"))
    model = models.CharField(max_length=100, verbose_name=_("Model"))
    object_id = models.CharField(max_length=255, verbose_name=_("Object ID"))
    action = models.CharField(max_length=16, choices=Action.choices, verbose_name=_("Action"))
    snapshot = models.JSONField(default=dict, verbose_name=_("Snapshot"))
    changed_fields = models.JSONField(default=list, verbose_name=_("Changed Fields"))
    tenant_id = models.CharField(
        max_length=64, blank=True, default="", db_index=True, verbose_name=_("Tenant")
    )
    subject_ref = models.CharField(
        max_length=64, blank=True, default="", db_index=True, verbose_name=_("Subject Reference")
    )
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
        # A version written while its actor is being deleted (a cascade) points
        # at a row that is gone by commit. Never dereference it: use actor_repr.
        db_constraint=False,
        verbose_name=_("Actor"),
    )
    actor_repr = models.CharField(max_length=255, blank=True, verbose_name=_("Actor (snapshot)"))
    timestamp = models.DateTimeField(auto_now_add=True, db_index=True, verbose_name=_("Timestamp"))

    class Meta:
        verbose_name = _("Object Version")
        verbose_name_plural = _("Object Versions")
        ordering = ["-id"]
        indexes = [
            models.Index(
                fields=["app_label", "model", "object_id", "id"], name="snap_objver_object_idx"
            )
        ]

    def __str__(self) -> str:
        return f"{self.app_label}.{self.model} {self.object_id} [{self.action}]"

    def save(self, *args, **kwargs):
        if self.pk is not None:
            raise ValidationError(_("Object versions are immutable and cannot be modified."))
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError(_("Object versions are immutable and cannot be deleted."))

    @classmethod
    def purge_expired(cls, *, now=None, dry_run: bool = False) -> int:
        """Delete versions past their retention window; the number of them.

        A tracked model uses its own window (:func:`retention_window`); versions
        of untracked or removed models use ``SNAPADMIN_HISTORY_RETENTION_DAYS``.
        """
        now = now or timezone.now()
        remaining = cls.objects.all()
        doomed = []
        for concrete, model in tracked_models().items():
            own = {"app_label": concrete._meta.app_label, "model": concrete._meta.model_name}
            remaining = remaining.exclude(**own)
            days = retention_window(model)
            if days:
                doomed.append(cls.objects.filter(**own, timestamp__lt=now - timedelta(days=days)))
        default = _default_days()
        if default > 0:
            doomed.append(remaining.filter(timestamp__lt=now - timedelta(days=default)))
        total = 0
        for queryset in doomed:
            total += queryset.count()
            if not dry_run:
                queryset.delete()
        return total


class RestoreResult(NamedTuple):
    """What :func:`restore_version` did."""

    instance: models.Model
    restored: list[str]
    skipped: list[str]
    created: bool


# ── Configuration ────────────────────────────────────────────────────────────


def history_option(model: type, name: str, default: Any = None) -> Any:
    """A history keyword of ``model``. A plain model has only its own keywords:
    no project-wide ``SNAPADMIN_TRACK_HISTORY`` switches history on."""
    if is_snap_model(model):
        return get_model_meta(model, name, default)
    return meta_for(model).get(name, default)


def _concrete(model: type[models.Model]) -> type[models.Model]:
    return cast("type[models.Model]", model._meta.concrete_model)


def configuration_problems(model: type[models.Model]) -> list[str]:
    """Why ``model``'s history declaration cannot be applied (``snapadmin.E043``)."""
    enabled = history_option(model, "track_history", False)
    if not isinstance(enabled, bool):
        return [f"track_history must be a bool, got {enabled!r}."]
    if not enabled:
        return []
    problems = []
    from snapadmin.models import EsStorageMode

    if is_es_mirrored(model) and cast(Any, model).es_storage_mode == EsStorageMode.ES_ONLY:
        problems.append("track_history needs a database table; an ES_ONLY model has none.")
    days = history_option(model, "history_retention_days")
    if days is not None and (isinstance(days, bool) or not isinstance(days, int)):
        problems.append(f"history_retention_days must be an int or None, got {days!r}.")
    excluded = history_option(model, "history_exclude_fields", ()) or ()
    if not isinstance(excluded, (list, tuple)) or not all(isinstance(n, str) for n in excluded):
        problems.append(f"history_exclude_fields must be a list of field names, got {excluded!r}.")
        return problems
    for name in excluded:
        try:
            model._meta.get_field(name)
        except FieldDoesNotExist:
            problems.append(f"history_exclude_fields names {name!r}, which is not a field.")
    return problems


def is_tracked(model: type) -> bool:
    """Whether ``model`` itself opted in, with a declaration that can be applied.
    An invalid one records nothing: a typo must not store an excluded field."""
    return (
        is_registered(model)
        and history_option(model, "track_history", False) is True
        and not configuration_problems(model)
    )


def _family(model: type[models.Model]) -> list[type[models.Model]]:
    """``model`` with its parents, concrete model and proxies: the same columns."""
    concrete = _concrete(model)
    related = [m for m in apps.get_models() if m._meta.concrete_model is concrete]
    return list(dict.fromkeys([model, concrete, *related, *model._meta.get_parent_list()]))


def tracked_model(model: type[models.Model]) -> type[models.Model] | None:
    """The model whose history settings apply to ``model``'s table, or ``None``."""
    concrete = _concrete(model)
    if is_tracked(concrete):
        return concrete
    for member in [model, *apps.get_models()]:
        if member._meta.concrete_model is concrete and is_tracked(member):
            return member
    return None


def tracked_models() -> dict[type[models.Model], type[models.Model]]:
    """``{concrete model: model holding its history settings}``."""
    found = {}
    for model in apps.get_models():
        concrete = _concrete(model)
        if concrete not in found and (tracked := tracked_model(concrete)) is not None:
            found[concrete] = tracked
    return found


def history_in_use() -> bool:
    """Whether the purge has history to look at: a tracked model, or versions left
    over from one while ``SNAPADMIN_HISTORY_RETENTION_DAYS`` still expires them."""
    return bool(tracked_models()) or (_default_days() > 0 and SnapObjectVersion.objects.exists())


def _default_days() -> int:
    return int(get_setting("SNAPADMIN_HISTORY_RETENTION_DAYS", DEFAULT_RETENTION_DAYS))


def retention_window(model: type[models.Model]) -> int | None:
    """Days a version of ``model`` is kept, ``None`` for no automatic purge.

    Never longer than a positive ``data_retention_days`` of the model. A per-row
    ``data_retention_date_field`` is not considered for deleted rows.
    """
    days = history_option(model, "history_retention_days")
    if days is None:
        days = _default_days()
    windows = [days] if days > 0 else []
    if is_snap_model(model):
        data_days = model._retention_rules()[0]  # type: ignore[attr-defined]
    else:
        data_days = meta_for(model).get("data_retention_days")
    if isinstance(data_days, int) and data_days > 0:
        windows.append(data_days)
    return min(windows) if windows else None


def _is_password(field: models.Field) -> bool:
    return field.name == "password" and issubclass(field.model, AbstractBaseUser)


def _is_stored(field: models.Field) -> bool:
    return not (
        _is_password(field)  # old hashes must not outlive a password change
        or getattr(field, "is_snap_encrypted", False)
        or getattr(field, "is_snap_blind_index", False)
        or getattr(field, "generated", False)
    )


def _excluded_names(model: type[models.Model]) -> set[str]:
    names: set[str] = set()
    for member in _family(model):
        names |= _with_attnames(member, history_option(member, "history_exclude_fields") or ())
    return names


def _stored_fields(model: type[models.Model]) -> list[models.Field]:
    excluded = _excluded_names(model)
    return [
        field
        for field in model._meta.concrete_fields
        if _is_stored(field) and not {field.name, field.attname} & excluded
    ]


# ── Snapshots ────────────────────────────────────────────────────────────────


def _serialize(field: models.Field, value: Any) -> Any:
    if value is None:
        return None
    if isinstance(field, models.JSONField):
        return json.loads(json.dumps(value, cls=field.encoder))
    if isinstance(field, models.FileField):
        return str(value)
    if isinstance(value, (bool, int, str)) or (isinstance(value, float) and isfinite(value)):
        return value
    if field.is_relation:
        return str(value)
    return field.value_to_string(SimpleNamespace(**{field.attname: value}))  # type: ignore[arg-type]


def _deserialize(field: models.Field, value: Any) -> Any:
    if value is None or isinstance(field, (models.JSONField, models.FileField)):
        return value
    if field.is_relation:
        return field.target_field.to_python(value)  # type: ignore[attr-defined]
    return field.to_python(value)


def subject_ref(identifier: Any) -> str:
    """The stored stand-in for a subject identifier: its full SHA-256.

    Pseudonymous, not secret — deliberately not keyed with ``SECRET_KEY``, so that
    rotating the key cannot make an erasure silently miss rows.
    """
    text = "" if identifier is None else str(identifier).strip()
    return hashlib.sha256(text.encode()).hexdigest() if text else ""


def _read_row(model: type[models.Model], instance: models.Model, using: str | None):
    """``(snapshot, tenant_id, subject_ref, found)`` as the database holds the row."""
    fields = _stored_fields(model)
    path = get_model_meta(model, "subject_path", None)
    tenant = tenancy._tenant_attname(model) if tenancy.is_tenant_scoped(model) else None
    wanted = dict.fromkeys(
        [f.attname for f in fields] + [name for name in (tenant, path) if name] + ["pk"]
    )
    row = (
        cast(Any, model)
        ._meta.concrete_model._base_manager.db_manager(using)
        .filter(pk=instance.pk)
        .values(*wanted)
        .first()
    )
    found = row is not None
    if row is None:
        row = {name: instance.__dict__.get(name) for name in wanted}
    snapshot = {f.name: _serialize(f, row[f.attname]) for f in fields}
    holder = "" if tenant is None or row[tenant] is None else str(row[tenant])
    return snapshot, holder, subject_ref(row[path]) if path else "", found


def _current_actor():
    user = _acting.get()
    if user is None:
        user = getattr(_request.get(), "user", None)
    if not isinstance(user, get_user_model()) or not user.is_authenticated or user.pk is None:
        return None, ""
    return user, str(user)[:255]


def _write(
    model: type[models.Model], instance: models.Model, action: Any, state: tuple
) -> SnapObjectVersion | None:
    """Store one version unless it would repeat the latest one."""
    snapshot, tenant, subject, _found = state
    concrete = _concrete(model)
    identity = {
        "app_label": concrete._meta.app_label,
        "model": concrete._meta.model_name,
        "object_id": str(instance.pk),
    }
    latest = SnapObjectVersion.objects.filter(**identity).order_by("-id").first()
    Action = SnapObjectVersion.Action
    previous = {} if latest is None or action == Action.CREATED else latest.snapshot
    if (
        action == Action.UPDATED
        and latest is not None
        and latest.action != Action.DELETED
        and previous == snapshot
    ):
        return None
    if action == Action.DELETED and latest is not None and not subject:
        subject = latest.subject_ref
    actor, actor_repr = _current_actor()
    if action == Action.DELETED and (concrete, instance.pk) == (
        getattr(getattr(actor, "_meta", None), "concrete_model", None),
        getattr(actor, "pk", None),
    ):
        actor = None  # the actor is the deleted row: no key to point at
    return SnapObjectVersion.objects.create(
        **identity,
        action=action,
        snapshot=snapshot,
        changed_fields=sorted(
            name
            for name, value in snapshot.items()
            if name not in previous or previous[name] != value
        ),
        tenant_id=tenant,
        subject_ref=subject,
        actor=actor,
        actor_repr=actor_repr,
    )


@contextmanager
def _atomic(using: str | None) -> Iterator[None]:
    with transaction.atomic(using=using):
        with transaction.atomic(using=router.db_for_write(SnapObjectVersion)):
            yield


@contextmanager
def _fail_safe(using: str | None, instance: models.Model) -> Iterator[None]:
    """A savepoint that logs instead of breaking the change being recorded."""
    try:
        with _atomic(using):
            yield
    except Exception:  # fail-safe by contract, like the audit trail
        logger.exception(
            "history_record_failed", model=instance._meta.label, object_id=str(instance.pk)
        )


# ── Receivers ────────────────────────────────────────────────────────────────


def _record_save(sender, instance, created=False, raw=False, using=None, **kwargs) -> None:
    if raw or _suppressed.get() == (_concrete(sender), str(instance.pk)):
        return
    model = tracked_model(sender)
    if model is None:
        return
    with _fail_safe(using, instance):
        action = SnapObjectVersion.Action.CREATED if created else SnapObjectVersion.Action.UPDATED
        _write(model, instance, action, _read_row(model, instance, using))


def _before_delete(sender, instance, using=None, **kwargs) -> None:
    model = tracked_model(sender)
    if model is None or _erasing.get():
        return
    # While the row and its parents still exist.
    with _fail_safe(using, instance):
        instance.__dict__[_PENDING] = _read_row(model, instance, using)


def _record_delete(sender, instance, using=None, **kwargs) -> None:
    state = instance.__dict__.pop(_PENDING, None)
    if _erasing.get():
        # An erasure that cannot remove the history must fail, not carry on.
        concrete = _concrete(sender)
        SnapObjectVersion.objects.filter(
            app_label=concrete._meta.app_label,
            model=concrete._meta.model_name,
            object_id=str(instance.pk),
        ).delete()
        return
    model = tracked_model(sender)
    if model is None or state is None:
        return
    with _fail_safe(using, instance):
        _write(model, instance, SnapObjectVersion.Action.DELETED, state)


_RECEIVERS = (
    (post_save, _record_save),
    (pre_delete, _before_delete),
    (post_delete, _record_delete),
)


def connect_history_receivers() -> None:
    """Connect the receivers for tracked models only; every other model keeps
    Django's fast delete. Idempotent."""
    tracked = tracked_models()
    for model in apps.get_models():
        if model._meta.concrete_model in tracked:
            for signal, receiver in _RECEIVERS:
                signal.connect(receiver, sender=model, dispatch_uid=f"{_UID}.{model._meta.label}")


def disconnect_history_receivers(model: type[models.Model]) -> None:
    """Undo :func:`connect_history_receivers` for one model."""
    for signal, _receiver in _RECEIVERS:
        signal.disconnect(sender=model, dispatch_uid=f"{_UID}.{model._meta.label}")


# ── Actor ────────────────────────────────────────────────────────────────────


class SnapHistoryMiddleware:
    """Names the actor of the versions written during one request.

    The user is read when a version is written, so a DRF token user counts.
    Sync and async capable.
    """

    sync_capable = True
    async_capable = True

    def __init__(self, get_response: Any) -> None:
        self.get_response = get_response
        if iscoroutinefunction(get_response):
            markcoroutinefunction(self)

    def __call__(self, request: Any) -> Any:
        if iscoroutinefunction(self):
            return self.__acall__(request)
        token = _request.set(request)
        try:
            return self.get_response(request)
        finally:
            _request.reset(token)

    async def __acall__(self, request: Any) -> Any:
        token = _request.set(request)
        try:
            return await self.get_response(request)
        finally:
            _request.reset(token)


@contextmanager
def acting_as(user: Any) -> Iterator[None]:
    """Name ``user`` as the actor, for background jobs."""
    token = _acting.set(user)
    try:
        yield
    finally:
        _acting.reset(token)


@contextmanager
def erasing() -> Iterator[None]:
    """Rows deleted in this block lose their history instead of gaining a version."""
    token = _erasing.set(True)
    try:
        yield
    finally:
        _erasing.reset(token)


# ── Reading ──────────────────────────────────────────────────────────────────


def versions_for(model: type[models.Model], object_id: Any) -> models.QuerySet:
    """The versions of one object, newest first, scoped to the bound tenant."""
    concrete = _concrete(model)
    versions = SnapObjectVersion.objects.filter(
        app_label=concrete._meta.app_label,
        model=concrete._meta.model_name,
        object_id=str(object_id),
    ).order_by("-id")
    if not any(tenancy.is_tenant_scoped(member) for member in _family(model)):
        return versions
    current = tenancy.get_current_tenant()
    if current is tenancy.ALL_TENANTS:
        return versions
    if current is None:
        return versions.none()
    return versions.filter(tenant_id=str(tenancy._tenant_value(current)))


def _model_of(version: SnapObjectVersion) -> type[models.Model] | None:
    try:
        model = apps.get_model(version.app_label, version.model)
    except LookupError:
        return None
    return tracked_model(model) or model


def _masked_members(model: type[models.Model]) -> Iterator[tuple[type[models.Model], set[str]]]:
    for member in _family(model):
        names = get_masked_fields(member._meta.app_label, member._meta.model_name or "")
        yield member, _with_attnames(member, names)


def _api_excluded(model: type[models.Model]) -> set[str]:
    names: set[str] = set()
    for member in _family(model):
        declared = get_model_meta(member, "api_exclude_fields", None) or ()
        names |= _with_attnames(member, declared)
    return names


def _visible(model: type[models.Model], snapshot: dict, user: Any, *, api: bool) -> dict:
    """``snapshot`` as ``user`` may see it under the rules in force today."""
    hidden = _excluded_names(model)
    for member in _family(model):
        hidden |= _with_attnames(member, _unreadable_fields(user, member))
    if api:
        hidden |= _api_excluded(model)
    masked = list(_masked_members(model))
    fields = {f.name: f for f in model._meta.concrete_fields}
    shown = {}
    for name, value in snapshot.items():
        field = fields.get(name)
        # A field that is gone has no rules left to judge it by: left out.
        if field is None or name in hidden or field.attname in hidden:
            continue
        if getattr(field, "is_snap_blind_index", False):
            continue
        if getattr(field, "is_snap_encrypted", False):
            value = None if value is None else audit.REDACTED
        else:
            for member, names in masked:
                if name in names:
                    value = mask_field(
                        member._meta.app_label, member._meta.model_name or "", name, value, user
                    )
        shown[name] = value
    return shown


def visible_snapshot(version: SnapObjectVersion, user: Any, *, api: bool = False) -> dict:
    """A version's values, filtered and masked for ``user``."""
    model = _model_of(version)
    return {} if model is None else _visible(model, version.snapshot, user, api=api)


def diff_versions(
    version: SnapObjectVersion,
    previous: SnapObjectVersion | None,
    user: Any,
    *,
    api: bool = False,
) -> dict[str, dict]:
    """``{field: {"old", "new"}}`` from ``previous`` to ``version``, filtered for ``user``."""
    model = _model_of(version)
    if model is None:
        return {}
    before = {} if previous is None else previous.snapshot
    old = _visible(model, before, user, api=api)
    new = _visible(model, version.snapshot, user, api=api)
    return {
        name: {"old": old.get(name), "new": new[name]}
        for name in new
        # Judged on the stored values: two different secrets may mask alike.
        if name not in before or before[name] != version.snapshot[name]
    }


def version_changes(version: SnapObjectVersion, user: Any, *, api: bool = False) -> dict[str, dict]:
    """:func:`diff_versions` against the previous version the bound tenant may see."""
    model = _model_of(version)
    if model is None:
        return {}
    previous = versions_for(model, version.object_id).filter(id__lt=version.id).first()
    return diff_versions(version, previous, user, api=api)


# ── Restoring ────────────────────────────────────────────────────────────────


def _may_write(model: type[models.Model], field: models.Field, user: Any, *, api: bool) -> bool:
    """Whether ``user`` may set ``field``: readable, writable and seen unmasked."""
    if user is None:
        return True
    names = {field.name, field.attname}
    for member, masked in _masked_members(model):
        if names & _with_attnames(member, _unreadable_fields(user, member)):
            return False
        if not all(user_can_access_field(user, member, name, write=True) for name in names):
            return False
        if names & masked and not user_can_view_pii(
            user, field.name, app_label=member._meta.app_label, model_name=member._meta.model_name
        ):
            return False
    if not api:
        return True
    if names & _api_excluded(model):
        return False
    if (
        not field.editable
        or getattr(field, "auto_now", False)
        or getattr(field, "auto_now_add", False)
    ):
        return True  # server-managed: no client assigns it, allowlist or not
    for member in _family(model):
        allowed = get_model_meta(member, "api_write_fields", None)
        if allowed is not None and not names & _with_attnames(member, allowed):
            return False
    return True


def _is_required(field: models.Field) -> bool:
    return not (
        field.null
        or field.blank
        or field.has_default()
        or getattr(field, "db_default", NOT_PROVIDED) is not NOT_PROVIDED
        or getattr(field, "auto_now", False)
        or getattr(field, "auto_now_add", False)
        or getattr(field, "generated", False)
        or getattr(field, "is_snap_blind_index", False)
    )


def _key_fields(model: type[models.Model]) -> set[str]:
    """The primary key, parent links and parents' keys: set from the object id."""
    keys = {model._meta.pk.name}
    for parent, link in model._meta.parents.items():
        keys |= _key_fields(parent)
        if link is not None:
            keys.add(link.name)
    return keys


def restore_version(
    version: SnapObjectVersion,
    *,
    user: Any = None,
    request: Any = None,
    api: bool = False,
    skip_fields: Collection[str] = (),
) -> RestoreResult:
    """Put an object back into the state of ``version``.

    With ``user``, a field that user may not read, write or see unmasked is not
    restored; without one (trusted code) there are no field limits.
    ``skip_fields`` names fields an existing row keeps (listed in ``skipped``); a
    re-created row gets its stored values. A relation is only restored to a row
    that ``user`` or the bound tenant may see. The tenant of an existing row is
    never changed. Raises
    ``SnapObjectVersion.DoesNotExist`` for a version or row the bound tenant may
    not see, and ``ValidationError`` when the state cannot be restored.
    """
    model = _model_of(version)
    if model is None or not is_tracked(model):
        raise ValidationError(_("History is not tracked for this model."))
    if not versions_for(model, version.object_id).filter(pk=version.pk).exists():
        raise SnapObjectVersion.DoesNotExist
    using = router.db_for_write(model)
    pk = model._meta.pk.to_python(version.object_id)
    try:
        with transaction.atomic(using=using):
            return _restore(model, version, pk, using, user, request, api, skip_fields)
    except IntegrityError as exc:
        raise ValidationError(
            _("The stored state conflicts with the current data and cannot be restored.")
        ) from exc


def _check_target(field, value, user) -> None:
    """Refuse to point ``field`` at a row outside the caller's tenant scope.

    Without a ``user`` (trusted code) only a single bound tenant limits the targets.
    """
    related = field.related_model
    if user is None and (
        not tenancy.is_tenant_scoped(related)
        or tenancy.get_current_tenant() in (None, tenancy.ALL_TENANTS)
    ):
        return
    visible = tenancy.scope_queryset(related, related._default_manager.all())
    try:
        found = visible.filter(**{field.target_field.attname: value}).exists()
    except (ValueError, ValidationError):  # a generic key that does not fit the model
        found = False
    if not found:
        raise ValidationError(
            _("Cannot restore: the field “%(field)s” refers to a row that is not available.")
            % {"field": field.name}
        )


def _check_generic_targets(model, instance, restored, user) -> None:
    """:func:`_check_target` for generic foreign keys, once both their columns are set."""
    from django.contrib.contenttypes.fields import GenericForeignKey
    from django.contrib.contenttypes.models import ContentType

    for relation in model._meta.private_fields:
        if not isinstance(relation, GenericForeignKey):
            continue
        content_type = model._meta.get_field(relation.ct_field)
        if not {content_type.name, relation.fk_field} & set(restored):
            continue
        value = getattr(instance, relation.fk_field)
        kind = ContentType.objects.filter(pk=getattr(instance, content_type.attname)).first()
        related = None if kind is None else kind.model_class()
        if value is None or related is None:
            continue  # points nowhere, or at a model that is gone
        _check_target(
            SimpleNamespace(
                name=relation.name, related_model=related, target_field=related._meta.pk
            ),
            value,
            user,
        )


def _apply_snapshot(model, instance, version, user, api, created, tenant, skip_fields):
    """Set the restorable values on ``instance``; ``(restored, skipped, dated)``,
    the last being the ``auto_now_add`` values to write back after an insert."""
    keys = _key_fields(model)
    excluded = _excluded_names(model)
    restored: list[str] = []
    skipped: list[str] = []
    dated: dict[str, Any] = {}
    for field in model._meta.concrete_fields:
        if field.name in keys or field.attname == tenant or not _restorable(field, created):
            continue
        name = field.name
        if {name, field.attname} & set(skip_fields):
            skipped.append(name)
            continue
        stored = _is_stored(field) and not {name, field.attname} & excluded
        if not stored or name not in version.snapshot:
            if created and _is_required(field):
                raise ValidationError(
                    _("Cannot re-create the object: the required field “%(field)s” is not stored.")
                    % {"field": name}
                )
            skipped.append(name)
            continue
        # Judged before the value is parsed: nothing of a hidden value may show.
        if not _may_write(model, field, user, api=api):
            if created and version.snapshot[name] is not None:
                raise ValidationError(
                    _("Cannot re-create the object: you may not set the field “%(field)s”.")
                    % {"field": name}
                )
            skipped.append(name)
            continue
        try:
            value = _deserialize(field, version.snapshot[name])
        except (ValidationError, ValueError, TypeError, ArithmeticError):
            # The parser's own message quotes the value.
            raise ValidationError(
                _("Cannot restore: the stored value of the field “%(field)s” is not valid.")
                % {"field": name}
            ) from None
        if field.is_relation and value is not None:
            _check_target(field, value, user)
        if isinstance(field, models.FileField) and value and not field.storage.exists(value):
            skipped.append(name)
            continue
        setattr(instance, field.attname, value)
        restored.append(name)
        if created and getattr(field, "auto_now_add", False):
            dated[field.attname] = value
    return restored, skipped, dated


def _restorable(field: models.Field, created: bool) -> bool:
    """Whether a restore considers ``field`` at all: an existing row keeps what is
    not editable or updatable, and what is stamped on every save."""
    if getattr(field, "generated", False) or getattr(field, "is_snap_blind_index", False):
        return False
    return created or (
        field.editable
        and getattr(field, "updatable", True)
        and not getattr(field, "auto_now", False)
    )


def _restore(model, version, pk, using, user, request, api, skip_fields) -> RestoreResult:
    created = not model._base_manager.db_manager(using).filter(pk=pk).exists()
    tenant = tenancy._tenant_attname(model) if tenancy.is_tenant_scoped(model) else None
    if created:
        instance = model()
        instance.pk = pk
        before: dict[str, Any] = {}
        if tenant and version.tenant_id:
            setattr(instance, tenant, version.tenant_id)
    else:
        visible = tenancy.scope_queryset(model, model._default_manager.db_manager(using).all())
        found = visible.filter(pk=pk).first()
        # Under all tenants too: one tenant's old values never move into another's row.
        if found is None or (tenant and str(getattr(found, tenant)) != version.tenant_id):
            raise SnapObjectVersion.DoesNotExist
        instance = found
        before = {
            f.name: getattr(instance, f.attname)
            for f in model._meta.concrete_fields
            if _is_stored(f)
        }

    restored, skipped, dated = _apply_snapshot(
        model, instance, version, user, api, created, tenant, () if created else skip_fields
    )
    _check_generic_targets(model, instance, restored, user)

    token = _suppressed.set((model._meta.concrete_model, str(pk)))
    try:
        instance.full_clean(
            exclude=[f.name for f in model._meta.concrete_fields if f.name not in restored]
        )
        if created:
            instance.save(force_insert=True, using=using)
        elif restored:
            automatic = [
                f.name for f in model._meta.concrete_fields if getattr(f, "auto_now", False)
            ]
            instance.save(update_fields=[*restored, *automatic], using=using)
        if dated:
            # The insert stamped "now", which would start a new retention period.
            model._base_manager.db_manager(using).filter(pk=pk).update(**dated)
            instance.refresh_from_db(using=using)
            if is_es_mirrored(model):
                cast(Any, instance).index_in_es()
    finally:
        _suppressed.reset(token)

    with _fail_safe(using, instance):
        _write(
            model, instance, SnapObjectVersion.Action.RESTORED, _read_row(model, instance, using)
        )
    if request is not None:
        changes = {
            name: audit.change_entry(
                model,
                name,
                before.get(name),
                getattr(instance, model._meta.get_field(name).attname),
            )
            for name in restored
            if created or before.get(name) != getattr(instance, model._meta.get_field(name).attname)
        }
        audit.record_audit(
            request, audit.CREATE if created else audit.UPDATE, instance, changes or None
        )
    return RestoreResult(instance, restored, skipped, created)


def record_versions(rows: Iterable[models.Model], *, user: Any = None) -> int:
    """Record the current state of ``rows``: for bulk writes, which send no
    signals, and as a baseline after switching tracking on. Returns the number of
    versions written."""
    written = 0
    with acting_as(user if user is not None else _acting.get()):
        for row in rows:
            model = tracked_model(type(row))
            if model is None or row.pk is None:
                continue
            using = row._state.db or router.db_for_write(model)
            with _atomic(using):
                state = _read_row(model, row, using)
                if not state[3]:
                    continue
                known = versions_of_table(model).filter(object_id=str(row.pk)).exists()
                action = (
                    SnapObjectVersion.Action.UPDATED if known else SnapObjectVersion.Action.CREATED
                )
                written += _write(model, row, action, state) is not None
    return written


def versions_of_table(model: type[models.Model]) -> models.QuerySet:
    """Every tenant's versions of one table — for erasure and maintenance."""
    concrete = _concrete(model)
    return SnapObjectVersion.objects.filter(
        app_label=concrete._meta.app_label, model=concrete._meta.model_name
    )


# ── Data subjects ────────────────────────────────────────────────────────────


def subject_refs(identifier: str, matches: dict) -> set[str]:
    """The references a subject request looks for: the identifier's, and those the
    same subject's own rows carried earlier (a changed e-mail address).

    Earlier ones are taken only from a subject row that matched now or no longer
    exists, and never when another subject uses that identifier.
    """
    base = subject_ref(identifier)
    refs = {base}
    for model in apps.get_models():
        if not (is_registered(model) and get_model_meta(model, "is_data_subject", False)):
            continue
        with tenancy._background_context(model, "subject_request"):
            refs |= _earlier_refs(model, base, matches)
    return refs


def _earlier_refs(model: type[models.Model], base: str, matches: dict) -> set[str]:
    """The references ``model``'s subject rows carried before ``base``."""
    history = versions_of_table(model)
    matched = {str(row.pk) for row in matches.get(model, ())}
    named = set(history.filter(subject_ref=base).values_list("object_id", flat=True))
    live = {
        str(pk)
        for pk in cast(Any, model)
        ._meta.concrete_model._base_manager.filter(pk__in=list(named))
        .values_list("pk", flat=True)
    }
    own = matched | (named - live)
    earlier = set(
        history.filter(object_id__in=list(own))
        .exclude(subject_ref="")
        .values_list("subject_ref", flat=True)
    ) - {base}
    if not earlier:
        return set()
    earlier -= set(history.exclude(object_id__in=list(own)).values_list("subject_ref", flat=True))
    column = get_model_meta(model, "subject_identifier", None) or "pk"
    others = _concrete(model)._base_manager.exclude(pk__in=list(own))
    for value in others.values_list(column, flat=True).iterator():
        earlier.discard(subject_ref(value))
    return earlier


def subject_history(refs: set[str], rows: dict) -> list[models.QuerySet]:
    """Every version to erase: all versions of any object that has one with a
    reference in ``refs``, or that is among ``rows`` (``{model: instances}``)."""
    objects: dict[tuple[str, str], set[str]] = {}
    for app_label, model_name, object_id in (
        SnapObjectVersion.objects.filter(subject_ref__in=list(refs))
        .values_list("app_label", "model", "object_id")
        .iterator()
    ):
        objects.setdefault((app_label, model_name), set()).add(object_id)
    for model, instances in rows.items():
        concrete = _concrete(model)
        key = (concrete._meta.app_label, concrete._meta.model_name or "")
        objects.setdefault(key, set()).update(str(row.pk) for row in instances)
    found = []
    for (app_label, model_name), ids in objects.items():
        ordered = sorted(ids)
        for start in range(0, len(ordered), _CHUNK):
            queryset = SnapObjectVersion.objects.filter(
                app_label=app_label,
                model=model_name,
                object_id__in=ordered[start : start + _CHUNK],
            )
            if queryset.exists():
                found.append(queryset)
    return found


def _versions_naming(identifier: str, user_pks: Collection[Any]) -> list[int]:
    """Keys of the versions whose ``actor_repr`` names an erased subject: the actor
    is one of the erased user rows, or the name is the identifier itself."""
    named = models.Q(actor_repr__in={identifier, identifier.strip()} - {""})
    if user_pks:
        named |= models.Q(actor_id__in=list(user_pks))
    return list(SnapObjectVersion.objects.filter(named).values_list("pk", flat=True))


def _blank_actor_names(pks: list[int]) -> None:
    """Blank ``actor_repr`` on the versions ``pks`` (a queryset update)."""
    for start in range(0, len(pks), _CHUNK):
        SnapObjectVersion.objects.filter(pk__in=pks[start : start + _CHUNK]).update(actor_repr="")


def export_subject_history(refs: set[str], operator: Any) -> tuple[list[dict], list[str]]:
    """The subject's own versions for a subject-access export, and the labels of
    models no longer installed (nothing can say what is guarded in them).

    Raises ``PermissionError`` when ``operator`` may not read a stored column.
    """
    entries: list[dict] = []
    unknown: set[str] = set()
    for version in (
        SnapObjectVersion.objects.filter(subject_ref__in=list(refs)).order_by("id").iterator()
    ):
        model = _model_of(version)
        if model is None:
            unknown.add(f"{version.app_label}.{version.model}")
            continue
        guarded: set[str] = set()
        for member in _family(model):
            guarded |= _with_attnames(member, _unreadable_fields(operator, member))
        refused = sorted(set(version.snapshot) & guarded)
        if refused:
            raise PermissionError(
                f"{model._meta.label}: the operator may not read these columns "
                f"(api_field_permissions): {', '.join(refused)}"
            )
        snapshot = dict(version.snapshot)
        for field in model._meta.concrete_fields:
            if field.name in snapshot and getattr(field, "is_snap_encrypted", False):
                snapshot[field.name] = None if snapshot[field.name] is None else audit.REDACTED
            if getattr(field, "is_snap_blind_index", False):
                snapshot.pop(field.name, None)
        entries.append(
            {
                "model": model._meta.label,
                "object_id": version.object_id,
                "action": version.action,
                "timestamp": version.timestamp.isoformat(),
                "snapshot": snapshot,
            }
        )
    return entries, sorted(unknown)


def redactable_names(model: type[models.Model]) -> set[str]:
    """Names that must not be in a stored snapshot of ``model`` any more."""
    return _excluded_names(model) | {
        f.name for f in model._meta.concrete_fields if not _is_stored(f)
    }
