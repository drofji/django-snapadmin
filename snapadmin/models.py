"""
snapadmin/models.py
Core module for SnapAdmin — an auto-registration layer on top of Django's built-in admin with Unfold integration.
"""

import copy
import hashlib
import secrets
import string
from collections.abc import Callable, Collection, Mapping, Sequence
from contextlib import AbstractContextManager
from datetime import timedelta
from enum import Enum
from typing import Any, NamedTuple, cast

from django.apps import apps
from django.core.exceptions import FieldDoesNotExist, ValidationError
from django.contrib import admin
from django.contrib import messages
from django.contrib.auth.base_user import AbstractBaseUser
from django.contrib.admin.models import CHANGE, LogEntry

# ADDITION/DELETION are re-exported: snapadmin.models.ADDITION/CHANGE/DELETION is a
# pinned public constant set (tests/test_public_contract.py).
from django.contrib.admin.models import ADDITION as ADDITION
from django.contrib.admin.models import DELETION as DELETION
from django.contrib.contenttypes.models import ContentType
from django.db import models, router, transaction
from django.http import HttpResponseRedirect
from django.urls import reverse
from django.utils import timezone
from django.utils.functional import Promise
from django.db.models.signals import post_delete
from django.utils.html import escape
from django.utils.safestring import mark_safe
from django.utils.translation import gettext_lazy as _
from django.conf import settings

# The Unfold-detection block and the admin-generation methods that used to
# live here moved to snapadmin.admin_gen (#SIMPL1f); UNFOLD_INSTALLED and
# _wysiwyg_widget are imported back below since formatted_id() (and a test)
# still reach them at snapadmin.models.<name>.

from snapadmin import fields as snapfields
from snapadmin import registry
from snapadmin import retention
from snapadmin import admin_gen
from snapadmin.admin_gen import AdminGenMixin
from snapadmin.admin_gen import _wysiwyg_widget as _wysiwyg_widget  # re-export, see above
from snapadmin.conf import get_setting
from snapadmin.es import EsManager, EsStorageMode, SnapEsUnavailable
from snapadmin.es import SnapEsBulkError as SnapEsBulkError  # re-export
from snapadmin.es import EsQuerySet as EsQuerySet  # re-export
from snapadmin.es.mirror import EsMirrorMixin as EsMirrorMixin

# The ES state and helpers moved to snapadmin.es.mirror; these are the same objects.
from snapadmin.es.mirror import _ES_CLIENTS as _ES_CLIENTS
from snapadmin.es.mirror import _ES_DEFAULT_AGG_SIZE as _ES_DEFAULT_AGG_SIZE
from snapadmin.es.mirror import _ES_ENSURED as _ES_ENSURED
from snapadmin.es.mirror import _ES_EXACT_FILTER_TYPES as _ES_EXACT_FILTER_TYPES
from snapadmin.es.mirror import _ES_KEYWORD_SUBFIELD_TYPES as _ES_KEYWORD_SUBFIELD_TYPES
from snapadmin.es.mirror import _ES_STATE_LOCK as _ES_STATE_LOCK
from snapadmin.es.mirror import _ES_STATE_SETTINGS as _ES_STATE_SETTINGS
from snapadmin.es.mirror import _es_delete_state as _es_delete_state
from snapadmin.es.mirror import _forget_es_state as _forget_es_state
from snapadmin.es.mirror import (
    _forget_es_state_on_setting_change as _forget_es_state_on_setting_change,
)
from snapadmin.es.mirror import suppress_es_delete_receiver as suppress_es_delete_receiver
from snapadmin.es.references import connect_es_reference_receivers

# Re-exported: callers import these from snapadmin.models (a public path).
from snapadmin.fields import DjangoFieldAttributeEnum as DjangoFieldAttributeEnum
from snapadmin.fields import SnapField as SnapField
from snapadmin.history import SnapObjectVersion as SnapObjectVersion
from snapadmin.jobs import SnapExportJob as SnapExportJob
from snapadmin.jobs import SnapImportJob as SnapImportJob
from snapadmin.jobs import SnapJobBase as SnapJobBase
from snapadmin.jobs import SnapReindexJob as SnapReindexJob
from snapadmin.logging_config import get_logger
from snapadmin.masking import _HiddenFieldsAdminMixin
from snapadmin.registry import get_model_meta, is_registered, register, is_snap_model

logger = get_logger(__name__)


# ===========================================================================
# API Token Models
# ===========================================================================


def validate_allowed_models(value):
    """Validator for :attr:`APIToken.allowed_models`: a list of ``"app_label.ModelName"`` strings,
    each naming a model that actually exists."""
    if not isinstance(value, list):
        raise ValidationError(_("Allowed models must be a list."))
    for item in value:
        if not isinstance(item, str) or "." not in item:
            raise ValidationError(_("Invalid model format: '%(item)s'."), params={"item": item})
        parts = item.split(".")
        if len(parts) != 2:
            raise ValidationError(_("Invalid model format: '%(item)s'."), params={"item": item})
        try:
            apps.get_model(parts[0], parts[1])
        except LookupError:
            raise ValidationError(
                _("Model '%(item)s' does not exist."), params={"item": item}
            ) from None


def validate_allowed_scopes(value):
    """Every entry must be a non-blank string — SnapAdmin never inspects what
    a scope *means* (that is entirely the project's), only its shape.
    """
    if not isinstance(value, list):
        raise ValidationError(_("Allowed scopes must be a list."))
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise ValidationError(_("Invalid scope: '%(item)s'."), params={"item": item})


TOKEN_KEY_LENGTH = 40
TOKEN_PREFIX_LENGTH = 8


def _generate_token_key() -> str:
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(TOKEN_KEY_LENGTH))


def hash_token_key(raw_key: str) -> str:
    """Return the SHA-256 hex digest of a raw token key.

    Token keys are high-entropy random strings, so a single fast cryptographic
    hash (rather than a slow password hash) is the appropriate, constant-cost
    way to store them: the raw key is never written to the database, and lookup
    is an indexed equality match on the digest.
    """
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


class APIToken(models.Model):
    # Holds the raw secret only on the in-memory instance that just minted it
    # (during save/create). It is never persisted and is None for any token
    # re-fetched from the database.
    _raw_token_key: str | None = None

    token_name = models.CharField(
        max_length=100,
        verbose_name=_("Token Name"),
        help_text=_(
            "A descriptive name for this token (e.g. 'CI Pipeline', 'Read-only dashboard')."
        ),
    )
    token_prefix = models.CharField(
        max_length=TOKEN_PREFIX_LENGTH,
        blank=True,
        editable=False,
        verbose_name=_("Token Prefix"),
        help_text=_("First 8 characters of the key, for identification. Not secret."),
    )
    token_digest = models.CharField(
        max_length=64,
        unique=True,
        blank=True,
        editable=False,
        verbose_name=_("Token Digest"),
        help_text=_(
            "SHA-256 hash of the secret key. The raw key is never stored — it is shown only once, at creation."
        ),
    )
    # settings.AUTH_USER_MODEL (not a hard-coded auth.User) so projects with a
    # custom user model can use the package.
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="api_tokens",
        verbose_name=_("Owner"),
    )
    expiration_date = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name=_("Expiration Date"),
        help_text=_("Leave blank for a token that never expires."),
    )
    allowed_models = models.JSONField(
        default=list,
        blank=True,
        validators=[validate_allowed_models],
        verbose_name=_("Allowed Models"),
        help_text=_("List of 'app_label.ModelName' strings this token can access."),
    )
    allowed_scopes = models.JSONField(
        default=list,
        blank=True,
        validators=[validate_allowed_scopes],
        verbose_name=_("Allowed Scopes"),
        help_text=_(
            "Free-form strings a project's own views may check with token_has_scope() — SnapAdmin stores and exposes them, the meaning is the project's. Empty denies every scope check (fail-closed), unlike an empty Allowed Models."
        ),
    )
    tenant_id = models.CharField(
        max_length=64,
        blank=True,
        default="",
        verbose_name=_("Tenant"),
        help_text=_(
            "The one tenant this token works in. Blank: the tenant is resolved from the request, as for a login."
        ),
    )
    is_active = models.BooleanField(
        default=True,
        verbose_name=_("Is Active"),
        help_text=_("Inactive tokens are rejected without being deleted."),
    )
    created_at = models.DateTimeField(auto_now_add=True, verbose_name=_("Created At"))
    last_used_at = models.DateTimeField(null=True, blank=True, verbose_name=_("Last Used At"))

    class Meta:
        verbose_name = _("API Token")
        verbose_name_plural = _("API Tokens")
        ordering = ["-created_at"]
        permissions = [
            # Unlocks unmasked PII in the admin + REST API (see snapadmin.masking).
            ("view_raw_pii", _("Can view unmasked PII data")),
        ]

    def __str__(self) -> str:
        return f"{self.token_name} ({self.user.get_username()})"

    @property
    def token_key(self) -> str | None:
        """The raw secret key.

        Available only on the instance that just created the token; it is hashed
        at rest and never reloaded, so this returns ``None`` for a token fetched
        from the database. Use :attr:`token_prefix` to identify stored tokens.
        """
        return self._raw_token_key

    def save(self, *args, **kwargs):
        # Mint and hash the key on first save (covers create_for_user,
        # objects.create, and a bare APIToken(...).save() from the admin).
        if not self.token_digest:
            raw_key = _generate_token_key()
            self._raw_token_key = raw_key
            self.token_prefix = raw_key[:TOKEN_PREFIX_LENGTH]
            self.token_digest = hash_token_key(raw_key)
        super().save(*args, **kwargs)

    @property
    def is_expired(self) -> bool:
        if self.expiration_date is None:
            return False
        return timezone.now() > self.expiration_date

    @property
    def is_valid(self) -> bool:
        return self.is_active and not self.is_expired

    def can_access_model(self, app_label: str, model_name: str) -> bool:
        """Whether this token may target ``app_label.ModelName``.

        An **empty** ``allowed_models`` is *not* unrestricted access: it means
        "any model the owning user already has Django permissions for". The token
        scope is always AND-ed with ``user.has_perm`` (see
        ``snapadmin.api.authentication.token_has_permission``), so an empty list
        delegates entirely to the user's permissions. A **non-empty** list
        further narrows access to exactly those entries.
        """
        if not self.allowed_models:
            return True
        return f"{app_label}.{model_name}" in self.allowed_models

    def touch(self) -> None:
        APIToken.objects.filter(pk=self.pk).update(last_used_at=timezone.now())

    def rotate(self, request=None) -> str:
        """Replace the secret in place: same row, id, scopes and history.

        Clearing ``token_digest`` before saving re-triggers the same minting
        branch :meth:`save` already uses on first create, so create and
        rotate can never mint a key two different ways. The new raw key is
        returned exactly once — the way creation does — and the old key
        stops authenticating immediately, since a lookup is by digest, not
        against a list of historically valid keys.

        Written to the audit trail as an update (never the raw key — only
        the prefix, which is not secret). ``request`` threads through when
        the caller has one (the ``rotate`` viewset action always does);
        called as a bare model method with no request, the row still
        records the rotation, just with no identifiable actor.
        """
        old_prefix = self.token_prefix
        self.token_digest = ""
        self.save(update_fields=["token_prefix", "token_digest"])

        from snapadmin import audit

        audit.record_audit(
            request,
            audit.UPDATE,
            self,
            {"token_digest": {"old": f"prefix {old_prefix}", "new": f"prefix {self.token_prefix}"}},
        )
        # save() above has just minted one, so this is never the None a token
        # loaded from the database returns.
        return cast(str, self.token_key)

    @classmethod
    def create_for_user(
        cls,
        user: AbstractBaseUser,
        token_name: str,
        allowed_models: list[str] | None = None,
        allowed_scopes: list[str] | None = None,
        expires_in_days: int | None = None,
        tenant_id: str = "",
    ) -> "APIToken":
        expiration_date = None
        if expires_in_days is not None:
            expiration_date = timezone.now() + timedelta(days=expires_in_days)
        return cls.objects.create(
            user=user,
            token_name=token_name,
            allowed_models=allowed_models or [],
            allowed_scopes=allowed_scopes or [],
            expiration_date=expiration_date,
            tenant_id=tenant_id,
        )


