"""
Feature-adoption collector for ``snapadmin_info`` (the ``features`` section).

A commerce-readiness checklist: for each business-important SnapAdmin capability —
backups, retention-based deletion, audit trail, PII masking (fields and rules), field encryption,
database sharding,
the REST/GraphQL APIs,
API tokens, Elasticsearch, background tasks, health/error alerting, rate limiting,
the read-only / write / delete guards, user-defined REST actions, field-level permission
guards and SSO — report whether it is actually turned on or in use in *this* project
(``✓``) or sitting unused (``✗``). Where a capability is adopted per-model or per-field,
``--verbose`` adds a one-line count.

This complements the ``version`` collector (which lists the ``SNAPADMIN_*_ENABLED``
toggles): here the signal is *adoption* — a model actually declaring retention, a
masked field actually configured, a token actually issued — not just a default flag.

Living inventory: whenever a new business-important capability or its gating setting
ships, add a probe here (see the "Keep the feature-adoption audit current" rule).
Nothing here prints a secret — only booleans and counts.
"""

from __future__ import annotations

import re

from django.apps import apps
from django.conf import settings
from django.db.models import Model

from snapadmin.admin_gen import _is_admin_restricted
from snapadmin.conf import (
    _THROTTLE_SETTINGS,
    _resolve_throttle_rate,
    GRAPHQL_ENABLED_DEFAULT,
    REST_API_ENABLED_DEFAULT,
    get_setting,
)
from snapadmin.diagnostics.registry import register
from snapadmin.registry import get_model_meta, is_registered, is_snap_model
from snapadmin.retention import retention_setting


def _masking_pending_apps() -> tuple[bool, str]:
    """Masking written ahead for apps not installed yet (#EXT3s) — on when
    ``SNAPADMIN_MASKING_PENDING_APPS`` lists any label."""
    pending = get_setting("SNAPADMIN_MASKING_PENDING_APPS", None) or []
    if not isinstance(pending, (list, tuple, set, frozenset)):
        return False, ""
    labels = sorted(str(label) for label in pending)
    return bool(labels), ", ".join(labels)


def _overrides_background_context(model) -> bool:
    """Whether ``model`` supplies its own cross-tenant job context (#EXT3r) — a
    ``SnapModel`` overriding ``snap_background_context``, or a plain model
    declaring one."""
    from snapadmin.models import SnapModel

    hook = getattr(model, "snap_background_context", None)
    if hook is None:
        return False
    default = SnapModel.__dict__["snap_background_context"].__func__
    return getattr(hook, "__func__", hook) is not default


def _flag(name: str, default: bool) -> bool:
    return bool(getattr(settings, name, default))


def _count(n: int, noun: str) -> str:
    """A short ``"3 models"`` detail, or ``""`` when there is nothing to count."""
    if not n:
        return ""
    return f"{n} {noun}{'' if n == 1 else 's'}"


#: The detail of a capability that is switched on but cannot resolve its own
#: configuration. The startup report groups these apart from "off".
MISCONFIGURED = "misconfigured — run manage.py check"


def _extra_missing_detail(*module_names: str, extra: str) -> str:
    """Flag a setting reported "on" whose packages (#DEP1e) are not actually installed.

    ``rest_api``/``graphql`` read only ``SNAPADMIN_*_ENABLED`` — true even when the ``[api]``/
    ``[graphql]`` extra was never installed, which would otherwise crash the moment
    ``snapadmin.urls`` is imported (``snapadmin.checks.E010`` catches this too, but
    ``snapadmin_info`` should not quietly report "on" for a feature that cannot actually run).
    Uses ``find_spec`` — no import, no side effect — matching ``exporting.xlsx_available()``.
    """
    import importlib.util

    if all(importlib.util.find_spec(name) is not None for name in module_names):
        return ""
    return f"[{extra}] extra not installed"


def _concrete_snap_models() -> list[type[Model]]:
    return [model for model in apps.get_models() if is_registered(model)]


