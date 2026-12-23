"""
Admin base classes and registration for SnapAdmin.

Resolves the admin ``ModelAdmin``/inline/widget base lazily: django-unfold's themed
classes when ``unfold`` is installed *and* in ``INSTALLED_APPS`` (``UNFOLD_INSTALLED``
is then ``True``), otherwise Django's built-in admin — so the package renders either
way. Owns the admins of the package's own models — the error log, the audit log and
the API tokens, registered by :func:`register_builtin_admins` (which
``register_all_admins()`` calls; a project without SnapModels calls it itself) —
and the public inline bases (``SnapTabularInline``/``SnapStackedInline``). The
auto-generated per-model ``ModelAdmin`` is built by ``register_admin`` /
``register_all_admins`` in :mod:`snapadmin.models`; this module owns the shared base
classes those build on.
"""

from django import forms
from django.contrib import admin, messages
from django.contrib.admin.options import InlineModelAdmin
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.db import models
from django.db.models import Case, Q, Value, When
from django.template.loader import render_to_string
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils.html import format_html
from django.utils.safestring import mark_safe
from django.utils.text import smart_split, unescape_string_literal
from django.utils.translation import gettext_lazy as _

from snapadmin import audit, registry
from snapadmin.masking import _HiddenFieldsAdminMixin
from snapadmin.models import APIToken, ErrorEvent, SnapadminAuditLog
from snapadmin.tenancy import resolve_token_tenant
from snapadmin.unfold_compat import detect_unfold
from snapadmin.widgets import SmartModelSelectorWidget

# One process-wide decision, shared with snapadmin.admin_gen and the auth /
# extra-settings styling, logged when Unfold is listed but fails to import (#EXT3j).
UNFOLD_INSTALLED, _UNFOLD_FALLBACK_REASON = detect_unfold()

if UNFOLD_INSTALLED:
    from unfold.admin import ModelAdmin, TabularInline, StackedInline
    from unfold.contrib.filters.admin import RelatedDropdownFilter, ChoicesDropdownFilter
    from unfold.decorators import display
else:
    from django.contrib.admin import ModelAdmin, TabularInline, StackedInline

    RelatedDropdownFilter = admin.RelatedFieldListFilter
    ChoicesDropdownFilter = admin.ChoicesFieldListFilter

    def display(description=None, header=False, label=False, **kwargs):
        def decorator(func):
            if description:
                func.short_description = description
            return func

        return decorator


class SnapGuardedInlineMixin(_HiddenFieldsAdminMixin):
    """The same field guards on an inline; adding is refused when a required field
    is one the viewer may not fill in.

    For a hand-written inline of a model with masked fields or
    ``api_field_permissions`` guards (``snapadmin.W045``)::

        class PatientInline(SnapGuardedInlineMixin, admin.TabularInline):
            model = Patient

    :class:`SnapTabularInline` and :class:`SnapStackedInline` already include it.
    """

    def has_add_permission(self, request, obj=None):
        allowed = super().has_add_permission(request, obj)
        return allowed and not self._snap_unfillable(request)


#: The name before the mixin became public.
_GuardedInlineMixin = SnapGuardedInlineMixin


class SnapTabularInline(SnapGuardedInlineMixin, TabularInline):
    """
    Standard inline class for SnapAdmin. Fallback to Django admin if Unfold is missing.
    """

    extra = 1


class SnapStackedInline(SnapGuardedInlineMixin, StackedInline):
    """
    Standard stacked inline class for SnapAdmin. Fallback to Django admin if Unfold is missing.
    """

    extra = 1