# ===========================================================================
# Error Monitoring
# ===========================================================================

ERROR_MESSAGE_MAX_LENGTH = 2000
ERROR_TRACEBACK_MAX_LENGTH = 10000


class ErrorEvent(models.Model):
    """One server-side error captured by ``SnapErrorMonitorMiddleware``.

    Events feed the 15-minute spike alert and the daily grouped digest email
    (see :mod:`snapadmin.monitoring`). Rows are purged automatically after
    ``SNAPADMIN_ERROR_RETENTION_DAYS`` by the digest task.
    """

    exception_class = models.CharField(
        max_length=255,
        verbose_name=_("Exception"),
        help_text=_("Exception class name, or HTTP<code> for a 5xx response without an exception."),
    )
    message = models.TextField(blank=True, verbose_name=_("Message"))
    path = models.CharField(max_length=500, blank=True, verbose_name=_("Path"))
    method = models.CharField(max_length=10, blank=True, verbose_name=_("Method"))
    status_code = models.PositiveIntegerField(default=500, verbose_name=_("Status Code"))
    fingerprint = models.CharField(
        max_length=64,
        db_index=True,
        blank=True,
        verbose_name=_("Fingerprint"),
        help_text=_("SHA-256 of exception class + path — groups repeats of the same error."),
    )
    traceback = models.TextField(blank=True, verbose_name=_("Traceback"))
    created_at = models.DateTimeField(
        auto_now_add=True, db_index=True, verbose_name=_("Occurred At")
    )

    class Meta:
        verbose_name = _("Error Event")
        verbose_name_plural = _("Error Events")
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"{self.exception_class} @ {self.path or '—'}"

    @staticmethod
    def fingerprint_for(exception_class: str, path: str) -> str:
        return hashlib.sha256(f"{exception_class}|{path}".encode("utf-8")).hexdigest()

    @classmethod
    def record(
        cls,
        *,
        exception_class: str,
        message: str = "",
        path: str = "",
        method: str = "",
        status_code: int = 500,
        traceback_text: str = "",
    ) -> "ErrorEvent":
        """Persist one event, truncating unbounded inputs to safe lengths."""
        return cls.objects.create(
            exception_class=exception_class[:255],
            message=message[:ERROR_MESSAGE_MAX_LENGTH],
            path=path[:500],
            method=method[:10],
            status_code=status_code,
            fingerprint=cls.fingerprint_for(exception_class[:255], path[:500]),
            traceback=traceback_text[:ERROR_TRACEBACK_MAX_LENGTH],
        )


class SnapadminAuditLog(models.Model):
    """An append-only record of one administrative create/update/delete.

    Written by :func:`snapadmin.audit.record_audit` for actions performed through
    a SnapAdmin-generated admin. Rows are **immutable**: ``save`` refuses to
    update a persisted row and ``delete`` refuses outright, so the trail cannot be
    edited or single-object-deleted through the ORM (the admin is read-only too).
    Retention pruning uses ``QuerySet.delete()``, which bypasses the instance
    guard by design; for defence against direct DB tampering, add a database
    trigger / append-only role on top.
    """

    class Action(models.TextChoices):
        CREATE = "create", _("Created")
        UPDATE = "update", _("Updated")
        DELETE = "delete", _("Deleted")

    action = models.CharField(
        max_length=16, choices=Action.choices, db_index=True, verbose_name=_("Action")
    )
    # actor keeps referential integrity but survives user deletion via actor_repr.
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
        verbose_name=_("Actor"),
    )
    actor_repr = models.CharField(max_length=255, blank=True, verbose_name=_("Actor (snapshot)"))
    ip_address = models.GenericIPAddressField(null=True, blank=True, verbose_name=_("IP Address"))
    user_agent = models.TextField(blank=True, verbose_name=_("User Agent"))
    content_type = models.ForeignKey(
        ContentType,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        verbose_name=_("Content Type"),
    )
    # app_label/model are snapshots so SIEM filtering survives content-type loss.
    app_label = models.CharField(
        max_length=100, blank=True, db_index=True, verbose_name=_("App Label")
    )
    model = models.CharField(max_length=100, blank=True, db_index=True, verbose_name=_("Model"))
    object_id = models.CharField(max_length=255, blank=True, verbose_name=_("Object ID"))
    object_repr = models.CharField(max_length=255, blank=True, verbose_name=_("Object"))
    changes = models.JSONField(
        null=True,
        blank=True,
        verbose_name=_("Changes"),
        help_text=_("Before/after field diff, if any."),
    )
    timestamp = models.DateTimeField(auto_now_add=True, db_index=True, verbose_name=_("Timestamp"))

    class Meta:
        verbose_name = _("Audit Log")
        verbose_name_plural = _("Audit Logs")
        ordering = ["-timestamp"]

    def __str__(self) -> str:
        # The change page's title and breadcrumb print this. With no viewer in
        # hand, a masked model's label is never part of it — see
        # snapadmin.masking.mask_object_repr.
        from snapadmin.masking import mask_object_repr

        label = mask_object_repr(self.app_label, self.model, self.object_id, self.object_repr)
        return f"{self.get_action_display()} {label} by {self.actor_repr or 'anonymous'}"

    def save(self, *args, **kwargs):
        # Append-only: a persisted row (pk already set) can never be re-saved.
        if self.pk is not None:
            raise ValidationError(_("Audit log entries are immutable and cannot be modified."))
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError(_("Audit log entries are immutable and cannot be deleted."))

    # GDPR retention (#RET2a). SnapadminAuditLog is deliberately not a SnapModel
    # and never registered (see the class docstring and snap_model()'s "no
    # retention purge" note) — registering it would also expose it through the
    # dynamic REST/GraphQL API and the offline cache, which is not what this
    # model is for. So it does not carry data_retention_days as a plain class
    # attribute the way SnapModel.purge_expired() reads one; instead it is read
    # live here, and snapadmin.tasks.purge_expired_data() calls this classmethod
    # directly (an explicit, additive call, not the apps.get_models() sweep).
    data_retention_field = "timestamp"

    @classmethod
    def data_retention_days(cls) -> int:
        """``SNAPADMIN_AUDIT_RETENTION_DAYS``, read live (not frozen at import time).

        Defaults to 365 — the value this setting has always documented, now
        actually enforced by an unattended purge instead of only by
        ``snapadmin_audit_export --purge``. Set to ``0`` or a negative number to
        disable automatic purging (the export command's own ``--purge`` still
        works, since it reads the same setting independently).
        """
        return int(get_setting("SNAPADMIN_AUDIT_RETENTION_DAYS", 365))

    @classmethod
    def purge_expired(cls, *, now=None, dry_run: bool = False) -> int:
        """Delete audit rows past :meth:`data_retention_days` (GDPR).

        Mirrors :meth:`SnapModel.purge_expired` for the one built-in model that
        is not a ``SnapModel``. ``QuerySet.delete()`` bypasses the append-only
        guard on :meth:`delete` by design — retention pruning is the one
        sanctioned way to remove a row, never a single-object delete.
        """
        retention_days = cls.data_retention_days()
        if retention_days <= 0:
            return 0
        now = now or timezone.now()
        cutoff = now - timedelta(days=retention_days)
        qs = cls.objects.filter(timestamp__lt=cutoff)
        if dry_run:
            return qs.count()
        count = qs.count()
        qs.delete()  # sanctioned bypass of the append-only guard — see above
        return count


# SnapJobBase, SnapExportJob, SnapReindexJob and SnapImportJob moved to
# snapadmin.jobs (#SIMPL1f) and are imported below, near the top of this
# file, alongside this module's other snapadmin.* imports — re-exported here
# so every existing ``from snapadmin.models import SnapExportJob`` etc. is
# unaffected. They stay part of this app's model state (Django resolves
# app_label from the containing app config, not the specific submodule), and
# this import runs while snapadmin.models is loading, which is when Django's
# app registry expects models to register.

# ===========================================================================
# Enums & Helpers
# ===========================================================================


class SnapModelAttributeEnum(str, Enum):
    """Names of ``SnapModel`` class attributes referenced by name elsewhere in the package."""

    ADMIN_OVERRIDES = "admin_overrides"


class SnapPurgeResult(int):
    """What :meth:`SnapModel.purge_expired` returns: the purged-row count, plus what was kept.

    An ``int`` subclass so every existing caller — arithmetic, ``== 3``,
    ``summary[label] = count`` — keeps working unchanged (#EXT2a).
    ``skipped_protected`` counts due rows left in place because a
    ``PROTECT``/``RESTRICT`` foreign key still points at them; they are retried
    on the next run, once whatever protects them is gone. Read it with
    ``getattr(result, "skipped_protected", 0)`` when the model may override
    ``purge_expired`` and return a plain ``int``.
    """

    skipped_protected: int

    def __new__(cls, purged: int, skipped_protected: int = 0) -> "SnapPurgeResult":
        result = super().__new__(cls, purged)
        result.skipped_protected = skipped_protected
        return result

    def __repr__(self) -> str:
        return f"SnapPurgeResult({int(self)}, skipped_protected={self.skipped_protected})"

    # int has no __str__ of its own (str() falls back to repr), so without this
    # an f-string or a log line would print the repr above instead of the number.
    def __str__(self) -> str:
        return int.__repr__(self)


class SnapPurgeError(Exception):
    """Raised when a GDPR purge cannot be fully applied across every storage layer.

    Typically means the primary database delete succeeded but a secondary
    store (e.g. the Elasticsearch mirror) could not be cleared — the caller
    must not treat the affected model as cleanly purged.
    """


# EsStorageMode, EsQuerySet, EsManager and SnapEsUnavailable moved to
# snapadmin.es (#SIMPL1f) and are imported below, near the top of this file,
# alongside this module's other snapadmin.* imports — re-exported here so
# every existing ``from snapadmin.models import EsManager`` etc. is unaffected.


class DjangoAdminClassAttributeEnum(str, Enum):
    """Names of ``ModelAdmin`` class attributes the generated admin writes onto."""

    FIELDS = "fields"
    FIELDSETS = "fieldsets"
    LIST_DISPLAY = "list_display"
    SEARCH_FIELDS = "search_fields"
    LIST_FILTER = "list_filter"
    AUTOCOMPLETE_FIELDS = "autocomplete_fields"
    MEDIA_CLASS = "Media"
    CSS_MEDIA = "css"
    JS_MEDIA = "js"
    ALL_MEDIA = "all"
    INLINES = "inlines"


