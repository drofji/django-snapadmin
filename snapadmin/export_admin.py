"""
snapadmin/export_admin.py

Export sources in the admin: the ``snap_export_<name>`` actions and the
read-only list of export jobs with their downloads.

A source is offered here only when its ``SNAPADMIN_EXPORT_SOURCES`` entry says
``"admin": True``. The action hands the selected primary keys to the job as
``filters={"pk__in": [...]}``, so the source **must apply** ``job.filters``.
"""

from __future__ import annotations

from functools import partial

from django.contrib import messages
from django.contrib.admin.utils import unquote
from django.core.exceptions import PermissionDenied
from django.http import FileResponse, Http404
from django.urls import path, reverse
from django.utils.html import format_html
from django.utils.translation import gettext_lazy as _

from snapadmin.admin import ModelAdmin
from snapadmin.exporting import (
    CONTENT_TYPES,
    _admin_source_specs,
    _spec_model,
    create_export_job,
    export_enabled,
    export_file_name,
    get_export_source_spec,
    get_export_storage,
    user_can_start_export_source,
)
from snapadmin.logging_config import get_logger
from snapadmin.masking import _HiddenFieldsAdminMixin
from snapadmin.models import SnapExportJob
from snapadmin.tenancy import ALL_TENANTS, get_current_tenant

logger = get_logger(__name__)

#: The most rows one admin action hands to a job: the keys are stored on it.
MAX_SELECTED_ROWS = 10_000


def _run_export_action(name: str, modeladmin, request, queryset) -> None:
    """Queue a CSV export of the selected rows through the source ``name``."""

    def refuse(message) -> None:
        modeladmin.message_user(request, message, messages.ERROR)

    # Checked again: the permission may have gone since the list was rendered.
    spec = get_export_source_spec(name)
    if (
        not export_enabled()
        or spec is None
        or not spec.admin
        or _spec_model(spec) is not modeladmin.model
        or not user_can_start_export_source(request.user, spec)
    ):
        refuse(_("You may not start this export."))
        return
    pks = [obj.pk for obj in queryset[: MAX_SELECTED_ROWS + 1]]
    if len(pks) > MAX_SELECTED_ROWS:
        refuse(_("Select at most %(limit)d rows for one export.") % {"limit": MAX_SELECTED_ROWS})
        return
    try:
        from snapadmin.tasks import run_export
    except ImportError:
        logger.warning("snapadmin.export.celery_missing", source=name)
        refuse(_("Background export requires Celery, which is not installed."))
        return
    try:
        job = create_export_job(
            modeladmin.model,
            filters={"pk__in": [pk if isinstance(pk, int) else str(pk) for pk in pks]},
            source=name,
            requested_by=request.user,
            tenant=get_current_tenant(),
        )
    except PermissionDenied:
        refuse(_("No single tenant is bound to this request, so nothing was exported."))
        return
    run_export.delay(str(job.pk))
    modeladmin.message_user(
        request, _("The export was started. See Export jobs for the file."), messages.SUCCESS
    )


class SnapExportActionsMixin:
    """One export action per ``admin: True`` source of this admin's model.

    Generated admins have it already; a hand-written one inherits it::

        class ProductAdmin(SnapExportActionsMixin, admin.ModelAdmin): ...
    """

    def get_actions(self, request):
        actions = super().get_actions(request)
        if self.actions is None or "_popup" in request.GET or not export_enabled():
            return actions
        for spec in _admin_source_specs():
            if _spec_model(spec) is not self.model:
                continue
            if not user_can_start_export_source(request.user, spec):
                continue
            key = f"snap_export_{spec.name}"
            # Django %-formats action descriptions, so a "%" in a label is doubled.
            description = _("Export: %(label)s") % {"label": spec.label}
            actions[key] = (
                partial(_run_export_action, spec.name),
                key,
                description.replace("%", "%%"),
            )
        return actions


class SnapExportJobAdmin(_HiddenFieldsAdminMixin, ModelAdmin):
    """Read-only list of export jobs; staff see their own, superusers all."""

    list_display = (
        "created_at",
        "app_label",
        "model",
        "source",
        "export_format",
        "status",
        "processed_rows",
        "download_link",
    )
    list_filter = ("status",)
    list_display_links = None
    ordering = ("-created_at",)
    actions = None

    def has_add_permission(self, request) -> bool:
        return False

    def has_change_permission(self, request, obj=None) -> bool:
        return False

    def has_delete_permission(self, request, obj=None) -> bool:
        return False

    def has_view_permission(self, request, obj=None) -> bool:
        user = request.user
        if not (user.is_active and user.is_staff):
            return False
        return user.has_perm("snapadmin.view_snapexportjob") or any(
            user_can_start_export_source(user, spec) for spec in _admin_source_specs()
        )

    def has_module_permission(self, request) -> bool:
        return self.has_view_permission(request)

    def get_queryset(self, request):
        """The only access check of the list and of a download."""
        queryset = super().get_queryset(request)
        if not self.has_view_permission(request):
            return queryset.none()
        if not request.user.is_superuser:
            queryset = queryset.filter(requested_by=request.user)
        tenant = get_current_tenant()
        if tenant is not ALL_TENANTS:
            # A blank tenant_id is a job of a model without tenants.
            queryset = queryset.filter(tenant_id__in=["", "" if tenant is None else str(tenant)])
        return queryset

    def get_urls(self):
        download = path(
            "<path:object_id>/download/",
            self.admin_site.admin_view(self.download_view),
            name="snapadmin_snapexportjob_download",
        )
        return [download, *super().get_urls()]

    def download_view(self, request, object_id: str) -> FileResponse:
        job = self.get_object(request, unquote(object_id))
        if job is None or job.status != SnapExportJob.Status.COMPLETED:
            raise Http404
        storage = get_export_storage()
        name = export_file_name(job)
        if not storage.exists(name):
            raise Http404
        return FileResponse(
            storage.open(name, "rb"),
            as_attachment=True,
            filename=job.file_name,
            content_type=CONTENT_TYPES.get(job.export_format, "application/octet-stream"),
        )

    @property
    def _download_url_name(self) -> str:
        return f"{self.admin_site.name}:snapadmin_snapexportjob_download"

    def download_link(self, obj: SnapExportJob) -> str:
        if obj.status != SnapExportJob.Status.COMPLETED:
            return "—"
        url = reverse(self._download_url_name, args=[obj.pk])
        return format_html('<a href="{}">{}</a>', url, _("Download"))

    download_link.short_description = _("File")  # type: ignore[attr-defined]
