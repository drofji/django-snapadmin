"""
snapadmin/admin_reports.py

The reports page of a generated admin. Mixed into the generated ``ModelAdmin``
of a model with ``snap_reports`` (see :mod:`snapadmin.reports`).
"""

from __future__ import annotations

from typing import Any

from django.core.exceptions import PermissionDenied
from django.http import HttpResponseNotAllowed
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils.translation import gettext as _

from snapadmin import reports
from snapadmin.admin_history import SnapHistoryAdminMixin


class SnapReportsAdminMixin:
    """``reports/``: every report the user may see, as a table and a chart."""

    change_list_template = "snapadmin/change_list_reports.html"

    def get_urls(self: Any):
        opts = self.model._meta
        return [
            path(
                "reports/",
                self.admin_site.admin_view(self.reports_view),
                name=f"{opts.app_label}_{opts.model_name}_reports",
            ),
            *super().get_urls(),  # type: ignore[misc]
        ]

    def _allowed_reports(self: Any, request: Any) -> list[reports.Report]:
        return [
            report
            for report in reports.reports_for(self.model)
            if reports.report_allowed(report, self.model, request.user)
        ]

    def changelist_view(self: Any, request: Any, extra_context: Any = None):
        opts = self.model._meta
        if self._allowed_reports(request):
            url = reverse(
                f"admin:{opts.app_label}_{opts.model_name}_reports",
                current_app=self.admin_site.name,
            )
            extra_context = {**(extra_context or {}), "snap_reports_url": url}
        return super().changelist_view(request, extra_context)  # type: ignore[misc]

    def reports_view(self: Any, request: Any):
        if request.method not in ("GET", "HEAD"):
            return HttpResponseNotAllowed(["GET", "HEAD"])
        allowed = self._allowed_reports(request)
        if not allowed or not (
            self.has_view_permission(request) or self.has_change_permission(request)
        ):
            raise PermissionDenied
        # A project's own row rule narrows the report as it narrows the list.
        within = self.get_queryset(request) if SnapHistoryAdminMixin._narrows_rows(self) else None
        items = []
        for report in allowed:
            result = reports.run_report(report, self.model, request.user, within=within)
            keys = [column["key"] for column in result["columns"]]
            items.append(
                {
                    **result,
                    "table": [[row[key] for key in keys] for row in result["rows"]],
                    "chart_data": reports.chart_data(result),
                    "chart_id": f"snap-report-{result['name']}",
                }
            )
        opts = self.model._meta
        context = {
            **self.admin_site.each_context(request),
            "opts": opts,
            "title": _("Reports: %(name)s") % {"name": opts.verbose_name_plural},
            "items": items,
            "has_chart": any(item["chart_data"] for item in items),
            "changelist_url": reverse(
                f"admin:{opts.app_label}_{opts.model_name}_changelist",
                current_app=self.admin_site.name,
            ),
        }
        return TemplateResponse(request, "snapadmin/reports.html", context)