@admin.display(description="ID")
def formatted_id(obj):
    """Changelist ``list_display`` column: an integer pk zero-padded to 6 digits with the
    leading zeros faded, any other pk type rendered verbatim."""
    pk = obj.pk
    # Only integer PKs get the zero-padded "000123" treatment. UUID/char/composite
    # PKs are rendered verbatim so the column never crashes on a non-int id.
    if isinstance(pk, int):
        raw = f"{pk:06d}"
        significant_start = next((i for i, ch in enumerate(raw) if ch != "0"), len(raw))
        leading = raw[:significant_start]
        number = raw[significant_start:] or "0"
        val = mark_safe(f'<span class="faded-zeros">{leading}</span>{number}')  # noqa: S308 - digits only
    else:
        # A char/UUID key is data, possibly user-supplied: escaped, never trusted
        # as markup (found by ruff's S308 audit, #QA1c).
        val = escape(str(pk))
    if globals().get("UNFOLD_INSTALLED", admin_gen.UNFOLD_INSTALLED):
        return [val, None, None]
    return val


class AdminFieldSets(NamedTuple):
    """:meth:`SnapModel.get_admin_fields`'s return shape (#ADM2b).

    A plain 5-tuple by construction, so existing positional unpacking,
    indexing and ``len()`` all keep working unchanged; new code can use the
    named members instead. Adding a sixth member remains a breaking change —
    the point of pinning this shape is that such a change is now announced
    (release notes, this docstring) rather than discovered as a silent
    ``ValueError`` at admin autodiscover.
    """

    form_fields: list[str]
    list_display: list[str]
    search_fields: list[str]
    list_filter: list[Any]
    autocomplete_fields: list[str]


# ===========================================================================
# Admin Mixin
# ===========================================================================


class PIIMaskingAdminMixin(_HiddenFieldsAdminMixin):
    """Masks configured PII fields in the admin for users without PII access.

    * **Changelist:** masked columns are swapped for request-bound display
      callables that obfuscate the value — thread-safe, since the request is
      passed into ``get_list_display``.
    * **Change form:** masked fields are dropped from the form for unprivileged
      users, so raw PII is never rendered in an editable input.
    * **Search, filters, lookups, date drill-down:** never match a masked field.
    * **Field guards:** ``api_field_permissions`` applies too — a field the viewer
      may not read is left out everywhere, one they may not write is read-only.

    Privileged users (superusers, ``snapadmin.view_raw_pii`` holders) see raw
    values in both views. Uses :mod:`snapadmin.masking`, so a field configured
    in ``SNAPADMIN_MASKING_RULES`` is obfuscated by its own rule here too.
    """

    def _snap_masked_fields(self) -> list[str]:
        from snapadmin.masking import get_masked_fields

        return get_masked_fields(self.model._meta.app_label, str(self.model._meta.model_name))

    def _snap_mask_column(self, field_name, user=None):
        from snapadmin.masking import mask_field

        opts = self.model._meta

        def column(obj):
            return mask_field(
                opts.app_label, opts.model_name, field_name, getattr(obj, field_name, None), user
            )

        # The model's own label, lazy translation intact — a title-cased field
        # name would relabel every masked column in every non-English admin
        # (#EXT2g). A masked name that is not a model field keeps the old label.
        try:
            label = opts.get_field(field_name).verbose_name
        except FieldDoesNotExist:
            label = field_name.replace("_", " ").title()
        column.short_description = label
        column.__name__ = f"masked_{field_name}"
        return column

    def get_list_display(self, request):
        from snapadmin.masking import user_can_view_pii

        display = list(super().get_list_display(request))
        masked = set(self._snap_masked_fields())
        if not masked or user_can_view_pii(request.user):
            return display
        return [
            self._snap_mask_column(name, request.user) if name in masked else name
            for name in display
        ]


class _SaveRowsRejected(Exception):
    """An inline's ``save_rows`` refused the rows: undo the whole change form."""

    def __init__(self, error: ValidationError, parent: tuple[Any, Any, bool]):
        super().__init__(error)
        self.error = error
        #: ``(model, key, existed before this request)`` of the parent row.
        self.parent = parent


def _remember_es_only(request, row: Any) -> None:
    """Keep the stored state of an ``ES_ONLY`` row about to be written: no database
    transaction covers it, so a refusing ``save_rows`` needs it to undo the write."""
    if not getattr(request, "_snap_may_undo", False):
        return
    if getattr(row, "es_storage_mode", None) != EsStorageMode.ES_ONLY:
        return
    before = request.__dict__.setdefault("_snap_es_only_before", {})
    for stored in type(row).es_mget([row.pk]).values():
        before.setdefault((type(row), str(row.pk)), stored)


def _resync_es(
    rows: list[tuple[Any, Any, bool]], es_only_before: dict[tuple[Any, str], Any] | None = None
) -> None:
    """Bring Elasticsearch back in line with a rolled-back save: a row that existed
    is indexed again (an ``ES_ONLY`` one from ``es_only_before``), the document of a
    new one is removed."""
    for model, pk, existed in rows:
        if not (registry.is_es_mirrored(model) and model._es_mirrors()):
            continue
        if not existed:
            model.delete_pks_from_es([pk])
        elif model.es_storage_mode != EsStorageMode.ES_ONLY:
            model.index_pks_in_es([pk])
        elif stored := (es_only_before or {}).get((model, str(pk))):
            try:
                stored.index_in_es()
            except SnapEsUnavailable as exc:
                logger.error(
                    "es_only_undo_failed", model=model.__name__, pk=str(pk), error=str(exc)
                )