def _api_tokens() -> tuple[bool, str]:
    """Active (enabled, unexpired) API token count — fail-soft if the table is absent."""
    try:
        from django.db.models import Q
        from django.utils import timezone

        from snapadmin.models import APIToken

        active = (
            APIToken.objects.filter(is_active=True)
            .filter(Q(expiration_date__isnull=True) | Q(expiration_date__gt=timezone.now()))
            .count()
        )
    except Exception:
        return False, ""
    return active > 0, _count(active, "active token")


def _sso() -> tuple[bool, str]:
    """Configured SSO providers — fail-soft if provider discovery raises."""
    try:
        from snapadmin.sso import get_sso_providers

        providers = get_sso_providers()
    except Exception:
        return False, ""
    return bool(providers), _count(len(providers), "provider")


def _profile() -> tuple[bool, str]:
    """``SNAPADMIN_PROFILE`` adoption (#SIMPL1g) — "on" means a project chose to
    set it at all, even to "full", not that a non-default profile is active.

    Reads the setting directly rather than through :func:`~snapadmin.conf.get_setting`:
    this *is* the profile mechanism being reported on, not a setting a profile
    resolves.
    """
    profile = getattr(settings, "SNAPADMIN_PROFILE", None)
    return profile is not None, profile or ""


def _masking_detail(masked_fields: int, ruled_fields: int) -> str:
    """``"3 fields"``, or ``"3 fields, 2 rules"`` when rules are configured."""
    detail = _count(masked_fields, "field")
    if not ruled_fields:
        return detail
    return f"{detail}, {_count(ruled_fields, 'rule')}"


def _backup_detail() -> str:
    """``"db, encrypted (2 recipients), destinations: local+sftp, restored"``.

    Reports what a run actually bundles (SNAPADMIN_BACKUP_INCLUDE), whether
    AGE encryption is configured, which destinations are active, whether the
    due windows are anchored to the schedule rather than to the last actual
    run, and whether a restore has ever completed — never the identity, only booleans, counts
    and destination names, all safe to print. The destinations/restore
    clauses are added only while backups are enabled — otherwise "local"
    (always the nominal staging destination) would print as "active" for a
    feature that is in fact off.
    """
    from snapadmin.backup import _active_destinations, get_backup_config
    from snapadmin.restore import last_restore_run

    config = get_backup_config()
    detail = "+".join(config.include)
    if config.age_recipients:
        detail += f", encrypted ({_count(len(config.age_recipients), 'recipient')})"
    if config.enabled:
        detail += f", destinations: {'+'.join(_active_destinations(config))}"
        if config.align_to_schedule:
            detail += ", schedule-aligned"
        tiers = [
            f"{label} {count}"
            for label, count in (
                ("daily", config.keep_daily),
                ("weekly", config.keep_weekly),
                ("monthly", config.keep_monthly),
            )
            if count > 0
        ]
        if tiers:
            detail += f", retention tiers: {' / '.join(tiers)}"
        if last_restore_run(config):
            detail += ", restored"
    return detail


def _snap_actions(models: list[type[Model]]) -> tuple[bool, str]:
    """``@snap_action`` adoption (#RFC1h) — fail-soft if the API views module can't import
    (REST disabled / DRF absent), same reasoning as :func:`_api_tokens`/:func:`_sso`."""
    try:
        from snapadmin.api.views import iter_snap_actions

        per_model = {m: iter_snap_actions(m) for m in models}
    except Exception:
        return False, ""
    total = sum(len(specs) for specs in per_model.values())
    if not total:
        return False, ""
    action_models = sum(1 for specs in per_model.values() if specs)
    return True, f"{_count(total, 'action')} on {_count(action_models, 'model')}"


def _field_permissions(models: list[type[Model]]) -> tuple[bool, str]:
    """``api_field_permissions`` adoption (#FUT3b) — fields gated, and how many models."""
    fields = 0
    field_models = 0
    for model in models:
        rules = get_model_meta(model, "api_field_permissions", {}) or {}
        if rules:
            field_models += 1
            fields += len(rules)
    if not fields:
        return False, ""
    return True, f"{_count(fields, 'field')} on {_count(field_models, 'model')}"


def _object_history() -> tuple[bool, str]:
    """``track_history`` adoption (``snapadmin.history``)."""
    from snapadmin.history import tracked_models

    tracked = len(tracked_models())
    if not tracked:
        return False, ""
    return True, _count(tracked, "model")


