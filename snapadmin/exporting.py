"""
snapadmin/exporting.py

Asynchronous, fault-tolerant background export of model rows.

Large synchronous exports time out; this module streams a model's rows to a
CSV, JSON or XLSX file in chunks, tracking progress on a :class:`SnapExportJob`
so an API consumer can poll status / ETA, cancel, and download the result.

Design notes
------------
* **Chunked** — rows are pulled ``SNAPADMIN_EXPORT_CHUNK_SIZE`` at a time
  (default 1000), ordered by primary key for a stable window.
* **Primary-key cursor (no OFFSET drift)** — paging uses ``pk__gt=<last pk>``
  rather than ``LIMIT/OFFSET``. A concurrent insert or delete elsewhere in the
  table can no longer shift the window and silently skip or duplicate a row, the
  way an ``OFFSET`` slice would. The last exported pk is persisted on the job as
  ``cursor_pk``.
* **Crash-safe resume** — each chunk is written to the (local) working file and
  ``fsync``-ed **before** the ``(cursor_pk, cursor_bytes)`` checkpoint is
  persisted, so a crash between the two can only ever leave the file with an
  *extra*, uncheckpointed tail — never a missing one. On resume the working file
  is first truncated back to ``cursor_bytes`` (the byte length confirmed at
  ``cursor_pk``), discarding that unconfirmed tail, and export continues from
  ``pk__gt=cursor_pk``. Re-processing is therefore idempotent: nothing already
  confirmed is repeated and nothing is lost.
* **Single-flight** — :func:`run_export_job` claims a job with an atomic
  compare-and-set (``pending``/``failed`` → ``processing``); a second worker that
  finds the job already ``processing`` bails out immediately, so two workers can
  never interleave writes into the same file. Tradeoff: a worker that crashes
  mid-``processing`` leaves the job stuck in ``processing`` (there is no
  heartbeat/TTL). Such a job needs an operator to reset its status (e.g. to
  ``pending`` via the admin/API) to be retried — at which point the crash-safe
  resume above continues from the last checkpoint rather than restarting.
* **Configurable storage** — the finished file is published through Django's
  storage API (``SNAPADMIN_EXPORT_STORAGE``, defaulting to a local
  ``FileSystemStorage`` rooted at :func:`export_dir`), so the download endpoint
  can serve it even when the web process and the Celery worker run on separate
  filesystems (S3, GCS, shared network storage, …).
* **Cancellable** — before each chunk the job's status is re-read; once it flips
  to ``cancelled`` the writer stops and leaves the partial file in place.
* **ES_ONLY models** — such a model has no table, so its rows are streamed with
  ``es_scan`` (no ``SNAPADMIN_ES_SEARCH_LIMIT`` cap). Only the stored columns
  are written: the primary key and the mapped, unencrypted fields. A filter is an
  exact value of one of them, or ``pk``/``id`` (``__in``); any other fails the
  job. ``es_scan`` cannot be resumed, so a re-dispatched job starts over, and a
  failed one (an outage, Elasticsearch switched off) leaves no file.
* **PII-aware** — ``SNAPADMIN_MASKED_FIELDS`` values are masked (see
  :mod:`snapadmin.masking`) unless the job's ``requested_by`` holds PII
  access, mirroring the REST serializer so an export can't be used to bypass
  masking a caller sees everywhere else in the API.
* **Line-based vs container formats** — everything above describes ``csv`` and
  ``json`` (newline-delimited), which are appended chunk by chunk. ``xlsx`` is a
  *container*: a workbook is a zip archive that only becomes readable once it is
  closed, so it cannot be appended to mid-stream and a half-written one is not a
  smaller export, it is a corrupt file. It is therefore written by
  :class:`_WorkbookWriter`, which streams the chunks into ``openpyxl``'s
  write-only workbook (spooled to a temporary file, so memory stays at one chunk)
  and moves the finished workbook into place in a single ``os.replace``. Two
  deliberate consequences: an ``xlsx`` job **does not resume** — a re-dispatched
  one re-exports from the first row — and a cancelled or failed ``xlsx`` job
  leaves **no** partial file to download, where a cancelled ``csv`` leaves the
  rows it managed to write. ``openpyxl`` is an optional dependency (the
  ``[xlsx]`` extra); requesting the format without it fails the job with a
  pointed ``ImproperlyConfigured`` rather than a ``ModuleNotFoundError``.
"""

from __future__ import annotations

import csv
import datetime
import importlib.util
import io
import json
import os
import re
from contextlib import AbstractContextManager
from dataclasses import dataclass
from decimal import Decimal
from functools import partial
from itertools import islice
from typing import Any, Callable, Iterator, Protocol, cast

from django.apps import apps
from django.conf import settings
from django.core.exceptions import FieldDoesNotExist, ImproperlyConfigured, PermissionDenied
from django.core.files import File
from django.core.files.storage import FileSystemStorage, Storage
from django.utils import timezone
from django.utils.module_loading import import_string

from snapadmin.audit import field_is_encrypted
from snapadmin.conf import get_setting
from snapadmin.es.errors import SnapEsUnavailable
from snapadmin.es.queryset import _PK_LOOKUPS, _matches
from snapadmin.es.storage import EsStorageMode
from snapadmin.logging_config import get_logger
from snapadmin.masking import (
    _field_rules,
    _unreadable_path,
    get_masked_fields,
    mask_field,
    user_can_view_pii,
)

logger = get_logger(__name__)

#: Download ``Content-Type`` per export format. An unknown value (a row written
#: before a format was retired, or by something other than the API) downloads as
#: a generic binary attachment rather than being mislabelled as text.
CONTENT_TYPES: dict[str, str] = {
    "csv": "text/csv",
    "json": "application/x-ndjson",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
}


def export_enabled() -> bool:
    return bool(get_setting("SNAPADMIN_EXPORT_ENABLED", True))


def export_chunk_size() -> int:
    return max(1, int(get_setting("SNAPADMIN_EXPORT_CHUNK_SIZE", 1000)))