class SnapSaveMixin:
    """``ModelAdmin`` mixin that writes an audit-trail entry on every admin save.

    Applied automatically to the admins :meth:`SnapModel.register_all_admins`
    generates. Add it to a hand-written ``ModelAdmin`` to get the same trail::

        class OrderAdmin(SnapSaveMixin, admin.ModelAdmin):
            ...

    A create records the initial field values; an edit records only what changed.

    It also adds the inlines of :func:`snapadmin.admin.register_inline`, and lets
    an inline save its rows itself with a ``save_rows(request, parent, changed,
    deleted)`` method.
    """

    def get_inlines(self, request, obj):
        declared = super().get_inlines(request, obj)
        extra = [i for i in registry.extra_inlines(self.model) if i not in declared]
        return [*declared, *extra] if extra else declared

    def get_formsets_with_inlines(self, request, obj=None):
        for formset, inline in super().get_formsets_with_inlines(request, obj):
            # save_formset() gets the formset only; this is how it finds the hook.
            formset._snap_inline = inline
            yield formset, inline

    def changeform_view(self, request, *args, **kwargs):
        try:
            return self._changeform_view_guarded(request, *args, **kwargs)
        except _SaveRowsRejected as rejected:
            # Raised through Django's transaction, so the parent is rolled back too.
            # Elasticsearch has no transaction: put its documents back by hand.
            _resync_es(
                [rejected.parent, *getattr(request, "_snap_saved_rows", ())],
                getattr(request, "_snap_es_only_before", None),
            )
            for message in rejected.error.messages:
                self.message_user(request, message, messages.ERROR)
            return HttpResponseRedirect(request.get_full_path())

    def _changeform_view_guarded(self, request, *args, **kwargs):
        view = super().changeform_view
        # The one view whose POST also writes the inlines' rows.
        inlines = [*self.inlines, *self.get_inlines(request, None)]
        written = [inline.model for inline in inlines]
        request._snap_may_undo = any(hasattr(inline, "save_rows") for inline in inlines)
        return self._report_es_failure(request, view, *args, also_writes=written, **kwargs)

    def delete_view(self, request, *args, **kwargs):
        view = super().delete_view
        return self._report_es_failure(request, view, *args, **kwargs)

    def changelist_view(self, request, *args, **kwargs):
        view = super().changelist_view
        return self._report_es_failure(request, view, *args, **kwargs)

    def history_view(self, request, *args, **kwargs):
        view = super().history_view
        return self._report_es_failure(request, view, *args, **kwargs)

    def _report_es_failure(self, request, view, *args, also_writes=(), **kwargs):
        """Run an admin view; Elasticsearch failing becomes an error message,
        never a success one or a 500.

        Only where an ``ES_ONLY`` model is involved — every other admin's view is
        called as it is. A write runs in a transaction, which takes the admin's
        own log entries back with it; a failed read leads to the admin index.
        """
        model = self.model
        es_only = getattr(model, "es_storage_mode", None) == EsStorageMode.ES_ONLY
        writing = request.method == "POST"
        if not es_only and not (
            writing
            and any(
                getattr(other, "es_storage_mode", None) == EsStorageMode.ES_ONLY
                for other in also_writes
            )
        ):
            return view(request, *args, **kwargs)
        try:
            if not writing:
                return view(request, *args, **kwargs)
            with transaction.atomic(using=router.db_for_write(model)):
                return view(request, *args, **kwargs)
        except SnapEsUnavailable as exc:
            event = "admin_es_write_failed" if writing else "admin_es_read_failed"
            logger.warning(event, model=model.__name__, error=str(exc))
            message = (
                _("The storage backend is unavailable. The change was not saved.")
                if writing
                else _("The storage backend is unavailable.")
            )
            self.message_user(request, message, messages.ERROR)
            # The index reads no ES_ONLY row, so a failed read cannot loop.
            target = (
                request.get_full_path() if writing else reverse(f"{self.admin_site.name}:index")
            )
            return HttpResponseRedirect(target)

    def _stamp_tenant(self, obj) -> None:
        """Force a tenant-scoped model's tenant column to this request's bound
        tenant on create (#FUT1b).

        The generated admin form never exposes the tenant column (it carries
        no Snap field ``show_in_form`` flag — see ``get_admin_fields()`` —
        by design, the same reasoning as the REST/GraphQL write paths:
        assignment is server-side only), so nothing else would ever set it.
        Refuses the save outright when no tenant is bound rather than
        silently creating a row nobody can ever see again — the row would
        otherwise carry an empty tenant value that matches no tenant's
        filter, an orphan indistinguishable from a bug.

        Under the all-tenants binding (an operator working across tenants) the
        tenant the form names is kept — the generated add form exposes the
        field, required, for exactly that binding (#EXT3q); with none named
        the save is still refused.
        """
        from django.core.exceptions import PermissionDenied

        from snapadmin.tenancy import (
            ALL_TENANTS,
            _tenant_attname,
            get_current_tenant,
            is_tenant_scoped,
        )

        model = type(obj)
        if not is_tenant_scoped(model):
            return
        current = get_current_tenant()
        attname = _tenant_attname(model)
        if current is ALL_TENANTS:
            if getattr(obj, attname, None) in (None, ""):
                raise PermissionDenied(
                    f"{model._meta.label} is tenant-scoped and this request is bound to all "
                    "tenants — name the tenant the new row belongs to."
                )
            return
        if current is None:
            raise PermissionDenied(
                f"No tenant is bound to this request — {model._meta.label} is "
                "tenant-scoped and refuses to create a row with no tenant assigned."
            )
        # The column, not the field name: a ForeignKey tenant field takes a model
        # instance under its name and the raw tenant value only under its attname.
        setattr(obj, attname, current)

    def save_model(self, request, obj, form, change):
        if not change:
            self._stamp_tenant(obj)
            super().save_model(request, obj, form, change)
            # Audit trail: snapshot the created field values.
            from snapadmin import audit

            created = {
                name: audit.change_entry(
                    type(obj),
                    name,
                    None,
                    audit.relation_value(type(obj), name, form.cleaned_data.get(name)),
                )
                for name in form.cleaned_data
            }
            audit.record_audit(request, audit.CREATE, obj, created or None)
            return
        from snapadmin import audit

        _remember_es_only(request, obj)

        change_lines = []
        changes = {}
        for field_name in form.changed_data:
            # Both sides in one shape first: a relation's initial value is a key
            # and its cleaned value a row (or a list and a queryset), which would
            # otherwise always compare unequal and record two different formats.
            # Keys, not labels — see audit.relation_value for why.
            old_val = audit.relation_value(self.model, field_name, form.initial.get(field_name))
            new_val = audit.relation_value(
                self.model, field_name, form.cleaned_data.get(field_name)
            )
            if old_val != new_val:
                change_lines.append(self._history_line(self.model, field_name, old_val, new_val))
                changes[field_name] = audit.change_entry(self.model, field_name, old_val, new_val)
        super().save_model(request, obj, form, change)
        if change_lines:
            LogEntry.objects.log_actions(
                user_id=request.user.id,
                queryset=[obj],
                action_flag=CHANGE,
                change_message="\n".join(change_lines),
                single_object=True,
            )
            # Remember we already wrote a granular "field: old -> new" entry for
            # this object so log_change() can suppress Django's generic duplicate.
            request._snap_logged_change = True
        if changes:
            audit.record_audit(request, audit.UPDATE, obj, changes)

    def delete_model(self, request, obj):
        # Capture the object before it is gone.
        from snapadmin import audit

        audit.record_audit(request, audit.DELETE, obj, None)
        super().delete_model(request, obj)

    def delete_queryset(self, request, queryset):
        # Bulk "delete selected" admin action — audit each row before deletion.
        from snapadmin import audit

        for obj in queryset:
            audit.record_audit(request, audit.DELETE, obj, None)
        super().delete_queryset(request, queryset)

    def log_change(self, request, obj, message):
        # Django's admin writes its own generic "Changed X." LogEntry after
        # save_model/save_related. When our save_model already logged the detailed
        # "field: old -> new" entry, that generic row is a duplicate (same object,
        # timestamp and user) — skip it. Otherwise fall back to the default entry
        # so changes we don't diff (e.g. M2M-only edits) still appear in history.
        if getattr(request, "_snap_logged_change", False):
            return None
        return super().log_change(request, obj, message)

    @staticmethod
    def _history_line(model, field_name: str, old, new) -> str:
        """One "field: 'old' -> 'new'" line of Django's admin history message.

        That message is a second copy of the diff and is shown in the admin's
        history view, so it gets the same redaction as the SnapAdmin trail:
        stored text, shown to anyone who may view the object, has no viewer to
        decide for, so a masked field is always masked here (the SnapAdmin trail
        keeps the raw diff and masks it per viewer when it is read).
        """
        from snapadmin import audit
        from snapadmin.masking import get_masked_fields, mask_field

        verbose = _(model._meta.get_field(field_name).verbose_name)
        if audit.field_is_encrypted(model, field_name):
            return f"{verbose}: {audit.REDACTED} -> {audit.REDACTED}"
        app_label, model_name = model._meta.app_label, model._meta.model_name or ""
        old_text, new_text = (audit.log_text(side) for side in (old, new))
        if field_name in get_masked_fields(app_label, model_name):
            old_text, new_text = (
                mask_field(app_label, model_name, field_name, side) for side in (old_text, new_text)
            )
        return f"{verbose}: '{old_text}' -> '{new_text}'"

    def save_related(self, request, form, formsets, change):
        from snapadmin import audit

        for formset in formsets:
            if not formset.has_changed():
                continue
            for related_form in formset.forms:
                try:
                    instance = related_form.instance
                    if not (instance.pk and related_form.has_changed()):
                        continue
                    # A row ticked for deletion: its edits are never saved.
                    if "DELETE" in related_form.changed_data:
                        continue
                    model = type(instance)
                    change_lines = []
                    for field_name in related_form.changed_data:
                        old_val, new_val = (
                            audit.relation_value(model, field_name, side.get(field_name))
                            for side in (related_form.initial, related_form.cleaned_data)
                        )
                        if old_val != new_val:
                            change_lines.append(
                                self._history_line(model, field_name, old_val, new_val)
                            )
                    if change_lines:
                        LogEntry.objects.log_actions(
                            user_id=request.user.id,
                            queryset=[instance],
                            action_flag=CHANGE,
                            change_message="\n".join(change_lines),
                            single_object=True,
                        )
                except Exception as exc:
                    # Django's own history entry is a courtesy next to the audit
                    # trail; failing to write it must not fail the save.
                    logger.warning(
                        "admin_log_entry_failed", model=type(instance).__name__, error=str(exc)
                    )
        super().save_related(request, form, formsets, change)

    def save_formset(self, request, form, formset, change):
        """Save an inline formset through the same guards as the parent row (#EXT3c).

        Django saves inline children straight from the formset, never through
        :meth:`save_model` — so a tenant-scoped child created inline used to get
        no tenant (an orphan the default-deny scoping hides from everyone) and
        no audit entry. Each new child is stamped exactly like a parent create
        (refused with no tenant bound), and every child created, changed or
        deleted inline gets its own audit row, with the same diff shape the
        parent's would have.
        """
        from snapadmin import audit

        instances = formset.save(commit=False)
        forms_by_instance = {id(inline_form.instance): inline_form for inline_form in formset.forms}
        save_rows = getattr(getattr(formset, "_snap_inline", None), "save_rows", None)

        created = []
        if save_rows is None:
            saved = request.__dict__.setdefault("_snap_saved_rows", [])
            for deleted in formset.deleted_objects:
                audit.record_audit(request, audit.DELETE, deleted, None)
                saved.append((type(deleted), deleted.pk, True))
                _remember_es_only(request, deleted)
                deleted.delete()

            for instance in instances:
                if instance._state.adding:
                    self._stamp_tenant(instance)
                    created.append(instance)
                existed = not instance._state.adding
                if existed:
                    _remember_es_only(request, instance)
                instance.save()
                saved.append((type(instance), instance.pk, existed))
            formset.save_m2m()
        elif instances or formset.deleted_objects:
            for instance in instances:
                # A hook gets instances only; many-to-many values live on the form.
                instance.snap_form_data = forms_by_instance[id(instance)].cleaned_data
                if instance._state.adding:
                    self._stamp_tenant(instance)
                    created.append(instance)
            # delete() clears the key, and the audit row is written afterwards.
            doomed = [copy.copy(deleted) for deleted in formset.deleted_objects]
            try:
                save_rows(request, formset.instance, instances, list(formset.deleted_objects))
            except ValidationError as exc:
                parent = formset.instance
                raise _SaveRowsRejected(exc, (type(parent), parent.pk, change)) from exc
            for deleted in doomed:
                audit.record_audit(request, audit.DELETE, deleted, None)

        for instance in created:
            inline_form = forms_by_instance.get(id(instance))
            values = getattr(inline_form, "cleaned_data", {}) or {}
            fields = {field.name for field in type(instance)._meta.concrete_fields}
            audit.record_audit(
                request,
                audit.CREATE,
                instance,
                {
                    name: audit.change_entry(
                        type(instance),
                        name,
                        None,
                        audit.relation_value(type(instance), name, values.get(name)),
                    )
                    for name in values
                    if name in fields
                }
                or None,
            )
        # Django lists a child here only when its form changed, with the changed
        # field names — relation sides are reduced to keys for the record only.
        for instance, changed_names in formset.changed_objects:
            inline_form = forms_by_instance.get(id(instance))
            initial = getattr(inline_form, "initial", {}) or {}
            values = getattr(inline_form, "cleaned_data", {}) or {}
            model = type(instance)
            audit.record_audit(
                request,
                audit.UPDATE,
                instance,
                {
                    name: audit.change_entry(
                        model,
                        name,
                        audit.relation_value(model, name, initial.get(name)),
                        audit.relation_value(model, name, values.get(name)),
                    )
                    for name in changed_names
                },
            )


# ===========================================================================
# Base SnapModel
# ===========================================================================