def _reports() -> tuple[bool, str]:
    """``snap_reports`` adoption (``snapadmin.reports``)."""
    from django.apps import apps

    from snapadmin.reports import reports_for

    count = sum(len(reports_for(model)) for model in apps.get_models())
    if not count:
        return False, ""
    return True, _count(count, "report")


def _retention_detail(
    model_count: int,
    file_model_count: int,
    audit_on: bool,
    export_days,
    date_model_count: int = 0,
) -> str:
    """Detail string for the ``retention_purge`` capability's several facets."""
    parts = []
    if model_count:
        parts.append(_count(model_count, "model"))
    if date_model_count:
        parts.append(f"{date_model_count} with data_retention_date_field")
    if file_model_count:
        parts.append(f"{file_model_count} with data_retention_files")
    if audit_on:
        parts.append("audit log")
    if export_days:
        parts.append(f"export jobs ({export_days}d)")
    return ", ".join(parts)


def _encryption() -> tuple[bool, str]:
    """``(on, "env, 2 keys, fingerprint 1a2b3c4d5e6f")`` — ids and digests only.

    "On" means key material actually resolves, not that the setting exists: a
    project can carry ``SNAPADMIN_ENCRYPTION`` with only ``STRICT`` in it. The
    detail names the *source* the keyset came from and its fingerprint, which is
    the value to compare between two environments — a restore into a host
    holding a different keyset is the one failure that looks like data
    corruption but is not. Key material itself is never printed here or
    anywhere else.
    """
    from snapadmin.encryption import keys as encryption_keys

    try:
        keyset = encryption_keys.get_keyset()
    except Exception:
        # Deliberately broad, like every neighbouring probe: `Collector.collect`
        # replaces the *entire* capability report with one `collector_error` if
        # anything escapes here, so a KEY_PROVIDER raising `RuntimeError` or a
        # non-UTF-8 KEY_FILE raising `UnicodeDecodeError` would cost all the
        # other rows too — the exact failure `snapadmin_info` exists to prevent.
        # `manage.py check` reports the specifics (snapadmin.E019); the audit's
        # job is to not claim a capability is on when it cannot even resolve.
        return False, MISCONFIGURED
    if keyset is None:
        return False, ""
    return True, (
        f"{keyset.source.value}, {_count(len(keyset), 'key')}, "
        f"fingerprint {keyset.fingerprint}, {_count(_encrypted_field_count(), 'field')} encrypted"
    )


def _encrypted_field_count() -> int:
    """How many model fields actually hold ciphertext.

    A configured keyset with nothing encrypted is a real state and a common one
    — key management shipped a release before the field types did — so the
    adoption audit has to tell "the key is set up" apart from "the key is in
    use". Counted by marker attribute, the same way every other
    encryption-aware surface detects a field.
    """
    from django.apps import apps

    return sum(
        1
        for model in apps.get_models()
        for field in model._meta.get_fields()
        if getattr(field, "is_snap_encrypted", False)
    )


def _sharding() -> tuple[bool, str]:
    """``(on, "2 shards, 1 replica, strategy 'hash'")`` — the routing shape.

    "On" means the shard map actually resolves, not merely that
    ``SNAPADMIN_SHARDING`` exists: a project can carry the setting with
    ``ENABLED: False``, or with a DSN the parser rejects. The detail names what
    a sharded deployment most needs to confirm at a glance — how many shards the
    router believes it has, how many replicas back them, and which strategy maps
    a key to a shard, since a strategy mismatch between two environments routes
    the same row to different databases.
    """
    from snapadmin.sharding.registration import (
        get_shards,
        get_sharding_config,
        is_sharding_enabled,
        parse_dsn,
    )

    if not is_sharding_enabled():
        return False, ""
    try:
        shards = get_shards()
        # Resolving the map is not enough: `get_shards` accepts a DSN string it
        # never parses, so validate each one the way check_sharding_config does
        # — an unparseable DSN means the router cannot reach that database.
        for shard in shards.values():
            parse_dsn(shard.primary_dsn)
            for replica_dsn in shard.replica_dsns:
                parse_dsn(replica_dsn)
    except Exception:
        # Broad for the same reason as `_encryption` above: one probe must never
        # blank the whole report. A CUSTOM_ROUTER_FUNC that fails to import, or
        # a DSN shape the parser trips over, raises more than ImproperlyConfigured.
        # `manage.py check` reports the specifics (snapadmin.E013); the audit's
        # job is to not claim a capability is on when it cannot even resolve.
        return False, MISCONFIGURED
    replicas = sum(len(shard.replica_dsns) for shard in shards.values())
    strategy = get_sharding_config().get("STRATEGY", "modulo")
    return True, (
        f"{_count(len(shards), 'shard')}, {_count(replicas, 'replica')}, strategy {strategy!r}"
    )


