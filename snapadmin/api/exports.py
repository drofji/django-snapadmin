"""
snapadmin/api/exports.py

Asynchronous background export API.

    POST   /api/exports/                 start an export → returns a job (id + status)
    GET    /api/exports/                 list your export jobs
    GET    /api/exports/<id>/            poll status + progress (rows, %, ETA)
    POST   /api/exports/<id>/cancel/     request cancellation
    GET    /api/exports/<id>/download/   download the finished file

Only ``SnapModel`` targets are exportable, and the caller must hold the model's
``view`` permission (token ``allowed_models`` scope applies). Jobs are private to
their requester; superusers see all.

``export_format`` is ``csv``, ``json`` (newline-delimited) or ``xlsx``. XLSX needs
the optional ``[xlsx]`` extra, and is rejected here with a 400 when it is missing
rather than accepted as a job that can only fail in the worker.
"""

from collections.abc import Mapping
from typing import Any

from django.apps import apps
from django.core.exceptions import PermissionDenied
from django.db import models as django_models
from django.http import FileResponse
from django.utils import timezone
from rest_framework import mixins, permissions, serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response

from snapadmin.api.authentication import SnapAPIAuthMixin, _refuses_get, token_has_permission
from snapadmin.exporting import (
    CONTENT_TYPES,
    _new_export_job,
    _spec_model,
    export_enabled,
    export_file_name,
    get_export_source_spec,
    get_export_storage,
    user_can_start_export_source,
    xlsx_available,
)
from snapadmin.masking import _hidden_fields
from snapadmin.models import APIToken, SnapExportJob
from snapadmin.registry import is_registered
from snapadmin.tenancy import _bound_api_token, get_current_tenant

#: JSON-compatible scalar/collection values a filter value may hold.
FilterValue = str | int | float | bool | list[object] | None


def _allowed_filters_for_model(model: type[django_models.Model]) -> dict[str, set[str]]:
    """Allowlist of own-field name -> permitted lookup suffixes for export filters.

    Only concrete fields declared directly on ``model`` itself are eligible (mirrors
    the field enumeration in ``snapadmin.api.filters._build_filters_for_model``, which
    builds django-filter ``FilterSet`` classes from the same "own field" notion) — a
    field without a ``column`` attribute is a reverse relation or a many-to-many, both
    of which require traversing a join and are therefore never allowlisted. Each
    eligible field maps to a small, type-appropriate set of lookup suffixes; a bare key
    (no ``__suffix``) is treated as ``exact``.
    """
    allowed: dict[str, set[str]] = {}
    for field in model._meta.get_fields():
        if not hasattr(field, "column"):
            continue
        name = field.name
        if isinstance(
            field,
            (
                django_models.CharField,
                django_models.TextField,
                django_models.EmailField,
                django_models.URLField,
                django_models.SlugField,
            ),
        ):
            allowed[name] = {"exact", "in", "icontains"}
        elif isinstance(field, django_models.UUIDField):
            allowed[name] = {"exact", "in"}
        elif isinstance(field, django_models.BooleanField):
            allowed[name] = {"exact"}
        elif isinstance(
            field,
            (
                django_models.IntegerField,
                django_models.BigIntegerField,
                django_models.SmallIntegerField,
                django_models.PositiveIntegerField,
                django_models.PositiveSmallIntegerField,
                django_models.FloatField,
                django_models.DecimalField,
            ),
        ):
            allowed[name] = {"exact", "in", "gte", "lte"}
        elif isinstance(field, (django_models.DateTimeField, django_models.DateField)):
            allowed[name] = {"exact", "in", "gte", "lte"}
        elif isinstance(field, django_models.ForeignKey):
            allowed[f"{name}_id"] = {"exact", "in"}
    return allowed


#: JSON value types a filter lookup can take; ``__in`` takes a list of them.
_FILTER_SCALARS = (str, int, float, bool, type(None))


def _validate_filter_shape(filters: object) -> dict[str, FilterValue]:
    """Refuse a ``filters`` payload that is not ``{lookup: value}`` of JSON scalars.

    The key allowlist below only reads keys, so it has to be handed a mapping:
    a JSON list used to pass it (its elements were read as keys) and fail in the
    worker, and a list of numbers crashed validation with a 500. Values are
    checked too, because ``qs.filter(**filters)`` accepts whatever it is given —
    a nested object is not a value any allowed lookup takes, and a string given
    to ``__in`` would silently match its individual characters.
    """
    if not isinstance(filters, dict):
        raise serializers.ValidationError(
            "filters must be a JSON object mapping a field lookup to a value, "
            'e.g. {"name__icontains": "widget"}.'
        )
    for key, value in filters.items():
        if key.endswith("__in"):
            if not isinstance(value, list):
                raise serializers.ValidationError(f"filters[{key!r}] must be a list.")
            if not all(isinstance(item, _FILTER_SCALARS) for item in value):
                raise serializers.ValidationError(
                    f"filters[{key!r}] must be a list of strings, numbers, booleans or nulls."
                )
        elif not isinstance(value, _FILTER_SCALARS):
            raise serializers.ValidationError(
                f"filters[{key!r}] must be a string, number, boolean or null."
            )
    return filters