class SnapModel(AdminGenMixin, EsMirrorMixin):
    """Abstract base model that generates the admin, the API and the search mapping.

    Subclass it instead of ``django.db.models.Model`` and declare ``Snap*Field``
    fields; the class attributes below then decide what SnapAdmin builds from them::

        from snapadmin import fields as snap, models as snap_models

        class Product(snap_models.SnapModel):
            name  = snap.SnapCharField(max_length=200, searchable=True)
            price = snap.SnapDecimalField(max_digits=10, decimal_places=2, filterable=True)

            api_write_fields = ["name", "price"]   # everything else is read-only via the API

    One call in ``admin.py`` registers every subclass in the project::

        SnapModel.register_all_admins()

    The model is abstract and adds no columns of its own, so subclassing it costs
    no migration. The attributes are grouped as:

    * **Admin** — ``admin_enabled``, ``admin_tabs``,
      ``snap_inlines``, ``admin_mixins`` (compose with third-party ``ModelAdmin``
      classes rather than replacing them), ``js_admin_files``/``css_admin_files``.
    * **API** — ``api_exclude_fields`` (never leaves the server),
      ``api_write_fields`` (mass-assignment allowlist), ``api_read_only`` /
      ``api_http_method_names`` (HTTP-method policy), ``api_filter_lookups`` /
      ``api_default_text_lookups`` / ``api_json_filters`` (generated query filters).
    * **Elasticsearch** — ``es_index_enabled``, ``es_storage_mode``,
      ``es_index_name``, ``es_mapping``.
    * **Compliance** — ``data_retention_days``/``data_retention_date_field``/
      ``data_retention_files`` for the GDPR purge.

    Each attribute is documented inline where it is declared below, and in full at
    https://drofji.github.io/django-snapadmin/#snap-model.
    """

    admin_enabled = True
    # A model the admin only shows (#EXT3p) — rows the application writes, a log.
    # True refuses add, change and delete for everyone; a collection of "add",
    # "change", "delete" refuses those only (a mixin in admin_mixins may still
    # grant one back). With "change" blocked the change page is read-only; with
    # "add" blocked too it shows every field when none carries show_in_form, and
    # snapadmin.W015 skips the model. An invalid value blocks all three
    # (snapadmin.E035). Admin only: the REST API has api_read_only.
    admin_read_only: bool | Collection[str] = False

    #: The ``purpose`` values :meth:`snap_background_context` is called with.
    BACKGROUND_PURPOSES: tuple[str, ...] = ("retention", "reindex", "subject_request")

    @classmethod
    def snap_background_context(cls, purpose: str) -> AbstractContextManager[None]:
        """The context a cross-tenant background job reads this model's rows in (#EXT3r).

        Entered by the retention purge (``purpose="retention"``), the
        Elasticsearch reindex (``"reindex"``) and the GDPR subject request
        (``"subject_request"``) — each of which must see every tenant's rows.
        The default binds :func:`~snapadmin.tenancy.use_all_tenants`, which is
        all SnapAdmin's own tenant scoping needs. Override it when the model's
        rows sit behind a tenancy of the project's own — a manager that refuses
        to run without its context, or PostgreSQL row-level security. On a
        ``tenant_scoped`` model SnapAdmin enters ``use_all_tenants()`` around the
        override itself, so the override returns only the project's part::

            @classmethod
            def snap_background_context(cls, purpose):
                return my_tenancy.cross_tenant(reason=f"snapadmin:{purpose}")
        """
        from snapadmin.tenancy import use_all_tenants

        return use_all_tenants()

    js_admin_files = []
    css_admin_files = []
    # Attributes/methods merged onto the generated ModelAdmin last, so they
    # always win over everything register_admin() itself produces (#ADM2a) —
    # e.g. {"list_per_page": 25} or a project's own get_readonly_fields.
    admin_overrides = {}
    snap_inlines = []
    # Whether the changelist shows the primary-key column first. ``None`` (the
    # default) shows it for integer keys only — a UUID is noise in a list; True
    # or False overrides that either way (#EXT2g).
    admin_list_display_pk: bool | None = None
    # Ecosystem compatibility: extra ModelAdmin base classes prepended
    # to the auto-generated admin, so third-party admin mixins compose with
    # SnapAdmin's config instead of replacing it — e.g.
    #   admin_mixins = [ImportExportModelAdmin]         # django-import-export
    #   admin_mixins = [reversion.admin.VersionAdmin]   # django-reversion
    #   admin_mixins = [SimpleHistoryAdmin]             # django-simple-history
    #   admin_mixins = [GuardedModelAdmin]              # django-guardian
    # Set admin_enabled = False instead to let a package fully own the admin.
    admin_mixins = []

    objects = EsManager()

    # Unfold specific
    compressed_fields = False
    warn_unsaved_form = True
    list_filter_submit = True
    admin_tabs = []

    # API field exposure control. Field names listed here are excluded from the
    # auto-generated REST serializer, the GraphQL object type and the
    # /api/models/schema/ introspection — use it for columns that must never
    # leave the server (internal notes, cost prices, soft-delete flags, …).
    # The admin is unaffected.
    api_exclude_fields: list[str] = []

    # API write allowlist. When set to a list, only the named fields accept a
    # client-supplied value on REST create/update — every other field becomes
    # read-only through the API (it may still be returned in responses, unless
    # also listed in api_exclude_fields). Use it to stop mass-assignment on
    # fields that must only ever change server-side (status flags, ownership
    # FKs, computed/internal columns). Left as None (the default), every
    # non-excluded field stays writable — a snapadmin.W004 system check warns
    # about this so the tradeoff is a deliberate choice, not an oversight.
    api_write_fields: list[str] | None = None

    # Per-model REST HTTP-method policy for the dynamic model API. By default a
    # SnapModel exposes full CRUD (list/retrieve/create/update/destroy). Two knobs
    # narrow that per model, without re-mounting routes:
    #
    #   api_read_only = True   -> only the safe read methods (GET/HEAD/OPTIONS) are
    #       allowed; POST/PUT/PATCH/DELETE answer 405 (no blank-row insert). For an
    #       import-only / reference table served read-only over the API.
    #   api_http_method_names  -> an explicit lowercase allowlist mirroring DRF's
    #       http_method_names, e.g. ["get", "post"]. HEAD and OPTIONS are always
    #       included. Takes precedence over api_read_only when both are set.
    #
    # Both default to today's full CRUD. A snapadmin.W007 system check flags a model
    # that is field-read-only (api_write_fields = []) yet still write-exposed,
    # nudging toward api_read_only.
    api_read_only: bool = False
    api_http_method_names: list[str] | None = None

    # Per-model override for the auto-generated REST API filters (see
    # snapadmin.api.filters). By default every text-type field (CharField,
    # TextField, EmailField, URLField, SlugField) exposes exact/icontains/
    # startswith/in lookups, with the bare ``?field=value`` query parameter
    # performing an *exact* match — index-usable, unlike the previous default
    # of an implicit substring (icontains) match on every text field, which
    # could not use an index and matched unrelated superstrings. Substring
    # search stays available via the explicit ``?field__icontains=value``
    # suffix. Set a field's lookup list here to widen or narrow that default
    # for one field on one model, e.g.
    #   api_filter_lookups = {"name": ["exact", "icontains"]}
    # Left as None (the default), every text field uses the model/project/library
    # default lookup set (see api_default_text_lookups below).
    api_filter_lookups: dict[str, list[str]] | None = None

    # Model-wide default lookup set for *every* text field, applied to any field
    # not named in api_filter_lookups. Use it to change the posture for a whole
    # model at once instead of enumerating each column — e.g. drop the
    # non-indexable ``icontains`` on a large table:
    #   api_default_text_lookups = ["exact", "startswith", "in"]
    # Precedence (first non-None wins): per-field api_filter_lookups → this
    # attribute → the project-wide SNAPADMIN_API_TEXT_LOOKUPS setting → the
    # library default (exact/icontains/startswith/in). Left as None (the default),
    # the project setting or library default applies.
    api_default_text_lookups: list[str] | None = None

    # Auto-generated REST API filters for JSON columns. JSONField gets no filter
    # by default — declare which key-paths within which JSON field are filterable
    # and the dynamic API exposes each as a `<json_field>__<key_path>` query param
    # (dots in the key-path become double underscores), e.g.:
    #   api_json_filters = {"payload": ["a.b", "a.c"]}
    # exposes ?payload__a__b=value and ?payload__a__c=value. A match covers both a
    # scalar value equal to `value` and, when the JSON value at that path is a
    # list, list-membership (does the list contain `value`). JSON columns carry no
    # index, so these filters always run as a full table scan — for filtering at
    # scale on large tables, use SnapModel.es_search() (Elasticsearch integration)
    # instead. Left as None (the default), no JSON key-path filters are exposed.
    api_json_filters: dict[str, list[str]] | None = None

    # GDPR data retention
    # Set data_retention_days to a positive integer to enable automatic deletion of old records.
    # Records older than this many days (measured on data_retention_field) will be removed.
    data_retention_days: int | None = None
    data_retention_field: str = "created_at"
    # Per-row retention (#EXT1o). Name a Date/DateTimeField holding *this row's
    # own* expiry instant — a delete_at an upstream supplier sets per record —
    # and the purge deletes a row once that moment has passed, instead of
    # measuring an age off one model-wide window. The two combine, with the
    # more specific rule winning:
    #
    #   date set, in the past    -> purged, whatever data_retention_days says
    #   date set, in the future  -> kept, even if older than data_retention_days
    #   date NULL                -> falls back to data_retention_days measured on
    #                               data_retention_field; never purged when that
    #                               is unset, so "no expiry declared" means "keep"
    #
    # Set it alone (data_retention_days left None) for a table where every row
    # carries its own deadline and there is no house rule at all. None (the
    # default) leaves retention exactly as it was.
    data_retention_date_field: str | None = None
    # Storage-backed field names (SnapFileField / SnapImageField) whose files are
    # deleted alongside an expiring row, so a purged row never leaves an orphaned
    # file behind on disk — see purge_expired()'s "files before rows" ordering
    # and the shared-file skip rule documented there. None (the default) purges
    # rows only, exactly today's behaviour.
    data_retention_files: list[str] | None = None

    # Object history (snapadmin.history): a snapshot after every change, with
    # restore. history_retention_days None uses SNAPADMIN_HISTORY_RETENTION_DAYS;
    # encrypted fields and history_exclude_fields are never stored.
    track_history: bool = False
    history_retention_days: int | None = None
    history_exclude_fields: Sequence[str] = ()

    # Declared aggregate reports (snapadmin.reports): a list of Report objects,
    # shown on the admin's reports page and served by the REST API.
    snap_reports: Sequence[Any] = ()

    # Multi-tenancy (#FUT1). Set tenant_scoped = True and add a tenant column
    # (snapadmin.tenancy.tenant_field()) to opt this model into row-level
    # tenant isolation. Once set, every generated surface — the admin, the
    # REST/GraphQL APIs, Elasticsearch routing, exports, imports, the offline
    # cache — requires a bound tenant context (snapadmin.tenancy.use_tenant())
    # to see or write any row; with none bound, every read returns empty and
    # every write is refused, never "every row" (default-deny). Isolation is
    # *logical*, not physical — one query path that bypasses the manager still
    # leaks; see SECURITY.md. False (the default) leaves a model exactly as
    # before: tenant scoping is opt-in, never retrofitted onto an existing
    # project's models. See snapadmin.tenancy for the full mechanism.
    tenant_scoped: bool = False
    # Name of the tenant column, resolved through get_model_meta() the same
    # way every other name here is — so a decorated plain model, or a project
    # setting, can override it too. None (the default) resolves to "tenant_id".
    tenant_field: str | None = None

    # Database sharding (#SHARD1e). Set shard_key to opt this model into
    # snapadmin.sharding's SnapAdminRouter — a model that never sets it (the
    # default) is entirely untouched, exactly like tenant_scoped above, and
    # resolved the same way (get_model_meta(), so a @snap_model()-decorated
    # plain model carries the same keyword). A string names the field the
    # router shards by (shard_key = "user_id"); True uses the project-wide
    # default (SNAPADMIN_SHARDING['SHARD_KEY'], itself defaulting to "id").
    # Inert unless SNAPADMIN_SHARDING['ENABLED'] is also True. See
    # snapadmin.sharding for the full mechanism.
    shard_key: str | bool | None = None

    # Offline mode
    # Set offline_mode = True to enable client-side caching (IndexedDB) of this model's
    # admin list view. When the browser loses connectivity, a red offline banner appears
    # and the last cached rows are shown; the cache is refreshed and queued changes are
    # synced automatically once the connection is restored.
    offline_mode: bool = False

    # How many of the most-recent rows (ordered by -pk) to prefetch and cache for
    # offline viewing. The offline-data endpoint clamps any client-supplied ?limit=
    # to this value and uses it as the default. Raise it for models you want fully
    # browsable offline; lower it on very wide rows to keep IndexedDB small.
    offline_cache_limit: int = 100

    # Large-dataset / performance tuning
    # These map straight onto Django admin's list-view knobs. The defaults match
    # Django's own, but SnapModel also auto-derives `list_select_related` from the
    # ForeignKey columns shown in the list view (see register_admin) so related
    # columns never trigger N+1 queries — no manual configuration required.
    #
    # list_per_page         — rows per page in the admin list view.
    # list_max_show_all     — cap for the "Show all" link (guards huge tables).
    # show_full_result_count — when False, the admin skips the second, unfiltered
    #   COUNT(*) it normally runs to display "X total"; on multi-million-row tables
    #   that full count is the single most expensive query, so disable it there.
    list_per_page: int = 100
    list_max_show_all: int = 200
    show_full_result_count: bool = True

    class Meta:
        abstract = True
        ordering = ["-pk"]

    def __init_subclass__(cls, **kwargs: Any) -> None:
        """Enter every subclass into the SnapAdmin registry as it is declared.

        Runs inside ``ModelBase.__new__``, *before* Django attaches ``_meta``, so
        it may only record the class itself — no field or ``Meta`` inspection.
        Abstract intermediate bases are registered alongside concrete models,
        which is what the ``issubclass`` test this replaces already matched;
        ``apps.get_models()`` filters the abstract ones out at every call site.
        """
        super().__init_subclass__(**kwargs)
        register(cls)

    @classmethod
    def is_concrete_subclass(cls, model: type) -> bool:
        """Whether ``model`` is a SnapAdmin model (a ``SnapModel`` subclass, not the base).

        Kept as the historical name and signature; the answer now comes from
        :mod:`snapadmin.registry`, which ``__init_subclass__`` populates.
        """
        return is_registered(model)

    def api_can_delete(self, request) -> bool:
        """Per-object deletion veto for the REST API (default: allow).

        Consulted by the dynamic model API's ``DELETE`` handler *after* the
        normal model permission check. Override on a model to forbid deleting
        specific objects without re-mounting the API routes — e.g. protect
        superusers or "system" rows::

            class Account(SnapModel):
                def api_can_delete(self, request) -> bool:
                    return not self.is_system

        Returning ``False`` makes the endpoint respond ``403 Forbidden``. A
        project-wide guard can also be configured with the
        ``SNAPADMIN_API_DELETE_GUARD`` setting (a dotted path to a
        ``Callable[[request, obj], bool]``); both must allow the delete.
        """
        return True

    @classmethod
    def _es_manager(cls) -> Any:
        return cls.objects

    @classmethod
    def _es_fallback_search_fields(cls) -> list[str]:
        return cls.get_admin_fields().search_fields

    def save(self, *args, **kwargs):
        kwargs = self._include_blind_index_columns(**kwargs)
        super().save(*args, **kwargs)

    def _include_blind_index_columns(self, **kwargs) -> dict:
        """Add each encrypted field's ``<field>_bi`` sibling to ``update_fields``.

        ``save(update_fields=["ssn"])`` writes exactly the columns it was given,
        so without this the ciphertext moves and its blind index does not — and
        the row silently stops being findable by its own value, which is the
        invisible-data failure the whole lookup guard exists to prevent. The
        index is derived from the field it indexes, so a caller updating the
        field always means the index too; there is no case where they diverge
        on purpose.

        Only touches the call when ``update_fields`` was actually passed: a
        plain ``save()`` already writes every column.
        """
        update_fields = kwargs.get("update_fields")
        if not update_fields:
            return kwargs
        named = set(update_fields)
        siblings = {
            field.blind_index_name
            for field in self._meta.get_fields()
            if getattr(field, "is_snap_encrypted", False)
            and getattr(field, "blind_index_name", None)
            and field.name in named
        }
        if siblings:
            kwargs["update_fields"] = [*update_fields, *sorted(siblings - named)]
        return kwargs

    def delete(self, *args, **kwargs):
        super().delete(*args, **kwargs)

    # The purge itself lives in snapadmin.retention, shared with plain
    # ``@snap_model`` models. These stay as overridable delegates, and the
    # functions call each other back through ``cls``.

    @classmethod
    def _retention_rules(cls) -> tuple[int | None, str, str | None]:
        """See :func:`snapadmin.retention.retention_rules`."""
        return retention.retention_rules(cls)

    @classmethod
    def _retention_filter(cls, now, retention_days, retention_field, date_field):
        """See :func:`snapadmin.retention.retention_filter`."""
        return retention.retention_filter(now, retention_days, retention_field, date_field)

    @staticmethod
    def _retention_es_query(now, retention_days, retention_field, date_field) -> dict:
        """See :func:`snapadmin.retention.retention_es_query`."""
        return retention.retention_es_query(now, retention_days, retention_field, date_field)

    @classmethod
    def _purge_expired_es_only(
        cls, now, retention_days, retention_field, date_field, dry_run: bool
    ) -> int:
        """See :func:`snapadmin.retention.purge_expired_es_only`."""
        return retention.purge_expired_es_only(
            cls, now, retention_days, retention_field, date_field, dry_run
        )

    @classmethod
    def _purge_expired_files(cls, qs, purging_pks: set) -> None:
        """See :func:`snapadmin.retention.purge_expired_files`."""
        retention.purge_expired_files(cls, qs, purging_pks)

    @classmethod
    def purge_expired(cls, *, now=None, dry_run: bool = False) -> SnapPurgeResult:
        """Delete records past this model's retention rules (GDPR).

        Two rules, either or both configured — see :func:`~snapadmin.retention.retention_filter`
        for how they combine. ``data_retention_days`` is the model-wide window,
        an age measured on ``data_retention_field``;
        :attr:`data_retention_date_field` is a per-row deadline, a column each
        row carries its own expiry in. Expired rows go from **every** storage
        layer the model uses:

        * ``DB_ONLY`` — bulk delete from the database.
        * ``DUAL``    — bulk delete from the database **and** the ES mirror.
        * ``ES_ONLY`` — delete the matching documents from Elasticsearch.

        When :attr:`data_retention_files` names storage-backed fields, their
        files are deleted **before** the rows — see :func:`~snapadmin.retention.purge_expired_files`
        for the shared-file and failure rules. ``ES_ONLY`` models never carry
        files (see the attribute's docstring: no DB table means no field to
        read a path from), so the file pass only runs for ``DB_ONLY``/``DUAL``.

        A due row that a ``PROTECT``/``RESTRICT`` foreign key still references
        (a tree whose parent is due before its children) is **kept**, not
        allowed to abort the whole model's purge: everything else goes, a due
        subtree goes leaves first, and the kept rows are retried on the next
        run. Their files are kept with them (see :meth:`_delete_expired_rows`).

        Returns a :class:`SnapPurgeResult` — an ``int``, the number of records
        purged (or that *would* be purged when ``dry_run=True``), whose
        ``skipped_protected`` attribute counts the due rows kept for that
        reason; ``0`` when retention is not configured. The
        count always reflects this model's own rows, never the cascade-inflated
        total that ``QuerySet.delete()`` reports when related rows are removed
        via ``on_delete=CASCADE``. ``dry_run=True`` touches nothing — no file is
        deleted and no row is counted as skipped — it only counts rows.

        For ``DUAL`` mode, raises :class:`SnapPurgeError` if the database delete
        succeeds but the Elasticsearch mirror cannot be cleared — the caller
        must not report that model as fully purged in that case. There is no
        two-phase commit across the DB and ES; the DB delete has already
        happened by the time this is raised, which is a known limitation of
        purging across heterogeneous stores.
        """
        return retention.purge_expired(cls, now=now, dry_run=dry_run)

    @classmethod
    def _delete_expired_rows(cls, qs, purging_pks: set) -> tuple[set, set]:
        """See :func:`snapadmin.retention.delete_expired_rows`."""
        return retention.delete_expired_rows(cls, qs, purging_pks)

    # ------------------------------------------------------------------
    # Human-readable representation
    # ------------------------------------------------------------------

    def __str__(self):
        for attr in ["name", "alias"]:
            val = getattr(self, attr, None)
            if val:
                return str(val)
        for pair in [("first_name", "last_name"), ("firstname", "lastname")]:
            first, last = getattr(self, pair[0], None), getattr(self, pair[1], None)
            if first and last:
                return f"{last}, {first}"
        return super().__str__()

    # get_admin_fields(), get_admin_media(), register_admin() and
    # register_all_admins() moved to snapadmin.admin_gen's AdminGenMixin
    # (#SIMPL1f) — SnapModel inherits it below, so every one of these stays
    # reachable exactly as before (SnapModel.get_admin_fields, an instance's
    # .register_admin(), etc.).