def _encryption_configured() -> tuple[bool, str]:
    """Field encryption judged from configuration alone — the startup report's probe.

    :func:`_encryption` resolves the keyset, and a project's ``KEY_PROVIDER``
    may fetch keys from a KMS over the network: not something to do inside
    ``django.setup()``. "On" here means an encrypted field exists or the setting
    names key material; whether the keys actually resolve is what
    ``snapadmin_info`` (and ``snapadmin.E019``) answer.
    """
    from snapadmin.encryption.keys import configured_source

    try:
        # Which of the four key sources is named — never what it holds.
        configured = configured_source() is not None
    except Exception:
        # Broad for the reason `_encryption` gives: one probe never blanks the report.
        return False, MISCONFIGURED
    fields = _encrypted_field_count()
    return configured or fields > 0, _count(fields, "field")


def _capabilities(*, live: bool = True) -> list[tuple[str, bool | None, str]]:
    """Every audited capability as ``(key, enabled, detail)`` in report order.

    ``live=False`` answers from configuration alone — no query, no connection,
    no key resolution — for the startup report, which runs inside
    ``django.setup()``. A capability that cannot be judged that way is
    ``enabled=None`` with the reason as its detail.
    """
    from snapadmin.models import SnapadminAuditLog

    models = _concrete_snap_models()

    retention = sum(1 for m in models if (retention_setting(m, "data_retention_days") or 0) > 0)
    # A per-row deadline column (#EXT1o) is a retention rule on its own — a
    # model carrying only that one is swept, so the audit has to count it or it
    # reports "off" for a table that is actively being purged.
    retention_dates = sum(1 for m in models if retention_setting(m, "data_retention_date_field"))
    # data_retention_files (#RET2c) and the always-on audit-log purge (#RET2a)
    # and opt-in export-job purge (#RET2b) all feed the same retention_purge
    # capability below — one entry for "is anything being auto-deleted here",
    # with the detail spelling out which of the four sweeps contribute.
    retention_files = sum(1 for m in models if retention_setting(m, "data_retention_files"))
    audit_retention_on = SnapadminAuditLog.data_retention_days() > 0
    export_retention_days = get_setting("SNAPADMIN_EXPORT_RETENTION_DAYS", None)
    # A field can be declared sensitive by either setting; count the union, and
    # report how many of them carry an explicit rule (iterating a rules dict
    # yields its field names, so both shapes fold in the same way).
    masked = get_setting("SNAPADMIN_MASKED_FIELDS", {}) or {}
    rules = get_setting("SNAPADMIN_MASKING_RULES", {}) or {}
    by_model: dict[str, set[str]] = {}
    for source in (masked, rules):
        for key, fields in source.items():
            by_model.setdefault(str(key).lower(), set()).update(str(f) for f in (fields or []))
    masked_fields = sum(len(fields) for fields in by_model.values())
    ruled_fields = sum(len(rule or {}) for rule in rules.values())
    es_enabled = _flag("ELASTICSEARCH_ENABLED", False)
    es_models = sum(1 for m in models if get_model_meta(m, "es_index_enabled", False))
    recipients = list(
        get_setting("SNAPADMIN_HEALTH_ALERT_EMAILS", [])
        or get_setting("SNAPADMIN_ERROR_ALERT_EMAILS", [])
    )
    # The effective rates (#EXT3f): an unset setting means the default throttle is
    # on, which the old "is either setting truthy" test reported as off.
    drf_rates = (getattr(settings, "REST_FRAMEWORK", {}) or {}).get("DEFAULT_THROTTLE_RATES") or {}
    throttled = any(
        _resolve_throttle_rate(name, drf_rates) is not None for name in _THROTTLE_SETTINGS
    )
    read_only = sum(1 for m in models if get_model_meta(m, "api_read_only", False))
    read_only_admins = sum(1 for m in models if _is_admin_restricted(m))
    custom_background = sum(1 for m in models if _overrides_background_context(m))
    # api_full_clean (#EXT1k) — "on" means at least one registered model runs its
    # own clean() on the API write path. Worth surfacing because the alternative
    # is silent: a cross-field rule the admin enforces and the API ignores looks
    # like nothing at all until a bad row is already in the database.
    full_clean_models = sum(1 for m in models if get_model_meta(m, "api_full_clean", False))
    write_allowlist = sum(
        1 for m in models if get_model_meta(m, "api_write_fields", None) is not None
    )
    # Registered plain models (@snap_model) carry none of SnapModel's machinery.
    # Worth surfacing, because these are the models the ES reindex deliberately
    # skips (and the retention purge, unless its keywords were passed). The
    # ``inventory`` section breaks this down per model (door + exact gap list, #PAR1e).
    decorated = sum(1 for m in models if not is_snap_model(m))
    offline_models = sum(1 for m in models if get_model_meta(m, "offline_mode", False))
    # "on" means the layer actually loads somewhere: the setting is enabled AND
    # at least one model has offline_mode=True (SnapModel.get_admin_media()'s
    # own gate, #JS2e) — the setting alone is not enough to mean anything is
    # actually running.
    connectivity_on = (
        bool(get_setting("SNAPADMIN_CONNECTIVITY_ENABLED", False)) and offline_models > 0
    )
    # GDPR subject-access declaration (#FUT4a/#FUT4b) — "on" means at least one
    # valid manage.py snapadmin_subject_request entry point exists; the detail
    # also names how many registered models a request from it can reach.
    subject_models = sum(1 for m in models if get_model_meta(m, "is_data_subject", False))
    subject_path_models = sum(1 for m in models if get_model_meta(m, "subject_path", None))
    # Multi-tenancy (#FUT1) — "on" means at least one registered model opted
    # into row-level isolation; the detail names how many, so an operator can
    # tell "no tenants configured" apart from "3 tenant-scoped models" at a
    # glance without reading snapadmin.checks' E009 output.
    tenant_scoped_models = sum(1 for m in models if get_model_meta(m, "tenant_scoped", False))
    # Stored-file cleanup (#EXT3d) — "on" means at least one file field opted into
    # removing a replaced file or a deleted row's file.
    file_cleanup_fields = sum(
        1
        for m in models
        for f in m._meta.concrete_fields
        if getattr(f, "delete_replaced", False) or getattr(f, "delete_on_delete", False)
    )

    # Typed up front: the two branches' tuples would otherwise join to a
    # variadic tuple inside the list.
    api_tokens: tuple[bool | None, str] = _api_tokens() if live else (None, "needs the database")

    return [
        (
            "rest_api",
            bool(get_setting("SNAPADMIN_REST_API_ENABLED", REST_API_ENABLED_DEFAULT)),
            _extra_missing_detail(
                "rest_framework", "drf_spectacular", "django_filters", extra="api"
            ),
        ),
        (
            "graphql",
            bool(get_setting("SNAPADMIN_GRAPHQL_ENABLED", GRAPHQL_ENABLED_DEFAULT)),
            _extra_missing_detail("graphene_django", extra="graphql"),
        ),
        ("audit_trail", bool(get_setting("SNAPADMIN_AUDIT_LOG_ENABLED", True)), ""),
        ("error_monitoring", bool(get_setting("SNAPADMIN_ERROR_MONITOR_ENABLED", True)), ""),
        ("backups", bool(get_setting("SNAPADMIN_BACKUP_ENABLED", False)), _backup_detail()),
        (
            "retention_purge",
            retention > 0
            or retention_dates > 0
            or audit_retention_on
            or bool(export_retention_days),
            _retention_detail(
                retention,
                retention_files,
                audit_retention_on,
                export_retention_days,
                retention_dates,
            ),
        ),
        ("pii_masking", masked_fields > 0, _masking_detail(masked_fields, ruled_fields)),
        ("masking_pending_apps", *_masking_pending_apps()),
        (
            "pii_access_check",
            get_setting("SNAPADMIN_PII_ACCESS_CHECK", None) not in (None, ""),
            "",
        ),
        ("field_encryption", *(_encryption() if live else _encryption_configured())),
        ("sharding", *_sharding()),
        ("api_tokens", *api_tokens),
        ("elasticsearch", es_enabled, _count(es_models, "indexed model") if es_enabled else ""),
        ("background_tasks", bool(getattr(settings, "CELERY_BROKER_URL", None)), ""),
        ("health_alerts", bool(recipients), _count(len(recipients), "recipient")),
        ("rate_limiting", throttled, ""),
        (
            "strict_query_params",
            bool(get_setting("SNAPADMIN_API_STRICT_QUERY_PARAMS", True)),
            "",
        ),
        ("model_validation", full_clean_models > 0, _count(full_clean_models, "model")),
        ("read_only_models", read_only > 0, _count(read_only, "model")),
        ("read_only_admins", read_only_admins > 0, _count(read_only_admins, "model")),
        (
            "custom_background_context",
            custom_background > 0,
            _count(custom_background, "model"),
        ),
        ("write_allowlist", write_allowlist > 0, _count(write_allowlist, "model")),
        ("strict_csp_markup", bool(get_setting("SNAPADMIN_CSP_STRICT", False)), ""),
        ("delete_guard", bool(get_setting("SNAPADMIN_API_DELETE_GUARD", None)), ""),
        ("decorated_models", decorated > 0, _count(decorated, "plain model")),
        ("show_in_form_default", bool(get_setting("SNAPADMIN_SHOW_IN_FORM_DEFAULT", False)), ""),
        (
            "connectivity_awareness",
            connectivity_on,
            _count(offline_models, "offline-capable model") if offline_models else "",
        ),
        ("snap_actions", *_snap_actions(models)),
        ("field_permissions", *_field_permissions(models)),
        ("object_history", *_object_history()),
        ("reports", *_reports()),
        (
            "gdpr_subject_access",
            subject_models > 0,
            f"{_count(subject_models, 'subject model')}, {_count(subject_path_models, 'model')} reachable"
            if subject_models
            else "",
        ),
        ("sso", *_sso()),
        ("profile", *_profile()),
        (
            "tenant_scoping",
            tenant_scoped_models > 0,
            _count(tenant_scoped_models, "tenant-scoped model"),
        ),
        ("file_cleanup", file_cleanup_fields > 0, _count(file_cleanup_fields, "file field")),
        ("startup_report", *_startup_report()),
    ]