def register_inline(target: type[models.Model] | str, inline: type) -> type:
    """Add ``inline`` to the admin of a model that belongs to another app.

    ``target`` is a model class or ``"app_label.Model"``. Call it in the child
    app's ``admin.py``; the order of the apps does not matter, because the list
    is read on every request. It reaches the generated admins and hand-written
    ones using ``SnapSaveMixin`` (``snapadmin.W056`` reports the others)::

        register_inline("shop.Product", ReviewInline)

    Returns ``inline``. Registering the same pair twice is a no-op.
    """
    if isinstance(target, str):
        app_label, _dot, model_name = target.partition(".")
        if not (app_label and model_name) or "." in model_name:
            raise TypeError(f'register_inline(): {target!r} is not "app_label.Model".')
        label = target
    elif isinstance(target, type) and issubclass(target, models.Model):
        label = target._meta.label_lower
    else:
        raise TypeError(
            f'register_inline(): the target is a model class or "app_label.Model", not {target!r}.'
        )
    if not (isinstance(inline, type) and issubclass(inline, InlineModelAdmin)):
        raise TypeError(f"register_inline(): {inline!r} is not an inline class.")
    registry.add_inline(label, inline)
    return inline


class _APITokenAdminForm(forms.ModelForm):
    """Refuses a tenant the chosen owner may not work in."""

    def clean(self):
        data = super().clean()
        tenant_id = data.get("tenant_id")
        owner = data.get("user")
        # A disabled token grants nothing, so it can be saved (and so switched off)
        # after its owner has left the tenant; enabling it checks again.
        if tenant_id and owner is not None and data.get("is_active"):
            if resolve_token_tenant(owner, tenant_id) is None:
                self.add_error("tenant_id", _("This tenant is not available to the token's owner."))
        return data


class APITokenAdmin(_HiddenFieldsAdminMixin, ModelAdmin):
    """
    Admin interface for managing API tokens using Unfold.
    """

    form = _APITokenAdminForm

    list_display = [
        "token_name",
        "user",
        "masked_key",
        "expiration_date",
        "is_active",
        "status_badge",
        "last_used_at",
        "created_at",
    ]
    list_filter = [
        ("is_active", ChoicesDropdownFilter),
        ("user", RelatedDropdownFilter),
        "tenant_id",
    ]
    search_fields = ["token_name", f"user__{get_user_model().USERNAME_FIELD}"]
    readonly_fields = ["full_key", "created_at", "last_used_at"]
    ordering = ["-created_at"]

    warn_unsaved_form = True
    list_filter_submit = True

    fieldsets = [
        (
            None,
            {
                "fields": ["token_name", "user", "full_key"],
            },
        ),
        (
            _("Access Control"),
            {
                "fields": [
                    "is_active",
                    "expiration_date",
                    "allowed_models",
                    "allowed_scopes",
                    "tenant_id",
                ],
            },
        ),
        (
            _("Audit"),
            {
                "fields": ["created_at", "last_used_at"],
                "classes": ["collapse"],
            },
        ),
    ]

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        if db_field.name == "allowed_models":
            kwargs["widget"] = SmartModelSelectorWidget()
        return super().formfield_for_dbfield(db_field, request, **kwargs)

    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        # The raw key exists only on the instance that just minted it. Surface it
        # once here, since it can never be retrieved from storage again.
        if not change and obj.token_key:
            self.message_user(
                request,
                _("API token created. Copy it now — it will not be shown again: %(key)s")
                % {"key": obj.token_key},
                level=messages.WARNING,
            )

    @display(description=_("Token Key"))
    def full_key(self, obj: APIToken):
        """Show the raw key once (right after creation) or the masked prefix."""
        if obj.token_key:
            return obj.token_key
        if obj.token_prefix:
            return f"{obj.token_prefix}•••••••• ({_('hidden — shown only once at creation')})"
        return "—"

    @display(description=_("Token Key"), header=True)
    def masked_key(self, obj: APIToken):
        """Show only the first 8 characters of the token key."""
        val = f"{obj.token_prefix}••••••••"
        if UNFOLD_INSTALLED:
            return [val, None, None]
        return val

    @display(description=_("Status"), label=True)
    def status_badge(self, obj: APIToken):
        """Render a coloured pill badge reflecting the token's current state."""
        if not obj.is_active:
            res = (_("Disabled"), "danger")
        elif obj.is_expired:
            res = (_("Expired"), "warning")
        else:
            res = (_("Active"), "success")

        if UNFOLD_INSTALLED:
            return res

        return res[0]


