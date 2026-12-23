"""
snapadmin/api/schema.py

The OpenAPI generator that lists every ``@snap_action`` as its own operation,
for the caller who asks.

The served views are in :mod:`snapadmin.api.schema_views`. A project with its
own schema view, or one using ``manage.py spectacular``, points
``SPECTACULAR_SETTINGS["DEFAULT_GENERATOR_CLASS"]`` at
``snapadmin.api.schema.SnapSchemaGenerator``.

Not imported by :mod:`snapadmin.api`: it imports the views, which need the apps.
"""

import weakref
from types import SimpleNamespace
from typing import Any

from django.apps import apps
from drf_spectacular.generators import SchemaGenerator
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema

from snapadmin.api.history import ObjectHistoryViewSet
from snapadmin.api.reports import ReportViewSet
from snapadmin.api.views import (
    _READ_ONLY_METHODS,
    DynamicModelViewSet,
    TokenModelPermission,
    iter_snap_actions,
    resolve_action_serializer,
    snap_action_allowed,
)
from snapadmin.registry import is_registered

_PATH_PLACEHOLDERS = ("{app_label}", "{model_name}", "{action_name}")


def _registered_models() -> list[type]:
    return [model for model in apps.get_models() if is_registered(model)]


class SnapSchemaGenerator(SchemaGenerator):
    """drf-spectacular's generator plus one operation per ``@snap_action``.

    With a request, only the actions its caller may run are listed (an anonymous
    reader sees none); without one (``manage.py spectacular``), all are. With
    ``public=False`` a generic model operation stays only when the caller may use
    it on at least one model, and ``app_label``/``model_name`` list those.

    The history and report operations are narrowed like that in every schema, to
    the models that answer them; an anonymous reader is not told their names.
    """

    _request: Any = None

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._attached: list = []

    def _attach_schema(self, view, schema) -> None:
        """Set ``view.schema``. DRF stores it globally, so the view gets a weak
        reference and this generator keeps the schema alive. Newer drf-spectacular
        versions have a private method for this; the oldest supported one has not."""
        view.schema = weakref.proxy(schema)
        self._attached.append(schema)

    def parse(self, input_request, public):
        self._request = input_request
        return super().parse(input_request, public)

    def has_view_permissions(self, path, method, view):
        if isinstance(view, (ObjectHistoryViewSet, ReportViewSet)):
            return self._caller() is not None  # filtered for the caller already
        if not isinstance(view, DynamicModelViewSet):
            return super().has_view_permissions(path, method, view)
        if getattr(view, "_snap_concrete", False):
            return True  # filtered for the caller when it was added
        models = self._reachable_models(method, view.action)
        if models:
            self._narrow_to_models(view, models)
        return bool(models)

    def _caller(self) -> Any:
        """The request, when somebody is logged in on it."""
        request = self._request
        return request if request is not None and request.user.is_authenticated else None

    def _answers_for_a_model(self, view) -> bool:
        """Drop a history or report operation no model answers (for this caller),
        and list the models that do; other views are left alone."""
        if not isinstance(view, (ObjectHistoryViewSet, ReportViewSet)):
            return True
        caller = self._caller()
        models = [
            model
            for model in _registered_models()
            if view._snap_serves(model, view.action, caller)
            and (caller is None or self._permitted(view, model, caller))
        ]
        if models and (caller is not None or self._request is None):
            self._narrow_to_models(view, models)
        return bool(models)

    def _permitted(self, view, model, request) -> bool:
        target = SimpleNamespace(
            action=view.action,
            kwargs={"app_label": model._meta.app_label, "model_name": model._meta.object_name},
        )
        return all(
            permission().has_permission(request, target) for permission in view.permission_classes
        )

    def _narrow_to_models(self, view, models) -> None:
        self._narrow_parameters(
            view,
            {
                "app_label": sorted({model._meta.app_label for model in models}),
                "model_name": sorted({model._meta.object_name for model in models}),
            },
        )

    def _get_paths_and_endpoints(self):
        endpoints = super()._get_paths_and_endpoints()
        callbacks = {
            (path_regex, method): callback for _path, path_regex, method, callback in self.endpoints
        }
        endpoints = [entry for entry in endpoints if self._answers_for_a_model(entry[3])]
        concrete = []
        for path, path_regex, method, view in endpoints:
            if isinstance(view, DynamicModelViewSet) and view.action == "dispatch_action":
                callback = callbacks[path_regex, method]
                concrete += self._action_endpoints(path, path_regex, method, callback)
        return endpoints + concrete

    def _action_endpoints(self, path, path_regex, method, callback):
        """The concrete entries behind one generic dispatcher path and method."""
        verb = method.lower()
        detail = "<int:pk>" in path_regex
        for model in _registered_models():
            for spec in iter_snap_actions(model):
                if spec.detail != detail or verb not in spec.methods:
                    continue
                if (
                    verb
                    not in self._model_view(model, "dispatch_action")._resolve_http_method_names()
                ):
                    continue
                if self._request is not None and not self._may_run(model, spec):
                    continue
                concrete_path = path
                for placeholder, value in zip(
                    _PATH_PLACEHOLDERS,
                    (model._meta.app_label, model._meta.object_name, spec.name),
                    strict=True,
                ):
                    concrete_path = concrete_path.replace(placeholder, value)
                view = self.create_view(callback, method)
                view._snap_concrete = True
                view.get_queryset = lambda model=model: SimpleNamespace(model=model)
                self._attach_schema(view, self._action_schema(model, spec, verb))
                yield concrete_path, path_regex, method, view

    def _action_schema(self, model, spec, verb):
        meta = model._meta
        operation_id = f"{meta.app_label}_{meta.model_name}_{spec.name}"
        if len(spec.methods) > 1:
            operation_id = f"{operation_id}_{verb}"
        parameters = []
        if spec.detail:
            parameters.append(OpenApiParameter("id", OpenApiTypes.INT, OpenApiParameter.PATH))
        request = None
        if spec.input is not None:
            serializer = resolve_action_serializer(spec.input)
            if verb in _READ_ONLY_METHODS:
                parameters.append(serializer)
            else:
                request = serializer

        def holder():
            """Carries the schema class that extend_schema builds."""

        extend_schema(
            operation_id=operation_id,
            tags=[f"{meta.app_label}.{meta.object_name}"],
            summary=spec.summary or None,
            description=spec.description,
            parameters=parameters,
            request=request,
            responses={200: resolve_action_serializer(spec.output) or OpenApiTypes.OBJECT},
        )(holder)
        return holder.kwargs["schema"]()

    def _model_view(self, model, action):
        view = DynamicModelViewSet()
        view.action = action
        view.kwargs = {"app_label": model._meta.app_label, "model_name": model._meta.object_name}
        return view

    def _may_run(self, model, spec) -> bool:
        return snap_action_allowed(self._request.user, self._request.auth, model, spec)

    def _reachable_models(self, method, action) -> list[type]:
        """The models whose ``action`` the caller may call with ``method``."""
        request = self._request
        if request is None or not request.user.is_authenticated:
            return []
        verb = method.lower()
        reachable = []
        for model in _registered_models():
            view = self._model_view(model, action)
            if verb not in view._resolve_http_method_names():
                continue
            if action == "dispatch_action":
                allowed = any(
                    verb in spec.methods and self._may_run(model, spec)
                    for spec in iter_snap_actions(model)
                )
            else:
                allowed = TokenModelPermission().has_permission(request, view)
            if allowed:
                reachable.append(model)
        return reachable

    def _narrow_parameters(self, view, enums) -> None:
        """Give ``view``'s path parameters an ``enum``."""

        class Narrowed(view.schema.__class__):
            def get_operation(self, *args, **kwargs):
                operation = super().get_operation(*args, **kwargs)
                for parameter in (operation or {}).get("parameters", []):
                    if parameter["in"] == "path" and parameter["name"] in enums:
                        parameter["schema"] = {
                            **parameter["schema"],
                            "enum": enums[parameter["name"]],
                        }
                return operation

        self._attach_schema(view, Narrowed())