def _startup_report() -> tuple[bool, str]:
    """Whether this process's configuration prints the startup report (#DX1)."""
    from snapadmin.diagnostics.startup import report_mode

    mode = report_mode()
    if mode == "auto":
        debug = bool(getattr(settings, "DEBUG", False))
        return debug, '"auto": the development server, under DEBUG'
    return bool(mode), ""


def needs_extra(caps: list[tuple[str, bool | None, str]]) -> dict[str, str]:
    """``{capability: extra}`` for each one switched on whose extra is not installed."""
    found = {}
    for key, enabled, detail in caps:
        match = re.fullmatch(r"\[([\w-]+)\] extra not installed", detail)
        if enabled and match:
            found[key] = match[1]
    return found


@register("features", title="Feature adoption", icon="🧩", order=15)
def collect(*, verbose: bool) -> dict:
    """Collect the feature-adoption checklist section."""
    caps = _capabilities()
    result: dict = {key: bool(enabled) for key, enabled, _detail in caps}
    missing = needs_extra(caps)
    if missing:
        # Flagged beside the on/off run: "✓ on" alone, for a surface whose
        # packages are missing, would read as working until its first request.
        result["needs_extra"] = [
            f"{key} — pip install 'django-snapadmin[{extra}]'" for key, extra in missing.items()
        ]
    if verbose:
        details = {key: detail for key, _enabled, detail in caps if detail}
        if details:
            result["details"] = details
    return result