class ErrorEventAdmin(_HiddenFieldsAdminMixin, ModelAdmin):
    """
    Read-only admin for errors captured by SnapErrorMonitorMiddleware.
    Events are created by the middleware and purged by the digest task,
    so manual add/change is disabled; delete stays available for cleanup.
    """

    list_display = [
        "created_at",
        "exception_class",
        "path",
        "method",
        "status_badge",
        "short_message",
    ]
    # Free-text fields get the all-values filter (distinct recorded values);
    # a choices dropdown would be empty since these fields declare no choices.
    list_filter = ["exception_class", "method", "status_code"]
    search_fields = ["exception_class", "message", "path"]
    readonly_fields = [
        "exception_class",
        "message",
        "path",
        "method",
        "status_code",
        "fingerprint",
        "traceback",
        "created_at",
    ]
    ordering = ["-created_at"]
    date_hierarchy = "created_at"
    list_filter_submit = True

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    @display(description=_("Status"), label=True)
    def status_badge(self, obj: ErrorEvent):
        """Coloured pill: 5xx are danger, everything else warning."""
        res = (str(obj.status_code), "danger" if obj.status_code >= 500 else "warning")
        if UNFOLD_INSTALLED:
            return res
        return res[0]

    @display(description=_("Message"))
    def short_message(self, obj: ErrorEvent):
        if len(obj.message) > 120:
            return f"{obj.message[:120]}…"
        return obj.message or "—"


