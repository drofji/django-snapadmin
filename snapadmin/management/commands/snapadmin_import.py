"""
Import CSV/NDJSON/XLSX rows into a SnapAdmin model, with a per-row NDJSON report.

    python manage.py snapadmin_import --model demo.Product --file products.csv
    python manage.py snapadmin_import --model demo.Product --file products.csv --format csv
    python manage.py snapadmin_import --model demo.Product --file p.csv \\
        --map '{"Product Name": "name"}' --natural-key name --on-conflict update
    python manage.py snapadmin_import --model demo.Product --file products.csv --resume
    python manage.py snapadmin_import --model demo.Product --file p.xlsx --sheet Products \\
        --decimal-comma --find-existing demo.apps.shop.importers.find_product_by_name

See :mod:`snapadmin.importing` for the full import contract (column mapping,
the natural-key duplicate rule, the ``on_conflict`` modes, the write-surface
guard). The command is the thin caller — :class:`~snapadmin.models.SnapImportJob`
and :func:`snapadmin.importing.run_import_job` are the engine, and running the
same command again with ``--resume`` continues a crashed run rather than
restarting the file.

The run's report — one NDJSON line per row plus a summary line — is written
through the same storage seam the export API downloads from
(``SNAPADMIN_EXPORT_STORAGE`` / :func:`snapadmin.exporting.export_dir`); its
path is printed at the end of a run.
"""

import json

from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.utils.module_loading import import_string

from snapadmin.importing import (
    SnapImportError,
    _ImportSummary,
    export_dir,
    import_chunk_size,
    run_import_job,
    start_import,
)
from snapadmin.registry import is_registered