def export_retention_days() -> int | None:
    """``SNAPADMIN_EXPORT_RETENTION_DAYS``, or ``None`` when retention is off.

    Unset (``None``) by default — unlike :attr:`SnapModel.data_retention_days`
    or the audit log's ``SNAPADMIN_AUDIT_RETENTION_DAYS`` (both on by
    default), this purge deletes files a project may want to keep around (a
    downloaded report, an archival export), so it is opt-in rather than
    on-by-default. See :func:`purge_expired_export_jobs`.
    """
    value = get_setting("SNAPADMIN_EXPORT_RETENTION_DAYS", None)
    if value in (None, ""):
        return None
    days = int(value)
    return days if days > 0 else None


#: Directory name of the default export location — and of the pre-0.1.0b12 one.
_EXPORT_DIR_NAME = "snapadmin_exports"


def _effective_export_dir() -> str:
    """The configured or default export directory, without creating it."""
    configured = get_setting("SNAPADMIN_EXPORT_DIR", "")
    if configured:
        return str(configured)
    base = getattr(settings, "BASE_DIR", None) or os.getcwd()
    return os.path.join(str(base), _EXPORT_DIR_NAME)


def export_dir() -> str:
    """Directory the (local) working export files are written to, created if missing.

    ``SNAPADMIN_EXPORT_DIR``, or else ``BASE_DIR/snapadmin_exports`` (the current
    working directory when the project has no ``BASE_DIR``), created with mode
    ``0o700``. Never ``MEDIA_ROOT``: a project serving its media would publish
    every export by URL (``snapadmin.W039``).

    This is also the location of the default :func:`get_export_storage` backend,
    so with no ``SNAPADMIN_EXPORT_STORAGE`` configured the working file and the
    published file are one and the same.
    """
    path = _effective_export_dir()
    if get_setting("SNAPADMIN_EXPORT_DIR", ""):
        os.makedirs(path, exist_ok=True)
    else:
        os.makedirs(path, mode=0o700, exist_ok=True)
    return path


class _DefaultExportStorage(FileSystemStorage):
    """The default export storage, which still sees files written before 0.1.0b12.

    Those live under ``MEDIA_ROOT/snapadmin_exports``. A file missing here is
    read from there, and deleting a file removes it from both places; nothing is
    ever written there. Names are resolved by a ``FileSystemStorage`` rooted at
    that directory, so one that escapes it is refused as usual.
    """

    def __init__(self, location: str, legacy_location: str) -> None:
        super().__init__(location=location)
        self._legacy = FileSystemStorage(location=legacy_location)

    def _holding(self, name: str) -> FileSystemStorage | None:
        """The legacy storage, when only it has ``name``."""
        if not super().exists(name) and self._legacy.exists(name):
            return self._legacy
        return None

    def exists(self, name):
        return super().exists(name) or self._legacy.exists(name)

    def _open(self, name, mode="rb"):
        legacy = self._holding(name) if "r" in mode else None
        return legacy.open(name, mode) if legacy else super()._open(name, mode)

    def delete(self, name):
        super().delete(name)
        self._legacy.delete(name)

    def get_modified_time(self, name):
        legacy = self._holding(name)
        return legacy.get_modified_time(name) if legacy else super().get_modified_time(name)

    def listdir(self, path):
        directories, files = super().listdir(path)
        try:
            old_directories, old_files = self._legacy.listdir(path)
        except FileNotFoundError:
            return directories, files
        return sorted({*directories, *old_directories}), sorted({*files, *old_files})


def get_export_storage() -> Storage:
    """Return the storage backend export files are published to and served from.

    Defaults to a local :class:`~django.core.files.storage.FileSystemStorage`
    rooted at :func:`export_dir`. Set ``SNAPADMIN_EXPORT_STORAGE`` to the dotted
    path of an alternative ``Storage`` subclass (e.g. an S3 / GCS backend) to
    make the feature deployment-topology-agnostic; the class is instantiated with
    no arguments, so it must be configured through its own settings.
    """
    configured = get_setting("SNAPADMIN_EXPORT_STORAGE", "")
    if configured:
        storage_cls = import_string(configured) if isinstance(configured, str) else configured
        return storage_cls()
    media_root = getattr(settings, "MEDIA_ROOT", "")
    if media_root and not get_setting("SNAPADMIN_EXPORT_DIR", ""):
        return _DefaultExportStorage(export_dir(), os.path.join(str(media_root), _EXPORT_DIR_NAME))
    return FileSystemStorage(location=export_dir())


def export_file_name(job) -> str:
    """Storage-relative name of the export file for ``job``."""
    return job.file_name or f"export_{job.pk}.{job.export_format}"


def output_path(job) -> str:
    """Absolute path of the local working file for ``job``.

    Retained for callers that read the file directly on the worker's filesystem;
    the download endpoint reads through :func:`get_export_storage` instead. A file
    written before 0.1.0b12 is found at its old place under ``MEDIA_ROOT``.
    """
    name = export_file_name(job)
    path = os.path.join(export_dir(), name)
    if not os.path.exists(path):
        storage = get_export_storage()
        if isinstance(storage, _DefaultExportStorage) and storage.exists(name):
            return storage._legacy.path(name)
    return path


def _working_path(name: str) -> str:
    """Absolute path of the local working file for storage-relative ``name``."""
    return os.path.join(export_dir(), name)


def _export_fields(model) -> list[str]:
    """Concrete, non-relational-reverse field names to include in the export."""
    return [f.name for f in model._meta.fields]


class ExportRowSource(Protocol):
    """The row-source contract the export writer drives.

    A source owns *what* rows to export and *how* each row looks; the writer owns
    everything else — chunking, progress, cancellation, crash-safe resume and
    storage. This lets a project export a set defined by a structured Elasticsearch
    query, an explicit key list, or a custom document shape without subclassing the
    job or its runner. Register one under a name in ``SNAPADMIN_EXPORT_SOURCES`` (a
    ``{name: "dotted.path.to.factory"}`` map, where the factory is
    ``factory(job) -> ExportRowSource``) and set ``SnapExportJob.source`` to that
    name. Blank ``source`` (the default) uses the built-in ORM source.
    """

    def field_names(self) -> list[str]:
        """Column order — the CSV header and the keys written from each row dict."""

    def count(self) -> int:
        """Total row count, for progress/ETA (may be an estimate)."""

    def iter_batches(
        self, *, cursor: str | None, chunk_size: int
    ) -> Iterator[tuple[list[dict], str]]:
        """Yield ``(rows, next_cursor)`` starting *after* ``cursor``.

        ``rows`` is a list of dicts keyed by :meth:`field_names`; ``next_cursor`` is
        an opaque string the writer checkpoints and passes back as ``cursor`` on a
        resume, so a source must be able to continue deterministically from it.
        ``cursor`` is ``None`` on a fresh run. Apply any PII masking here — the
        writer serializes the rows verbatim.
        """