def _retention_configured(model: type) -> bool:
    """Whether ``model`` declares any retention rule at all.

    One definition for every caller that has to decide "does this model get
    swept?" — the Celery task, the management command and ``snapadmin.W012``
    all ask exactly this, and answering it in three places is how a second rule
    ends up honoured by two of them. A per-row ``data_retention_date_field``
    counts on its own: a table where every row carries its own deadline needs
    no model-wide window, and skipping it for lack of one would leave it
    growing forever. A plain model counts only with its own ``@snap_model``
    retention keywords (:func:`snapadmin.retention.is_configured`).
    """
    return retention.is_configured(model)


# ===========================================================================
# Keeping the Elasticsearch mirror in step with deletes that bypass delete()
# ===========================================================================

#: Identifies the ``post_delete`` connection below, so re-running
#: :func:`connect_es_delete_receivers` (a second ``AppConfig.ready()`` under
#: autoreload, a project wiring a model declared after startup) updates the one
#: connection instead of stacking a second copy of it.
_ES_DELETE_DISPATCH_UID = "snapadmin.es_mirror_delete"


def _clear_es_mirror_on_delete(sender, instance, **kwargs) -> None:
    """``post_delete`` receiver: drop the deleted row's Elasticsearch document.

    ``SnapModel.delete()`` syncs ES itself, but nothing that bypasses it does:
    a ``QuerySet.delete()`` is one bulk SQL DELETE, and a row removed by an
    ``on_delete=CASCADE`` sweep is never handed to ``Model.delete()`` either.
    Both used to leave the document behind, so the index kept returning rows
    that no longer existed. This closes that hole for code that does not know
    ES is in the picture — which is the point: the alternative (remember to
    call :meth:`SnapModel.delete_pks_from_es` at every bulk-delete site) only
    protects the sites someone remembered.

    It costs one ``es.delete()`` round trip per deleted row, and connecting it
    also opts the model out of Django's fast-delete optimisation (the collector
    must materialise the rows to send the signal). That is why it is connected
    only for models that actually mirror to ES, and why a caller deleting a
    large number of rows should prefer the bulk helper inside
    :func:`suppress_es_delete_receiver`.
    """
    if getattr(_es_delete_state, "suppressed", False):
        return
    if getattr(instance, "_snap_es_mirror_cleared", False):
        return  # SnapModel.delete() already cleared it for this row
    instance.delete_from_es()


def connect_es_delete_receivers() -> None:
    """Wire :func:`_clear_es_mirror_on_delete` up for every mirrored model.

    Called from ``SnapAdminConfig.ready()``. Connects per model rather than
    globally (``sender=None``) on purpose: a signal receiver registered for
    *every* model would disable Django's fast-delete path project-wide, making
    every bulk delete in the project — including of models SnapAdmin has never
    heard of — materialise its rows. So the receiver is attached only to models
    that are both registered with SnapAdmin and actually mirror to
    Elasticsearch (``es_storage_mode`` other than ``DB_ONLY``, or
    ``es_index_enabled``); a ``DB_ONLY`` model keeps the fast path untouched.

    Idempotent, so it is safe to call again — which a project declaring models
    after startup (rare outside tests) can do to pick them up.
    """
    for model in apps.get_models():
        if not is_registered(model) or not hasattr(model, "delete_from_es"):
            continue
        mirrors_to_es = (
            get_model_meta(model, "es_index_enabled", False)
            or get_model_meta(model, "es_storage_mode", EsStorageMode.DB_ONLY)
            != EsStorageMode.DB_ONLY
        )
        if not mirrors_to_es:
            continue
        post_delete.connect(
            _clear_es_mirror_on_delete,
            sender=model,
            dispatch_uid=_ES_DELETE_DISPATCH_UID,
        )
    connect_es_reference_receivers()


# ===========================================================================
# Opting a plain django.db.models.Model in — @snap_model
# ===========================================================================

