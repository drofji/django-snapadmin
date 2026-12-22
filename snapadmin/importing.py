"""
snapadmin/importing.py

CSV / NDJSON / XLSX import, the write-side counterpart to :mod:`snapadmin.exporting`.

The export side is complete — jobs, formats, streaming, resumability,
pluggable sources — and this module mirrors that architecture for the
opposite direction: reading rows from a file and writing them into a model,
via :class:`~snapadmin.models.SnapImportJob`. Every project feeding master
data in from another system used to write this from scratch, even though
:class:`~snapadmin.models.SnapModel` already knows each model's fields, types
and validators.

The contract (design decisions, not implementation details someone could
have chosen differently by reading the code):

1. **Column -> field mapping.** Header-name matching by default
   (case-insensitive, whitespace/underscore-normalised, matched against both
   the field's name and its ``verbose_name``), plus an optional explicit
   ``column_map = {"CSV Header": "field_name"}`` that wins wherever it is
   given. An unmapped column is reported (in the run's summary) and skipped
   — never guessed at, never a hard failure.
2. **The duplicate key is a configurable natural key** — a field name or a
   tuple of field names. Left unset it defaults to the model's first
   ``unique=True`` field, or the primary key if the import file actually
   carries a mapped column for it; with neither, there is no way to detect a
   duplicate and every row is a create. A ``find_existing(model, row)`` hook
   replaces the key; what it returns is re-read under the job's tenant.
3. **On a duplicate hit:** ``on_conflict`` is ``"fail"`` (the default),
   ``"skip"`` or ``"update"``. **The default is "fail"** — an import that
   silently overwrites production rows because nobody passed a flag is the
   same class of bug the rest of this project's write-surface hardening
   exists to close. A "fail" duplicate is reported as a failed *row*, not a
   failed *run* — the same one-bad-row-must-not-abort-a-million-row-import
   principle as every other per-row failure here.
4. **Validation runs through the model's own field validators** —
   ``full_clean()`` on the constructed (or updated) instance, so every
   ``Snap*Field``'s extension/size/format rule applies for free. No parallel
   validation layer.
5. **The report is one NDJSON line per row** —
   ``{"row": <1-based>, "action": "created"|"updated"|"skipped"|"failed",
   "pk": …, "errors": {...}}`` — written through the same storage seam the
   export writer uses (:func:`snapadmin.exporting.get_export_storage`,
   :func:`snapadmin.exporting.export_dir`), plus one ``{"summary": {...}}``
   line once the run completes. **A malformed row is reported and the run
   continues** — one bad row must never abort a run processing a million of
   them.
6. **Crash-safe, chunked checkpoints — not one all-or-nothing transaction.**
   Each row's write is its own database transaction (a bad row's rollback
   never touches an already-committed one, and a poisoned transaction from
   one row's ``IntegrityError`` can't take a later row down with it); the
   job's own bookkeeping (``processed_rows``, the per-outcome counters, the
   report's crash-safe byte checkpoint) is persisted once per chunk, mirroring
   the export path's chunk size. A resumed run skips the rows a prior attempt
   already consumed (``processed_rows`` is itself the file-position cursor —
   rows are read from the file strictly in order, so no separate cursor is
   needed) and truncates the report back to its last confirmed length before
   appending, so a re-run cannot duplicate a report line either.
7. **Both a management command and a job.** ``manage.py snapadmin_import`` is
   the thin caller; :func:`run_import_job` (driving a
   :class:`~snapadmin.models.SnapImportJob`) is the engine — its summary names
   its shape in ``outcome`` (``finished`` / ``cancelled`` / ``failed`` /
   ``job_skipped``; read that, not ``skipped``, which is a row count in every
   shape but the unclaimed job's) — reusing the job
   model shape, chunking and resumability from the export/reindex jobs rather
   than inventing a parallel mechanism.
8. **The import path is a write surface from the first line, not a
   follow-up.** :func:`check_write_surface` enforces ``api_write_fields``,
   ``api_exclude_fields``, ``api_read_only`` / ``api_http_method_names`` and
   PII masking *before a single row is processed* — a column targeting an
   excluded, non-allowlisted or (for a requester without PII access) masked
   field fails the whole run with an error naming the field, rather than
   silently writing it. This is a structural check, run once against the
   resolved column mapping, not a per-row concern.
"""

from __future__ import annotations

import codecs
import contextlib
import csv
import datetime
import io
import itertools
import json
import os
import re
from itertools import islice
from typing import Any, Callable, Iterator, Literal, TypedDict, Union

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import IntegrityError, models, transaction
from django.utils import timezone

from snapadmin import xlsx_reader
from snapadmin.conf import get_setting
from snapadmin.es.errors import SnapEsUnavailable
from snapadmin.exporting import export_dir, get_export_storage
from snapadmin.logging_config import get_logger
from snapadmin.masking import get_masked_fields, user_can_view_pii
from snapadmin.registry import get_model_meta
from snapadmin.tenancy import (
    ALL_TENANTS,
    _tenant_attname,
    _tenant_field_names,
    get_current_tenant,
    is_tenant_scoped,
    tenant_field_name,
)

logger = get_logger(__name__)

DEFAULT_CHUNK_SIZE = 1000

#: HTTP verbs that mean "this model accepts writes through its own API" —
#: mirrors ``snapadmin.checks._api_writable_models``'s notion of "writable".
_WRITE_VERBS = frozenset({"post", "put", "patch"})

#: Extension -> import format, used when a caller does not pass one explicitly.
_FORMAT_BY_EXTENSION = {
    ".csv": "csv",
    ".json": "json",
    ".ndjson": "json",
    ".jsonl": "json",
    ".xlsx": "xlsx",
}