class _DefaultOrmSource:
    """Built-in source: ``model.objects.filter(**job.filters)`` as raw column rows,
    paged by a primary-key cursor and PII-masked per the job's requester. This is
    the behaviour a blank ``SnapExportJob.source`` keeps, byte-for-byte."""

    def __init__(self, job) -> None:
        model = job.target_model()
        self._pk_attname = model._meta.pk.attname
        self._model_key = (model._meta.app_label, model._meta.model_name)
        self._requested_by = job.requested_by
        self._masked = (
            set()
            if user_can_view_pii(job.requested_by)
            else set(get_masked_fields(model._meta.app_label, model._meta.model_name))
        )
        self._prepare(model, job.filters or {})

    def _prepare(self, model, filters: dict) -> None:
        self._fields = _export_fields(model)
        qs = model.objects.all()
        if filters:
            qs = qs.filter(**filters)
        self._qs = qs.order_by("pk")

    def _mask(self, batch: list[dict]) -> list[dict]:
        for row in batch:
            for name in self._masked:
                if name in row:
                    row[name] = mask_field(*self._model_key, name, row[name], self._requested_by)
        return batch

    def field_names(self) -> list[str]:
        return self._fields

    def count(self) -> int:
        return self._qs.count()

    def iter_batches(
        self, *, cursor: str | None, chunk_size: int
    ) -> Iterator[tuple[list[dict], str]]:
        while True:
            chunk_qs = self._qs.filter(pk__gt=cursor) if cursor is not None else self._qs
            batch = list(chunk_qs[:chunk_size].values(*self._fields))
            if not batch:
                return
            cursor = str(batch[-1][self._pk_attname])
            yield self._mask(batch), cursor


def _field_equals(field, expected: object, obj) -> bool:
    return field.to_python(getattr(obj, field.attname)) == expected


class _EsOnlySource(_DefaultOrmSource):
    """The built-in source for an ``ES_ONLY`` model: the index is its only copy.

    Streams ``es_scan`` (tenant-scoped like every ES query) and applies the job's
    filters itself, refusing one it cannot apply rather than ignoring it.
    """

    #: ``es_scan`` takes no starting position, so a re-dispatched job starts over.
    resumable = False

    def _prepare(self, model, filters: dict) -> None:
        if not getattr(settings, "ELASTICSEARCH_ENABLED", False):
            raise SnapEsUnavailable(
                f"{model.__name__} is ES_ONLY and ELASTICSEARCH_ENABLED is off: "
                "its rows cannot be read."
            )
        self._model = model
        stored = {model._meta.pk.name, *(model.get_es_mapping() or {})}
        self._columns = [
            field
            for field in model._meta.fields
            if field.name in stored and not field_is_encrypted(model, field.name)
        ]
        self._fields = [field.name for field in self._columns]
        self._conditions = [self._condition(key, value) for key, value in filters.items()]

    def _condition(self, key: str, value: object) -> Callable[[Any], bool]:
        if key in _PK_LOOKUPS:
            return partial(_matches, key=key, value=value)
        name = key.removesuffix("__exact")
        for field in self._columns:
            if name in (field.name, field.attname):
                # Compared as the field's own type: a filter may carry "5" for 5.
                expected = field.to_python(value)
                return partial(_field_equals, field, expected)
        raise ValueError(
            f"Export filter {key!r} cannot be applied to {self._model._meta.label}: it is "
            "ES_ONLY, which takes an exact value of a stored field, or pk/id (__in)."
        )

    def _scan(self, page_size: int | None = None) -> Iterator[Any]:
        for obj in self._model.es_scan(page_size=page_size):
            if all(condition(obj) for condition in self._conditions):
                yield obj

    def count(self) -> int:
        if not self._conditions:
            return self._model.es_count()
        return sum(1 for _ in self._scan())

    def _row(self, obj) -> dict:
        row = {}
        for field in self._columns:
            value = field.value_from_object(obj)
            # The document holds JSON types; hand on what a database row would.
            row[field.name] = None if value is None else field.to_python(value)
        return row

    def iter_batches(
        self, *, cursor: str | None, chunk_size: int
    ) -> Iterator[tuple[list[dict], str]]:
        # ES refuses a page above index.max_result_window (10,000 by default).
        rows = self._scan(min(chunk_size, 10_000))
        while batch := [self._row(obj) for obj in islice(rows, chunk_size)]:
            yield self._mask(batch), str(batch[-1][self._pk_attname])


@dataclass(frozen=True)
class ExportSourceSpec:
    """A dict entry of ``SNAPADMIN_EXPORT_SOURCES``: a source that may be started
    through REST, ``snapadmin_export`` and (with ``admin``) an admin action."""

    name: str
    factory: str | Callable[[Any], ExportRowSource]
    model_label: str
    permission: str
    label: str
    admin: bool
    masks_pii: bool


def _export_sources() -> dict:
    registry = get_setting("SNAPADMIN_EXPORT_SOURCES", None) or {}
    return registry if isinstance(registry, dict) else {}


def get_export_source_spec(name: str) -> ExportSourceSpec | None:
    """The spec of the dict entry ``name``; ``None`` for an unknown name, a plain
    (factory-only) entry and an incomplete dict (``snapadmin.E038``)."""
    entry = _export_sources().get(name)
    if not isinstance(entry, dict):
        return None
    factory, model, permission = (entry.get(key) for key in ("factory", "model", "permission"))
    if not factory or not isinstance(model, str) or not isinstance(permission, str):
        return None
    if not model or not permission:
        return None
    return ExportSourceSpec(
        name=name,
        factory=factory,
        model_label=model,
        permission=permission,
        label=str(entry.get("label") or name),
        # Only a real True: a string "False" must not open a door or lift masking.
        admin=entry.get("admin") is True,
        masks_pii=entry.get("masks_pii") is True,
    )