def _validate_export_filters(
    model: type[django_models.Model],
    filters: dict[str, FilterValue],
    hidden_fields: frozenset[str] | set[str] = frozenset(),
) -> None:
    """Reject any ``filters`` key that is not an allowlisted own-field + safe lookup.

    Guards against ``qs.filter(**job.filters)`` (see ``snapadmin.exporting._run``) being
    used as a relation-traversal oracle: a caller authorized to export model A must not
    be able to reach fields on a related model B (``fk__field``, a reverse relation, a
    many-to-many, ...) that their ``view`` permission on A never covered, nor use an
    arbitrary Django lookup as a resource-exhaustion vector. ``hidden_fields`` (see
    ``snapadmin.masking._hidden_fields``: masked for a caller without PII access,
    or read-guarded by ``api_field_permissions``) is rejected the same way —
    ``job.total_rows`` would otherwise leak a match/no-match or exact count for a
    value the caller may not read.
    """
    allowed = _allowed_filters_for_model(model)
    rejected: list[str] = []
    for key in filters:
        field_name, _, lookup = key.partition("__")
        lookup = lookup or "exact"
        if (
            field_name not in allowed
            or lookup not in allowed[field_name]
            or field_name in hidden_fields
        ):
            rejected.append(key)
    if rejected:
        # Keyed by the field, like every other filters error; repr() so an
        # empty or whitespace key is still visible in the message.
        raise serializers.ValidationError(
            {
                "filters": (
                    f"Invalid filter key(s): {', '.join(repr(key) for key in sorted(rejected))}. "
                    "Filters may only target the exported model's own fields with an allowed "
                    "lookup (no relation traversal)."
                )
            }
        )


class ExportJobSerializer(serializers.ModelSerializer):
    progress_percent = serializers.IntegerField(read_only=True)
    eta_seconds = serializers.IntegerField(read_only=True, allow_null=True)
    eta_at = serializers.DateTimeField(read_only=True, allow_null=True)
    download_url = serializers.SerializerMethodField()

    class Meta:
        model = SnapExportJob
        fields = [
            "id",
            "app_label",
            "model",
            "export_format",
            "filters",
            "source",
            "status",
            "total_rows",
            "processed_rows",
            "progress_percent",
            "eta_seconds",
            "eta_at",
            "error",
            "created_at",
            "started_at",
            "finished_at",
            "download_url",
        ]
        read_only_fields = [
            "id",
            "source",
            "status",
            "total_rows",
            "processed_rows",
            "error",
            "created_at",
            "started_at",
            "finished_at",
        ]

    def get_download_url(self, obj) -> str | None:
        if obj.status != SnapExportJob.Status.COMPLETED:
            return None
        request = self.context.get("request")
        url = f"/api/exports/{obj.pk}/download/"
        return request.build_absolute_uri(url) if request else url


class ExportJobCreateSerializer(serializers.ModelSerializer):
    class Meta:
        model = SnapExportJob
        fields = ["app_label", "model", "export_format", "filters", "source"]
        extra_kwargs = {
            "source": {
                "help_text": "Name of a dict entry of SNAPADMIN_EXPORT_SOURCES; app_label and "
                "model may then be omitted."
            }
        }

    def get_fields(self):
        fields = super().get_fields()
        data = getattr(self, "initial_data", None)
        if isinstance(data, Mapping) and data.get("source"):
            # Filled in from the source's entry by validate().
            fields["app_label"].required = False
            fields["model"].required = False
        return fields

    def _resolve_source(self, attrs: dict[str, Any]) -> None:
        """Fill and check ``app_label``/``model`` against the named source."""
        name = attrs["source"]
        request = self.context["request"]
        spec = get_export_source_spec(name)
        source_model = None if spec is None else _spec_model(spec)
        # One answer for unknown, plain and forbidden, so names cannot be probed.
        if (
            spec is None
            or source_model is None
            or not user_can_start_export_source(request.user, spec)
            or not _can_view(request, source_model._meta.app_label, source_model._meta.object_name)
        ):
            raise serializers.ValidationError({"source": f"Unknown export source '{name}'."})
        opts = source_model._meta
        errors = {}
        if attrs.get("app_label", opts.app_label) != opts.app_label:
            errors["app_label"] = f"Export source '{name}' belongs to {opts.label}."
        if attrs.get("model", opts.model_name).lower() != opts.model_name:
            errors["model"] = f"Export source '{name}' belongs to {opts.label}."
        if errors:
            raise serializers.ValidationError(errors)
        # The spelling a token's ``allowed_models`` uses.
        attrs["app_label"], attrs["model"] = opts.app_label, opts.object_name

    def validate_filters(self, value: object) -> dict[str, FilterValue]:
        return _validate_filter_shape(value)

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if attrs.get("source"):
            self._resolve_source(attrs)
        app_label: str = attrs["app_label"]
        model_name: str = attrs["model"]
        try:
            model = apps.get_model(app_label, model_name)
        except LookupError:
            raise serializers.ValidationError(
                f"Unknown model '{app_label}.{model_name}'."
            ) from None
        if not is_registered(model):
            raise serializers.ValidationError("Only SnapModel-backed models can be exported.")

        request = self.context["request"]
        # A registered source says itself that its model may be exported.
        unreadable = not attrs.get("source") and _refuses_get(model)
        if unreadable or not _can_view(request, app_label, model_name):
            raise serializers.ValidationError("You do not have permission to export this model.")

        if attrs.get("export_format") == SnapExportJob.Format.XLSX and not xlsx_available():
            raise serializers.ValidationError(
                "XLSX export needs the optional openpyxl dependency: "
                "`pip install django-snapadmin[xlsx]`. Use csv or json instead."
            )

        filters = attrs.get("filters") or {}
        if filters:
            _validate_export_filters(model, filters, _hidden_fields(request.user, model))
        return attrs


