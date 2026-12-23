"""
management/commands/snapadmin_subject_request.py

GDPR subject-access request (SAR): export or delete everything SnapAdmin
knows about one data subject, across every model that declares a
``subject_path`` reaching them (#FUT4).

    python manage.py snapadmin_subject_request export \\
        --model demo.Customer --identifier alice@example.com --user admin_username \\
        [--format json|csv] [--recipient AGE_KEY]...

    python manage.py snapadmin_subject_request delete \\
        --model demo.Customer --identifier alice@example.com --user admin_username \\
        [--confirm]

``--model`` names a model with ``is_data_subject = True`` (e.g. ``demo.Customer``);
``--identifier`` is the raw value of that model's ``subject_identifier`` field
(e.g. an email address). Every registered model whose ``subject_path`` reaches
that value — including the subject model itself, since a subject's own path
equals its identifier (#FUT4a) — is swept.

**Both actions are gated on raw-PII access** — ``snapadmin.view_raw_pii``, or the
project's ``SNAPADMIN_PII_ACCESS_CHECK`` when set — the same decision that already
unlocks unmasked PII elsewhere in the admin/API: a SAR export is
unmasked by design (it goes to the subject), so the operator running it must
already be trusted with raw PII. ``--user`` names the operator for the audit
trail and the permission check — running this command is not a bypass of
Django's own permission model, it is a CLI door onto the same one.

**Export** reuses the existing async-export machinery
(:mod:`snapadmin.exporting`) rather than a second exporter: one
``SnapExportJob`` per matched model, ``filters={subject_path: identifier}``,
run synchronously in this process. ``requested_by`` is set to the resolved
operator, so the existing masking bypass for a PII-privileged requester
already produces an unmasked export — no separate "skip masking" branch to
get wrong. A ``manifest.json`` alongside the per-model files lists what was
exported. Pass one or more ``--recipient`` age/SSH public keys to AGE-encrypt
the bundle in place (see :mod:`snapadmin.crypto`) — recommended, since an
unmasked SAR bundle is exactly the kind of artefact that should not sit in
plaintext once written.

**Deletion is dry-run by default** — pass ``--confirm`` to actually delete.
Both modes run the identical pre-flight (a Django ``Collector`` walk over
every matched row, including cascade spillover it discovers on its own — a
more complete picture than the subject_path declarations alone), so the dry
run is a genuine preview of what ``--confirm`` would do, not a separate,
weaker check. If any row is protected (``on_delete=PROTECT`` — the demo's
``Order.customer`` uses it), the whole run refuses up front and deletes
nothing, rather than deleting in dependency order to route around it — safer,
and consistent with dry-run-by-default. A deletion audit entry is written to
``SnapadminAuditLog`` after a successful run; that log is never itself
subject-scoped (it is deliberately outside the general registry, see
``SnapadminAuditLog``'s docstring), so the entry recording a deletion cannot
be swept away by a later one for the same subject.

**Honest limits, stated here and in the docs, not just implied:** this command
cannot reach a backup bundle, an Elasticsearch copy it does not mirror
directly, or any third-party store a project integrates outside SnapAdmin. It
is only as complete as the SnapAdmin registry and every model's own
``subject_path`` declaration.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Sequence
from typing import Any, cast

from django.core.exceptions import ImproperlyConfigured
from django.core.management.base import BaseCommand, CommandError

from snapadmin.registry import is_es_mirrored


def _identifier_fingerprint(value: str) -> str:
    """A short, stable, non-reversible stand-in for the raw identifier.

    The raw value (an email address, typically) is personal data in its own
    right — it must not be written into the audit trail's object_repr, which
    is not masked the way ``changes`` is. Mirrors ``crypto.fingerprint``'s
    shape for the same reason: enough to correlate two runs, never enough to
    recover the original value.
    """
    return hashlib.sha256(value.strip().encode()).hexdigest()[:12]


class Command(BaseCommand):
    help = (
        "GDPR subject-access request: export or delete everything reachable from one data subject."
    )

    def add_arguments(self, parser):
        parser.add_argument("action", choices=["export", "delete"])
        parser.add_argument(
            "--model",
            required=True,
            help="The subject model, 'app_label.ModelName' (is_data_subject=True), e.g. demo.Customer",
        )
        parser.add_argument(
            "--identifier",
            required=True,
            help="The raw value of the subject model's subject_identifier field (e.g. an email address)",
        )
        parser.add_argument(
            "--user",
            required=True,
            help="Username of the operator running this request — checked for raw-PII access "
            "(snapadmin.view_raw_pii, or SNAPADMIN_PII_ACCESS_CHECK) and recorded in the audit trail",
        )
        parser.add_argument(
            "--format",
            choices=["json", "csv"],
            default="json",
            help="Export file format (default: json). Ignored for 'delete'.",
        )
        parser.add_argument(
            "--recipient",
            action="append",
            default=[],
            help="An age or SSH public key to encrypt the export bundle to. May be "
            "repeated; any one matching identity decrypts independently. "
            "Ignored for 'delete'.",
        )
        parser.add_argument(
            "--confirm",
            action="store_true",
            help="Actually delete. Without it, 'delete' only previews what would "
            "be removed. Ignored for 'export'.",
        )

    def handle(self, *args, **options):
        from django.apps import apps

        from snapadmin import history
        from snapadmin.registry import get_model_meta, is_registered

        app_label, _, model_name = options["model"].partition(".")
        if not model_name:
            raise CommandError("--model must be 'app_label.ModelName', e.g. demo.Customer")
        try:
            subject_model = apps.get_model(app_label, model_name)
        except LookupError as exc:
            raise CommandError(
                f"--model {options['model']!r} does not resolve to an installed model."
            ) from exc
        if not (
            is_registered(subject_model) and get_model_meta(subject_model, "is_data_subject", False)
        ):
            raise CommandError(
                f"{options['model']} does not declare is_data_subject = True — it is not a "
                "valid subject-access entry point."
            )

        operator = self._resolve_operator(options["user"])
        identifier = options["identifier"]

        self.stderr.write(
            self.style.WARNING(
                "This command reaches only the SnapAdmin registry — it cannot see or touch a "
                "backup bundle, an Elasticsearch copy this model does not mirror, or any "
                "third-party store outside SnapAdmin."
            )
        )

        failed: list[str] = []
        stale: list[str] = []
        matches = self._collect_matches(identifier, failed)
        # Rows deleted earlier, or since renamed, live on in the object history.
        refs = history.subject_refs(identifier, matches)
        versions = history.subject_history(refs, matches)
        named = history._versions_naming(identifier, ())
        if not matches and not failed and not versions and not named:
            self.stdout.write("No rows matched this identifier in any subject-scoped model.")
            return

        if options["action"] == "export":
            failed += self._run_export(
                matches,
                unreadable=failed,
                identifier=identifier,
                refs=refs,
                operator=operator,
                export_format=options["format"],
                recipients=options["recipient"],
            )
        elif matches or versions or named or options["confirm"]:
            from contextlib import ExitStack

            from snapadmin.tenancy import _background_context

            # The erasure runs inside every matched model's cross-tenant context, not
            # only the lookup: a project's context (row-level security) must cover the
            # DELETEs too, or they remove nothing while the report says they did.
            with ExitStack() as stack:
                for model in matches:
                    stack.enter_context(_background_context(model, "subject_request"))
                failed += self._run_delete(
                    matches,
                    identifier=identifier,
                    refs=refs,
                    operator=operator,
                    confirm=options["confirm"],
                    unreadable=failed,
                    stale=stale,
                )

        errors = []
        if failed:
            errors.append(
                "This request is incomplete: Elasticsearch could not answer for "
                + ", ".join(sorted(set(failed)))
                + ". The subject's data may still be there — run it again once "
                "Elasticsearch is reachable."
            )
        if stale:
            errors.append(
                "This request is incomplete: the rows of "
                + ", ".join(sorted(stale))
                + " were deleted from the database, but their Elasticsearch documents "
                "were not. Another run cannot find those rows — once Elasticsearch is "
                "reachable, run the delete_pks_from_es() calls printed above."
            )
        if errors:
            raise CommandError(" ".join(errors))

    # ------------------------------------------------------------------

    def _resolve_operator(self, username: str):
        from django.contrib.auth import get_user_model

        User = get_user_model()
        try:
            operator = User.objects.get(**{User.USERNAME_FIELD: username})
        except User.DoesNotExist as exc:
            raise CommandError(f"No user named {username!r}.") from exc
        from snapadmin.masking import user_can_view_pii

        # The one decision point every masking surface asks, so a project's own
        # SNAPADMIN_PII_ACCESS_CHECK applies to the operator too (#EXT3t).
        if not user_can_view_pii(operator):
            raise CommandError(
                f"{username!r} may not see raw PII (snapadmin.view_raw_pii, or "
                "SNAPADMIN_PII_ACCESS_CHECK when set) — a subject-access export is unmasked by "
                "design, so the operator running it must already be trusted with raw PII."
            )
        return operator

    def _collect_matches(self, identifier: str, failed: list[str] | None = None) -> dict:
        """Every registered model's rows matching ``identifier`` via its own
        ``subject_path`` — {model: [instance, ...]}. Includes the subject
        model itself (its subject_path always equals its subject_identifier,
        the zero-hop case, #FUT4a).

        ``failed`` receives the ``ES_ONLY`` models Elasticsearch could not answer
        for: their rows are unknown, not absent."""
        failed = [] if failed is None else failed
        from django.apps import apps

        from snapadmin.es.errors import is_not_found
        from snapadmin.models import EsQuerySet, EsStorageMode, SnapEsUnavailable
        from snapadmin.registry import get_model_meta, is_registered
        from snapadmin.tenancy import _background_context

        matches = {}
        for model in apps.get_models():
            if not is_registered(model):
                continue
            path = get_model_meta(model, "subject_path", None)
            if not path:
                continue
            # Every tenant's rows: a subject's data is theirs whatever tenant holds
            # it, and with no request there is no tenant bound — a tenant-scoped
            # model answered nothing, so the export and the erasure missed it (#EXT3r).
            with _background_context(model, "subject_request"):
                if get_model_meta(model, "es_storage_mode", None) != EsStorageMode.ES_ONLY:
                    rows = list(model._default_manager.filter(**{path: identifier}))
                else:
                    # es_scan, not the manager: the manager stops at SNAPADMIN_ES_SEARCH_LIMIT.
                    try:
                        everything = EsQuerySet(model, list(cast(Any, model).es_scan()))
                        rows = list(everything.filter(**{path: identifier}))
                    except SnapEsUnavailable as exc:
                        if not is_not_found(exc.__cause__):  # no index yet
                            failed.append(model._meta.label)
                        rows = []
            if rows:
                matches[model] = rows
        return matches

    # ------------------------------------------------------------------
    # Export
    # ------------------------------------------------------------------

    def _run_export(
        self,
        matches: dict,
        *,
        unreadable: list[str],
        identifier: str,
        operator,
        refs: set[str] | None = None,
        export_format: str,
        recipients: list[str],
    ) -> list[str]:
        from django.utils import timezone

        from snapadmin.exporting import _run_export_job, export_file_name, get_export_storage
        from snapadmin.models import EsStorageMode, SnapadminAuditLog, SnapExportJob
        from snapadmin.tenancy import _background_context

        storage = get_export_storage()
        manifest = {
            "identifier_fingerprint": _identifier_fingerprint(identifier),
            "requested_by": operator.get_username(),
            "generated_at": timezone.now().isoformat(),
            "unmasked": True,
            "files": [],
        }

        from snapadmin import history

        # Before any file is written: a refusal leaves nothing behind.
        try:
            entries, unknown = history.export_subject_history(
                refs or {history.subject_ref(identifier)}, operator
            )
        except PermissionError as exc:
            raise CommandError(f"Export of the object history failed: {exc}") from exc

        failed: list[str] = []
        for model, rows in matches.items():
            es_only = getattr(model, "es_storage_mode", None) == EsStorageMode.ES_ONLY
            path = _subject_path_for(model)
            job = SnapExportJob.objects.create(
                app_label=model._meta.app_label,
                model=model._meta.model_name,
                export_format=export_format,
                filters={path: identifier},
                requested_by=operator,
            )
            # Inside the same cross-tenant context the rows were collected in: the
            # job's own tenant is empty here, and default-deny would export nothing.
            _run_export_job(job.pk, _background_context(model, "subject_request"))
            job.refresh_from_db()
            completed = job.status == SnapExportJob.Status.COMPLETED
            exported = {job.total_rows, job.processed_rows} if es_only else {job.total_rows}
            if es_only and (not completed or exported != {len(rows)}):
                # Elasticsearch's part: finish the other models, then fail.
                if completed:
                    storage.delete(export_file_name(job))
                self.stdout.write(self.style.ERROR(f"  FAILED {model._meta.label}: {job.error}"))
                failed.append(model._meta.label)
                continue
            if not completed:
                raise CommandError(f"Export of {model._meta.label} failed: {job.error}")
            if job.total_rows != len(rows):
                # A subject's export that silently leaves rows out is worse than none.
                raise CommandError(
                    f"Export of {model._meta.label}: found {len(rows)} row(s) for the subject "
                    f"but exported {job.total_rows} — refusing an incomplete subject export."
                )
            manifest["files"].append(
                {
                    "model": model._meta.label,
                    "row_count": len(rows),
                    "file": export_file_name(job),
                    "format": export_format,
                }
            )
            self.stdout.write(
                self.style.SUCCESS(f"  EXPORTED {model._meta.label}: {len(rows)} row(s)")
            )

        if entries:
            history_name = (
                f"sar_history_{_identifier_fingerprint(identifier)}_{uuid.uuid4().hex}.json"
            )
            stored = storage.save(
                history_name, _as_content_file(json.dumps(entries, indent=2, sort_keys=True))
            )
            manifest["files"].append(
                {
                    "model": "snapadmin.SnapObjectVersion",
                    "row_count": len(entries),
                    "file": stored,
                    "format": "json",
                }
            )
            self.stdout.write(self.style.SUCCESS(f"  EXPORTED object history: {len(entries)}"))
        if unknown:
            manifest["history_omitted"] = unknown
            self.stdout.write(
                self.style.WARNING(
                    "  History of models that are no longer installed was left out: "
                    + ", ".join(unknown)
                )
            )

        if unreadable or failed:
            manifest["incomplete"] = sorted({*unreadable, *failed})

        manifest_name = (
            f"sar_manifest_{_identifier_fingerprint(identifier)}_{uuid.uuid4().hex}.json"
        )
        actual_name = storage.save(
            manifest_name, _as_content_file(json.dumps(manifest, indent=2, sort_keys=True))
        )
        manifest["files"].append(
            {"model": None, "row_count": None, "file": actual_name, "format": "json"}
        )

        if recipients:
            self._encrypt_bundle(storage, manifest, recipients)

        SnapadminAuditLog.objects.create(
            action=SnapadminAuditLog.Action.CREATE,
            actor=operator,
            actor_repr=str(operator)[:255],
            app_label="snapadmin",
            model="subject_access_export",
            object_repr=f"SAR export for subject {_identifier_fingerprint(identifier)[:255]}",
            changes={"files": {"old": None, "new": [f["file"] for f in manifest["files"]]}},
        )
        self.stdout.write(self.style.SUCCESS(f"\nManifest: {actual_name}"))
        return failed

    def _encrypt_bundle(self, storage, manifest: dict, recipients: list[str]) -> None:
        from snapadmin.crypto import encrypt_stream

        for entry in manifest["files"]:
            name = entry["file"]
            encrypted_name = f"{name}.age"
            with storage.open(name, "rb") as reader, storage.open(encrypted_name, "wb") as writer:
                # Some storage backends need bytes returned from .open(), not
                # a lazy file wrapper — encrypt_stream only ever reads/writes,
                # so any binary file-like object works either way.
                encrypt_stream(reader, writer, recipients)
            storage.delete(name)
            entry["file"] = encrypted_name
        self.stdout.write(
            self.style.SUCCESS(
                f"  Encrypted to {len(recipients)} recipient(s) — plaintext removed."
            )
        )

    # ------------------------------------------------------------------
    # Deletion
    # ------------------------------------------------------------------

    def _run_delete(
        self,
        matches: dict,
        *,
        identifier: str,
        operator,
        refs: set[str] | None = None,
        confirm: bool,
        unreadable: Sequence[str] = (),
        stale: list[str] | None = None,
    ) -> list[str]:
        from django.db import router
        from django.db.models.deletion import Collector, ProtectedError

        from snapadmin import history

        from snapadmin.models import (
            EsQuerySet,
            EsStorageMode,
            SnapEsUnavailable,
        )

        db_matches = {}
        es_matches = {}
        for model, rows in matches.items():
            if getattr(model, "es_storage_mode", EsStorageMode.DB_ONLY) == EsStorageMode.ES_ONLY:
                es_matches[model] = rows
            else:
                db_matches[model] = rows

        report: dict[str, int] = {}
        collector = None
        if db_matches:
            first_model = next(iter(db_matches))
            collector = Collector(using=router.db_for_write(first_model))
            try:
                # collect() requires a homogeneous (single-model) iterable per
                # call — one call per matched model, accumulating into the
                # same collector, mirrors how QuerySet.delete() itself walks
                # a mixed deletion graph internally.
                for rows in db_matches.values():
                    collector.collect(rows)
            except ProtectedError as exc:
                blockers = sorted({obj._meta.label for obj in exc.protected_objects})
                self.stdout.write(
                    self.style.ERROR(
                        "REFUSED — deleting these rows is blocked by a protected relation: "
                        + ", ".join(blockers)
                    )
                )
                self.stdout.write(
                    "Nothing was deleted. Resolve the blocking rows manually (delete or "
                    "reassign them) before retrying."
                )
                return []
            for model, objs in collector.data.items():
                report[model._meta.label] = report.get(model._meta.label, 0) + len(objs)
        stored_files = _stored_files_of(collector) if collector is not None else []

        # Counted before the rows go: deleting them removes their versions too.
        refs = refs or {history.subject_ref(identifier)}
        erased = history.subject_history(refs, {**matches, **_cascaded(collector)})
        version_count = sum(queryset.count() for queryset in erased)
        # Read before the delete too: it sets the actor of these versions to NULL.
        named = _names_to_blank(identifier, _erased_users(matches, collector), erased)

        mode = "DRY RUN" if not confirm else "DELETED"
        planned = dict(report)
        if not confirm:
            planned.update({model._meta.label: len(rows) for model, rows in es_matches.items()})
        for label, count in sorted(planned.items()):
            self.stdout.write(f"  {mode} {label}: {count} row(s)")

        if not confirm:
            self._report_dry_run(len(stored_files), version_count, len(named))
            return []

        stale = [] if stale is None else stale
        if collector is not None:
            with history.erasing():
                stale += self._delete_collected(collector)
        self._erase_history(erased, version_count, named)
        deleted_files, failed_files = _delete_stored_files(stored_files)
        self.stdout.write(f"  DELETED files: {deleted_files}")
        if failed_files:
            self.stdout.write(
                self.style.ERROR(
                    f"  FAILED files: {len(failed_files)} — the rows are gone, these stored files "
                    "are not; remove them by hand: " + "; ".join(failed_files)
                )
            )
        failed: list[str] = []
        for model, rows in es_matches.items():
            # The already-resolved instances are wrapped directly, not re-queried.
            label = model._meta.label
            try:
                EsQuerySet(model, rows).delete()
            except SnapEsUnavailable as exc:
                self.stdout.write(self.style.ERROR(f"  FAILED {label}: {exc}"))
                failed.append(label)
                continue
            report[label] = len(rows)
            self.stdout.write(f"  DELETED {label}: {len(rows)} row(s)")

        self._record_deletion_audit(
            operator,
            identifier,
            report,
            files_deleted=deleted_files,
            versions_deleted=version_count,
            failed=sorted({*unreadable, *failed, *stale}),
        )
        self.stdout.write(
            self.style.SUCCESS(
                f"\nDeleted {sum(report.values())} row(s) across {len(report)} model(s)."
            )
        )
        return failed

    def _report_dry_run(self, files: int, versions: int, names: int) -> None:
        # Counts only: a stored file's name is often personal data itself.
        self.stdout.write(f"  DRY RUN files: {files}")
        if versions:
            self.stdout.write(f"  DRY RUN history versions: {versions}")
        if names:
            self.stdout.write(f"  DRY RUN history actor names: {names}")
        self.stdout.write("\nDry run complete — no data was deleted. Pass --confirm to delete.")

    def _erase_history(self, erased: list, version_count: int, named: list) -> None:
        """What the row deletion did not already take with it (rows deleted earlier)."""
        for queryset in erased:
            queryset.delete()
        if version_count:
            self.stdout.write(f"  DELETED history versions: {version_count}")
        if named:
            from snapadmin import history

            history._blank_actor_names(named)
            self.stdout.write(f"  BLANKED history actor names: {len(named)}")

    def _delete_collected(self, collector) -> list[str]:
        """Delete the collected rows and their Elasticsearch documents; the labels
        of the models whose documents could not be deleted."""
        from snapadmin.models import suppress_es_delete_receiver

        # Keys first: Django clears them on the instances as it deletes.
        mirrored = _mirrored_keys(collector)
        # One bulk call per model below, which reports whether it worked; the
        # per-row receiver only logs a failure.
        with suppress_es_delete_receiver():
            collector.delete()
        stale = []
        for model, pks in mirrored.items():
            if model.delete_pks_from_es(pks):
                continue
            label = model._meta.label
            keys = [pk if isinstance(pk, int) else str(pk) for pk in pks]
            self.stdout.write(
                self.style.ERROR(
                    f"  FAILED {label}: the Elasticsearch documents were not deleted. "
                    f"Repeat with: {model.__name__}.delete_pks_from_es({keys})"
                )
            )
            stale.append(label)
        return stale

    def _record_deletion_audit(
        self,
        operator,
        identifier: str,
        report: dict[str, int],
        *,
        files_deleted: int,
        versions_deleted: int,
        failed: list[str],
    ) -> None:
        from snapadmin.models import SnapadminAuditLog

        # SnapadminAuditLog is deliberately outside the general registry (see
        # its own class docstring) and therefore never subject-scoped — this
        # entry cannot itself be swept away by a later deletion for the same
        # subject. That is the whole answer to "the entry recording the
        # deletion must not be deleted by it": it structurally cannot be.
        SnapadminAuditLog.objects.create(
            action=SnapadminAuditLog.Action.DELETE,
            actor=operator,
            actor_repr=str(operator)[:255],
            app_label="snapadmin",
            model="subject_access_deletion",
            object_repr=f"SAR deletion for subject {_identifier_fingerprint(identifier)}"[:255],
            changes={
                "models_deleted": {"old": None, "new": report},
                "files_deleted": {"old": None, "new": files_deleted},
                **(
                    {"history_versions_deleted": {"old": None, "new": versions_deleted}}
                    if versions_deleted
                    else {}
                ),
                **({"models_failed": {"old": None, "new": failed}} if failed else {}),
            },
        )


def _cascaded(collector) -> dict:
    """``{model: rows}`` of everything ``collector`` collected row by row. A tracked
    model has delete receivers, so none of its rows is ever fast-deleted."""
    return {} if collector is None else {m: list(rows) for m, rows in collector.data.items()}


def _erased_users(matches: dict, collector) -> set:
    """Keys of the user rows this erasure deletes, cascaded ones included."""
    from django.contrib.auth import get_user_model

    user_model = get_user_model()._meta.concrete_model
    found = {
        row.pk
        for model, rows in [*matches.items(), *_cascaded(collector).items()]
        if model._meta.concrete_model is user_model
        for row in rows
    }
    for queryset in collector.fast_deletes if collector is not None else ():
        if queryset.model._meta.concrete_model is user_model:
            found.update(queryset.values_list("pk", flat=True))
    return found


def _names_to_blank(identifier: str, user_pks: set, erased: list) -> list[int]:
    """Keys of the versions that stay (not among ``erased``) but name the subject as actor."""
    from snapadmin import history

    kept = set(history._versions_naming(identifier, user_pks))
    for queryset in erased:
        kept.difference_update(queryset.values_list("pk", flat=True))
    return sorted(kept)


def _mirrored_keys(collector) -> dict:
    """``{model: [pk, ...]}`` for every row ``collector`` will delete that has an
    Elasticsearch document, cascaded and fast-deleted rows included."""
    found: dict = {}
    for model, rows in collector.data.items():
        if is_es_mirrored(model) and model._es_mirrors():
            found[model] = [row.pk for row in rows]
    for queryset in collector.fast_deletes:
        model = queryset.model
        if is_es_mirrored(model) and model._es_mirrors():
            pks = list(queryset.values_list("pk", flat=True))
            if pks:
                found[model] = found.get(model, []) + pks
    return found


def _stored_files_of(collector) -> list[tuple[type, object, str]]:
    """Every stored file the collected rows name that no surviving row names.

    All file fields, whatever their cleanup flags: an erasure that leaves the
    subject's uploads in storage is not an erasure (decision 2026-10-17). A file
    another row still names is left alone, and counted nowhere.
    """
    from django.db import models

    from snapadmin.fields import _file_name, _file_referenced

    found: dict[tuple[str, str, str], tuple[type, object, str]] = {}
    for model, rows in collector.data.items():
        doomed_pks = {row.pk for row in rows}
        for field in model._meta.concrete_fields:
            if not isinstance(field, models.FileField):
                continue
            for row in rows:
                name = _file_name(row.__dict__.get(field.attname))
                key = (model._meta.label, field.name, name)
                if (
                    name
                    and key not in found
                    and not _file_referenced(model, field.name, name, exclude_pks=doomed_pks)
                ):
                    found[key] = (model, field, name)
    return list(found.values())


def _delete_stored_files(stored_files) -> tuple[int, list[str]]:
    """Remove each file after its rows are gone; ``(deleted, failures)``.

    Re-checked after the delete, so a row that came to name the file in the
    meantime keeps it. A storage error is reported, never raised — the rows are
    already deleted, and the operator must see which files are left.
    """
    from snapadmin.fields import _file_referenced

    deleted, failures = 0, []
    for model, field, name in stored_files:
        try:
            if _file_referenced(model, field.name, name):
                continue
            if field.storage.exists(name):
                field.storage.delete(name)
                deleted += 1
        except Exception as exc:
            failures.append(f"{model._meta.label}.{field.name}: {exc}")
    return deleted, failures


def _subject_path_for(model) -> str:
    from snapadmin.registry import get_model_meta

    path = get_model_meta(model, "subject_path", None)
    if not path:  # _collect_matches filters these out first; kept as a loud guard
        raise ImproperlyConfigured(f"{model._meta.label} has no subject_path.")
    return path


def _as_content_file(text: str):
    from django.core.files.base import ContentFile

    return ContentFile(text.encode("utf-8"))