class SnapImportError(Exception):
    """A structural problem that fails the whole import job.

    Distinct from a per-row validation failure (which is reported and the
    run continues): this is raised for something wrong with the *shape* of
    the request itself — an unknown format, a natural key that names a
    non-existent or unmapped field, or a write-surface violation — none of
    which get more correct by processing more rows.
    """


def import_chunk_size() -> int:
    return max(1, int(get_setting("SNAPADMIN_IMPORT_CHUNK_SIZE", DEFAULT_CHUNK_SIZE)))


def guess_import_format(file_path: str) -> str:
    """Infer ``"csv"``/``"json"``/``"xlsx"`` from ``file_path``'s extension.

    Raises :class:`SnapImportError` for an extension this module does not
    recognise — the caller must pass ``import_format`` explicitly rather than
    have a typo'd path silently picked as one format or the other.
    """
    _, ext = os.path.splitext(file_path)
    fmt = _FORMAT_BY_EXTENSION.get(ext.lower())
    if fmt is None:
        raise SnapImportError(
            f"Can't infer an import format from {file_path!r} — pass --format explicitly "
            f"(one of: csv, json, xlsx)."
        )
    return fmt


def _normalize_header(name: str) -> str:
    """Case/whitespace/underscore-insensitive key for header matching."""
    return re.sub(r"[\s_]+", "_", str(name).strip().lower()).strip("_")


def _import_fields(model) -> list:
    """Concrete fields eligible for import — mirrors ``exporting._export_fields``."""
    return list(model._meta.fields)


#: Delimiters looked for in a CSV header line.
CSV_DELIMITERS = (",", ";", "\t", "|")
_SEP_LINE = re.compile(r'sep=([^"])', re.IGNORECASE)
_UTF16_BOMS = (codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)


def _csv_encoding(name: str) -> str:
    """The canonical name of the text codec ``name``, or :class:`SnapImportError`."""
    try:
        codec = codecs.lookup(name)
    except (LookupError, ValueError):
        codec = None
    # "base64", "rot13" and friends are codecs but cannot decode a file.
    if codec is None or not getattr(codec, "_is_text_encoding", True):
        raise SnapImportError(f"Unknown CSV encoding {name!r}.")
    return "utf-8" if codec.name == "utf-8-sig" else codec.name


def _csv_delimiter(value: str) -> str:
    """One delimiter character, accepting ``"\\t"`` and ``"tab"`` for a tab."""
    if value == "\\t" or value.lower() == "tab":
        return "\t"
    if len(value) != 1 or value in '"\r\n':
        raise SnapImportError(f"Unusable CSV delimiter {value!r}: pass one character, or 'tab'.")
    return value


def _scan_header(line: str, quoted: bool, counts: dict[str, int]) -> bool:
    """Count delimiters outside quotes; return whether a quote is still open.

    As in the csv module, a quote opens a quoted part only at the start of a
    field, so the one in ``5" size`` is an ordinary character.
    """
    field_start = not quoted
    index = 0
    while index < len(line):
        char = line[index]
        if quoted:
            if char == '"':
                if line[index + 1 : index + 2] == '"':
                    index += 1
                else:
                    quoted = False
        elif char == '"' and field_start:
            quoted, field_start = True, False
        else:
            field_start = char in counts
            if field_start:
                counts[char] += 1
        index += 1
    return quoted


@contextlib.contextmanager
def _open_csv(file_path: str, encoding: str, delimiter: str) -> Iterator[tuple]:
    """Yield ``(lines, encoding, delimiter)``, blank arguments being detected.

    ``lines`` starts at the header: a BOM and Excel's ``sep=`` line are gone.
    Nothing but a UTF-16 BOM changes the UTF-8 default — a wrong guess would
    corrupt data silently.
    """
    if not encoding:
        with open(file_path, "rb") as raw:
            encoding = "utf-16" if raw.read(2) in _UTF16_BOMS else "utf-8"
    try:
        with open(
            file_path, newline="", encoding="utf-8-sig" if encoding == "utf-8" else encoding
        ) as fh:
            first = fh.readline().removeprefix("\ufeff")
            sep = _SEP_LINE.fullmatch(first.rstrip("\r\n"))
            if sep:
                first = fh.readline()
                delimiter = delimiter or sep.group(1)
            head = [first] if first else []
            if not delimiter:
                counts = dict.fromkeys(CSV_DELIMITERS, 0)
                quoted = _scan_header(first, False, counts)
                while quoted and (line := fh.readline()):
                    head.append(line)
                    quoted = _scan_header(line, quoted, counts)
                best = max(counts.values())
                leaders = [char for char, count in counts.items() if count == best]
                # The comma wins whenever it occurs, and every tie.
                delimiter = "," if counts[","] or len(leaders) > 1 else leaders[0]
            yield itertools.chain(head, fh), encoding, delimiter
    except UnicodeError as exc:
        raise SnapImportError(
            f"{file_path} cannot be decoded as {encoding}. The encoding is not guessed: pass "
            "--encoding, e.g. --encoding cp1252 for a file saved by Excel on Western "
            "European Windows."
        ) from exc