def _admin_source_specs() -> list[ExportSourceSpec]:
    specs = (get_export_source_spec(name) for name in _export_sources())
    return [spec for spec in specs if spec is not None and spec.admin]


def _spec_model(spec: ExportSourceSpec):
    """The model of ``spec``, or ``None`` when the label names none."""
    try:
        return apps.get_model(spec.model_label)
    except (LookupError, ValueError):
        return None


def user_can_start_export_source(user, spec: ExportSourceSpec) -> bool:
    """Whether ``user`` holds the source's ``permission`` *and* ``view`` on its model."""
    model = _spec_model(spec)
    if model is None or user is None or not (user.is_authenticated and user.is_active):
        return False
    view = f"{model._meta.app_label}.view_{model._meta.model_name}"
    return bool(user.has_perm(spec.permission) and user.has_perm(view))


def create_export_job(
    model,
    *,
    export_format: str = "csv",
    filters: dict | None = None,
    source: str = "",
    requested_by=None,
    tenant=None,
):
    """Create a pending ``SnapExportJob`` for ``model``; the caller runs or queues it.

    A tenant-scoped model needs exactly one ``tenant``: ``None`` and
    ``ALL_TENANTS`` raise ``PermissionDenied``. Permissions are the caller's to
    check. A dict ``source`` is refused (``ValueError``) for another model than
    its own.
    """
    return _new_export_job(
        model,
        (model._meta.app_label, model._meta.object_name),
        export_format=export_format,
        filters=filters,
        source=source,
        requested_by=requested_by,
        tenant=tenant,
    )


def _new_export_job(
    model,
    names: tuple[str, str],
    *,
    export_format: str = "csv",
    filters: dict | None = None,
    source: str = "",
    requested_by=None,
    tenant=None,
):
    """:func:`create_export_job`, storing ``names`` as the caller spelled them."""
    from snapadmin.models import SnapExportJob
    from snapadmin.tenancy import ALL_TENANTS, is_tenant_scoped

    spec = get_export_source_spec(source) if source else None
    if spec is not None and _spec_model(spec) is not model:
        raise ValueError(f"Export source {source!r} belongs to {spec.model_label}.")
    tenant_id = ""
    if is_tenant_scoped(model):
        if tenant is None or tenant is ALL_TENANTS or str(tenant) == "":
            raise PermissionDenied(
                f"No tenant is bound to this request — {model._meta.label} is "
                "tenant-scoped and refuses to create an export job with no "
                "tenant assigned."
            )
        tenant_id = str(tenant)
    return SnapExportJob.objects.create(
        app_label=names[0],
        model=names[1],
        export_format=export_format,
        filters=filters or {},
        source=source,
        requested_by=requested_by,
        tenant_id=tenant_id,
    )


class _MaskedSource:
    """A dict source without ``masks_pii``: every column named like a masked field
    of its model is masked here, for the job's requester. A renamed or combined
    column cannot be recognised."""

    def __init__(self, source: ExportRowSource, job, model) -> None:
        self._source = source
        self.resumable = getattr(source, "resumable", True)
        self._key = (model._meta.app_label, model._meta.model_name)
        self._requested_by = job.requested_by
        # Column name (field name or attname) -> the field whose rule applies.
        self._masked: dict[str, str] = {}
        if user_can_view_pii(job.requested_by):
            return
        for name in get_masked_fields(*self._key):
            self._masked[name] = name
            try:
                attname = getattr(model._meta.get_field(name), "attname", None)
            except FieldDoesNotExist:
                continue
            if attname:
                self._masked[attname] = name

    def field_names(self) -> list[str]:
        return self._source.field_names()

    def count(self) -> int:
        return self._source.count()

    def iter_batches(
        self, *, cursor: str | None, chunk_size: int
    ) -> Iterator[tuple[list[dict], str]]:
        for batch, next_cursor in self._source.iter_batches(cursor=cursor, chunk_size=chunk_size):
            yield [self._mask(row) for row in batch], next_cursor

    def _mask(self, row: dict) -> dict:
        masked = dict(row)
        for column, name in self._masked.items():
            if column in masked:
                masked[column] = mask_field(*self._key, name, masked[column], self._requested_by)
        return masked


def get_export_source(job) -> ExportRowSource:
    """Resolve the row source for ``job``.

    Blank ``job.source`` -> the built-in :class:`_DefaultOrmSource`. Otherwise the
    name is looked up in ``SNAPADMIN_EXPORT_SOURCES`` and its factory (a dotted
    path or a callable, alone or as the ``factory`` of a dict entry) is called
    with the job. A dict entry without ``masks_pii`` is wrapped so that masked
    columns are masked. An unknown name or an incomplete dict raises
    ``ImproperlyConfigured`` (surfaced as a failed job, never a crashed worker).
    """
    if not job.source:
        mode = getattr(job.target_model(), "es_storage_mode", None)
        return (_EsOnlySource if mode == EsStorageMode.ES_ONLY else _DefaultOrmSource)(job)
    dotted = _export_sources().get(job.source)
    if dotted is None:
        raise ImproperlyConfigured(
            f"Export source {job.source!r} is not registered in SNAPADMIN_EXPORT_SOURCES."
        )
    spec = None
    if isinstance(dotted, dict):
        spec = get_export_source_spec(job.source)
        model = None if spec is None else _spec_model(spec)
        if spec is None or model is None:
            raise ImproperlyConfigured(
                f"Export source {job.source!r} is incomplete (snapadmin.E038)."
            )
        dotted = spec.factory
    factory = import_string(dotted) if isinstance(dotted, str) else dotted
    if spec is None or spec.masks_pii:
        return factory(job)
    masked = _MaskedSource(factory(job), job, model)
    # Nothing to mask for this requester: the source itself does.
    return masked if masked._masked else masked._source


def _publish(storage: Storage, name: str, working_path: str) -> None:
    """Publish the finished working file into ``storage`` under ``name``.

    When the storage already stores files at ``working_path`` (the default local
    ``FileSystemStorage`` rooted at :func:`export_dir`), the working file *is* the
    published file and nothing needs copying. For any other backend the file is
    uploaded, replacing a stale copy from a previous run if present.
    """
    try:
        if os.path.abspath(storage.path(name)) == os.path.abspath(working_path):
            return
    except NotImplementedError:
        pass  # Remote storage (S3, GCS, …) — fall through to upload.
    if storage.exists(name):
        storage.delete(name)
    with open(working_path, "rb") as fh:
        storage.save(name, File(fh))