#: Sentinel for "this keyword was not passed", distinct from an explicit
#: ``None`` — which several of the settings below use as a meaningful value
#: ("no write allowlist", "no per-field lookup override"). Typed ``Any`` so the
#: public signature can still advertise each parameter's real type.
_UNSET: Any = object()


def _as_list(value: Any) -> Any:
    """Copy a sequence of names into a list, passing ``None``/``_UNSET`` through.

    The copy matters: the caller's list must not stay live inside the registry,
    where a later ``append`` would silently re-configure the model.
    """
    if value is None or value is _UNSET:
        return value
    return [str(item) for item in value]


def _as_lookup_map(value: Any) -> Any:
    """Copy a ``{field: [lookup, …]}`` mapping, passing ``None``/``_UNSET`` through."""
    if value is None or value is _UNSET:
        return value
    return {str(key): _as_list(item) for key, item in value.items()}


#: ``SnapModel`` class attributes with no ``@snap_model()`` keyword counterpart
#: yet — the model-side mirror of ``fields._SNAP_FIELD_WRAPPER_DOCUMENTED_EXCLUSIONS``
#: (#PAR1d). Each is tracked by a specific #RFC1g capability that needs more than
#: a keyword to retrofit (an attached manager, a shared purge classmethod, an
#: admin-generation refactor). ``objects`` (the attached ``EsManager``) is
#: deliberately not tracked here: it is a manager instance, not a scalar/list
#: config value, so there is no sensible ``objects=`` keyword to add in the
#: first place. ``tests/test_snap_model_decorator.py``'s drift guard asserts
#: every name here still exists on ``SnapModel`` (catching a stale entry) and
#: is never accepted as a decorator keyword (catching an entry #RFC1g already
#: closed that nobody remembered to remove from this set).
_SNAP_MODEL_UNEXPOSED_ATTRIBUTES: frozenset[str] = frozenset(
    {
        # Elasticsearch — needs EsMirrorMixin, not just a keyword (#RFC1g row 1).
        "es_index_enabled",
        "es_storage_mode",
        "es_index_name",
        "es_mapping",
        "es_index_settings",
        "es_auto_mapping",
        "es_query_routing",
    }
)


def snap_model(
    *,
    api_exclude_fields: Sequence[str] | None = _UNSET,
    api_write_fields: Sequence[str] | None = _UNSET,
    api_read_only: bool = _UNSET,
    api_http_method_names: Sequence[str] | None = _UNSET,
    api_filter_lookups: Mapping[str, Sequence[str]] | None = _UNSET,
    api_default_text_lookups: Sequence[str] | None = _UNSET,
    api_json_filters: Mapping[str, Sequence[str]] | None = _UNSET,
    offline_mode: bool = _UNSET,
    offline_cache_limit: int = _UNSET,
    search_fields: Sequence[str] | None = _UNSET,
    subject_path: str | None = _UNSET,
    is_data_subject: bool = _UNSET,
    subject_identifier: str | None = _UNSET,
    shard_key: str | bool | None = _UNSET,
    data_retention_days: int | None = _UNSET,
    data_retention_field: str = _UNSET,
    data_retention_files: Sequence[str] | None = _UNSET,
    data_retention_date_field: str | None = _UNSET,
    track_history: bool = _UNSET,
    history_retention_days: int | None = _UNSET,
    history_exclude_fields: Sequence[str] = _UNSET,
    snap_reports: Sequence[Any] = _UNSET,
    admin_enabled: bool = _UNSET,
    admin_read_only: bool | Collection[str] = _UNSET,
    admin_list_display_pk: bool | None = _UNSET,
    admin_tabs: Sequence[Mapping[str, Any]] = _UNSET,
    snap_inlines: Sequence[type] = _UNSET,
    admin_mixins: Sequence[type] = _UNSET,
    js_admin_files: str | Sequence[str] = _UNSET,
    css_admin_files: str | Sequence[str] = _UNSET,
    compressed_fields: bool = _UNSET,
    warn_unsaved_form: bool = _UNSET,
    list_filter_submit: bool = _UNSET,
    list_per_page: int = _UNSET,
    list_max_show_all: int = _UNSET,
    show_full_result_count: bool = _UNSET,
) -> Callable[[type[models.Model]], type[models.Model]]:
    """Opt a plain ``django.db.models.Model`` into SnapAdmin, without subclassing.

    :class:`SnapModel` is the declarative route: subclass it, declare ``Snap*Field``
    fields, and SnapAdmin generates everything. This decorator is the other route,
    for a model layer you cannot or do not want to rewrite — a brownfield schema, a
    model whose base class belongs to a third-party package, fields from
    ``django-money``/``phonenumber_field``/``model-utils``. The model stays a plain
    Django model; the decorator only registers it and records its configuration::

        from django.db import models
        from snapadmin.models import snap_model

        @snap_model(
            api_write_fields=["name", "price"],   # mass-assignment allowlist
            api_exclude_fields=["cost_price"],    # never leaves the server
            search_fields=["name"],               # what ?search= matches on
        )
        class Product(models.Model):
            name = models.CharField(max_length=200)
            price = models.DecimalField(max_digits=10, decimal_places=2)
            cost_price = models.DecimalField(max_digits=10, decimal_places=2)

    From that point the model is a SnapAdmin model everywhere the question is asked
    (:func:`snapadmin.registry.is_registered`): the REST API mounts CRUD routes for
    it, the GraphQL schema gains a type, the offline endpoints and the system checks
    see it, and ``snapadmin_info`` inventories it. Adding no field and no attribute,
    the decorator needs no migration.

    **What it does not give you.** This is registration and metadata only — it
    attaches none of :class:`SnapModel`'s runtime machinery, and the surfaces that
    need that machinery skip a decorated plain model rather than half-work:

    * **No Elasticsearch by keyword.** This decorator accepts no ``es_*``
      keywords. To mirror a plain model, inherit :class:`EsMirrorMixin` as well
      and set the ``es_*`` class attributes on it; without the mixin there is no
      ``es_search()``, no ``es_reindex_all()`` and no mirroring on save.
    * **No admin niceties** that live on the base class — ``formatted_id``, the
      audit/PII ``save()`` hooks, ``admin_overrides``.

    **Generated admin — opt-in.** ``admin_enabled=True`` makes
    ``SnapModel.register_all_admins()`` generate a ``ModelAdmin`` with the same
    masking, field guards, audit trail and theme as a ``SnapModel``'s; without it
    the model gets none. The form shows every editable field, the list the primary
    key plus the first five simple columns (no relation, text, JSON, binary, file
    or encrypted field), the search box ``search_fields``; a field wrapped in
    ``snap_field()`` follows its flags, and relations use a plain select unless
    ``autocomplete=True``. Only the keyword enables it: a class attribute, a
    ``SNAPADMIN_*`` setting or a parent model never does. A ``ModelAdmin``
    registered by hand first wins; ``@admin.register`` afterwards raises Django's
    ``AlreadyRegistered``, so remove one of the two or register yours first.

    **Retention purge — permanent deletion.** Passing ``data_retention_days`` or
    ``data_retention_date_field`` to a plain model attaches ``purge_expired()``,
    which the ``purge_expired_data`` task and the
    ``snapadmin_purge_expired_data`` command then run::

        @snap_model(subject_path=None, data_retention_days=365,
                    data_retention_field="counted_at", data_retention_files=["scan"])

    Rows are read and deleted through an unfiltered ``QuerySet``: rows a custom
    ``objects`` manager hides (soft-deleted ones) are **deleted too**. Only the
    keywords count: class attributes and ``SNAPADMIN_DATA_RETENTION_*`` settings
    never enable or change the purge of a plain model, a proxy or child class is
    not configured by its parent's keywords, and an existing ``purge_expired``
    is never replaced (the sweep calls yours). A ``tenant_scoped`` model is
    purged across all tenants, like a ``SnapModel``.

    Needing any of those means subclassing :class:`SnapModel` (or adding an
    explicit manager and hooks of your own); everything above stays reachable by
    doing so later, since both routes end up in the same registry.

    Every keyword mirrors the :class:`SnapModel` class attribute of the same name
    and is read back through :func:`snapadmin.registry.get_model_meta`. Only the
    keywords actually passed are recorded, so applying the decorator to a
    ``SnapModel`` subclass overrides exactly those and leaves the rest of the
    class-level configuration in place.

    ``subject_path``/``is_data_subject``/``subject_identifier`` are the one
    exception to "mirrors a ``SnapModel`` class attribute": :class:`SnapModel`
    declares **no** default for ``subject_path`` on purpose, so a subclass that
    never sets it is indistinguishable from one that never even considered it —
    ``check_subject_paths`` (``snapadmin.E011``) catches exactly that silence on
    *either* registration door. Declaring is mandatory once a model is
    registered at all; there is no safe implicit default for "does this model
    carry personal data reachable from a subject" the way there is for, say,
    ``api_read_only=False``.

    :param api_exclude_fields: Field names kept out of the REST serializer, the
        GraphQL type and the schema endpoint.
    :param api_write_fields: Mass-assignment allowlist; ``None`` (the default)
        leaves every non-excluded field writable.
    :param api_read_only: Serve the model over safe HTTP methods only.
    :param api_http_method_names: Explicit lowercase HTTP-verb allowlist; wins
        over ``api_read_only``.
    :param api_filter_lookups: Per-field query-filter lookups,
        ``{"name": ["exact", "icontains"]}``.
    :param api_default_text_lookups: Lookup set for every text field not named in
        ``api_filter_lookups``.
    :param api_json_filters: Filterable key-paths inside JSON columns,
        ``{"payload": ["a.b"]}``.
    :param offline_mode: Expose the model to the admin's offline cache.
    :param offline_cache_limit: How many recent rows the offline cache prefetches.
    :param search_fields: Field names DRF's ``?search=`` matches against. A plain
        model has no ``searchable=True`` Snap fields to derive this from, so
        without it ``?search=`` is a no-op for the model.
    :param subject_path: A forward-only, ``__``-joined ORM lookup path (at most
        three relation hops) from this model to the field carrying the GDPR
        subject's identifying value, e.g. ``"customer__email"``. ``None`` is a
        valid, explicit declaration ("this model carries nothing subject-scoped");
        never leave it undeclared. A path with zero ``__`` segments names a field
        on this model directly (the value-match case, e.g. an audit row storing
        a copied email).
    :param is_data_subject: Marks this model as a valid subject-access-request
        entry point — an operator may run "everything for the person identified
        by X" against it. Requires ``subject_identifier`` and
        ``subject_path == subject_identifier`` (enforced by
        ``check_subject_paths``, not merely documented).
    :param subject_identifier: The field name on *this* model holding the raw
        identifier value, required when ``is_data_subject=True``.
    :param shard_key: Opts this model into ``snapadmin.sharding``'s
        ``SnapAdminRouter`` — a string names the field to shard by
        (``shard_key="user_id"``), ``True`` uses the project-wide default
        (``SNAPADMIN_SHARDING['SHARD_KEY']``). Left unset, the model is
        untouched by sharding, mirroring ``tenant_scoped``. Inert unless
        ``SNAPADMIN_SHARDING['ENABLED']`` is also ``True``.
    :param data_retention_days: Purge rows older than this many days; ``None``
        or ``0`` disables the window.
    :param data_retention_field: Date/DateTimeField the age is measured on
        (default ``"created_at"``).
    :param data_retention_files: FileField names whose stored files are deleted
        with the rows.
    :param data_retention_date_field: Date/DateTimeField holding each row's own
        deadline.
    :param admin_enabled: Generate the admin (default ``False`` for a plain
        model). The keywords below only take effect with it (``snapadmin.W042``)
        and default to the :class:`SnapModel` attribute of the same name:
        ``admin_read_only`` (a bool, or a collection of ``"add"``, ``"change"``,
        ``"delete"``), ``admin_list_display_pk``, ``admin_tabs``,
        ``snap_inlines``, ``admin_mixins``, ``js_admin_files``,
        ``css_admin_files``, ``compressed_fields``, ``warn_unsaved_form``,
        ``list_filter_submit``, ``list_per_page``, ``list_max_show_all``,
        ``show_full_result_count``.
    **Object history** (:mod:`snapadmin.history`): ``track_history=True`` stores a
    snapshot after every change; ``history_retention_days`` (default: the setting
    ``SNAPADMIN_HISTORY_RETENTION_DAYS``) and ``history_exclude_fields`` tune it.

    **Reports** (:mod:`snapadmin.reports`): ``snap_reports=[Report(...)]`` declares
    aggregate reports of the model.

    :raises TypeError: if applied to anything that is not a ``models.Model``
        subclass, or a retention, history or admin keyword has the wrong type.
    :raises ValueError: if ``data_retention_days`` is negative.
    """
    retention_given: dict[str, Any] = {
        name: value
        for name, value in (
            ("data_retention_days", data_retention_days),
            ("data_retention_field", data_retention_field),
            ("data_retention_files", data_retention_files),
            ("data_retention_date_field", data_retention_date_field),
        )
        if value is not _UNSET
    }
    retention.validate_keywords(retention_given)
    if retention_given.get("data_retention_files") is not None:
        retention_given["data_retention_files"] = list(retention_given["data_retention_files"])

    meta: dict[str, Any] = {
        "api_exclude_fields": _as_list(api_exclude_fields),
        "api_write_fields": _as_list(api_write_fields),
        "api_read_only": api_read_only,
        "api_http_method_names": _as_list(api_http_method_names),
        "api_filter_lookups": _as_lookup_map(api_filter_lookups),
        "api_default_text_lookups": _as_list(api_default_text_lookups),
        "api_json_filters": _as_lookup_map(api_json_filters),
        "offline_mode": offline_mode,
        "offline_cache_limit": offline_cache_limit,
        "search_fields": _as_list(search_fields),
        "subject_path": subject_path,
        "is_data_subject": is_data_subject,
        "subject_identifier": subject_identifier,
        "shard_key": shard_key,
        "track_history": track_history,
        "history_retention_days": history_retention_days,
        "history_exclude_fields": history_exclude_fields,
        # A wrong type is kept as given, for snapadmin.E044 to report.
        "snap_reports": list(snap_reports) if isinstance(snap_reports, tuple) else snap_reports,
    }
    if track_history is not _UNSET and not isinstance(track_history, bool):
        raise TypeError(f"track_history must be a bool, got {track_history!r}.")
    if history_retention_days is not _UNSET and not (
        history_retention_days is None
        or (
            isinstance(history_retention_days, int) and not isinstance(history_retention_days, bool)
        )
    ):
        raise TypeError(
            f"history_retention_days must be an int or None, got {history_retention_days!r}."
        )
    if history_exclude_fields is not _UNSET:
        if not isinstance(history_exclude_fields, (list, tuple)) or not all(
            isinstance(name, str) for name in history_exclude_fields
        ):
            raise TypeError(
                f"history_exclude_fields must be a list of field names, got {history_exclude_fields!r}."
            )
        meta["history_exclude_fields"] = list(history_exclude_fields)
    given = {name: value for name, value in meta.items() if value is not _UNSET}
    admin_given = {
        name: value
        for name, value in (
            ("admin_enabled", admin_enabled),
            ("admin_read_only", admin_read_only),
            ("admin_list_display_pk", admin_list_display_pk),
            ("admin_tabs", admin_tabs),
            ("snap_inlines", snap_inlines),
            ("admin_mixins", admin_mixins),
            ("js_admin_files", js_admin_files),
            ("css_admin_files", css_admin_files),
            ("compressed_fields", compressed_fields),
            ("warn_unsaved_form", warn_unsaved_form),
            ("list_filter_submit", list_filter_submit),
            ("list_per_page", list_per_page),
            ("list_max_show_all", list_max_show_all),
            ("show_full_result_count", show_full_result_count),
        )
        if value is not _UNSET
    }
    given.update(admin_gen._validate_admin_keywords(admin_given))

    def decorator(model: type[models.Model]) -> type[models.Model]:
        if not (isinstance(model, type) and issubclass(model, models.Model)):
            raise TypeError(
                f"@snap_model can only decorate a django.db.models.Model subclass, got {model!r}."
            )
        entry = {**given, **retention_given}
        enables_purge = not is_snap_model(model) and (
            "data_retention_days" in retention_given
            or "data_retention_date_field" in retention_given
        )
        if enables_purge:
            # All four, explicitly: a key left out would fall through
            # get_model_meta to a project-wide SNAPADMIN_DATA_RETENTION_* setting.
            entry = {**retention.RETENTION_DEFAULTS, **entry}
        register(model, **entry)
        if enables_purge and not hasattr(model, "purge_expired"):
            model.purge_expired = classmethod(retention.attached_purge_expired)  # type: ignore[attr-defined]
        logger.debug(
            "snap_model_registered",
            model=f"{model._meta.app_label}.{model.__name__}",
            settings=sorted(entry),
        )
        return model

    return decorator


