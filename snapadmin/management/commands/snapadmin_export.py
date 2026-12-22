"""
manage.py snapadmin_export — run or queue one export without the REST API.

    snapadmin_export --model shop.Product --format csv --output products.csv
    snapadmin_export --source product_catalog --user alice --background

Without ``--user`` there is no requester: masked fields are masked and columns
guarded by ``api_field_permissions`` are left out. ``SNAPADMIN_EXPORT_ENABLED``
controls the web surfaces only; this command works without it.
"""

from __future__ import annotations

import json
import shutil

from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

from snapadmin.exporting import (
    _export_sources,
    _spec_model,
    create_export_job,
    export_file_name,
    get_export_source_spec,
    get_export_storage,
    run_export_job,
    user_can_start_export_source,
    xlsx_available,
)
from snapadmin.models import SnapExportJob
from snapadmin.registry import is_registered
from snapadmin.tenancy import is_tenant_scoped


class Command(BaseCommand):
    help = "Export the rows of a model, or of a registered export source, to a file."

    def add_arguments(self, parser):
        parser.add_argument("--model", help="app_label.Model; optional for a dict source.")
        parser.add_argument(
            "--source", default="", help="A name in SNAPADMIN_EXPORT_SOURCES (default: the ORM)."
        )
        parser.add_argument(
            "--format", default="csv", choices=["csv", "json", "xlsx"], dest="export_format"
        )
        parser.add_argument("--filters", help="JSON object of field lookups.")
        parser.add_argument("--user", help="Export as this user (permissions are checked).")
        parser.add_argument("--tenant", help="Required for a tenant-scoped model.")
        parser.add_argument("--output", help="Also copy the finished file to this path.")
        parser.add_argument("--background", action="store_true", help="Queue through Celery.")

    def handle(self, *args, **options):
        source = options["source"]
        spec = get_export_source_spec(source) if source else None
        if source and source not in _export_sources():
            raise CommandError(f"Unknown export source '{source}'.")
        model = self._model(options["model"], source, spec)
        user = self._user(options["user"], model, spec)
        tenant = options["tenant"]
        if is_tenant_scoped(model) and not tenant:
            raise CommandError(f"{model._meta.label} is tenant-scoped: --tenant is required.")
        if not is_tenant_scoped(model) and tenant is not None:
            raise CommandError(f"{model._meta.label} is not tenant-scoped: drop --tenant.")
        filters = self._filters(options["filters"])
        if options["export_format"] == "xlsx" and not xlsx_available():
            raise CommandError("XLSX export needs `pip install django-snapadmin[xlsx]`.")

        run_export = None
        if options["background"]:
            if options["output"]:
                raise CommandError("--output cannot be combined with --background.")
            try:
                from snapadmin.tasks import run_export
            except ImportError as exc:
                raise CommandError("--background requires Celery to be installed.") from exc

        job = create_export_job(
            model,
            export_format=options["export_format"],
            filters=filters,
            source=source,
            requested_by=user,
            tenant=tenant,
        )
        if run_export is not None:
            run_export.delay(str(job.pk))
            self.stdout.write(f"Queued export job {job.pk}.")
            return

        run_export_job(job.pk)
        job.refresh_from_db()
        if job.status != SnapExportJob.Status.COMPLETED:
            raise CommandError(f"Export job {job.pk} {job.status}: {job.error}")
        name = export_file_name(job)
        if options["output"]:
            with get_export_storage().open(name, "rb") as src, open(options["output"], "wb") as dst:
                shutil.copyfileobj(src, dst)
            name = options["output"]
        self.stdout.write(f"Export job {job.pk}: {job.processed_rows} rows in {name}")

    def _model(self, label, source, spec):
        source_model = None
        if spec is not None:
            source_model = _spec_model(spec)
            if source_model is None:
                raise CommandError(f"Export source '{source}' names an unknown model.")
        if not label:
            if source_model is None:
                raise CommandError("--model is required.")
            return source_model
        try:
            model = apps.get_model(label)
        except (LookupError, ValueError) as exc:
            raise CommandError(f"Unknown model '{label}'.") from exc
        if source_model is not None and model is not source_model:
            raise CommandError(f"Export source '{source}' belongs to {spec.model_label}.")
        if not is_registered(model):
            raise CommandError("Only SnapModel-backed models can be exported.")
        return model

    def _user(self, username, model, spec):
        if username is None:
            return None
        users = get_user_model()
        try:
            user = users._default_manager.get_by_natural_key(username)
        except users.DoesNotExist as exc:
            raise CommandError(f"No user '{username}'.") from exc
        if spec is not None:
            allowed = user_can_start_export_source(user, spec)
        else:
            opts = model._meta
            allowed = user.is_active and user.has_perm(f"{opts.app_label}.view_{opts.model_name}")
        if not allowed:
            raise CommandError(f"User '{username}' does not have permission for this export.")
        return user

    def _filters(self, raw):
        if raw is None:
            return {}
        try:
            filters = json.loads(raw)
        except ValueError as exc:
            raise CommandError(f"--filters is not valid JSON: {exc}") from exc
        if not isinstance(filters, dict):
            raise CommandError("--filters must be a JSON object.")
        return filters