# ─────────────────────────────────────────────────────────────────────────────
# Format writers
#
# The chunk loop in _run owns rows, progress, cancellation and checkpoints; a
# writer owns the bytes. Splitting them is what lets a container format (XLSX)
# share the loop with the line-based ones without teaching the loop about zip
# archives — it only has to know whether the format can be resumed.
# ─────────────────────────────────────────────────────────────────────────────


class _ExportWriter(Protocol):
    """The sink contract :func:`_run` drives, one implementation per format."""

    #: Whether a re-dispatched job may continue from ``(cursor_pk, cursor_bytes)``
    #: instead of re-exporting from the first row.
    resumable: bool

    #: Bytes confirmed on disk, checkpointed as ``cursor_bytes``. Meaningful only
    #: for a resumable writer; a container writer leaves it at 0.
    byte_len: int

    def start(self, *, resuming: bool, byte_len: int) -> None:
        """Open the sink, writing any header the format needs on a fresh run."""

    def write(self, batch: list[dict]) -> None:
        """Write one chunk, updating :attr:`byte_len`."""

    def finish(self) -> None:
        """Called once all rows are written — the point a container is closed."""

    def close(self) -> None:
        """Release resources, on the completed *and* the cancelled/failed path."""


class _LineFileWriter:
    """Append-only writer for the line-based formats (CSV and NDJSON).

    Every chunk is ``fsync``-ed before :func:`_run` checkpoints it, so the file
    can always be truncated back to a confirmed byte length on resume — the
    crash-safety property described in the module docstring.
    """

    resumable = True

    def __init__(self, path: str, fields: list[str], *, is_csv: bool) -> None:
        self._path = path
        self._fields = fields
        self._is_csv = is_csv
        self._handle: io.BufferedWriter | None = None
        self.byte_len = 0

    def start(self, *, resuming: bool, byte_len: int) -> None:
        self.byte_len = byte_len
        self._handle = open(self._path, "ab" if resuming else "wb")
        if self._is_csv and not resuming:
            self.byte_len += _write_bytes(self._handle, _csv_header_bytes(self._fields))

    def write(self, batch: list[dict]) -> None:
        self.byte_len += _write_bytes(self._handle, _rows_bytes(batch, self._fields, self._is_csv))

    def finish(self) -> None:
        """Nothing to finalise — every chunk is already durable on disk."""

    def close(self) -> None:
        cast(io.BufferedWriter, self._handle).close()


class _WorkbookWriter:
    """XLSX writer, backed by the optional ``openpyxl`` dependency.

    Rows are streamed into a write-only workbook, which spools them to a
    temporary file as they arrive rather than holding the sheet in memory, so the
    ceiling is one chunk (``SNAPADMIN_EXPORT_CHUNK_SIZE`` rows) regardless of how
    large the export is. The workbook is assembled on :meth:`finish` next to the
    working file and moved into place with a single ``os.replace``, so the path
    the download endpoint reads either holds a complete workbook or nothing.

    ``resumable`` is ``False``: the spool is not a workbook until it is closed, so
    there is nothing to resume into and a re-dispatched job starts over.
    """

    resumable = False

    #: Sheet name of the exported rows. Excel caps sheet names at 31 characters
    #: and forbids []:*?/\\ — a constant sidesteps both.
    sheet_title = "Export"

    def __init__(self, path: str, fields: list[str]) -> None:
        self._path = path
        self._fields = fields
        # openpyxl ships no types, and the workbook only exists from start()
        # onwards — the writer protocol's own contract (see _ExportWriter).
        self._workbook: Any = None
        self._sheet: Any = None
        self._cell_cls: Any = None
        self.byte_len = 0

    def start(self, *, resuming: bool, byte_len: int) -> None:
        workbook_cls, self._cell_cls = _load_openpyxl()
        self._workbook = workbook_cls(write_only=True)
        self._sheet = self._workbook.create_sheet(title=self.sheet_title)
        self._sheet.append(list(self._fields))

    def write(self, batch: list[dict]) -> None:
        for row in batch:
            self._sheet.append(
                [_xlsx_cell(self._sheet, self._cell_cls, row.get(name)) for name in self._fields]
            )

    def finish(self) -> None:
        spool = f"{self._path}.part"
        self._workbook.save(spool)
        os.replace(spool, self._path)

    def close(self) -> None:
        # openpyxl removes its own spool file when save() succeeds and otherwise
        # only at interpreter exit — far too late for a Celery worker, which would
        # accumulate one abandoned spool per cancelled or failed XLSX export. The
        # sheet is closed first: dropping the file while its XML stream is still
        # open leaves a generator that raises "I/O operation on closed file" from
        # whichever unrelated code happens to trigger the collection. ``_writer``
        # exists from the header row start() wrote, and save() has already removed
        # its spool by the time a completed export gets here.
        spool = self._sheet._writer
        if os.path.exists(spool.out):
            self._sheet.close()
            spool.cleanup()


def _writer_for(job, fields: list[str], working_path: str) -> _ExportWriter:
    """Return the writer for ``job``'s format (see ``SnapExportJob.Format``)."""
    from snapadmin.models import SnapExportJob

    if job.export_format == SnapExportJob.Format.XLSX:
        return _WorkbookWriter(working_path, fields)
    return _LineFileWriter(
        working_path, fields, is_csv=job.export_format == SnapExportJob.Format.CSV
    )


def _load_openpyxl():
    """Return ``(Workbook, WriteOnlyCell)``, imported lazily.

    ``openpyxl`` (MIT) is an optional dependency: XLSX is a convenience format
    most installs never ask for, and the licence-hygiene rule keeps anything the
    core does not need out of the base install. The pointed error therefore fires
    when an XLSX export actually runs, not on import.
    """
    try:
        from openpyxl import Workbook
        from openpyxl.cell import WriteOnlyCell
    except ImportError as exc:
        raise ImproperlyConfigured(
            "XLSX export needs the openpyxl library. Install the optional extra "
            "`pip install django-snapadmin[xlsx]`, or export this job as csv or json."
        ) from exc
    return Workbook, WriteOnlyCell