# ===========================================================================
# A computed column as a method — @snap_property
# ===========================================================================


def snap_property(
    *,
    verbose_name: str | None = None,
    show_in_list: bool = True,
    show_in_form: bool = False,
    safe_html: bool = False,
    tab: str | Promise | None = None,
    row: str | None = None,
    help_text: str | Promise = "",
) -> Callable[[Callable[[models.Model], Any]], "snapfields.SnapFunctionField"]:
    """Turn a method into a computed, display-only admin column.

    The decorator form of :class:`~snapadmin.fields.SnapFunctionField` — the
    same computed column (no database column, no migration, HTML-escaped
    unless ``safe_html=True``) written as a method instead of a field
    assignment::

        class OrderItem(SnapModel):
            quantity = SnapPositiveIntegerField(...)
            price = SnapDecimalField(...)

            @snap_property(verbose_name="Line total")
            def line_total(self):
                return f"{self.quantity * self.price:.2f}"

    is exactly::

            line_total = SnapFunctionField(
                func=lambda obj: f"{obj.quantity * obj.price:.2f}",
                verbose_name="Line total",
            )

    ``func`` receives the model instance exactly as an ordinary (undecorated)
    method receives ``self``, so the method body needs no change to become a
    computed column.

    **Not a second rendering path — #RFC1d's own constraint.** The decorator
    builds the identical :class:`~snapadmin.fields.SnapFunctionField` instance
    the field form builds and stores it under the method's name, so it is
    picked up by the exact code that already scans a model's class attributes
    for one (:meth:`SnapModel.get_admin_fields`) — that enumeration is
    untouched. This works unmodified on *either* door: a
    :class:`SnapFunctionField` is not a ``models.Field`` (nothing in its MRO
    defines ``contribute_to_class``), so assigning one as a class attribute —
    whether the class is a :class:`SnapModel` subclass or a plain model
    decorated with :func:`snap_model` — triggers no Django field machinery
    either way. It never appears in ``_meta.get_fields()`` and produces no
    migration, on both routes.

    **On a plain model** the column is shown by the generated admin, which the
    model opts into with ``@snap_model(admin_enabled=True)``.

    :param verbose_name: Column heading. Defaults to the method name with
        underscores turned into spaces, matching Django's own field default.
    :param show_in_list: Include the column on the admin changelist. Default
        ``True``.
    :param show_in_form: Also show the value read-only on the change form
        (never the add form), through the admin method ``snap_form_<name>``.
        Default ``False``.
    :param safe_html: Trust the returned value as pre-sanitised HTML instead of
        escaping it before display. Default ``False``.
    :param tab: The change-form tab the read-only value sits in.
    :param row: Group the read-only value onto one form row with the fields
        sharing this ``row=`` name.
    """

    def decorator(func: Callable[[models.Model], Any]) -> "snapfields.SnapFunctionField":
        name = getattr(func, "__name__", "") or ""
        resolved_verbose_name = verbose_name if verbose_name is not None else name.replace("_", " ")
        return snapfields.SnapFunctionField(
            func=func,
            verbose_name=resolved_verbose_name,
            show_in_list=show_in_list,
            show_in_form=show_in_form,
            safe_html=safe_html,
            tab=tab,
            row=row,
            help_text=help_text,
        )

    return decorator


def reindexable_snapmodels() -> list[type["SnapModel"]]:
    """Every registered model that maintains an Elasticsearch index.

    A model qualifies when it carries the mirror (:class:`EsMirrorMixin`, which
    ``SnapModel`` includes) and opts into ES via ``es_index_enabled`` or a
    non-``DB_ONLY`` storage mode (``DUAL`` / ``ES_ONLY``). Shared by the
    ``snapadmin_reindex`` management command, the ``run_es_reindex`` task and the
    admin reindex API so all three agree on what "ES-enabled" means.
    """
    return [
        cast("type[SnapModel]", model)
        for model in apps.get_models()
        if is_registered(model)
        and hasattr(model, "es_reindex_all")
        and (
            get_model_meta(model, "es_index_enabled", False)
            or get_model_meta(model, "es_storage_mode", EsStorageMode.DB_ONLY)
            != EsStorageMode.DB_ONLY
        )
    ]


def run_reindex(*, chunk_size: int = 500) -> dict:
    """Bulk-reindex every ES-enabled SnapModel; return a per-model summary.

    Shared by the admin reindex API and the ``run_es_reindex`` Celery task so the
    synchronous and asynchronous paths behave identically. Each model's
    ``es_reindex_all`` summary is collected under its ``app_label.Model`` label;
    the top level reports how many models were indexed vs. errored.
    """
    results: dict[str, dict] = {}
    indexed_models = 0
    errored_models = 0
    for model in reindexable_snapmodels():
        label = f"{model._meta.app_label}.{model.__name__}"
        summary = model.es_reindex_all(chunk_size=chunk_size)
        results[label] = summary
        if summary.get("errors"):
            errored_models += 1
        elif not summary.get("skipped"):
            indexed_models += 1
    return {
        "models": len(results),
        "indexed_models": indexed_models,
        "errored_models": errored_models,
        "results": results,
    }


# ── Signals for Elasticsearch ──────────────────────────────────────────────

# Signals for Elasticsearch are now handled by SnapModel.save() and delete()
# to better support ES_ONLY mode and ensure correct transaction handling.


def __getattr__(name: str) -> Any:
    # UNFOLD_INSTALLED stays importable from here without deciding the theme at
    # import time (see snapadmin.admin_gen).
    if name == "UNFOLD_INSTALLED":
        return admin_gen.UNFOLD_INSTALLED
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