def read_header(
    file_path: str,
    import_format: str,
    *,
    encoding: str = "",
    delimiter: str = "",
    sheet: str = "",
) -> list[str]:
    """Return the column names of ``file_path`` without reading the whole file.

    For NDJSON this is the key order of the *first* line — later lines may
    carry a different key set (an unmapped one is reported per rule 1; a
    missing one just yields ``None`` for that row's coercion, handled by
    ``field.null``/full_clean the same way a blank CSV cell is).
    """
    if import_format == "csv":
        with _open_csv(file_path, encoding, delimiter) as (lines, _, used):
            return next(csv.reader(lines, delimiter=used), [])
    if import_format == "json":
        with open(file_path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                return list(json.loads(line).keys())
        return []
    if import_format == "xlsx":
        return xlsx_reader.read_header(file_path, sheet)
    raise SnapImportError(_unknown_format(import_format))


def _unknown_format(import_format: str) -> str:
    return f"Unknown import format {import_format!r} (expected 'csv', 'json' or 'xlsx')."


def iter_input_rows(
    file_path: str,
    import_format: str,
    *,
    encoding: str = "",
    delimiter: str = "",
    sheet: str = "",
) -> Iterator[dict]:
    """Yield each data row of ``file_path`` as a ``{column: raw_value}`` dict."""
    if import_format == "csv":
        with _open_csv(file_path, encoding, delimiter) as (lines, _, used):
            yield from csv.DictReader(lines, delimiter=used)
        return
    if import_format == "json":
        with open(file_path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                yield json.loads(line)
        return
    if import_format == "xlsx":
        yield from xlsx_reader.iter_rows(file_path, sheet)
        return
    raise SnapImportError(_unknown_format(import_format))


def resolve_column_map(
    model,
    header: list[str],
    *,
    explicit: dict[str, str] | None = None,
) -> tuple[dict[str, str], list[str]]:
    """Return ``(column -> field_name, unmapped_columns)`` for ``header``.

    ``explicit`` (``{"CSV Header": "field_name"}``) wins wherever a header is
    named in it; every other header is matched by normalised name against
    both the field's ``name`` and its ``verbose_name``. A header matching
    neither is returned in ``unmapped_columns`` rather than raising — rule 1.
    """
    explicit = explicit or {}
    fields = _import_fields(model)
    fields_by_name = {f.name: f for f in fields}
    by_norm_name = {_normalize_header(f.name): f.name for f in fields}
    by_norm_verbose = {_normalize_header(str(f.verbose_name)): f.name for f in fields}

    column_map: dict[str, str] = {}
    unmapped: list[str] = []
    for column in header:
        if column in explicit:
            field_name = explicit[column]
            if field_name not in fields_by_name:
                raise SnapImportError(
                    f"column_map[{column!r}] names {field_name!r}, which is not a field on "
                    f"{model._meta.label}."
                )
            column_map[column] = field_name
            continue
        norm = _normalize_header(column)
        mapped: str | None = by_norm_name.get(norm) or by_norm_verbose.get(norm)
        if mapped is None:
            unmapped.append(column)
            continue
        column_map[column] = mapped
    return column_map, unmapped


def resolve_natural_key(
    model,
    *,
    explicit: str | tuple[str, ...] | list[str] | None,
    mapped_field_names: set[str],
) -> tuple[str, ...] | None:
    """Resolve the duplicate-detection key — rule 2.

    ``explicit`` (a field name, or a tuple/list of them) always wins and must
    name real fields. Otherwise: the model's first ``unique=True`` field
    (excluding the primary key), or the primary key itself if the import file
    actually maps a column to it; with neither, ``None`` — every row is then
    a create, since there is nothing to detect a duplicate with.
    """
    fields_by_name = {f.name: f for f in model._meta.fields}

    if explicit:
        keys = (explicit,) if isinstance(explicit, str) else tuple(explicit)
        for name in keys:
            if name not in fields_by_name:
                raise SnapImportError(
                    f"natural_key names {name!r}, which is not a field on {model._meta.label}."
                )
        return keys

    for f in model._meta.fields:
        if f.unique and not f.primary_key:
            return (f.name,)

    pk_name = model._meta.pk.name
    if pk_name in mapped_field_names:
        return (pk_name,)

    return None


def check_write_surface(model, field_names: set[str], *, requested_by=None) -> None:
    """Enforce the write-surface rules — rule 8. Raises :class:`SnapImportError`.

    Checked once against the resolved column mapping, before any row is
    processed: a model that refuses writes through its own API refuses them
    here too, a column targeting an excluded or non-allowlisted field is
    rejected by name, and a column targeting a masked/PII field is rejected
    unless ``requested_by`` is a user with PII access (``requested_by=None``
    — the default for a bare CLI invocation with no ``--requested-by`` — has
    no PII access, the fail-closed default).
    """
    if get_model_meta(model, "api_read_only", False):
        raise SnapImportError(
            f"{model._meta.label} is api_read_only — import refuses to write to it."
        )
    methods = get_model_meta(model, "api_http_method_names", None)
    if methods is not None and not _WRITE_VERBS.intersection(m.lower() for m in methods):
        raise SnapImportError(
            f"{model._meta.label}'s api_http_method_names excludes every write verb — "
            "import refuses to write to it."
        )

    if is_tenant_scoped(model):
        tenant_field = tenant_field_name(model)
        # A foreign-key tenant column answers to its field name and its column alike.
        if _tenant_field_names(model) & field_names:
            raise SnapImportError(
                f"Column targets {tenant_field!r} on {model._meta.label}, a tenant-scoped "
                "model's tenant column — import assigns it from --tenant, never from a file "
                "column (rejected, not silently overwritten)."
            )

    excluded = set(get_model_meta(model, "api_exclude_fields", []) or [])
    excluded_hit = sorted(field_names & excluded)
    if excluded_hit:
        raise SnapImportError(
            f"Column(s) target excluded field(s) on {model._meta.label}: {', '.join(excluded_hit)}."
        )

    allowlist = get_model_meta(model, "api_write_fields", None)
    if allowlist is not None:
        disallowed = sorted(field_names - set(allowlist))
        if disallowed:
            raise SnapImportError(
                f"Column(s) target field(s) outside api_write_fields on {model._meta.label}: "
                f"{', '.join(disallowed)}."
            )

    masked = set(get_masked_fields(model._meta.app_label, model._meta.model_name))
    masked_hit = sorted(field_names & masked)
    if masked_hit and not user_can_view_pii(requested_by):
        raise SnapImportError(
            f"Column(s) target masked/PII field(s) on {model._meta.label}: "
            f"{', '.join(masked_hit)}. The requester has no PII access (pass "
            "--requested-by a user holding it) — import refuses to write raw values into them."
        )


def _coerce(field, raw: Any, *, decimal_comma: bool = False, xlsx: bool = False) -> Any:
    """One column value -> the Python value ``field.attname`` accepts.

    A blank string against a nullable field becomes ``None`` (the common CSV
    convention for "no value"); everything else goes through the field's own
    ``to_python()``, so a genuinely malformed value raises the same
    ``ValidationError`` ``full_clean()`` would — caught by the per-row loop,
    never a parallel validation layer (rule 4).

    A typed spreadsheet cell is prepared first where ``to_python()`` alone would
    lose or distort it, and an Excel error cell is refused.
    """
    if isinstance(raw, xlsx_reader.CellError):
        raise ValidationError(f"The cell holds the spreadsheet error {raw.code}.")
    if raw == "" and field.null:
        return None
    if isinstance(field, models.BooleanField) and isinstance(raw, str):
        # Spreadsheets write "TRUE", "yes", "on"; Django's own parser takes only
        # True/False, "t"/"f", "True"/"False" and "1"/"0" (#EXT3g).
        token = raw.strip().lower()
        if token in _TRUE_TOKENS:
            return True
        if token in _FALSE_TOKENS:
            return False
    numeric = isinstance(field, (models.DecimalField, models.FloatField, models.IntegerField))
    if decimal_comma and numeric and isinstance(raw, str):
        raw = _from_decimal_comma(raw)
    if xlsx and isinstance(raw, float):
        if isinstance(field, models.IntegerField) and not raw.is_integer():
            # int() would silently cut the fraction off.
            raise ValidationError("The cell is not a whole number.")
        if isinstance(field, models.DecimalField):
            # 15 significant digits is what Excel itself keeps; the binary float
            # would otherwise bring more decimal places than the cell shows.
            raw = format(raw, ".15g")
    if (
        isinstance(field, models.DateTimeField)
        and isinstance(raw, datetime.datetime)
        and settings.USE_TZ
        and timezone.is_naive(raw)
    ):
        return timezone.make_aware(raw)
    return field.to_python(raw)


#: Boolean spellings a CSV or spreadsheet export uses, read case-insensitively.
_TRUE_TOKENS = frozenset({"true", "t", "yes", "y", "on", "1"})
_FALSE_TOKENS = frozenset({"false", "f", "no", "n", "off", "0"})

#: A space, no-break space or narrow no-break space between two digits.
_GROUP_SPACE = re.compile("(?<=[0-9])[ \u00a0\u202f](?=[0-9])")
#: ``1.234.567,89``: groups of three with one separator throughout, or no groups.
_DECIMAL_COMMA = re.compile(
    r"[+-]?(?:[0-9]{1,3}(?P<sep>[. '])[0-9]{3}(?:(?P=sep)[0-9]{3})*|[0-9]+)(?:,[0-9]+)?"
)


def _from_decimal_comma(text: str) -> str:
    """``"1.234,50"`` -> ``"1234.50"``. Anything ambiguous is refused, never guessed."""
    candidate = _GROUP_SPACE.sub(" ", text.strip())
    match = _DECIMAL_COMMA.fullmatch(candidate)
    if match is None:
        raise ValidationError("Not a number in decimal-comma notation (e.g. 1.234,50).")
    if match["sep"]:
        candidate = candidate.replace(match["sep"], "")
    return candidate.replace(",", ".")


def _build_field_values(
    model,
    column_map: dict[str, str],
    row: dict,
    *,
    decimal_comma: bool = False,
    xlsx: bool = False,
) -> dict[str, Any]:
    fields_by_name = {f.name: f for f in model._meta.fields}
    values: dict[str, Any] = {}
    for column, field_name in column_map.items():
        field = fields_by_name[field_name]
        values[field.attname] = _coerce(
            field, row.get(column), decimal_comma=decimal_comma, xlsx=xlsx
        )
    return values


def _natural_key_values(
    natural_key: tuple[str, ...],
    column_map: dict[str, str],
    row: dict,
) -> dict[str, Any] | None:
    """The natural key's raw column values for one ``row``, or ``None`` if the
    row does not carry every key column (nothing to dedupe this row against)."""
    field_to_column = {field_name: column for column, field_name in column_map.items()}
    values: dict[str, Any] = {}
    for name in natural_key:
        column = field_to_column.get(name)
        if column is None or column not in row:
            return None
        values[name] = row[column]
    return values


class _RowRefused(Exception):
    """One row the ``find_existing`` hook could not settle."""


def _hook_name(hook: Callable) -> str:
    """``module.qualname`` of a hook, as recorded on the job."""
    described: Any = hook if hasattr(hook, "__qualname__") else type(hook)
    return f"{described.__module__}.{described.__qualname__}"[:255]


def _find_with_hook(model, hook: Callable, row: dict):
    """The row ``hook`` points at, re-read so that only a visible one is touched."""
    try:
        result = hook(model, dict(row))
    except Exception as exc:
        # The type only: an exception's text may quote the row or another one.
        raise _RowRefused(f"find_existing raised {type(exc).__name__}.") from exc
    if result is None:
        return None
    if not isinstance(result, model):
        raise _RowRefused(f"find_existing must return a {model._meta.label} or None.")
    visible = model.objects.filter(pk=result.pk).first()
    if visible is None:
        raise _RowRefused("find_existing returned a row this import may not reach.")
    return visible


def _message_dict(exc: ValidationError) -> dict[str, list[str]]:
    if hasattr(exc, "message_dict"):
        return {k: list(v) for k, v in exc.message_dict.items()}
    return {"__all__": list(exc.messages)}


def _process_row(
    model,
    column_map: dict[str, str],
    natural_key: tuple[str, ...] | None,
    on_conflict: str,
    row_number: int,
    row: dict,
    *,
    decimal_comma: bool = False,
    xlsx: bool = False,
    find_existing: Callable | None = None,
) -> dict:
    """Process one row to completion. Never raises — every failure mode
    becomes a ``"failed"`` report entry so one bad row can't abort the run.

    Each row is its own top-level database transaction: a failure rolls back
    only that row, and a later row is never poisoned by an earlier one's
    aborted transaction (the way sharing one long transaction across many
    rows would leave it, on a backend like PostgreSQL).
    """
    from snapadmin.models import SnapImportJob

    try:
        with transaction.atomic():
            key_values = None
            if find_existing is not None:
                existing = _find_with_hook(model, find_existing, row)
            else:
                if natural_key:
                    key_values = _natural_key_values(natural_key, column_map, row)
                if key_values and (decimal_comma or xlsx):
                    # A blank stays raw: coerced to NULL it would match NULL rows.
                    fields_by_name = {f.name: f for f in model._meta.fields}
                    key_values = {
                        name: value
                        if value == ""
                        else _coerce(
                            fields_by_name[name], value, decimal_comma=decimal_comma, xlsx=xlsx
                        )
                        for name, value in key_values.items()
                    }
                existing = model.objects.filter(**key_values).first() if key_values else None

            if existing is not None:
                if on_conflict == SnapImportJob.OnConflict.FAIL:
                    return {
                        "row": row_number,
                        "action": "failed",
                        "pk": existing.pk,
                        "errors": {
                            "__all__": [
                                f"Duplicate key {key_values!r} matches existing pk={existing.pk!r}."
                                if find_existing is None
                                else f"Duplicate row: find_existing matched pk={existing.pk!r}."
                            ]
                        },
                    }
                if on_conflict == SnapImportJob.OnConflict.SKIP:
                    return {"row": row_number, "action": "skipped", "pk": existing.pk, "errors": {}}
                # on_conflict == "update"
                values = _build_field_values(
                    model, column_map, row, decimal_comma=decimal_comma, xlsx=xlsx
                )
                for attname, value in values.items():
                    setattr(existing, attname, value)
                existing.full_clean()
                existing.save()
                return {"row": row_number, "action": "updated", "pk": existing.pk, "errors": {}}

            values = _build_field_values(
                model, column_map, row, decimal_comma=decimal_comma, xlsx=xlsx
            )
            if is_tenant_scoped(model):
                # check_write_surface already refused a column mapped to the
                # tenant field itself — this is the only door a new row's
                # tenant is ever assigned through (#FUT1b). No tenant, or the
                # all-tenants sentinel, would store an orphan no tenant sees
                # (the sentinel as a value, even) — refuse the row (#EXT3q).
                current = get_current_tenant()
                if current is None or current is ALL_TENANTS:
                    raise ValueError(
                        f"{model._meta.label} is tenant-scoped and this import has no single "
                        "tenant to assign the row to — run it with --tenant."
                    )
                values[_tenant_attname(model)] = current
            instance = model(**values)
            instance.full_clean()
            instance.save()
            return {"row": row_number, "action": "created", "pk": instance.pk, "errors": {}}
    except ValidationError as exc:
        return {"row": row_number, "action": "failed", "pk": None, "errors": _message_dict(exc)}
    except (_RowRefused, ValueError, TypeError, IntegrityError, SnapEsUnavailable) as exc:
        return {
            "row": row_number,
            "action": "failed",
            "pk": None,
            "errors": {"__all__": [str(exc)]},
        }


def _tally(job, entry: dict) -> None:
    action = entry["action"]
    if action == "created":
        job.created_count += 1
    elif action == "updated":
        job.updated_count += 1
    elif action == "skipped":
        job.skipped_count += 1
    else:
        job.failed_count += 1
    job.processed_rows += 1


def _write_lines(handle, lines: list[dict]) -> None:
    buffer = io.StringIO()
    for line in lines:
        buffer.write(json.dumps(line, default=str))
        buffer.write("\n")
    data = buffer.getvalue().encode("utf-8")
    handle.write(data)
    handle.flush()
    os.fsync(handle.fileno())


def _report_path(job) -> str:
    return os.path.join(export_dir(), job.report_file_name)


def _publish_report(job) -> None:
    """Publish the local report file through the export storage seam."""
    storage = get_export_storage()
    working_path = _report_path(job)
    try:
        if os.path.abspath(storage.path(job.report_file_name)) == os.path.abspath(working_path):
            return
    except NotImplementedError:
        pass  # Remote storage — fall through to upload.
    if storage.exists(job.report_file_name):
        storage.delete(job.report_file_name)
    with open(working_path, "rb") as fh:
        storage.save(job.report_file_name, fh)


def start_import(
    model,
    *,
    file_path: str,
    import_format: str | None = None,
    column_map: dict[str, str] | None = None,
    natural_key: str | tuple[str, ...] | list[str] | None = None,
    on_conflict: str = "fail",
    requested_by=None,
    resume: bool = False,
    tenant: Any = None,
    encoding: str | None = None,
    delimiter: str | None = None,
    sheet: str | None = None,
    decimal_comma: bool | None = None,
    find_existing: Callable | None = None,
):
    """Create (or, with ``resume``, reuse) a :class:`SnapImportJob` for ``model``.

    ``resume=True`` looks for the most recent unfinished-or-failed job for
    this model *and* this source file name (two different files targeting
    the same model must never resume each other's job) and resets it to
    ``pending`` — a resumed job keeps its original ``tenant`` regardless of
    what this call was given; a running import's tenant is not something a
    later ``--resume`` may change.

    ``tenant`` (#FUT1b) is required when ``model`` is tenant-scoped — import
    is a CLI/management-command surface with no request to resolve a tenant
    from, so the operator must say so explicitly (``--tenant`` on
    ``snapadmin_import``); refuses to create the job otherwise. Every row
    this job creates is stamped with it (:func:`_process_row`), and a column
    mapped to the tenant field itself is rejected by :func:`check_write_surface`.

    CSV files are read as UTF-8 (UTF-16 when the file has its BOM) and the
    delimiter is detected from the header line: comma, semicolon, tab or pipe.
    ``encoding`` and ``delimiter`` replace both; they are kept on the job, and a
    resume with a different value is refused.

    ``sheet`` names the worksheet of an XLSX file (needed when it has several
    visible ones). ``decimal_comma=True`` reads ``1.234,50`` as 1234.50 in CSV
    and XLSX text cells of number fields. ``find_existing(model, row)`` replaces
    the natural key: it returns the instance the row duplicates, or ``None``;
    pass the same callable to :func:`run_import_job`. All three are kept on the
    job, an omitted one keeps the job's value on resume, and a different one is
    refused.
    """
    from snapadmin.models import SnapImportJob

    fmt = import_format or guess_import_format(file_path)
    options: dict[str, str] = {}
    if encoding is not None:
        options["csv_encoding"] = _csv_encoding(encoding)
    if delimiter is not None:
        options["csv_delimiter"] = _csv_delimiter(delimiter)
    if sheet is not None:
        options["xlsx_sheet"] = sheet
    if find_existing is not None and natural_key:
        raise SnapImportError("Pass either natural_key or find_existing, not both.")
    hook_name = "" if find_existing is None else _hook_name(find_existing)
    source_name = os.path.basename(file_path)

    if resume:
        existing = (
            SnapImportJob.objects.filter(
                app_label=model._meta.app_label, model=model.__name__, source_name=source_name
            )
            .exclude(status=SnapImportJob.Status.COMPLETED)
            .order_by("-created_at")
            .first()
        )
        if existing is not None:
            _resume_job(existing, options, decimal_comma, hook_name)
            return existing

    _refuse_options_for(fmt, options, decimal_comma)
    tenant_id = ""
    if is_tenant_scoped(model):
        if tenant is None:
            raise SnapImportError(
                f"{model._meta.label} is tenant-scoped — pass --tenant (a tenant this "
                "import's rows are assigned to; there is no request here to resolve one from)."
            )
        if tenant is ALL_TENANTS:
            # str() of the sentinel would be stored as the rows' tenant (#EXT3q).
            raise SnapImportError(
                f"{model._meta.label} is tenant-scoped — ALL_TENANTS is a reading binding, "
                "not a tenant; pass the one tenant this import's rows belong to."
            )
        tenant_id = str(tenant)

    return SnapImportJob.objects.create(
        app_label=model._meta.app_label,
        model=model.__name__,
        import_format=fmt,
        source_name=source_name,
        column_map=column_map or {},
        natural_key=([natural_key] if isinstance(natural_key, str) else list(natural_key or [])),
        on_conflict=on_conflict,
        requested_by=requested_by,
        tenant_id=tenant_id,
        decimal_comma=bool(decimal_comma),
        find_existing=hook_name,
        **options,
    )


def _resume_job(existing, options: dict[str, str], decimal_comma, hook_name: str) -> None:
    """Reset ``existing`` to pending, refusing an option that differs from its own."""
    from snapadmin.models import SnapImportJob

    _refuse_options_for(existing.import_format, options, decimal_comma)
    if decimal_comma is not None:
        if decimal_comma != existing.decimal_comma and (
            existing.processed_rows or existing.decimal_comma
        ):
            raise SnapImportError(
                f"Cannot resume with decimal_comma={decimal_comma}: this job reads the "
                f"file with decimal_comma={existing.decimal_comma}."
            )
        existing.decimal_comma = decimal_comma
    if hook_name:
        recorded = existing.find_existing
        if (recorded or existing.processed_rows) and recorded != hook_name:
            raise SnapImportError(
                f"Cannot resume with find_existing {hook_name!r}: this job finds "
                f"duplicates with {recorded or 'its natural key'!r}."
            )
        existing.find_existing = hook_name
    # A job that wrote rows before it could record these was read as
    # UTF-8 with commas, and has to go on that way.
    legacy = {"csv_encoding": "utf-8", "csv_delimiter": ","}
    for name, value in options.items():
        stored = getattr(existing, name) or (legacy[name] if existing.processed_rows else "")
        if stored and stored != value:
            raise SnapImportError(
                f"Cannot resume with {name.partition('_')[2]} {value!r}: this job "
                f"reads the file with {stored!r}."
            )
        setattr(existing, name, value)
    existing.status = SnapImportJob.Status.PENDING
    existing.error = ""
    existing.save(update_fields=["status", "error", "decimal_comma", "find_existing", *options])


def _refuse_options_for(
    import_format: str, options: dict[str, str], decimal_comma: bool | None
) -> None:
    if import_format != "csv" and {"csv_encoding", "csv_delimiter"} & options.keys():
        raise SnapImportError("encoding and delimiter apply to CSV files only.")
    if import_format != "xlsx" and "xlsx_sheet" in options:
        raise SnapImportError("sheet applies to XLSX files only.")
    if decimal_comma and import_format == "json":
        raise SnapImportError("decimal_comma applies to CSV and XLSX files only.")


class _ImportCounts(TypedDict):
    created: int
    updated: int
    skipped: int
    failed: int


class _ImportFinished(_ImportCounts):
    outcome: Literal["finished"]
    total: int
    unmapped_columns: list[str]


class _ImportCancelled(_ImportCounts):
    outcome: Literal["cancelled"]
    cancelled: Literal[True]


class _ImportFailed(_ImportCounts):
    outcome: Literal["failed"]
    errors: list[str]


class _ImportJobSkipped(TypedDict):
    outcome: Literal["job_skipped"]
    job_skipped: Literal[True]
    reason: str


#: What :func:`run_import_job` returns: one shape per ``outcome``. A caller
#: branches on ``summary["outcome"]``; ``skipped``, where present, is a row count.
_ImportSummary = Union[_ImportFinished, _ImportCancelled, _ImportFailed, _ImportJobSkipped]


def run_import_job(
    job,
    *,
    file_path: str,
    chunk_size: int | None = None,
    on_progress=None,
    find_existing: Callable | None = None,
) -> _ImportSummary:
    """Execute (or resume) the import for ``job``. See the module docstring.

    Single-flight, like :func:`snapadmin.exporting.run_export_job`: the job
    is claimed with an atomic compare-and-set that only a ``pending`` or
    ``failed`` job wins. A structural problem (an unmapped natural key, a
    write-surface violation, an unreadable file) raises inside ``_run`` and
    is captured onto the job as ``failed`` here, never raised out — this is a
    background-job runner, not a request handler.

    A job started with ``find_existing`` needs the same callable here; the name
    recorded on the job is only compared, never imported.
    """
    from snapadmin.models import SnapImportJob

    Status = SnapImportJob.Status
    claimed = SnapImportJob.objects.filter(
        pk=job.pk, status__in=[Status.PENDING, Status.FAILED]
    ).update(status=Status.PROCESSING)
    if not claimed:
        logger.info("snapadmin.import.skipped", job=str(job.pk))
        return {
            "outcome": "job_skipped",
            "job_skipped": True,
            "reason": "already processing or finished",
        }

    job.refresh_from_db()
    # #FUT1b: replay the tenant captured on the job at start_import() time —
    # a blank tenant_id (the target model was never tenant-scoped) binds
    # None, a no-op everywhere tenant scoping is gated on is_tenant_scoped().
    from snapadmin.tenancy import use_tenant

    try:
        with use_tenant(job.tenant_id or None):
            return _run(
                job,
                file_path=file_path,
                chunk_size=chunk_size or import_chunk_size(),
                on_progress=on_progress,
                find_existing=find_existing,
            )
    except Exception as exc:
        logger.exception("snapadmin.import.failed", job=str(job.pk))
        job.status = Status.FAILED
        job.error = str(exc)
        job.finished_at = timezone.now()
        job.save(update_fields=["status", "error", "finished_at"])
        return {
            "outcome": "failed",
            "errors": [str(exc)],
            "created": job.created_count,
            "updated": job.updated_count,
            "skipped": job.skipped_count,
            "failed": job.failed_count,
        }


def _read_options(job) -> dict[str, str]:
    """How ``job`` reads its file; blank values are detected."""
    encoding, delimiter = job.csv_encoding, job.csv_delimiter
    if job.import_format == "csv" and job.processed_rows:
        encoding, delimiter = encoding or "utf-8", delimiter or ","
    return {"encoding": encoding, "delimiter": delimiter, "sheet": job.xlsx_sheet}


def _check_hook(job, find_existing: Callable | None) -> None:
    """Refuse a run whose hook is not the one the job was started or run with."""
    name = "" if find_existing is None else _hook_name(find_existing)
    if job.find_existing and name != job.find_existing:
        raise SnapImportError(
            f"This job finds duplicates with {job.find_existing!r}: pass that callable as "
            "find_existing (--find-existing)."
        )
    if name:
        if job.natural_key:
            raise SnapImportError("Pass either natural_key or find_existing, not both.")
        if job.processed_rows and not job.find_existing:
            raise SnapImportError(
                "This job was run without find_existing; it cannot be resumed with one."
            )
        job.find_existing = name


def _resolve_import_plan(job, file_path: str, *, hooked: bool = False):
    """The column map and natural key this file/model pair will be read with.

    Raises :class:`SnapImportError` for every shape the run cannot proceed
    with — an empty file, a header naming none of the model's fields, a natural
    key whose fields the file does not carry — before a single row is written.
    """
    model = job.target_model()
    header = read_header(file_path, job.import_format, **_read_options(job))
    if not header:
        raise SnapImportError(f"{file_path} has no header row (or is empty) — nothing to import.")

    column_map, unmapped_columns = resolve_column_map(
        model, header, explicit=job.column_map or None
    )
    if not column_map:
        raise SnapImportError(f"No column in {file_path} maps to a field on {model._meta.label}.")
    mapped_field_names = set(column_map.values())

    check_write_surface(model, mapped_field_names, requested_by=job.requested_by)

    natural_key = (
        None
        if hooked
        else resolve_natural_key(
            model,
            explicit=tuple(job.natural_key) if job.natural_key else None,
            mapped_field_names=mapped_field_names,
        )
    )
    missing = [name for name in natural_key or () if name not in mapped_field_names]
    if missing:
        raise SnapImportError(
            f"Natural key field(s) not present in {file_path}'s mapped columns: "
            f"{', '.join(missing)}."
        )
    return model, column_map, natural_key, unmapped_columns


def _prepare_report_file(job) -> tuple[str, int]:
    """Position the report file for this attempt; return ``(path, rows to skip)``.

    On a resume the file is truncated back to the byte length the last committed
    chunk confirmed. A counter with no local report to resume into (another
    worker, an ephemeral volume) restarts the job clean rather than skipping
    rows no report ever described.
    """
    report_path = _report_path(job)
    if job.processed_rows > 0 and os.path.exists(report_path):
        with open(report_path, "r+b") as truncator:
            truncator.truncate(job.report_cursor_bytes)
        return report_path, job.processed_rows

    if os.path.exists(report_path):
        os.remove(report_path)
    if job.processed_rows:
        job.processed_rows = 0
        job.created_count = job.updated_count = job.skipped_count = job.failed_count = 0
    return report_path, 0


def _chunks(rows, chunk_size: int):
    """Yield ``chunk_size``-sized lists from ``rows`` until it is exhausted."""
    row_iter = iter(rows)
    while True:
        chunk = list(islice(row_iter, chunk_size))
        if not chunk:
            return
        yield chunk


def _run(
    job, *, file_path: str, chunk_size: int, on_progress, find_existing: Callable | None = None
) -> _ImportSummary:
    from snapadmin.models import SnapImportJob

    Status = SnapImportJob.Status
    _check_hook(job, find_existing)
    model, column_map, natural_key, unmapped_columns = _resolve_import_plan(
        job, file_path, hooked=find_existing is not None
    )
    xlsx = job.import_format == "xlsx"

    options = _read_options(job)
    if job.import_format == "csv":
        with _open_csv(file_path, options["encoding"], options["delimiter"]) as (
            _,
            encoding,
            delimiter,
        ):
            options.update(encoding=encoding, delimiter=delimiter)
    elif xlsx:
        options["sheet"] = xlsx_reader.sheet_name(file_path, options["sheet"])

    if job.started_at is None:
        job.started_at = timezone.now()
    if not job.report_file_name:
        job.report_file_name = f"import_{job.pk}_report.ndjson"
    if xlsx:
        # Every attempt: this pass also refuses a formula with no stored result,
        # which the rows themselves would show as a blank cell.
        total = xlsx_reader.count_rows(file_path, options["sheet"], columns=set(column_map))
        job.total_rows = job.total_rows or total
    elif not job.total_rows:
        # A second full read of the file (rows are discarded as counted, so
        # this stays memory-flat) — the price of a progress percentage
        # instead of only a raw processed-rows count. Unset on resume (the
        # file hasn't changed), so this never re-runs on a later attempt.
        # It also decodes the whole file, so an unreadable one writes no row.
        job.total_rows = sum(1 for _ in iter_input_rows(file_path, job.import_format, **options))
    # Recorded only now: a run that could not read the file stays free to be
    # resumed with other values.
    job.csv_encoding, job.csv_delimiter = options["encoding"], options["delimiter"]
    job.xlsx_sheet = options["sheet"]
    job.save(
        update_fields=[
            "started_at",
            "report_file_name",
            "total_rows",
            "csv_encoding",
            "csv_delimiter",
            "xlsx_sheet",
            "find_existing",
        ]
    )

    report_path, skip_rows = _prepare_report_file(job)
    row_number = skip_rows
    cancelled = False

    report_handle = open(report_path, "ab")
    try:
        rows = iter_input_rows(file_path, job.import_format, **options)
        for _ in range(skip_rows):
            try:
                next(rows)
            except StopIteration:
                break

        for chunk_rows in _chunks(rows, chunk_size):
            # The whole chunk — every row's write (or, for a failed row, its
            # rolled-back savepoint) plus the job's own checkpoint advance —
            # commits as one transaction. A crash anywhere before this block
            # exits leaves *nothing* from this chunk durable: not the row
            # writes, not processed_rows, not the report's confirmed byte
            # length. Resume therefore always restarts at a clean chunk
            # boundary and can never re-create a row this chunk already
            # committed — the property the "no duplicates after a crash"
            # requirement actually depends on.
            with transaction.atomic():
                chunk_entries = []
                for row in chunk_rows:
                    row_number += 1
                    entry = _process_row(
                        model,
                        column_map,
                        natural_key,
                        job.on_conflict,
                        row_number,
                        row,
                        decimal_comma=job.decimal_comma,
                        xlsx=xlsx,
                        find_existing=find_existing,
                    )
                    chunk_entries.append(entry)
                    _tally(job, entry)

                # Report lines are written (and fsynced) here, still inside
                # the transaction that will commit processed_rows /
                # report_cursor_bytes together — see snapadmin.exporting's
                # crash-safe writer for the same fsync-before-checkpoint
                # ordering, applied here at chunk instead of line grain.
                _write_lines(report_handle, chunk_entries)
                job.report_cursor_bytes = report_handle.tell()
                job.save(
                    update_fields=[
                        "processed_rows",
                        "created_count",
                        "updated_count",
                        "skipped_count",
                        "failed_count",
                        "report_cursor_bytes",
                    ]
                )

            if on_progress:
                on_progress(job)

            job.refresh_from_db(fields=["status"])
            if job.status == Status.CANCELLED:
                cancelled = True
                break

        if cancelled:
            logger.info("snapadmin.import.cancelled", job=str(job.pk), rows=job.processed_rows)
            return {
                "outcome": "cancelled",
                "cancelled": True,
                "created": job.created_count,
                "updated": job.updated_count,
                "skipped": job.skipped_count,
                "failed": job.failed_count,
            }

        summary: _ImportFinished = {
            "outcome": "finished",
            "created": job.created_count,
            "updated": job.updated_count,
            "skipped": job.skipped_count,
            "failed": job.failed_count,
            "total": job.processed_rows,
            "unmapped_columns": unmapped_columns,
        }
        _write_lines(report_handle, [{"summary": summary}])
        job.report_cursor_bytes = report_handle.tell()
        job.save(update_fields=["report_cursor_bytes"])
    finally:
        report_handle.close()
    _publish_report(job)
    job.status = Status.COMPLETED
    job.finished_at = timezone.now()
    job.save(update_fields=["status", "finished_at"])
    if on_progress:
        on_progress(job)
    logger.info(
        "snapadmin.import.completed",
        job=str(job.pk),
        rows=job.processed_rows,
        created=job.created_count,
        updated=job.updated_count,
        skipped=job.skipped_count,
        failed=job.failed_count,
    )
    return summary