def _can_view(request, app_label: str, model_name: str) -> bool:
    """Mirror the model-view permission check used by the CRUD API."""
    token = getattr(request, "auth", None)
    if isinstance(token, APIToken):
        return token_has_permission(token, request.user, app_label, model_name, "view")
    user = getattr(request, "user", None)
    if user is None or not user.is_authenticated:
        return False
    return user.has_perm(f"{app_label}.view_{model_name.lower()}")


class ExportJobViewSet(
    SnapAPIAuthMixin,
    mixins.CreateModelMixin,
    mixins.RetrieveModelMixin,
    mixins.ListModelMixin,
    viewsets.GenericViewSet,
):
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        qs = SnapExportJob.objects.all()
        if not self.request.user.is_superuser:
            qs = qs.filter(requested_by=self.request.user)
        if _bound_api_token(self.request) is not None:
            # A tenant-bound token never reaches another tenant's job or file, not
            # even its owner's. A blank job is of a model without tenants.
            qs = qs.filter(tenant_id__in=["", str(get_current_tenant())])
        return qs

    def get_serializer_class(self):
        return ExportJobCreateSerializer if self.action == "create" else ExportJobSerializer

    def create(self, request, *args, **kwargs):
        if not export_enabled():
            return Response(
                {"detail": "Background export is disabled."}, status=status.HTTP_403_FORBIDDEN
            )
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        # Enqueue the worker (runs synchronously under CELERY_TASK_ALWAYS_EAGER).
        # Celery is an optional dependency — surface a clear 503 instead of a raw
        # ModuleNotFoundError (500) when it is not installed/configured.
        try:
            from snapadmin.tasks import run_export
        except ImportError:
            return Response(
                {
                    "detail": "Background export requires Celery. Install it with "
                    "`pip install django-snapadmin[celery]` and configure a broker "
                    "(CELERY_BROKER_URL)."
                },
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        # #FUT1b: capture the submitter's tenant now, while a request (and
        # therefore a resolvable tenant context) is in hand — run_export_job
        # replays it via snapadmin.tenancy.use_tenant() when the worker
        # actually runs, since a Celery task has no request of its own.
        data = dict(serializer.validated_data)
        names = (data.pop("app_label"), data.pop("model"))
        try:
            job = _new_export_job(
                apps.get_model(*names),
                names,
                requested_by=request.user,
                tenant=get_current_tenant(),
                **data,
            )
        except PermissionDenied as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_403_FORBIDDEN)
        run_export.delay(str(job.pk))

        job.refresh_from_db()
        output = ExportJobSerializer(job, context={"request": request})
        return Response(output.data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=["post"])
    def cancel(self, request, pk=None):
        job = self.get_object()
        if job.is_finished:
            return Response(
                {"detail": f"Job already {job.status}."}, status=status.HTTP_409_CONFLICT
            )
        job.status = SnapExportJob.Status.CANCELLED
        # finished_at stamps every terminal status, cancellation included — the
        # export-retention purge (SNAPADMIN_EXPORT_RETENTION_DAYS) measures its
        # window on this field, and a cancelled job can leave a real partial
        # file on disk (see snapadmin.exporting's module docstring) that needs
        # to be reachable by that sweep just like a completed job's file.
        job.finished_at = timezone.now()
        job.save(update_fields=["status", "finished_at"])
        return Response(ExportJobSerializer(job, context={"request": request}).data)

    @action(detail=True, methods=["get"])
    def download(self, request, pk=None):
        job = self.get_object()
        if job.status != SnapExportJob.Status.COMPLETED:
            return Response(
                {"detail": f"Job is '{job.status}', not ready for download."},
                status=status.HTTP_409_CONFLICT,
            )
        storage = get_export_storage()
        name = export_file_name(job)
        if not storage.exists(name):
            return Response(
                {"detail": "Export file is no longer available."}, status=status.HTTP_410_GONE
            )
        content_type = CONTENT_TYPES.get(job.export_format, "application/octet-stream")
        return FileResponse(
            storage.open(name, "rb"),
            as_attachment=True,
            filename=job.file_name,
            content_type=content_type,
        )