class Command(BaseCommand):
    help = "Import CSV/NDJSON/XLSX rows into a SnapAdmin model, with a per-row NDJSON report."

    def add_arguments(self, parser):
        parser.add_argument(
            "--model",
            required=True,
            help="Target model, as app_label.ModelName (e.g. demo.Product).",
        )
        parser.add_argument(
            "--file", required=True, help="Path to the CSV, NDJSON or XLSX input file."
        )
        parser.add_argument(
            "--format",
            choices=["csv", "json", "xlsx"],
            default=None,
            help="Input format. Inferred from --file's extension when omitted "
            "(.csv -> csv; .json/.ndjson/.jsonl -> json; .xlsx -> xlsx).",
        )
        parser.add_argument(
            "--encoding",
            default=None,
            help="CSV only: text encoding, e.g. cp1252. Default: UTF-8, or UTF-16 when the "
            "file has its BOM; nothing else is guessed.",
        )
        parser.add_argument(
            "--delimiter",
            default=None,
            help="CSV only: field delimiter, 'tab' for a tab. Default: detected from the "
            "header line (comma, semicolon, tab or pipe).",
        )
        parser.add_argument(
            "--sheet",
            default=None,
            help="XLSX only: worksheet to read. Needed when the workbook has several visible ones.",
        )
        parser.add_argument(
            "--decimal-comma",
            action="store_true",
            help="CSV and XLSX: read text such as 1.234,50 in number columns as 1234.50.",
        )
        parser.add_argument(
            "--find-existing",
            default=None,
            help="Dotted path to a find_existing(model, row) callable that returns the row a "
            "file row duplicates, or None. Replaces the natural key.",
        )
        parser.add_argument(
            "--map",
            default=None,
            help='Explicit header -> field-name overrides, as JSON: \'{"CSV Header": "field_name"}\'. '
            "Wins over header-name matching wherever a header is named here.",
        )
        parser.add_argument(
            "--natural-key",
            default=None,
            help="Comma-separated field name(s) that identify a duplicate row. Defaults to the "
            "model's first unique=True field, or the primary key if the file carries it.",
        )
        parser.add_argument(
            "--on-conflict",
            choices=["fail", "skip", "update"],
            default="fail",
            help="What to do on a duplicate-key hit (default: fail — reported per-row, never "
            "a silent overwrite).",
        )
        parser.add_argument(
            "--chunk-size",
            type=int,
            default=None,
            help=f"Rows per checkpoint (default: SNAPADMIN_IMPORT_CHUNK_SIZE, "
            f"currently {import_chunk_size()}).",
        )
        parser.add_argument(
            "--resume",
            action="store_true",
            help="Continue the most recent unfinished/failed job for this model and file "
            "from its checkpoint.",
        )
        parser.add_argument(
            "--requested-by",
            default=None,
            help="Username to attribute this run to — required to import into a column "
            "targeting a masked/PII field (a run with no requester has no PII access).",
        )
        parser.add_argument(
            "--tenant",
            default=None,
            help="The tenant every row this run creates is assigned to — required when "
            "--model is tenant-scoped (snapadmin.tenancy); there is no request here "
            "to resolve one from. Ignored for a model that is not tenant-scoped.",
        )

    @staticmethod
    def _model_from(label: str):
        """The registered model ``app_label.ModelName`` names, or a CommandError."""
        try:
            app_label, model_name = label.split(".", 1)
            model = apps.get_model(app_label, model_name)
        except (ValueError, LookupError):
            raise CommandError(f"Unknown model: {label} (use app_label.ModelName)") from None
        if not is_registered(model):
            raise CommandError(f"{label} is not a SnapAdmin model.")
        return model

    @staticmethod
    def _column_map_from(raw: str | None) -> dict | None:
        """``--map`` parsed, or a CommandError naming what is wrong with it."""
        if not raw:
            return None
        try:
            column_map = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise CommandError(f"--map is not valid JSON: {exc}") from exc
        if not isinstance(column_map, dict):
            raise CommandError('--map must be a JSON object, e.g. \'{"CSV Header": "field"}\'.')
        return column_map

    @staticmethod
    def _user_from(username: str | None):
        """``--requested-by`` resolved to a user, or a CommandError naming it."""
        if not username:
            return None
        User = get_user_model()
        try:
            return User.objects.get(**{User.USERNAME_FIELD: username})
        except User.DoesNotExist:
            raise CommandError(f"No user named {username!r}.") from None

    @staticmethod
    def _hook_from(path: str | None):
        """``--find-existing`` imported, or a CommandError naming it."""
        if not path:
            return None
        try:
            hook = import_string(path)
        except ImportError as exc:
            raise CommandError(f"--find-existing {path!r} cannot be imported: {exc}") from exc
        if not callable(hook):
            raise CommandError(f"--find-existing {path!r} is not callable.")
        return hook

    def _report(self, summary: _ImportSummary, report_path: str | None) -> None:
        """Print one run's outcome, and fail the command when the run did.

        Branches on ``outcome``: only a claimed job's summary carries row counts
        (#EXT3e).
        """
        if summary["outcome"] == "job_skipped":
            self.stdout.write(f"skipped ({summary['reason']})")
            return
        if summary["outcome"] == "cancelled":
            self.stdout.write(
                self.style.WARNING(
                    f"cancelled — {summary['created']} created, {summary['updated']} updated, "
                    f"{summary['skipped']} skipped, {summary['failed']} failed so far"
                )
            )
            return
        if summary["outcome"] == "failed":
            raise CommandError(f"Import failed: {summary['errors'][0]}")

        unmapped = summary.get("unmapped_columns") or []
        suffix = f" ({len(unmapped)} unmapped column(s): {', '.join(unmapped)})" if unmapped else ""
        self.stdout.write(
            self.style.SUCCESS(
                f"{summary['created']} created, {summary['updated']} updated, "
                f"{summary['skipped']} skipped, {summary['failed']} failed{suffix}"
            )
        )
        if report_path:
            self.stdout.write(f"Report: {report_path}")
        if summary.get("failed"):
            raise CommandError(f"{summary['failed']} row(s) failed — see the report for details.")

    def handle(self, *args, **options):
        model = self._model_from(options["model"])
        column_map = self._column_map_from(options["map"])
        natural_key = (
            [name.strip() for name in options["natural_key"].split(",") if name.strip()]
            if options["natural_key"]
            else None
        )
        requested_by = self._user_from(options["requested_by"])
        find_existing = self._hook_from(options["find_existing"])

        try:
            job = start_import(
                model,
                file_path=options["file"],
                import_format=options["format"],
                column_map=column_map,
                natural_key=natural_key,
                on_conflict=options["on_conflict"],
                tenant=options["tenant"],
                requested_by=requested_by,
                resume=options["resume"],
                encoding=options["encoding"],
                delimiter=options["delimiter"],
                sheet=options["sheet"],
                decimal_comma=options["decimal_comma"] or None,
                find_existing=find_existing,
            )
        except (SnapImportError, OSError) as exc:
            raise CommandError(str(exc)) from exc

        def _progress(job):
            self.stdout.write(f"  {job.processed_rows}/{job.total_rows} rows processed")
            self.stdout.flush()

        summary = run_import_job(
            job,
            file_path=options["file"],
            chunk_size=options["chunk_size"],
            on_progress=_progress,
            find_existing=find_existing,
        )

        if job.csv_delimiter:
            shown = "tab" if job.csv_delimiter == "\t" else repr(job.csv_delimiter)
            self.stdout.write(f"CSV read as {job.csv_encoding}, delimiter {shown}")

        report_path = f"{export_dir()}/{job.report_file_name}" if job.report_file_name else None
        self._report(summary, report_path)
