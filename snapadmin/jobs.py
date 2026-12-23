"""
snapadmin/jobs.py

The resumable, progress-tracking background-job models: :class:`SnapExportJob`,
:class:`SnapReindexJob` and :class:`SnapImportJob`, sharing :class:`SnapJobBase`.

Split out of ``snapadmin.models`` (#SIMPL1f) and re-exported from there
unchanged: ``from snapadmin.models import SnapExportJob`` keeps working. This
module stays inside the ``snapadmin`` package (not a subpackage) so Django's
app-config resolution for these model classes is unaffected by the move —
they are still declared under the same app as before, just in a different
file that ``snapadmin.models`` imports at module level.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta

from django.apps import apps
from django.conf import settings
from django.db import models
from django.utils import timezone
from django.utils.translation import gettext_lazy as _


class SnapJobBase(models.Model):
    """Abstract base for a resumable, progress-tracking background job.

    Shared by :class:`SnapExportJob` and :class:`SnapReindexJob`: both are
    created up front and filled in chunk by chunk by a runner that updates
    ``processed_rows`` so a poller can report live progress (``progress_percent``)
    and an ETA (``eta_seconds``), resume from a crash via a ``cursor_pk``
    checkpoint (``pk__gt`` cursor pagination, no OFFSET drift), and can be
    stopped between chunks by setting ``status`` to ``cancelled``
    (``is_finished`` then becomes true). ``cursor_pk`` itself is declared on
    each concrete subclass rather than here — its ``help_text`` carries a
    genuinely different meaning per job (last *exported* vs last *indexed*
    row) and collapsing that into one shared string would make one of the two
    readings a lie.
    """

    class Status(models.TextChoices):
        PENDING = "pending", _("Pending")
        PROCESSING = "processing", _("Processing")
        COMPLETED = "completed", _("Completed")
        FAILED = "failed", _("Failed")
        CANCELLED = "cancelled", _("Cancelled")

    #: Human-readable prefix for __str__, set by each concrete subclass
    #: (e.g. "Export", "Reindex"). A plain class attribute, not a model field.
    job_label: str = ""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    app_label = models.CharField(max_length=100, verbose_name=_("App Label"))
    model = models.CharField(max_length=100, verbose_name=_("Model"))
    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.PENDING,
        db_index=True,
        verbose_name=_("Status"),
    )
    total_rows = models.PositiveIntegerField(default=0, verbose_name=_("Total Rows"))
    processed_rows = models.PositiveIntegerField(
        default=0,
        verbose_name=_("Processed Rows"),
        help_text=_("Rows written so far — drives progress-percent and ETA reporting."),
    )
    error = models.TextField(blank=True, verbose_name=_("Error"))
    created_at = models.DateTimeField(
        auto_now_add=True, db_index=True, verbose_name=_("Created At")
    )
    started_at = models.DateTimeField(null=True, blank=True, verbose_name=_("Started At"))
    finished_at = models.DateTimeField(null=True, blank=True, verbose_name=_("Finished At"))
    # The submitter's tenant (#FUT1b), captured once when the job targets a
    # tenant_scoped model and stamped here so a worker that runs later, in a
    # different process with no request in hand, can replay it via
    # snapadmin.tenancy.use_tenant() — see SnapExportJob/SnapImportJob's
    # creation paths. Blank for a job targeting a model that is not
    # tenant-scoped, and for SnapReindexJob, whose sweep is deliberately
    # cross-tenant (see snapadmin.reindexing) and never stamps this field.
    tenant_id = models.CharField(
        max_length=64,
        blank=True,
        default="",
        db_index=True,
        verbose_name=_("Tenant"),
        help_text=_(
            "The submitter's tenant, replayed when the job runs. Blank for a job whose target model is not tenant-scoped."
        ),
    )

    # [[epoch_seconds, processed_rows], …], newest last: the window the ETA is
    # computed from. Written by save() below, so no runner has to know about it.
    progress_samples = models.JSONField(
        default=list, blank=True, editable=False, verbose_name=_("Progress Samples")
    )

    #: How many samples the ETA window keeps, how many it needs, and the minimum
    #: seconds between two kept samples (faster chunks are merged).
    eta_window_samples: int = 30
    eta_min_samples: int = 3
    eta_sample_interval: float = 1.0

    class Meta:
        abstract = True
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"{self.job_label} {self.app_label}.{self.model} [{self.status}] {self.processed_rows}/{self.total_rows}"

    def save(self, *args, **kwargs):
        update_fields = kwargs.get("update_fields")
        if update_fields is not None and {"started_at", "processed_rows"} & set(update_fields):
            self._sample_progress(restart="started_at" in update_fields)
            kwargs["update_fields"] = list(dict.fromkeys([*update_fields, "progress_samples"]))
        super().save(*args, **kwargs)

    def _sample_progress(self, *, restart: bool) -> None:
        sample = [timezone.now().timestamp(), self.processed_rows]
        samples = list(self.progress_samples or [])
        # A new attempt, or a counter that went back: earlier time says nothing.
        if restart or (samples and sample[1] < samples[-1][1]):
            samples = []
        elif len(samples) > 1 and samples[-1][0] - samples[-2][0] < self.eta_sample_interval:
            samples.pop()
        samples.append(sample)
        self.progress_samples = samples[-self.eta_window_samples :]

    def target_model(self):
        """Resolve the model this job targets (raises LookupError if unknown)."""
        return apps.get_model(self.app_label, self.model)

    @property
    def is_finished(self) -> bool:
        return self.status in (self.Status.COMPLETED, self.Status.FAILED, self.Status.CANCELLED)

    @property
    def progress_percent(self) -> int:
        if not self.total_rows:
            return 100 if self.status == self.Status.COMPLETED else 0
        return min(100, round(self.processed_rows * 100 / self.total_rows))

    @property
    def eta_seconds(self):
        """Estimated seconds remaining, or ``None`` when not computable yet.

        The rate is taken over the recent :attr:`progress_samples` up to now, so a
        stalled job's ETA grows. A job without samples (an older row, or code that
        writes the counters itself) uses the average since ``started_at``.
        """
        if self.status == self.Status.COMPLETED:
            return 0
        if self.status != self.Status.PROCESSING:
            return None
        now = timezone.now()
        samples = self.progress_samples
        if samples:
            if len(samples) < self.eta_min_samples:
                return None
            elapsed = now.timestamp() - samples[0][0]
            done = samples[-1][1] - samples[0][1]
        elif self.started_at and self.processed_rows:
            elapsed = (now - self.started_at).total_seconds()
            done = self.processed_rows
        else:
            return None
        rate = done / elapsed if elapsed > 0 else 0
        if rate <= 0:
            return None
        return round(max(0, self.total_rows - self.processed_rows) / rate)

    @property
    def eta_at(self) -> datetime | None:
        """When the job is expected to finish; its finish time once completed."""
        if self.status == self.Status.COMPLETED:
            return self.finished_at
        seconds = self.eta_seconds
        return None if seconds is None else timezone.now() + timedelta(seconds=seconds)


class SnapExportJob(SnapJobBase):
    """A background CSV / JSON / XLSX export of a model's rows.

    Created via ``POST /api/exports/``; a Celery task
    (``snapadmin.run_export``) fills it in chunk by chunk, updating
    ``processed_rows`` so ``GET /api/exports/<id>/`` can report live progress and
    an ETA. Fault-tolerant: the writer resumes from the ``cursor_pk`` /
    ``cursor_bytes`` checkpoint (not the ``processed_rows`` counter) so a retry
    never duplicates or skips a row — except for ``xlsx``, a container format
    that a retry re-exports from the first row. Cancellable: setting ``status`` to
    ``cancelled`` stops the task between chunks. See :mod:`snapadmin.exporting`.
    """

    job_label = "Export"

    class Format(models.TextChoices):
        # CSV and JSON (newline-delimited) are line-based: the writer appends
        # chunk after chunk and resumes from a byte offset. XLSX is a *container*
        # format written whole on completion, so it needs the optional [xlsx]
        # extra (openpyxl) and does not resume — see snapadmin.exporting.
        CSV = "csv", "CSV"
        JSON = "json", "JSON"
        XLSX = "xlsx", "XLSX"

    export_format = models.CharField(
        max_length=8, choices=Format.choices, default=Format.CSV, verbose_name=_("Format")
    )
    filters = models.JSONField(
        default=dict,
        blank=True,
        verbose_name=_("Filters"),
        help_text=_("ORM field=value filters applied to the export queryset."),
    )
    # Named row source (see SNAPADMIN_EXPORT_SOURCES + snapadmin.exporting). Blank
    # (the default) uses the built-in ORM source: model.objects.filter(**filters)
    # serialized as raw column rows. A non-blank value names a registered custom
    # source (ES-query-backed, key-list-backed, custom document shape); the runner's
    # crash-safe chunking / progress / cancel / resume / storage are unchanged.
    source = models.CharField(
        max_length=64,
        blank=True,
        default="",
        verbose_name=_("Row Source"),
        help_text=_("Registered SNAPADMIN_EXPORT_SOURCES name; blank uses the default ORM source."),
    )
    # Crash-safe resume checkpoint (see snapadmin.exporting). cursor_pk is the
    # primary key of the last exported row, used for pk__gt cursor pagination on
    # resume (no OFFSET drift); cursor_bytes is the working file's byte length
    # confirmed at that pk, used to truncate any uncheckpointed tail on resume.
    # Stored as a string so any primary-key type (int / UUID / char) round-trips.
    # (Declared here rather than on SnapJobBase — see the base's docstring.)
    cursor_pk = models.CharField(
        max_length=255,
        blank=True,
        default="",
        verbose_name=_("Resume Cursor (PK)"),
        help_text=_("Primary key of the last exported row; blank means start from the beginning."),
    )
    cursor_bytes = models.PositiveBigIntegerField(
        default=0,
        verbose_name=_("Resume Byte Offset"),
        help_text=_("Byte length of the working file confirmed at cursor_pk."),
    )
    file_name = models.CharField(max_length=255, blank=True, verbose_name=_("File Name"))
    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
        verbose_name=_("Requested By"),
    )

    class Meta(SnapJobBase.Meta):
        verbose_name = _("Export Job")
        verbose_name_plural = _("Export Jobs")


class SnapReindexJob(SnapJobBase):
    """A background Elasticsearch reindex of a model's rows.

    Created by the ``snapadmin_reindex`` management command; the runner in
    :mod:`snapadmin.reindexing` fills it in chunk by chunk, updating
    ``processed_rows`` so the command can report live progress and an ETA.
    Fault-tolerant: the runner resumes from the ``cursor_pk`` checkpoint
    (``pk__gt`` cursor pagination, no OFFSET drift) so a retry with ``--resume``
    picks up where a crash left off rather than restarting the whole table.
    Reindexing is idempotent — each document is written under ``_id = pk``, so a
    resumed (or fully restarted) run only ever overwrites, never duplicates.
    Cancellable: setting ``status`` to ``cancelled`` stops the runner between
    chunks. See :mod:`snapadmin.reindexing`.
    """

    job_label = "Reindex"

    # Crash-safe resume checkpoint (see snapadmin.reindexing): cursor_pk is the
    # primary key of the last indexed row, used for pk__gt cursor pagination on
    # resume (no OFFSET drift). Stored as a string so any primary-key type
    # (int / UUID / char) round-trips. ES_ONLY models have no DB pk cursor and
    # always reindex in a single pass, so this stays blank for them.
    # (Declared here rather than on SnapJobBase — see the base's docstring.)
    cursor_pk = models.CharField(
        max_length=255,
        blank=True,
        default="",
        verbose_name=_("Resume Cursor (PK)"),
        help_text=_("Primary key of the last indexed row; blank means start from the beginning."),
    )

    class Meta(SnapJobBase.Meta):
        verbose_name = _("Reindex Job")
        verbose_name_plural = _("Reindex Jobs")


class SnapImportJob(SnapJobBase):
    """A background CSV / NDJSON / XLSX import of rows into a model, mirroring
    :class:`SnapExportJob`'s architecture for the opposite direction.

    Created via ``manage.py snapadmin_import``; the runner in
    :mod:`snapadmin.importing` fills it in chunk by chunk, updating
    ``processed_rows`` (and the per-outcome counters below) so the command can
    report live progress. Fault-tolerant: unlike the export/reindex jobs, a
    row here needs no cursor into the *target* model — ``processed_rows``
    itself is the resume cursor into the *input file* (skip that many rows
    from the top and continue), because rows are read from the file strictly
    in order. The run's own NDJSON report (one line per row plus a summary
    line) is checkpointed the same crash-safe way :class:`SnapExportJob`'s
    line-based writer is (``report_cursor_bytes`` truncates any
    uncheckpointed tail before a resume appends further), through the same
    storage seam (:func:`snapadmin.exporting.get_export_storage`). Cancellable:
    setting ``status`` to ``cancelled`` stops the runner between chunks. See
    :mod:`snapadmin.importing`.
    """

    job_label = "Import"

    class Format(models.TextChoices):
        CSV = "csv", "CSV"
        JSON = "json", "JSON"
        XLSX = "xlsx", "XLSX"

    class OnConflict(models.TextChoices):
        # The default is FAIL, deliberately — see snapadmin.importing's module
        # docstring: an import that silently overwrites production rows
        # because nobody passed a flag is the same class of bug this whole
        # batch of fixes exists to close.
        FAIL = "fail", _("Fail")
        SKIP = "skip", _("Skip")
        UPDATE = "update", _("Update")

    import_format = models.CharField(
        max_length=8, choices=Format.choices, default=Format.CSV, verbose_name=_("Format")
    )
    source_name = models.CharField(
        max_length=255,
        blank=True,
        verbose_name=_("Source File"),
        help_text=_("Display-only name of the input file this job reads."),
    )
    # Explicit header -> field-name overrides (see snapadmin.importing.resolve_column_map).
    # Header-name matching fills in every column not named here.
    column_map = models.JSONField(
        default=dict,
        blank=True,
        verbose_name=_("Column Map"),
        help_text=_(
            "Explicit CSV/JSON header -> field name overrides; header-name matching fills the rest."
        ),
    )
    # How to read a CSV file, kept on the job so that a resumed run reads it the same way.
    csv_encoding = models.CharField(
        max_length=32, blank=True, default="", verbose_name=_("CSV Encoding")
    )
    csv_delimiter = models.CharField(
        max_length=1, blank=True, default="", verbose_name=_("CSV Delimiter")
    )
    decimal_comma = models.BooleanField(default=False, verbose_name=_("Decimal Comma"))
    xlsx_sheet = models.CharField(
        max_length=31, blank=True, default="", verbose_name=_("XLSX Sheet")
    )
    find_existing = models.CharField(
        max_length=255,
        blank=True,
        default="",
        verbose_name=_("Find Existing"),
        help_text=_(
            "Name of the duplicate hook this job was started with. A record only: it is "
            "never imported from the database."
        ),
    )
    # A field name or list of field names; blank resolves the default at run time
    # (the model's first unique=True field, or the pk if the file carries it).
    natural_key = models.JSONField(
        default=list,
        blank=True,
        verbose_name=_("Natural Key"),
        help_text=_(
            "Field name(s) that identify a duplicate row; blank resolves the default at run time."
        ),
    )
    on_conflict = models.CharField(
        max_length=8,
        choices=OnConflict.choices,
        default=OnConflict.FAIL,
        verbose_name=_("On Conflict"),
    )
    # Crash-safe resume checkpoint for the NDJSON report file — see the class
    # docstring. Stored the same way SnapExportJob.cursor_bytes is.
    report_file_name = models.CharField(max_length=255, blank=True, verbose_name=_("Report File"))
    report_cursor_bytes = models.PositiveBigIntegerField(
        default=0,
        verbose_name=_("Report Resume Byte Offset"),
        help_text=_("Byte length of the report file confirmed as written."),
    )
    created_count = models.PositiveIntegerField(default=0, verbose_name=_("Created"))
    updated_count = models.PositiveIntegerField(default=0, verbose_name=_("Updated"))
    skipped_count = models.PositiveIntegerField(default=0, verbose_name=_("Skipped"))
    failed_count = models.PositiveIntegerField(default=0, verbose_name=_("Failed"))
    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
        verbose_name=_("Requested By"),
        help_text=_(
            "Used for PII-access checks on masked target fields; blank is treated as no PII access."
        ),
    )

    class Meta(SnapJobBase.Meta):
        verbose_name = _("Import Job")
        verbose_name_plural = _("Import Jobs")
