"""
management/commands/snapadmin_redact_history.py

Remove hidden values from old rows of Django's admin history (``LogEntry``).

Admin history messages are stored text, shown to anyone who may view the object.
Rows written before SnapAdmin masked them still hold the values. A value may
contain quotes and newlines, so it cannot be cut out safely: a message is kept
only when every line of it is a ``Label: 'old' -> 'new'`` line of a visible field,
and is otherwise replaced as a whole.

Usage::

    python manage.py snapadmin_redact_history                      # dry run, counts only
    python manage.py snapadmin_redact_history --before 2026-12-01 --confirm
    python manage.py snapadmin_redact_history --app auth --model user --object-repr \\
        --before 2026-12-01 --confirm

``--versions`` works on the object history instead (``snapadmin.history``): it
removes from stored snapshots the values of fields that are now encrypted or in
``history_exclude_fields``, with the same ``--app/--model/--before/--confirm``.

This cannot be undone: take a database backup first. Backups made earlier still
hold the values.
"""

import datetime
import json
import re

from django.conf import settings
from django.contrib.admin.models import LogEntry
from django.contrib.contenttypes.models import ContentType
from django.core.management.base import BaseCommand, CommandError
from django.db import router, transaction
from django.utils import timezone, translation
from django.utils.dateparse import parse_date

#: What replaces a message that cannot be shown to be free of hidden values.
REDACTED_MESSAGE = "[redacted by snapadmin_redact_history]"
#: What replaces an inline object's label inside Django's JSON messages.
REDACTED_LABEL = "[redacted]"


def _family(model) -> list:
    """``model`` with its parents, concrete model and proxies: a rule declared on
    any of them applies, because the same columns are behind all of them."""
    from django.apps import apps

    concrete = model._meta.concrete_model
    related = [m for m in apps.get_models() if m._meta.concrete_model is concrete]
    return list(dict.fromkeys([model, concrete, *related, *model._meta.get_parent_list()]))


def _hidden_names(model) -> set[str]:
    """Masked, encrypted and read-guarded field names of ``model`` and its family."""
    from snapadmin.masking import _read_guarded_fields, _with_attnames, get_masked_fields

    hidden: set[str] = set()
    for member in _family(model):
        masked = get_masked_fields(member._meta.app_label, member._meta.model_name)
        hidden |= _with_attnames(member, masked) | _read_guarded_fields(member)
    return hidden


def _visible_labels(model, hidden: set[str]) -> set[str]:
    """Labels, in every language, that belong to visible fields only."""
    languages = {code for code, _name in settings.LANGUAGES} | {settings.LANGUAGE_CODE}
    visible: set[str] = set()
    secret: set[str] = set()
    fields = [f for f in model._meta.get_fields() if hasattr(f, "verbose_name")]
    for language in [None, *sorted(languages)]:
        with translation.override(language):
            for field in fields:
                label = str(field.verbose_name)
                names = {field.name, getattr(field, "attname", field.name)}
                target = secret if names & hidden else visible
                target.update((label, translation.gettext(label)))
    return visible - secret


def _django_message(message: str) -> list | None:
    """``message`` parsed, if it has the exact shape Django's admin writes."""
    if not message.startswith("["):
        return None
    try:
        items = json.loads(message)
    except ValueError:
        return None
    for item in items:
        if not isinstance(item, dict) or not set(item) <= {"added", "changed", "deleted"}:
            return None
        for detail in item.values():
            if not isinstance(detail, dict) or not set(detail) <= {"name", "object", "fields"}:
                return None
    return items