def xlsx_available() -> bool:
    """Whether the optional ``[xlsx]`` extra (``openpyxl``) can be imported.

    Uses ``find_spec`` rather than a real import so asking the question costs
    nothing and has no side effects — the REST layer calls it on every export
    request to reject ``xlsx`` with a 400 up front, instead of accepting a job
    that can only fail in the worker minutes later.
    """
    return importlib.util.find_spec("openpyxl") is not None


#: Characters Excel rejects outright (openpyxl raises ``IllegalCharacterError``).
#: Stripped rather than allowed to fail an entire export over one row's stray byte.
_XLSX_ILLEGAL_RE = re.compile(r"[\000-\010\013\014\016-\037]")

#: Excel's hard ceiling on the text length of a single cell.
XLSX_MAX_CELL_CHARS = 32767

#: Value types openpyxl writes natively; anything else is exported as text.
#: ``datetime.datetime`` is covered by ``date``, and ``bool`` by ``int``.
_XLSX_NATIVE_TYPES = (bool, int, float, Decimal, datetime.date, datetime.time, datetime.timedelta)


def _xlsx_value(value: object) -> object:
    """Coerce ``value`` into something openpyxl accepts.

    This cannot be left to openpyxl: an unsupported value (a ``UUID``, a
    ``dict``, an aware datetime) does not fail one cell, it kills the sheet's
    row generator and every later ``append`` raises ``StopIteration``. So:

    * numbers, ``Decimal``, dates, times and durations pass through, so Excel
      receives real numbers and dates rather than text;
    * an aware datetime is converted to the project's current timezone and
      stripped of its ``tzinfo`` (Excel has no concept of one), matching how
      Django renders datetimes everywhere else; an aware time, which has no
      date to convert against, only loses its ``tzinfo``;
    * anything else becomes ``str(value)``, as the CSV and JSON writers do.
    """
    if isinstance(value, datetime.datetime):
        return timezone.localtime(value).replace(tzinfo=None) if timezone.is_aware(value) else value
    if isinstance(value, datetime.time):
        return value.replace(tzinfo=None) if value.utcoffset() is not None else value
    if value is None or isinstance(value, _XLSX_NATIVE_TYPES):
        return value
    return _XLSX_ILLEGAL_RE.sub("", str(value))[:XLSX_MAX_CELL_CHARS]


def _xlsx_cell(sheet, cell_cls, value: object) -> object:
    """Return what to append for ``value`` — a bare value, or a text-typed cell.

    openpyxl infers a cell's type from its text, so a string beginning with ``=``
    is stored as a **formula**: exported row data that Excel evaluates when the
    file is opened, the spreadsheet counterpart of CSV injection. Those values
    get a cell whose type is pinned to text, so Excel shows the characters that
    are actually in the database and executes nothing.
    """
    value = _xlsx_value(value)
    if isinstance(value, str) and value.startswith("="):
        cell = cell_cls(sheet, value=value)
        cell.data_type = "s"
        return cell
    return value


def run_export_job(job_id) -> None:
    """Execute (or resume) the export for ``job_id``.

    Single-flight: the job is claimed with an atomic compare-and-set that only
    a ``pending`` or ``failed`` job wins; if the job is missing, already
    ``processing`` (another worker holds it), ``completed`` or ``cancelled``,
    this returns without touching the file. Fail-safe: any error is captured
    onto the job as ``failed`` with the message, never raised out of the worker.
    """
    from snapadmin.models import SnapExportJob

    Status = SnapExportJob.Status
    claimed = SnapExportJob.objects.filter(
        pk=job_id, status__in=[Status.PENDING, Status.FAILED]
    ).update(status=Status.PROCESSING)
    if not claimed:
        logger.info("snapadmin.export.skipped", job=str(job_id))
        return

    job = SnapExportJob.objects.get(pk=job_id)
    # #FUT1b: replay the submitter's tenant (captured on the job when it was
    # created, while a request was in hand — a worker has none of its own).
    # A blank tenant_id (the target model was never tenant-scoped) binds
    # None, which is a no-op everywhere tenant scoping is gated on
    # is_tenant_scoped().
    from snapadmin.tenancy import use_tenant

    _run_claimed_job(job, use_tenant(job.tenant_id or None))


def _run_export_job(job_id, context: AbstractContextManager[None]) -> None:
    """Run ``job_id`` inside ``context`` instead of the job's own tenant — for a
    caller that must read across tenants (the GDPR subject request, #EXT3r).
    Claims the job exactly like :func:`run_export_job`. A subject's export must be
    whole, so a column its operator may not read fails the job."""
    from snapadmin.models import SnapExportJob

    Status = SnapExportJob.Status
    claimed = SnapExportJob.objects.filter(
        pk=job_id, status__in=[Status.PENDING, Status.FAILED]
    ).update(status=Status.PROCESSING)
    if not claimed:
        logger.info("snapadmin.export.skipped", job=str(job_id))
        return
    _run_claimed_job(SnapExportJob.objects.get(pk=job_id), context, require_all=True)


def _run_claimed_job(
    job, context: AbstractContextManager[None], *, require_all: bool = False
) -> None:
    from snapadmin.models import SnapExportJob

    Status = SnapExportJob.Status
    try:
        with context:
            job._snap_require_all = require_all
            _run(job)
    except Exception as exc:
        logger.exception("snapadmin.export.failed", job=str(job.pk))
        job.status = Status.FAILED
        job.error = str(exc)
        job.finished_at = timezone.now()
        job.save(update_fields=["status", "error", "finished_at"])


def _guarded_model(job):
    """The job's model when it declares ``api_field_permissions``, else ``None``.

    A custom source's job may name no model at all; it then has no model fields."""
    spec = get_export_source_spec(job.source) if job.source else None
    if spec is not None:
        # A registered source's rows are of its own model, whatever the job names.
        model = _spec_model(spec)
    else:
        try:
            model = job.target_model()
        except (LookupError, ValueError):
            return None
    return model if model is not None and _field_rules(model) else None