class SnapadminAuditLogAdmin(_HiddenFieldsAdminMixin, ModelAdmin):
    """Fully read-only view of the immutable audit trail.

    Add, change and delete are all disabled — the trail is append-only and must
    not be alterable from the admin. Rows are written by
    ``snapadmin.audit.record_audit`` and pruned by the retention purge.

    The stored diff (``{field: {"old": …, "new": …}}``) is rendered as a
    field-level table rather than raw JSON, and every object links to
    :meth:`timeline_view` — its full change history on one page, newest first.
    Both are masked through ``snapadmin.masking.mask_changes``, so reading the
    trail never becomes a way around ``SNAPADMIN_MASKED_FIELDS``. So is each
    row's object label (``object_repr`` — ``str(instance)``, often a name or an
    email), through ``snapadmin.masking.mask_object_repr``: in the list column,
    the change form, the search and the timeline header alike.
    """

    #: Entries rendered on one timeline page. The view is a diff reader, not a
    #: changelist: an object with years of history would otherwise render
    #: thousands of tables into a single response. The full history stays
    #: available through ``manage.py snapadmin_audit_export``.
    timeline_max_entries = 100

    class Media:
        css = {"all": ["snapadmin/css/audit.css"]}

    list_display = [
        "timestamp",
        "action_badge",
        "actor_repr",
        "model",
        "object_timeline",
        "ip_address",
    ]
    list_filter = ["action", "app_label", "model"]
    search_fields = ["actor_repr", "object_repr", "object_id", "ip_address", "model"]
    readonly_fields = [
        "action",
        "actor",
        "actor_repr",
        "ip_address",
        "user_agent",
        "content_type",
        "app_label",
        "model",
        "object_id",
        "object_repr",
        "changes",
        "timeline_link",
        "timestamp",
    ]
    ordering = ["-timestamp"]
    date_hierarchy = "timestamp"
    list_filter_submit = True

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def get_queryset(self, request):
        # #FUT1b: hide a row naming an object outside the current tenant —
        # see snapadmin.audit.visible_audit_queryset for the fail-closed rule.
        queryset = audit.visible_audit_queryset(super().get_queryset(request))
        # Whether this viewer may read each row's object label, decided once per
        # request for every row, so the list column and the change form — which
        # see only the row — answer for the viewer rather than for nobody.
        hidden = self._hidden_label_filter(request.user)
        return queryset.annotate(
            snap_object_repr_hidden=(
                Case(When(hidden, then=Value(True)), default=Value(False))
                if hidden is not None
                else Value(False)
            )
        )

    @staticmethod
    def _hidden_label_filter(user) -> Q | None:
        """The rows whose object label ``user`` may not read, or ``None`` for none."""
        from snapadmin.masking import hidden_object_repr_models

        condition = None
        for app_label, model_name in hidden_object_repr_models(user):
            pair = Q(app_label__iexact=app_label, model__iexact=model_name)
            condition = pair if condition is None else condition | pair
        return condition

    def get_search_fields(self, request):
        # A label this viewer may not read must not be searchable either: a
        # search that answers "one row" for "Smith" confirms the name as surely
        # as printing it. The label is searched separately, below, over the
        # rows whose label this viewer may read.
        fields = list(super().get_search_fields(request))
        if self._hidden_label_filter(request.user) is None:
            return fields
        return [name for name in fields if name != "object_repr"]

    def get_search_results(self, request, queryset, search_term):
        results, may_have_duplicates = super().get_search_results(request, queryset, search_term)
        hidden = self._hidden_label_filter(request.user)
        if (
            hidden is None
            or not search_term
            or "object_repr" not in super().get_search_fields(request)
        ):
            return results, may_have_duplicates
        label_matches = Q()
        for bit in smart_split(search_term):
            if bit[:1] in {'"', "'"} and bit[-1:] == bit[:1]:
                bit = unescape_string_literal(bit)
            label_matches &= Q(object_repr__icontains=bit)
        return results | queryset.filter(label_matches).exclude(hidden), may_have_duplicates

    @staticmethod
    def _object_label(obj: SnapadminAuditLog) -> str:
        """``obj.object_repr``, or its neutral stand-in where the viewer may not read it.

        The viewer's answer comes from :meth:`get_queryset`'s annotation. A row
        that did not come through it — a display method called directly — is
        answered for no viewer at all, which hides every masked model's label.
        """
        from snapadmin.masking import mask_object_repr

        if getattr(obj, "snap_object_repr_hidden", None) is False:
            return obj.object_repr
        return mask_object_repr(obj.app_label, obj.model, obj.object_id, obj.object_repr)

    @staticmethod
    def _object_visible_to_tenant(app_label: str, model_name: str, object_id: str) -> bool:
        """Whether the timeline's target object passes #FUT1b's tenant scoping.

        Same reasoning as :func:`snapadmin.audit.visible_audit_queryset`, for
        one specific object reached directly by URL — the changelist's own
        filtering does not protect a viewer who guesses or bookmarks a
        timeline URL for a row the changelist itself would have hidden.
        """
        from django.apps import apps as django_apps

        from snapadmin.tenancy import is_tenant_scoped

        try:
            model = django_apps.get_model(app_label, model_name)
        except LookupError:
            return True
        if not is_tenant_scoped(model):
            return True
        return model.objects.filter(pk=object_id).exists()

    def get_urls(self):
        # The per-object timeline is mounted *before* the default admin URLs:
        # those end in a catch-all "<path:object_id>/" that would otherwise
        # swallow "timeline/…" and 404 on a missing audit row.
        custom = [
            path(
                "timeline/<str:app_label>/<str:model>/<path:object_id>/",
                self.admin_site.admin_view(self.timeline_view),
                name="snapadmin_snapadminauditlog_timeline",
            ),
        ]
        return custom + super().get_urls()

    def timeline_view(
        self, request, app_label: str, model: str, object_id: str
    ) -> TemplateResponse:
        """Render every recorded change to one object as a diff timeline.

        Gated on the audit log's own view permission — the same thing that
        gates the changelist, which already exposes these rows — and masked per
        viewer, so the timeline can never reveal more than the list it is
        reached from. Also gated on #FUT1b's tenant scoping (see
        :meth:`_object_visible_to_tenant`) — a direct/bookmarked URL must not
        reach a timeline the changelist itself would have hidden.
        """
        from snapadmin.masking import mask_object_repr

        if not self.has_view_permission(request):
            raise PermissionDenied
        if not self._object_visible_to_tenant(app_label, model, object_id):
            raise PermissionDenied

        entries = SnapadminAuditLog.objects.filter(
            app_label=app_label,
            model=model,
            object_id=object_id,
        ).order_by("-timestamp")
        total = entries.count()
        items = [
            {
                "entry": entry,
                "rows": audit.diff_rows(
                    self._readable_changes(
                        entry, self._visible_changes(entry, request.user), request.user
                    )
                ),
            }
            for entry in entries[: self.timeline_max_entries]
        ]
        context = {
            **self.admin_site.each_context(request),
            "opts": self.model._meta,
            "title": _("Audit timeline"),
            "target": f"{app_label}.{model} #{object_id}",
            "target_repr": (
                mask_object_repr(
                    app_label, model, object_id, items[0]["entry"].object_repr, request.user
                )
                if items
                else ""
            ),
            "entries": items,
            "total": total,
            "limit": self.timeline_max_entries,
            "truncated": total > len(items),
            "changelist_url": reverse("admin:snapadmin_snapadminauditlog_changelist"),
        }
        return TemplateResponse(request, "snapadmin/audit_timeline.html", context)

    def get_object(self, request, object_id, from_field=None):
        obj = super().get_object(request, object_id, from_field)
        if obj is not None:
            obj._snap_viewer = request.user
        return obj

    @staticmethod
    def _readable_changes(obj: SnapadminAuditLog, changes: dict | None, user) -> dict | None:
        """``changes`` without the fields whose ``api_field_permissions`` read guard
        ``user`` fails; with no viewer in hand every guarded field is left out."""
        from django.apps import apps as django_apps

        from snapadmin.masking import _unreadable_fields

        try:
            model = django_apps.get_model(obj.app_label, obj.model)
        except (LookupError, ValueError):
            return changes
        unreadable = _unreadable_fields(user, model)
        if not changes or not unreadable:
            return changes
        return {name: diff for name, diff in changes.items() if name not in unreadable}

    @staticmethod
    def timeline_url(obj: SnapadminAuditLog) -> str | None:
        """Admin URL of ``obj``'s timeline, or ``None`` if it names no object.

        A row whose app/model/id snapshot is blank (a legacy or hand-written
        entry) has nothing to link to.
        """
        if not (obj.app_label and obj.model and obj.object_id):
            return None
        return reverse(
            "admin:snapadmin_snapadminauditlog_timeline",
            args=[obj.app_label, obj.model, obj.object_id],
        )

    @staticmethod
    def _visible_changes(obj: SnapadminAuditLog, user=None) -> dict | None:
        """``obj.changes`` as ``user`` may see it — masked field by field.

        ``mask_changes`` returns the raw value for a viewer who may see raw PII
        (globally, or for one field through a rule's ``permission``), so this is
        the single call both the change form and the timeline go through.
        """
        from snapadmin.masking import mask_changes

        return mask_changes(obj.app_label, obj.model, obj.changes, user)

    @staticmethod
    def _render_diff(changes: dict | None) -> str:
        """Render a ``changes`` diff as the field-level table.

        Every value is escaped by the template — an audit row holds whatever was
        typed into the admin, so it is markup only after Django has escaped it.
        """
        return mark_safe(  # noqa: S308 - the template autoescapes every value
            render_to_string(
                "snapadmin/audit_diff.html",
                {"rows": audit.diff_rows(changes)},
            )
        )

    def get_exclude(self, request, obj=None):
        # Keep the raw "changes" JSONField out of the change form entirely: it
        # is rendered as a diff table by get_readonly_fields instead. Left in,
        # it is no longer covered by readonly_fields (the swap below renames
        # it), so Django puts it in the form — and a view-only user gets every
        # field rendered read-only from the model, printing the *unmasked* diff
        # next to the masked one.
        # "object_repr" likewise: it is swapped for the viewer-aware label below.
        return [*(super().get_exclude(request, obj) or []), "changes", "object_repr"]

    def get_readonly_fields(self, request, obj=None):
        # Swap the raw "changes" field for a rendered diff — masked unless the
        # viewer holds PII access, since the diff snapshot would otherwise leak
        # a masked field's raw value to anyone who can read the audit trail.
        from snapadmin.masking import user_can_view_pii

        fields = list(super().get_readonly_fields(request, obj))
        rendered = "changes_diff" if user_can_view_pii(request.user) else "masked_changes"
        swaps = {"changes": rendered, "object_repr": "object_label"}
        return [swaps.get(f, f) for f in fields]

    @display(description=_("Object"))
    def object_label(self, obj: SnapadminAuditLog) -> str:
        """The object label on the change form, as this viewer may see it."""
        return self._object_label(obj)

    @display(description=_("Changes"))
    def changes_diff(self, obj: SnapadminAuditLog):
        """The raw diff, rendered as a table (viewers with PII access)."""
        viewer = getattr(obj, "_snap_viewer", None)
        return self._render_diff(self._readable_changes(obj, obj.changes, viewer))

    @display(description=_("Changes"))
    def masked_changes(self, obj: SnapadminAuditLog):
        """The diff with configured PII masked, rendered as a table.

        Masks with no viewer in hand — a display method sees only the object —
        so every masked field is masked here. A rule's per-field ``permission``
        widens access only on the surfaces that resolve the viewer per request
        (the timeline, the changelist, the API, exports); this one stays as
        strict as it has always been.
        """
        viewer = getattr(obj, "_snap_viewer", None)
        changes = self._visible_changes(obj)
        return self._render_diff(self._readable_changes(obj, changes, viewer))

    @display(description=_("Timeline"))
    def timeline_link(self, obj: SnapadminAuditLog):
        """Link from one entry to the full history of the object it touched."""
        url = self.timeline_url(obj)
        if url is None:
            return "—"
        return format_html('<a href="{}">{}</a>', url, _("View the full change timeline"))

    @display(description=_("Object"))
    def object_timeline(self, obj: SnapadminAuditLog):
        """The object column, linked to that object's diff timeline."""
        label = self._object_label(obj) or obj.object_id or "—"
        url = self.timeline_url(obj)
        if url is None:
            return label
        return format_html('<a href="{}">{}</a>', url, label)

    @display(description=_("Action"), label=True)
    def action_badge(self, obj: SnapadminAuditLog):
        colours = {"create": "success", "update": "info", "delete": "danger"}
        res = (obj.get_action_display(), colours.get(obj.action, "info"))
        if UNFOLD_INSTALLED:
            return res
        return res[0]