class Command(BaseCommand):
    help = (
        "Redact hidden field values from old admin history (LogEntry) rows. A dry run "
        "unless --confirm is given. Irreversible: back up the database first; older "
        "backups still hold the values."
    )

    def add_arguments(self, parser):
        parser.add_argument("--app", default=None, help="Only this app_label")
        parser.add_argument("--model", default=None, help="Only this model name")
        parser.add_argument(
            "--before",
            default=None,
            help="Only rows before this date (YYYY-MM-DD, exclusive); required with --confirm",
        )
        parser.add_argument(
            "--batch-size", type=int, default=500, help="Rows per transaction (default: 500)"
        )
        parser.add_argument(
            "--object-repr",
            action="store_true",
            help="Also replace the rows' object labels, including those inside JSON messages",
        )
        parser.add_argument(
            "--versions",
            action="store_true",
            help="Redact the object history: drop fields now encrypted or excluded",
        )
        parser.add_argument(
            "--confirm", action="store_true", help="Write the changes (cannot be undone)"
        )

    def handle(self, *args, **options):
        confirm = options["confirm"]
        if options["batch_size"] < 1:
            raise CommandError("--batch-size must be at least 1")
        if confirm and not options["before"]:
            raise CommandError("--confirm needs --before YYYY-MM-DD: newer rows are already masked")
        if options["versions"]:
            self._redact_versions(options)
            return
        rows = LogEntry.objects.all()
        if options["before"]:
            rows = rows.filter(action_time__lt=self._midnight(options["before"]))

        types = ContentType.objects.all().order_by("app_label", "model")
        if options["app"]:
            types = types.filter(app_label=options["app"].lower())
        if options["model"]:
            types = types.filter(model=options["model"].lower())

        counts: dict[str, int] = {}
        self._labels_kept = 0
        for content_type in types:
            model = content_type.model_class()
            if model is None:
                continue
            hidden = _hidden_names(model)
            if not hidden:
                continue
            changed = self._process(
                rows.filter(content_type=content_type),
                model,
                _visible_labels(model, hidden),
                options,
            )
            if changed:
                counts[model._meta.label] = changed

        verb = "redacted" if confirm else "would be redacted"
        for label, count in counts.items():
            self.stdout.write(f"{label}: {count}")
        self.stdout.write(f"{sum(counts.values())} row(s) {verb}.")
        if self._labels_kept:
            self.stdout.write(
                f"{self._labels_kept} row(s) keep inline object labels in Django's messages; "
                "add --object-repr to replace them."
            )
        if not confirm:
            self.stdout.write("Dry run: nothing was written.")
        elif counts:
            self._record(counts)

    def _redact_versions(self, options) -> None:
        from django.apps import apps

        from snapadmin.history import SnapObjectVersion, redactable_names

        rows = SnapObjectVersion.objects.order_by("pk")
        if options["before"]:
            rows = rows.filter(timestamp__lt=self._midnight(options["before"]))
        if options["app"]:
            rows = rows.filter(app_label=options["app"].lower())
        if options["model"]:
            rows = rows.filter(model=options["model"].lower())
        counts: dict[str, int] = {}
        for app_label, model_name in set(rows.values_list("app_label", "model").order_by()):
            try:
                model = apps.get_model(app_label, model_name)
            except LookupError:
                continue
            names = redactable_names(model)
            own = rows.filter(app_label=app_label, model=model_name)
            last, total = 0, 0
            while batch := list(own.filter(pk__gt=last)[: options["batch_size"]]):
                last = batch[-1].pk
                changed = [v for v in batch if names & set(v.snapshot)]
                for version in changed:
                    version.snapshot = {k: v for k, v in version.snapshot.items() if k not in names}
                    version.changed_fields = [f for f in version.changed_fields if f not in names]
                if changed and options["confirm"]:
                    SnapObjectVersion.objects.bulk_update(changed, ["snapshot", "changed_fields"])
                total += len(changed)
            if total:
                counts[model._meta.label] = total
        verb = "redacted" if options["confirm"] else "would be redacted"
        for label, count in sorted(counts.items()):
            self.stdout.write(f"{label}: {count}")
        self.stdout.write(f"{sum(counts.values())} version(s) {verb}.")
        if not options["confirm"]:
            self.stdout.write("Dry run: nothing was written.")
        elif counts:
            self._record(counts)

    @staticmethod
    def _midnight(value: str) -> datetime.datetime:
        try:
            day = parse_date(value)
        except ValueError:
            day = None
        if day is None:
            raise CommandError("--before: expected a date as YYYY-MM-DD")
        moment = datetime.datetime.combine(day, datetime.time.min)
        return timezone.make_aware(moment) if settings.USE_TZ else moment

    def _process(self, rows, model, visible: set[str], options) -> int:
        # "." never crosses a line, and the message is split into lines.
        line = None
        if visible:
            alternatives = "|".join(re.escape(label) for label in sorted(visible))
            # A matcher, not a builder of history lines: hence no f-string.
            line = re.compile("(?:" + alternatives + "): '.*' -> '.*'")
        using = router.db_for_write(LogEntry)
        rows = rows.using(using).order_by("pk")
        total, last = 0, None
        while True:
            with transaction.atomic(using=using):
                page = rows if last is None else rows.filter(pk__gt=last)
                if options["confirm"]:
                    page = page.select_for_update()
                batch = list(page[: options["batch_size"]])
                if not batch:
                    return total
                last = batch[-1].pk
                changed = [e for e in batch if self._redact(e, model, line, options)]
                total += len(changed)
                if changed and options["confirm"]:
                    LogEntry.objects.using(using).bulk_update(
                        changed, ["change_message", "object_repr"]
                    )

    def _redact(self, entry, model, line, options) -> bool:
        """Redact ``entry`` in memory; whether anything changed."""
        from snapadmin.masking import _neutral_object_repr

        before = (entry.change_message, entry.object_repr)
        message = entry.change_message
        items = _django_message(message)
        if items is not None:
            details = [d for item in items for d in item.values() if "object" in d]
            open_labels = [d for d in details if d["object"] != REDACTED_LABEL]
            if open_labels and options["object_repr"]:
                for detail in open_labels:
                    detail["object"] = REDACTED_LABEL
                entry.change_message = json.dumps(items)
            elif open_labels:
                self._labels_kept += 1
        elif message and message != REDACTED_MESSAGE:
            if line is None or not all(line.fullmatch(part) for part in message.split("\n")):
                entry.change_message = REDACTED_MESSAGE
        if options["object_repr"]:
            entry.object_repr = _neutral_object_repr(
                model._meta.app_label, model._meta.model_name, entry.object_id or ""
            )
        return (entry.change_message, entry.object_repr) != before

    @staticmethod
    def _record(counts: dict[str, int]) -> None:
        from snapadmin.models import SnapadminAuditLog

        SnapadminAuditLog.objects.create(
            action=SnapadminAuditLog.Action.UPDATE,
            actor_repr="snapadmin_redact_history",
            app_label="snapadmin",
            model="history_redaction",
            object_repr="Admin history redaction",
            changes={"rows_redacted": {"old": None, "new": counts}},
        )