def _run(job) -> None:
    from snapadmin.models import SnapExportJob

    # The row source owns the queryset/query, the column shape and PII masking; the
    # rest of this function owns chunking, progress, cancellation, crash-safe resume
    # and storage — identically for the built-in ORM source and any custom one.
    source = get_export_source(job)
    declared = source.field_names()
    # A column the requester may not read is left out whole, header included —
    # decided now, not when the job was queued. No requester reads none of them.
    guarded = _guarded_model(job)
    fields = [
        name
        for name in declared
        if guarded is None or not _unreadable_path(job.requested_by, guarded, name)
    ]
    withheld = [name for name in declared if name not in fields]
    if withheld and (getattr(job, "_snap_require_all", False) or not fields):
        raise PermissionError(
            "The requesting user may not read these columns (api_field_permissions): "
            + ", ".join(withheld)
        )

    job.total_rows = source.count()
    if not job.file_name:
        job.file_name = f"export_{job.pk}.{job.export_format}"
    if job.started_at is None:
        job.started_at = timezone.now()
    # Status is already PROCESSING (claimed by run_export_job); persist the rest.
    job.save(update_fields=["total_rows", "file_name", "started_at"])

    name = export_file_name(job)
    working_path = _working_path(name)
    chunk = export_chunk_size()
    writer = _writer_for(job, fields, working_path)
    # A container format has nothing to resume into (see _WorkbookWriter), so it
    # takes the fresh-start branch below and re-exports from the first row.
    # A guarded model's export never resumes: the permissions, and with them the
    # columns, may differ from those the partial file was written with.
    # A source without the attribute (the ORM's, a custom one) can be resumed.
    source_resumable = getattr(source, "resumable", True)
    resuming = (
        source_resumable
        and guarded is None
        and writer.resumable
        and bool(job.cursor_pk)
        and os.path.exists(working_path)
    )

    if resuming:
        # Discard any flushed-but-uncheckpointed tail (crash between fsync and
        # the checkpoint save) so re-processing from cursor_pk cannot duplicate.
        with open(working_path, "r+b") as truncator:
            truncator.truncate(job.cursor_bytes)
    else:
        if os.path.exists(working_path):
            # A stale partial with no cursor to resume from — start clean.
            os.remove(working_path)
        if job.cursor_pk:
            # cursor_pk was set (by this job's own prior attempt) but the local
            # working file it refers to isn't here — a different worker node,
            # or an ephemeral volume that didn't survive a restart. The cursor
            # is meaningless without the file it was checkpointed against:
            # trusting it while opening a fresh file would silently skip every
            # row up to that pk. Clear it and restart the export from scratch,
            # including the progress counter (it will double-count against the
            # rows this fresh pass re-writes otherwise).
            job.cursor_pk = ""
            job.cursor_bytes = 0
            job.processed_rows = 0

    cursor = job.cursor_pk if resuming else None
    writer.start(resuming=resuming, byte_len=job.cursor_bytes if resuming else 0)
    try:
        batches = source.iter_batches(cursor=cursor, chunk_size=chunk)
        while True:
            # Cancellation checkpoint — re-read just the status *before* pulling the
            # next batch, so a cancel stops us without writing it.
            job.refresh_from_db(fields=["status"])
            if job.status == SnapExportJob.Status.CANCELLED:
                return

            try:
                batch, next_cursor = next(batches)
            except StopIteration:
                break

            if withheld:
                batch = [{name: row[name] for name in fields if name in row} for row in batch]
            writer.write(batch)

            # Persist the checkpoint *after* the bytes are durable, so a crash
            # can only under-count (a safe, idempotent re-process of the tail).
            job.cursor_pk = next_cursor
            job.cursor_bytes = writer.byte_len
            job.processed_rows += len(batch)
            job.save(update_fields=["cursor_pk", "cursor_bytes", "processed_rows"])

        writer.finish()
    except Exception:
        # A source that cannot resume has no use for a partial file, and in the
        # default storage it would be the published one.
        if not source_resumable and os.path.exists(working_path):
            os.remove(working_path)
        raise
    finally:
        writer.close()

    _publish(get_export_storage(), name, working_path)
    job.status = SnapExportJob.Status.COMPLETED
    job.finished_at = timezone.now()
    job.save(update_fields=["status", "finished_at"])
    logger.info("snapadmin.export.completed", job=str(job.pk), rows=job.processed_rows)


# ─────────────────────────────────────────────────────────────────────────────
# Retention (#RET2b) — SNAPADMIN_EXPORT_RETENTION_DAYS
#
# Export/reindex job rows and the files they wrote are never cleaned up on
# their own: an export streams into place, gets downloaded, and the job row
# and its published file both just sit there — quietly filling a disk on a
# project that runs scheduled exports. This purge removes finished job rows
# past the window, their published files, and any export file left behind
# with no matching job row at all (a worker that died mid-export leaves
# exactly that — the row is created before the file starts writing, so an
# orphan here means a row was removed some other way while its file survived,
# e.g. by hand, or by a pre-#RET2b version of this purge).
# ─────────────────────────────────────────────────────────────────────────────


def _purge_export_jobs(queryset, storage, result: dict, *, dry_run: bool) -> None:
    """Delete each job's published file, then — only if every one went — the rows.

    A storage failure leaves the **whole batch** of rows intact (and is recorded
    in ``result["failed"]``), so the next run retries it rather than leaving a
    row pointing at a file that is gone, or a file no row names.
    """
    from snapadmin.models import SnapExportJob

    if dry_run:
        result["jobs_deleted"]["SnapExportJob"] = queryset.count()
        return

    pks = []
    for job in queryset.iterator():
        pks.append(job.pk)
        name = export_file_name(job)
        try:
            if storage.exists(name):
                storage.delete(name)
                result["files_deleted"] += 1
        except Exception as exc:
            logger.error(
                "snapadmin.export_retention.file_delete_failed",
                job=str(job.pk),
                name=name,
                error=str(exc),
            )
            result["failed"].append(f"SnapExportJob {job.pk} file {name!r}: {exc}")
    if pks and not result["failed"]:
        deleted, _ = SnapExportJob.objects.filter(pk__in=pks).delete()
        result["jobs_deleted"]["SnapExportJob"] = deleted
    else:
        result["jobs_deleted"]["SnapExportJob"] = 0


