"""
snapadmin/api/history.py

REST access to the object history (:mod:`snapadmin.history`)::

    GET  history/<app_label>/<model_name>/<object_id>/?limit=50&offset=0
    POST history/<app_label>/<model_name>/<object_id>/<version_id>/restore/

Separate top-level URLs, so that a project's own ``@snap_action`` named
``history`` is never shadowed, and any kind of primary key works.
"""

from __future__ import annotations

from typing import Any

from django.apps import apps
from django.core.exceptions import ValidationError
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import exceptions, permissions, viewsets
from rest_framework.response import Response

from snapadmin import history
from snapadmin.api.authentication import SnapAPIAuthMixin, _refuses_get, token_has_permission
from snapadmin.api.views import (
    SnapAnonRateThrottle,
    SnapUserRateThrottle,
    TokenModelPermission,
)
from snapadmin.models import APIToken
from snapadmin.registry import get_model_meta, is_registered

DEFAULT_LIMIT = 50
MAX_LIMIT = 200


def _restore_verbs(model: Any) -> set[str]:
    """The writing methods ``model`` accepts through the API."""
    allowed = get_model_meta(model, "api_http_method_names", None)
    if allowed is None:
        read_only = get_model_meta(model, "api_read_only", False)
        allowed = [] if read_only else ["post", "put", "patch"]
    return {name.lower() for name in allowed} & {"post", "put", "patch"}


class HistoryPermission(TokenModelPermission):
    """Reading needs ``view`` on the model, restoring needs ``change``."""

    _action_map = {"list": "view", "restore": "change", "metadata": "view"}


class ObjectHistoryViewSet(SnapAPIAuthMixin, viewsets.ViewSet):
    """The versions of one object, and restoring one."""

    permission_classes = [permissions.IsAuthenticated, HistoryPermission]
    throttle_classes = [SnapAnonRateThrottle, SnapUserRateThrottle]

    @staticmethod
    def _snap_serves(model: Any, action: str, request: Any) -> bool:
        """Whether ``action`` can answer for ``model`` at all (the OpenAPI schema asks)."""
        if history.tracked_model(model) is None:
            return False
        return bool(_restore_verbs(model)) if action == "restore" else not _refuses_get(model)

    def _target(self) -> tuple[Any, str]:
        """``(model, key as stored)``; 404 unless the model is tracked and the
        object is visible to the caller."""
        try:
            model = apps.get_model(self.kwargs["app_label"], self.kwargs["model_name"])
            if not is_registered(model) or history.tracked_model(model) is None:
                raise exceptions.NotFound()
            pk = model._meta.pk.to_python(self.kwargs["object_id"])
        except (LookupError, ValidationError):
            raise exceptions.NotFound() from None
        from snapadmin.tenancy import scope_queryset

        if model._base_manager.filter(pk=pk).exists():
            visible = scope_queryset(model, model._default_manager.all())
            if not visible.filter(pk=pk).exists():
                raise exceptions.NotFound()
        elif not history.versions_for(model, pk).exists():
            raise exceptions.NotFound()
        return model, str(pk)

    def _number(self, name: str, default: int) -> int:
        raw = self.request.query_params.get(name, default)
        try:
            value = int(raw)
        except ValueError:
            value = -1
        if value < 0:
            raise exceptions.ValidationError({name: "Must be a non-negative integer."})
        return value

    @extend_schema(
        parameters=[
            OpenApiParameter("limit", int, description="At most 200; default 50."),
            OpenApiParameter("offset", int),
        ],
        responses=OpenApiTypes.OBJECT,
    )
    def list(self, request, app_label: str, model_name: str, object_id: str) -> Response:
        model, key = self._target()
        if _refuses_get(model):
            raise exceptions.MethodNotAllowed(request.method)
        limit = min(self._number("limit", DEFAULT_LIMIT), MAX_LIMIT)
        offset = self._number("offset", 0)
        versions = history.versions_for(model, key)
        # One more than asked for: the oldest shown is compared with it.
        rows = list(versions[offset : offset + limit + 1])
        names_actors = request.user.has_perm("snapadmin.view_snapobjectversion")
        results = []
        for index, version in enumerate(rows[:limit]):
            previous = rows[index + 1] if index + 1 < len(rows) else None
            changes = history.diff_versions(version, previous, request.user, api=True)
            snapshot = history.visible_snapshot(version, request.user, api=True)
            item = {
                "id": version.pk,
                "action": version.action,
                "timestamp": version.timestamp.isoformat(),
                "changed_fields": [name for name in version.changed_fields if name in snapshot],
                "changes": changes,
                "snapshot": snapshot,
            }
            if names_actors:
                item["actor"] = version.actor_repr or None
            results.append(item)
        return Response({"count": versions.count(), "results": results})

    @extend_schema(request=None, responses=OpenApiTypes.OBJECT)
    def restore(
        self, request, app_label: str, model_name: str, object_id: str, version_id: int
    ) -> Response:
        model, key = self._target()
        version = history.versions_for(model, key).filter(pk=version_id).first()
        if version is None:
            raise exceptions.NotFound()
        exists = model._base_manager.filter(pk=key).exists()
        if not _restore_verbs(model) & ({"put", "patch"} if exists else {"post"}):
            raise exceptions.MethodNotAllowed(request.method)
        if not exists:
            token = request.auth
            may_add = (
                token_has_permission(token, request.user, app_label, model_name, "add")
                if isinstance(token, APIToken)
                else request.user.has_perm(f"{app_label}.add_{model_name.lower()}")
            )
            if not may_add:
                raise exceptions.PermissionDenied()
        try:
            result = history.restore_version(version, user=request.user, request=request, api=True)
        except history.SnapObjectVersion.DoesNotExist:
            raise exceptions.NotFound() from None
        except ValidationError as exc:
            raise exceptions.ValidationError({"detail": exc.messages}) from exc
        return Response(
            {
                "id": str(result.instance.pk),
                "created": result.created,
                "restored": result.restored,
                "skipped": result.skipped,
            }
        )
