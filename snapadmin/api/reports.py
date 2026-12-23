"""
snapadmin/api/reports.py

REST access to the declared reports (:mod:`snapadmin.reports`)::

    GET reports/<app_label>/<model_name>/          the reports the caller may run
    GET reports/<app_label>/<model_name>/<name>/   one result

A refused report is not listed, and asking for it answers 404.
"""

from __future__ import annotations

from typing import Any

from django.apps import apps
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema
from rest_framework import exceptions, permissions, viewsets
from rest_framework.response import Response

from snapadmin import reports
from snapadmin.api.authentication import SnapAPIAuthMixin, _refuses_get
from snapadmin.api.views import (
    SnapAnonRateThrottle,
    SnapUserRateThrottle,
    TokenModelPermission,
)
from snapadmin.models import APIToken
from snapadmin.registry import is_registered


class ReportViewSet(SnapAPIAuthMixin, viewsets.ViewSet):
    """The reports of one model."""

    permission_classes = [permissions.IsAuthenticated, TokenModelPermission]
    throttle_classes = [SnapAnonRateThrottle, SnapUserRateThrottle]

    @staticmethod
    def _snap_serves(model: Any, action: str, request: Any) -> bool:
        """Whether ``model`` has a report to show, to ``request``'s caller if given."""
        if _refuses_get(model):
            return False
        declared = reports.reports_for(model)
        if request is None:
            return bool(declared)
        token = request.auth if isinstance(request.auth, APIToken) else None
        return any(
            reports.report_allowed(report, model, request.user, api=True, token=token)
            for report in declared
        )

    def _model(self) -> Any:
        try:
            model = apps.get_model(self.kwargs["app_label"], self.kwargs["model_name"])
        except LookupError:
            raise exceptions.NotFound() from None
        if not is_registered(model):
            raise exceptions.NotFound()
        if _refuses_get(model):
            raise exceptions.MethodNotAllowed(self.request.method)
        return model

    def _caller(self) -> dict[str, Any]:
        token = self.request.auth
        return {"api": True, "token": token if isinstance(token, APIToken) else None}

    @extend_schema(operation_id="reports_list", responses=OpenApiTypes.OBJECT)
    def list(self, request, app_label: str, model_name: str) -> Response:
        model = self._model()
        results = [
            {"name": report.name, "title": reports.report_title(report)}
            for report in reports.reports_for(model)
            if reports.report_allowed(report, model, request.user, **self._caller())
        ]
        return Response({"results": results})

    @extend_schema(operation_id="reports_retrieve", responses=OpenApiTypes.OBJECT)
    def retrieve(self, request, app_label: str, model_name: str, name: str) -> Response:
        model = self._model()
        for report in reports.reports_for(model):
            if report.name == name and reports.report_allowed(
                report, model, request.user, **self._caller()
            ):
                return Response(reports.run_report(report, model, request.user, **self._caller()))
        raise exceptions.NotFound()