def register_builtin_admins(site: admin.AdminSite | None = None) -> None:
    """Register SnapAdmin's own admins — the error log, the audit log and (behind
    its gate) the API tokens — on ``site`` (``admin.site`` by default).

    ``SnapModel.register_all_admins()`` calls this. A project that uses the error
    monitor, the audit trail or token auth **without** declaring a SnapModel calls
    it from one of its own ``admin.py`` files — otherwise the middleware records
    errors no admin page shows (``snapadmin.W031`` says so). Idempotent, and a
    model the project already registered keeps the project's own admin.
    """
    from snapadmin.admin_gen import _token_admin_enabled

    target = site if site is not None else admin.site
    builtins: list[tuple[type, type]] = [
        (ErrorEvent, ErrorEventAdmin),
        (SnapadminAuditLog, SnapadminAuditLogAdmin),
    ]
    if _token_admin_enabled():
        builtins.insert(0, (APIToken, APITokenAdmin))

    from snapadmin.export_admin import SnapExportJobAdmin
    from snapadmin.exporting import _admin_source_specs
    from snapadmin.models import SnapExportJob

    # Only with a source offered in the admin: nobody else gets a new menu entry.
    if _admin_source_specs():
        builtins.append((SnapExportJob, SnapExportJobAdmin))
    for model, model_admin in builtins:
        if not target.is_registered(model):
            target.register(model, model_admin)