def _orphan_export_files(storage, cutoff, known_names: set[str]) -> Iterator[str]:
    """Names in the export storage older than ``cutoff`` that no job claims.

    A storage backend that cannot list or cannot report a modification time
    yields nothing rather than guessing: an unknown age is not an old age.
    """
    try:
        _, storage_files = storage.listdir("")
    except NotImplementedError:
        return
    for name in storage_files:
        if name in known_names:
            continue
        try:
            modified = storage.get_modified_time(name)
        except (NotImplementedError, OSError):
            continue
        if timezone.is_naive(modified):
            modified = timezone.make_aware(modified)
        if modified < cutoff:
            yield name


def _purge_orphan_files(storage, cutoff, result: dict, *, dry_run: bool) -> None:
    from snapadmin.models import SnapExportJob

    known_names = set(
        SnapExportJob.objects.exclude(file_name="").values_list("file_name", flat=True)
    )
    for name in _orphan_export_files(storage, cutoff, known_names):
        if dry_run:
            result["orphan_files_deleted"] += 1
            continue
        try:
            storage.delete(name)
            result["orphan_files_deleted"] += 1
        except Exception as exc:
            logger.error(
                "snapadmin.export_retention.orphan_delete_failed",
                name=name,
                error=str(exc),
            )
            result["failed"].append(f"orphan file {name!r}: {exc}")


def purge_expired_export_jobs(*, now=None, dry_run: bool = False) -> dict:
    """Purge finished ``SnapExportJob``/``SnapReindexJob`` rows and their files.

    A no-op (``{"enabled": False, ...}``) when :func:`export_retention_days`
    is unset — this purge is opt-in, unlike the always-on model/audit-log
    retention. Otherwise, for jobs whose ``finished_at`` is older than the
    window:

    * **Files before rows.** Each ``SnapExportJob``'s published file is
      deleted from :func:`get_export_storage` first; only once every file in
      the batch is confirmed gone (or was already missing) are the job rows
      themselves deleted. A storage failure is appended to the returned
      ``"failed"`` list — never only logged — and leaves **every** row in this
      run's batch intact, so the whole batch is safely retryable on the next
      run rather than orphaning a row from the file it names.
    * ``SnapReindexJob`` rows carry no file, so they are deleted directly.
    * **Orphan sweep.** Any file in the export storage with no matching
      ``SnapExportJob.file_name`` at all, and whose modification time is
      older than the retention window, is treated as abandoned and removed.
      This assumes the export storage location is used exclusively for
      SnapAdmin exports — its documented purpose (see :func:`export_dir`) —
      not a shared bucket with unrelated files; state this assumption where
      the setting is documented, not just here.

    **Known limitation:** a ``SnapReindexJob`` cancelled through the API never
    gets a ``finished_at`` stamp (see ``snapadmin/reindexing.py``'s
    cancellation path), so a cancelled reindex job is invisible to the cutoff
    below and is not purged by this function until that gap is closed
    elsewhere. A cancelled ``SnapExportJob`` does not share this gap — its
    ``cancel`` action stamps ``finished_at`` precisely so this purge can reach
    it, since a cancelled export can leave a real partial file on disk (see
    the module docstring).
    """
    from snapadmin.models import SnapExportJob, SnapReindexJob

    retention_days = export_retention_days()
    result: dict = {
        "enabled": retention_days is not None,
        "jobs_deleted": {},
        "files_deleted": 0,
        "orphan_files_deleted": 0,
        "failed": [],
    }
    if retention_days is None:
        return result

    now = now or timezone.now()
    cutoff = now - datetime.timedelta(days=retention_days)
    storage = get_export_storage()

    _purge_export_jobs(
        SnapExportJob.objects.filter(
            status__in=[
                SnapExportJob.Status.COMPLETED,
                SnapExportJob.Status.FAILED,
                SnapExportJob.Status.CANCELLED,
            ],
            finished_at__lt=cutoff,
        ),
        storage,
        result,
        dry_run=dry_run,
    )

    reindex_qs = SnapReindexJob.objects.filter(
        status__in=[SnapReindexJob.Status.COMPLETED, SnapReindexJob.Status.FAILED],
        finished_at__lt=cutoff,
    )
    if dry_run:
        result["jobs_deleted"]["SnapReindexJob"] = reindex_qs.count()
    else:
        deleted, _ = reindex_qs.delete()
        result["jobs_deleted"]["SnapReindexJob"] = deleted

    _purge_orphan_files(storage, cutoff, result, dry_run=dry_run)
    return result


def _write_bytes(handle, data: bytes) -> int:
    """Write ``data`` to ``handle``, force it to disk, and return its length."""
    handle.write(data)
    handle.flush()
    os.fsync(handle.fileno())
    return len(data)


#: First characters a spreadsheet treats as the start of a formula when it opens
#: a CSV file (OWASP "CSV injection", CWE-1236): ``=``/``+``/``-``/``@`` start
#: one outright, and a leading tab or carriage return is stripped by some
#: spreadsheets before the rest is evaluated.
CSV_FORMULA_TRIGGERS = frozenset("=+-@\t\r")


def _csv_cell(value: object) -> object:
    """Neutralise ``value`` for a CSV cell: text opening with a formula trigger
    gets a leading ``'``, which every major spreadsheet reads as "this is text".

    Only ``str`` is touched. A number is written by ``str()`` too, but ``-5``
    from an integer column is data a spreadsheet should sum, and it cannot
    carry a formula; text is where a user-supplied ``=HYPERLINK(…)`` lives. The
    ``xlsx`` writer solves the same problem with a typed cell (see
    :func:`_xlsx_cell`); JSON is left verbatim, since programs read it.
    """
    if isinstance(value, str) and value[:1] in CSV_FORMULA_TRIGGERS:
        return "'" + value
    return value


def _csv_header_bytes(fields: list[str]) -> bytes:
    # A custom export source names its own columns, so a header cell reaches
    # the same spreadsheet a value does.
    buffer = io.StringIO()
    csv.writer(buffer).writerow([_csv_cell(name) for name in fields])
    return buffer.getvalue().encode("utf-8")


def _rows_bytes(batch: list[dict], fields: list[str], is_csv: bool) -> bytes:
    buffer = io.StringIO()
    if is_csv:
        writer = csv.DictWriter(buffer, fieldnames=fields)
        for row in batch:
            writer.writerow({name: _csv_cell(value) for name, value in row.items()})
    else:
        for row in batch:
            buffer.write(json.dumps(row, default=str) + "\n")
    return buffer.getvalue().encode("utf-8")
