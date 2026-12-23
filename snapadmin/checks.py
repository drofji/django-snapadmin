"""
snapadmin/checks.py

Startup configuration checks (onboarding / drop-in DX).

SnapAdmin is settings-driven, so a typo in a setting used to fail silently or
deep inside a request. These Django system checks (run on ``manage.py check``,
``runserver``, ``migrate``, and in CI) surface misconfiguration early with an
actionable hint. Everything here is advisory: a warning never blocks boot, and
each check is a no-op when its feature is unconfigured.
"""

import inspect
import os
import re
import stat
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from urllib.parse import urlparse

from django.apps import AppConfig, apps
from django.conf import settings
from django.core.checks import CheckMessage, Error, Info, Warning
from django.core.exceptions import FieldDoesNotExist, ImproperlyConfigured
from django.db import models
from django.forms.models import _get_foreign_key
from django.utils.module_loading import import_string

from snapadmin import conf
from snapadmin.conf import (
    GRAPHQL_ENABLED_DEFAULT,
    REST_API_ENABLED_DEFAULT,
    get_setting,
)
from snapadmin.es.backend import client_class, search_backend
from snapadmin.logging_config import get_logger
from snapadmin.limits import DEFAULT_LOGIN_LIMITS, _login_limits_problem
from snapadmin.registry import (
    get_model_meta,
    inline_registrations,
    is_es_mirrored,
    is_registered,
    is_snap_model,
    meta_for,
)

logger = get_logger(__name__)


def _resolve_model(dotted: str):
    """``"app.Model"`` → model class, or ``None`` if unresolvable."""
    try:
        app_label, model_name = str(dotted).split(".", 1)
    except ValueError:
        return None
    try:
        return apps.get_model(app_label, model_name)
    except LookupError:
        return None


def check_analytics_db_alias(app_configs, **kwargs):
    alias = get_setting("SNAPADMIN_ANALYTICS_DB_ALIAS", "") or ""
    if alias and alias not in settings.DATABASES:
        return [
            Warning(
                f"SNAPADMIN_ANALYTICS_DB_ALIAS = {alias!r} is not a configured DATABASES alias.",
                hint="Read-replica routing will be ignored (queries stay on 'default'). "
                "Add the alias to DATABASES or clear the setting.",
                id="snapadmin.W001",
            )
        ]
    return []


def _masking_shape_error(message: str) -> Error:
    """``snapadmin.E028``: a masking setting written in a shape it cannot mean.

    Raised instead of letting ``.items()``/iteration blow up inside the check
    run (which used to stop ``manage.py check`` itself) or, worse, iterating a
    string into single-character "field names" that match nothing.
    """
    return Error(
        message,
        hint="SNAPADMIN_MASKED_FIELDS = {'app.Model': ['field', ...]}; "
        "SNAPADMIN_MASKING_RULES = {'app.Model': {'field': {'replacement': '…'}}}. "
        "Until this is fixed, only the field names that can be read out of the value are masked.",
        id="snapadmin.E028",
    )


def _pending_masking_apps() -> set[str] | None:
    """``SNAPADMIN_MASKING_PENDING_APPS`` as lower-case app labels — ``None`` when
    the value is not a list of labels (``check_masking_pending_apps`` reports it)."""
    pending = get_setting("SNAPADMIN_MASKING_PENDING_APPS", None) or []
    if not isinstance(pending, (list, tuple, set, frozenset)) or not all(
        isinstance(label, str) for label in pending
    ):
        return None
    return {label.lower() for label in pending}


def _installed_app_names() -> set[str]:
    """Every name an installed app answers to, lower-cased: its label, its dotted
    module path and that path's last part (``demo.apps.shop`` is also ``shop``) —
    so a pending list can never excuse an app that is in fact installed."""
    names: set[str] = set()
    for config in apps.get_app_configs():
        names.update(
            {config.label.lower(), config.name.lower(), config.name.rsplit(".", 1)[-1].lower()}
        )
    return names


def _unresolved_masking_key(setting: str, key, error: Error) -> CheckMessage:
    """What an ``'app.Model'`` key that resolves to no model is reported as (#EXT3s).

    An Error — a typo fails open — unless the key's app is listed in
    ``SNAPADMIN_MASKING_PENDING_APPS`` and is not installed: masking written
    ahead of a module rollout is Info until the app arrives. Never downgraded
    without the list, so a typo'd app label still errors.
    """
    app_label = str(key).split(".", 1)[0].lower()
    installed = _installed_app_names()
    if (
        "." in str(key)
        and app_label in (_pending_masking_apps() or set())
        and (app_label not in installed)
    ):
        return Info(
            f"{setting} key {key!r} belongs to {app_label!r}, which is listed in "
            "SNAPADMIN_MASKING_PENDING_APPS and not installed yet — it is masked once the app "
            "is installed.",
            id="snapadmin.I002",
        )
    return error


def check_masking_pending_apps(app_configs, **kwargs):
    """``SNAPADMIN_MASKING_PENDING_APPS`` (#EXT3s): a list of app labels, none of them
    installed — an installed one is a stale entry (Warning)."""
    pending = get_setting("SNAPADMIN_MASKING_PENDING_APPS", None)
    if not pending:
        return []
    labels = _pending_masking_apps()
    if labels is None:
        return [
            _masking_shape_error(
                "SNAPADMIN_MASKING_PENDING_APPS must be a list of app labels, "
                f"got {type(pending).__name__}."
            )
        ]
    installed = _installed_app_names()
    return [
        Warning(
            f"SNAPADMIN_MASKING_PENDING_APPS lists {label!r}, which is installed — remove it.",
            hint="The list only excuses keys of apps that are not installed yet; a stale entry "
            "would excuse a typo in that app's keys if it were ever uninstalled.",
            id="snapadmin.W034",
        )
        for label in sorted(labels & installed)
    ]


def check_pii_access_check(app_configs, **kwargs):
    """Warn: ``SNAPADMIN_PII_ACCESS_CHECK`` cannot be used (#EXT3t).

    The decision fails closed — everyone but superusers is masked — which is
    safe, but it is a configuration nobody meant; say so at startup instead of
    in a log line on the first masked page.
    """
    from snapadmin.masking import _resolve_pii_access_check

    value = get_setting("SNAPADMIN_PII_ACCESS_CHECK", None)
    if value in (None, ""):
        return []
    try:
        _resolve_pii_access_check(value)
    except ImproperlyConfigured as exc:
        return [
            Warning(
                f"{exc} — raw PII is masked for everyone but superusers.",
                hint="Point it at a callable taking the user and returning a bool, e.g. "
                "'myproject.access.can_view_pii', or unset it to use snapadmin.view_raw_pii.",
                id="snapadmin.W035",
            )
        ]
    return []


def check_masked_fields(app_configs, **kwargs):
    errors = []
    masked = get_setting("SNAPADMIN_MASKED_FIELDS", None) or {}
    if not isinstance(masked, dict):
        return [
            _masking_shape_error(
                f"SNAPADMIN_MASKED_FIELDS must be a dict of 'app.Model' -> field names, "
                f"got {type(masked).__name__}."
            )
        ]
    for key, fields in masked.items():
        model = _resolve_model(key)
        if model is None:
            errors.append(
                _unresolved_masking_key(
                    "SNAPADMIN_MASKED_FIELDS",
                    key,
                    Error(
                        f"SNAPADMIN_MASKED_FIELDS key {key!r} does not resolve to an installed "
                        "model.",
                        hint="Use 'app_label.ModelName', e.g. 'demo.Customer'. For an app that "
                        "is not installed yet, list its label in SNAPADMIN_MASKING_PENDING_APPS.",
                        id="snapadmin.E001",
                    ),
                )
            )
            continue
        if fields is None:
            continue
        if not isinstance(fields, (list, tuple, set, frozenset, dict)):
            errors.append(
                _masking_shape_error(
                    f"SNAPADMIN_MASKED_FIELDS[{key!r}] must be a list of field names, "
                    f"got {type(fields).__name__}."
                )
            )
            continue
        model_fields = {f.name for f in model._meta.get_fields()}
        for field in fields:
            if not isinstance(field, str):
                errors.append(
                    _masking_shape_error(
                        f"SNAPADMIN_MASKED_FIELDS[{key!r}] lists {field!r}, which is not a "
                        "field name (a string)."
                    )
                )
                continue
            if field not in model_fields:
                errors.append(
                    Error(
                        f"SNAPADMIN_MASKED_FIELDS[{key!r}] lists unknown field {field!r}.",
                        hint=f"{key} has no field '{field}'. Check the spelling.",
                        id="snapadmin.E002",
                    )
                )
    return errors


def check_masking_rules(app_configs, **kwargs):
    """Validate ``SNAPADMIN_MASKING_RULES`` — a typo here silently unmasks.

    Unlike most misconfiguration, a rule pointing at a model or field that does
    not exist fails *open*: nothing is masked and nothing says so. These are
    errors, not warnings, for the same reason ``SNAPADMIN_MASKED_FIELDS`` gets
    E001/E002.
    """
    from snapadmin.masking import _has_nested_quantifier

    errors = []
    rules = get_setting("SNAPADMIN_MASKING_RULES", None) or {}
    if not isinstance(rules, dict):
        return [
            _masking_shape_error(
                f"SNAPADMIN_MASKING_RULES must be a dict of 'app.Model' -> field rules, "
                f"got {type(rules).__name__}."
            )
        ]
    for key, fields in rules.items():
        model = _resolve_model(key)
        if model is None:
            errors.append(
                _unresolved_masking_key(
                    "SNAPADMIN_MASKING_RULES",
                    key,
                    Error(
                        f"SNAPADMIN_MASKING_RULES key {key!r} does not resolve to an installed "
                        "model.",
                        hint="Use 'app_label.ModelName', e.g. 'demo.Customer'. Nothing is masked "
                        "for a key that does not resolve. For an app that is not installed yet, "
                        "list its label in SNAPADMIN_MASKING_PENDING_APPS.",
                        id="snapadmin.E003",
                    ),
                )
            )
            continue
        if fields is None:
            continue
        if not isinstance(fields, dict):
            errors.append(
                _masking_shape_error(
                    f"SNAPADMIN_MASKING_RULES[{key!r}] must be a dict of field -> rule, "
                    f"got {type(fields).__name__}."
                )
            )
            continue
        model_fields = {f.name for f in model._meta.get_fields()}
        for field, rule in fields.items():
            if field not in model_fields:
                errors.append(
                    Error(
                        f"SNAPADMIN_MASKING_RULES[{key!r}] names unknown field {field!r}.",
                        hint=f"{key} has no field '{field}'. Check the spelling.",
                        id="snapadmin.E004",
                    )
                )
                continue
            if not isinstance(rule, dict):
                errors.append(
                    Error(
                        f"SNAPADMIN_MASKING_RULES[{key!r}][{field!r}] is not a dict.",
                        hint="A rule is a dict with any of 'pattern', 'replacement' and "
                        "'permission'. This one is ignored, and the field falls back to "
                        "the built-in masker.",
                        id="snapadmin.E005",
                    )
                )
                continue
            pattern = rule.get("pattern")
            if not pattern:
                continue
            if _has_nested_quantifier(str(pattern)):
                errors.append(
                    Error(
                        f"SNAPADMIN_MASKING_RULES[{key!r}][{field!r}] pattern {pattern!r} "
                        f"quantifies a group that is itself quantified.",
                        hint="That shape can backtrack catastrophically, so it is refused at "
                        "runtime and the field falls back to the built-in masker. Rewrite "
                        "it without the nested quantifier (escape a literal '{' as '\\{').",
                        id="snapadmin.E005",
                    )
                )
                continue
            try:
                re.compile(str(pattern))
            except re.error as exc:
                errors.append(
                    Error(
                        f"SNAPADMIN_MASKING_RULES[{key!r}][{field!r}] pattern {pattern!r} "
                        f"is not a valid regex: {exc}.",
                        hint="The field falls back to the built-in masker until this compiles.",
                        id="snapadmin.E005",
                    )
                )
    return errors


def check_nested_apps(app_configs, **kwargs):
    warnings = []
    installed = {c.label for c in apps.get_app_configs()}
    nested = get_setting("SNAPADMIN_NESTED_APPS", None) or {}
    for source, target in nested.items():
        if target not in installed:
            warnings.append(
                Warning(
                    f"SNAPADMIN_NESTED_APPS maps {source!r} → {target!r}, but no app "
                    f"labelled {target!r} is installed.",
                    hint="The models will stay under their own group until the target app exists.",
                    id="snapadmin.W002",
                )
            )
    return warnings


def check_sso_providers(app_configs, **kwargs):
    warnings = []
    providers = get_setting("SNAPADMIN_SSO_PROVIDERS", None) or {}
    allowed_hosts = {
        host.lower() for host in (get_setting("SNAPADMIN_SSO_ALLOWED_HOSTS", None) or [])
    }
    for key, meta in providers.items():
        if not isinstance(meta, dict) or not (meta.get("url") or "").strip():
            warnings.append(
                Warning(
                    f"SNAPADMIN_SSO_PROVIDERS[{key!r}] has no usable 'url' and will not render.",
                    hint="Each provider needs a dict with a non-empty 'url', e.g. "
                    "{'label': '…', 'url': '/accounts/azure/login/'}.",
                    id="snapadmin.W003",
                )
            )
            continue
        url = meta["url"].strip()
        netloc = urlparse(url).netloc
        if url.startswith("//"):
            warnings.append(
                Warning(
                    f"SNAPADMIN_SSO_PROVIDERS[{key!r}]['url'] = {url!r} is protocol-relative.",
                    hint="A protocol-relative URL (starting with '//') resolves to an external "
                    "origin and will not render. Use a site-relative path ('/accounts/…') "
                    "or a full absolute URL ('https://…').",
                    id="snapadmin.W005",
                )
            )
        elif allowed_hosts and netloc and netloc.lower() not in allowed_hosts:
            warnings.append(
                Warning(
                    f"SNAPADMIN_SSO_PROVIDERS[{key!r}]['url'] host {netloc!r} is not in "
                    f"SNAPADMIN_SSO_ALLOWED_HOSTS and will not render.",
                    hint="Add the host to SNAPADMIN_SSO_ALLOWED_HOSTS or point the provider "
                    "at an allowed identity provider.",
                    id="snapadmin.W005",
                )
            )
    return warnings


def check_nesting_active_site(app_configs, **kwargs):
    """Warn when nesting settings are configured but another AdminSite is in play.

    ``install_nested_apps()`` (``snapadmin/apps.py``) only patches
    ``django.contrib.admin.site`` — the default ``AdminSite`` singleton. Reliably
    telling *which* ``AdminSite`` actually serves ``/admin/`` isn't possible from
    ``AppConfig.ready()`` (URLconf isn't guaranteed loaded yet, and app ready()
    order isn't guaranteed either), so this check runs later instead: by the time
    ``manage.py check`` runs, every ``AdminSite`` a project has instantiated and
    registered models on is discoverable via ``django.contrib.admin.sites.all_sites``.
    If one of those isn't the default site, nesting settings applied to the
    default site may never reach the index the user actually sees.
    """
    from snapadmin.nesting import nesting_configured

    if not nesting_configured():
        return []

    from django.contrib.admin.sites import all_sites, site as default_site

    # ``admin.site`` is a lazy proxy; ``all_sites`` holds the object behind it.
    default = getattr(default_site, "_wrapped", default_site)
    other_sites = sorted(
        getattr(s, "name", repr(s))
        for s in all_sites
        if s is not default and getattr(s, "_registry", None)
    )
    if not other_sites:
        return []
    return [
        Warning(
            "SNAPADMIN_NESTED_APPS / SNAPADMIN_HIDDEN_APPS / SNAPADMIN_APP_LABELS are "
            "configured, but at least one AdminSite other than the default "
            f"django.contrib.admin.site also has models registered on it: {', '.join(other_sites)}.",
            hint="SnapAdmin only patches the default site's get_app_list. If that other "
            "site is the one serving /admin/, these settings are silently ignored there. "
            "Register your models on django.contrib.admin.site instead, or apply "
            "snapadmin.nesting.apply_nested_apps to your custom site's get_app_list yourself.",
            id="snapadmin.W006",
        )
    ]


#: Model labels listed inline in a grouped warning before it truncates.
MODEL_LIST_CAP = 20


def _format_labels(labels: list[str]) -> str:
    """Render model labels as one compact, comma-separated clause.

    These checks are per-model but their advice is not: repeating an identical
    multi-line block (message *and* hint) once per model buried the actual signal
    under a wall of text on every ``manage.py`` run — 11 demo models produced 11
    copies. One warning listing the models reads in a glance and stays greppable.
    Very large projects would still overflow a terminal, so the list truncates.
    """
    if len(labels) <= MODEL_LIST_CAP:
        return ", ".join(labels)
    shown = ", ".join(labels[:MODEL_LIST_CAP])
    return f"{shown} (+{len(labels) - MODEL_LIST_CAP} more)"


def _api_writable_models():
    """SnapModels whose auto-generated API still accepts writes.

    A model served read-only (``api_read_only``) or with an explicit
    ``api_http_method_names`` allowlist that excludes every write verb has no
    mass-assignment surface, so the write-field checks skip it.
    """
    write_verbs = {"post", "put", "patch"}
    for model in apps.get_models():
        if not is_registered(model):
            continue
        if get_model_meta(model, "api_read_only", False):
            continue
        methods = get_model_meta(model, "api_http_method_names", None)
        if methods is not None and not write_verbs.intersection(m.lower() for m in methods):
            continue
        yield model


def check_api_write_fields(app_configs, **kwargs):
    if not get_setting("SNAPADMIN_REST_API_ENABLED", REST_API_ENABLED_DEFAULT):
        return []
    unguarded = sorted(
        model._meta.label
        for model in _api_writable_models()
        if get_model_meta(model, "api_write_fields", None) is None
    )
    if not unguarded:
        return []
    return [
        Warning(
            f"{len(unguarded)} model(s) have no api_write_fields set — on these, every field "
            "not listed in api_exclude_fields is writable through the auto-generated API "
            f"(create/update): {_format_labels(unguarded)}.",
            hint="Set api_write_fields = [...] on the model to restrict which "
            "fields accept client-supplied values (a mass-assignment guard). "
            "Leave unset only for models where every field is safe to write.",
            id="snapadmin.W004",
        )
    ]


def check_api_read_only(app_configs, **kwargs):
    """Warn: a model whose fields are all read-only but whose writes still reach the API.

    ``api_write_fields = []`` makes every field read-only, so a REST create inserts a
    blank row (all defaults) and an update is a silent no-op — a confusing surface.
    Such a model almost always wants ``api_read_only = True`` (a clean 405 on writes)
    instead. Quiet once the model sets ``api_read_only`` or an explicit
    ``api_http_method_names`` policy, so the tradeoff is a deliberate choice.
    """
    if not get_setting("SNAPADMIN_REST_API_ENABLED", REST_API_ENABLED_DEFAULT):
        return []
    inert = sorted(
        model._meta.label
        for model in apps.get_models()
        if is_registered(model)
        and get_model_meta(model, "api_write_fields", None) == []
        and not get_model_meta(model, "api_read_only", False)
        and get_model_meta(model, "api_http_method_names", None) is None
    )
    if not inert:
        return []
    return [
        Warning(
            f"{len(inert)} model(s) set api_write_fields = [] (no field is writable) but "
            "still expose create/update/delete through the API — a REST create inserts a "
            "blank row and an update is a silent no-op, rather than a clean 405: "
            f"{_format_labels(inert)}.",
            hint="Set api_read_only = True to serve these models read-only "
            "(list/retrieve/count/export) and answer 405 to POST/PUT/PATCH/DELETE, "
            "or set api_http_method_names to an explicit allowlist.",
            id="snapadmin.W007",
        )
    ]


def check_unfold_theme(app_configs, **kwargs):
    """Info: surface the stock-admin fallback so it is never silent.

    ``django-unfold`` is an optional theme (``pip install django-snapadmin[theme]``).
    SnapAdmin resolves its admin base class lazily — it uses Unfold's themed
    ``ModelAdmin``/widgets when the package is installed *and* ``'unfold'`` is in
    ``INSTALLED_APPS``, and otherwise renders on Django's built-in admin. When that
    fallback is active this emits one informational message (never an error, never
    blocks boot) so an operator who expected the themed UI can see why it isn't there.
    """
    from snapadmin.unfold_compat import NOT_INSTALLED, detect_unfold

    active, reason = detect_unfold()
    if active:
        return []
    if reason != NOT_INSTALLED:
        return [
            Warning(
                f"'unfold' is in INSTALLED_APPS but could not be imported ({reason}), so "
                "SnapAdmin fell back to Django's stock admin.",
                hint="The usual cause is an import cycle: a custom user model (or another "
                "module loaded during app setup) imports SnapAdmin, which then imports Unfold "
                "half-loaded. Import SnapAdmin lazily there, and register admins from admin.py.",
                id="snapadmin.W032",
            )
        ]
    return [
        Info(
            "SnapAdmin is running on Django's built-in admin theme — the optional "
            "django-unfold theme is not active.",
            hint="This is fully supported. For the themed UI, install the theme extra "
            "(pip install django-snapadmin[theme]) and add 'unfold', "
            "'unfold.contrib.filters', 'unfold.contrib.forms' and "
            "'unfold.contrib.inlines' to INSTALLED_APPS before 'django.contrib.admin'.",
            id="snapadmin.I001",
        )
    ]


def check_backup_age_recipients(app_configs, **kwargs):
    """Warn about a recipient string that cannot possibly be a valid age/SSH key.

    Deliberately advisory, not an error: a typo'd recipient among several
    still leaves the others working, and backups must not fail to *run* over
    a config mistake. Deliberately does not import pyrage or shell out to
    `age` (see `crypto.looks_like_recipient`) — a project may intend to use
    only one of the two backends, and this check must not force either.
    """
    from snapadmin.crypto import looks_like_recipient

    recipients = get_setting("SNAPADMIN_BACKUP_AGE_RECIPIENTS", None) or []
    bad = [value for value in recipients if not looks_like_recipient(str(value))]
    if not bad:
        return []
    return [
        Warning(
            f"SNAPADMIN_BACKUP_AGE_RECIPIENTS contains {len(bad)} entr{'y' if len(bad) == 1 else 'ies'} "
            f"that do not look like an age or SSH public key: {_format_labels([repr(v) for v in bad])}.",
            hint="Each entry must be an age public key ('age1…') or an SSH public key "
            "('ssh-ed25519 …' / 'ssh-rsa …'). A malformed entry will fail encryption "
            "the next time a backup runs rather than being silently skipped.",
            id="snapadmin.W008",
        )
    ]


def check_backup_env_requires_encryption(app_configs, **kwargs):
    """Error: ``env`` in ``SNAPADMIN_BACKUP_INCLUDE`` with no AGE recipients configured.

    A ``.env`` file holds ``SECRET_KEY``, DB passwords, S3 keys — anything else
    a backup ships is expendable if lost or read by the wrong person; this is
    not. Fail closed at startup rather than the first time a scheduled backup
    happens to include ``env`` and ships a plaintext secrets file to whatever
    destination is configured. :func:`snapadmin.backup.build_backup_bundle`
    repeats this exact guard at runtime (:class:`~snapadmin.backup.BackupError`)
    for the case where recipients were configured, then cleared, without a
    restart — this check alone cannot catch that.
    """
    include = get_setting("SNAPADMIN_BACKUP_INCLUDE", ["db"]) or []
    if "env" not in include:
        return []
    recipients = get_setting("SNAPADMIN_BACKUP_AGE_RECIPIENTS", None) or []
    if recipients:
        return []
    return [
        Error(
            "SNAPADMIN_BACKUP_INCLUDE includes 'env' but SNAPADMIN_BACKUP_AGE_RECIPIENTS "
            "is empty — a backup would ship your .env file's secrets (SECRET_KEY, DB "
            "password, …) to the backup destination in plain text.",
            hint="Set SNAPADMIN_BACKUP_AGE_RECIPIENTS to at least one age or SSH public "
            "key, or remove 'env' from SNAPADMIN_BACKUP_INCLUDE.",
            id="snapadmin.E007",
        )
    ]


def check_backup_offsite_requires_encryption(app_configs, **kwargs):
    """Warn: an active destination that leaves this host, with no AGE recipients.

    :func:`check_backup_env_requires_encryption` guards the ``env`` part of the
    bundle and nothing else — so a project that never bundles ``.env`` could
    ship the *database dump itself*, in plain gzip, to an FTP host, an SFTP
    Storage Box, an S3 bucket or a mounted NFS share without a word at startup.
    That dump is the same data the ``.env`` file merely unlocks.

    A **warning**, not an error, deliberately: unlike the ``env`` case this
    check cannot see the whole picture. The transport may already be encrypted
    (SFTP, FTPS, HTTPS to S3), the destination may encrypt at rest
    (SSE-KMS on a bucket, LUKS on the share), and either is a legitimate answer
    — none of which is visible from ``settings.py``. Blocking boot over a
    control SnapAdmin cannot observe would be wrong; staying silent about the
    common case, where nobody thought about it at all, is worse.

    ``local`` is excluded: it never leaves the machine that produced the dump —
    it is the staging directory the bundle is built in — so an unencrypted
    local-only setup is a defensible choice rather than an oversight. Every
    other destination in :data:`snapadmin.backup.DESTINATIONS` is off-host,
    and the active set is read through
    :func:`snapadmin.backup._active_destinations` so this check and the code
    that actually ships the dump can never disagree about which are live.
    """
    from snapadmin.backup import _active_destinations

    config = _backup_config_for_checks()
    if config is None:
        return []  # snapadmin.E029 reports the setting int() cannot read
    if not config.enabled or config.age_recipients:
        return []
    offsite = [dest for dest in _active_destinations(config) if dest != "local"]
    if not offsite:
        return []
    return [
        Warning(
            f"Backups are shipped off this host ({_format_labels(offsite)}) but "
            "SNAPADMIN_BACKUP_AGE_RECIPIENTS is empty — every database dump leaves "
            "the server unencrypted.",
            hint="Set SNAPADMIN_BACKUP_AGE_RECIPIENTS to at least one age or SSH public "
            "key ('manage.py snapadmin_age_keygen' makes one) and every dump is "
            "encrypted in-stream before it reaches disk. Ignore this if the "
            "destination already encrypts at rest and you trust its transport.",
            id="snapadmin.W021",
        )
    ]


def check_backup_sftp_dir(app_configs, **kwargs):
    """Warn: an absolute ``SNAPADMIN_BACKUP_SFTP_DIR`` on an active destination.

    The value is handed to ``sftp.chdir()`` and the upload then targets the
    working directory by bare filename, so it is **relative to the SSH login
    directory**. An absolute path only lands where it reads like it should if
    the account's own filesystem view really has it at the root — which on a
    jailed storage sub-account it does not. The failure mode is the reason this
    is worth a check at all: ``chdir`` succeeds (the server resolves the path
    somewhere), and it is the ``put`` that is refused, with paramiko's bare
    ``Failure`` and no path — which reads as a credentials or permissions
    problem rather than a wrong directory.

    ``"/"`` — the shipped default — is deliberately **not** flagged. On an
    ordinary account it means the login directory's own root and works; a check
    that fires on the value every project gets out of the box teaches people to
    ignore it. Where ``"/"`` itself is not writable, :func:`~snapadmin.backup.
    store_remote_sftp`'s failure message is what explains it.

    A warning, never an error: an absolute path is exactly right whenever the
    SSH account is not restricted to a subtree — or when the login directory
    *is* that path, as on several managed SFTP products (#EXT2d) — and nothing
    in ``settings.py`` says which kind of account this is. A system check must
    not open a network connection to find out, so the hint names both cases and
    the upload itself reports the directory the server resolved.
    """
    config = _backup_config_for_checks()
    if config is None:
        return []  # snapadmin.E029 reports the setting int() cannot read
    if not config.enabled or not config.sftp_host:
        return []
    directory = config.sftp_dir
    if not directory.startswith("/") or not directory.strip("/"):
        return []
    relative = directory.lstrip("/")
    return [
        Warning(
            f"SNAPADMIN_BACKUP_SFTP_DIR = {directory!r} is an absolute path, but the "
            "value is relative to the SSH login directory.",
            hint=f"Keep {directory!r} if 'pwd' right after an SSH login already prints "
            "it — some managed SFTP products log you in there, and the relative "
            f"form would then create {relative!r} inside it, one level too deep. "
            f"Otherwise write {relative!r}: on a jailed account (a storage "
            "sub-account, a chrooted user) the directory change appears to succeed "
            "and the upload is refused instead. The backup summary and the "
            "'db_backup_stored' log line name the directory the server actually "
            "used, so the first run shows which case you are in.",
            id="snapadmin.W022",
        )
    ]


#: Days simulated forward when timing a crontab's period — far enough for any
#: schedule saner than "once a year" (the worst realistic beat entry), bounded
#: so a pathological one degrades to "cannot determine" rather than a slow
#: system check on every ``manage.py`` invocation.
_CRONTAB_SIMULATION_DAYS = 400


def _crontab_period_hours(schedule) -> float | None:
    """Time a ``celery.schedules.crontab``'s period by direct simulation over
    its declared field sets (``minute``/``hour``/``day_of_week``/
    ``day_of_month``/``month_of_year`` — plain ``set[int]`` attributes).

    Deliberately does **not** call the schedule's own ``remaining_estimate()``
    / ``is_due()`` — both anchor their result against the real wall-clock
    time the call happens to run at (verified by reading
    ``celery.schedules.crontab.remaining_delta``'s source: it calls
    ``self.now()`` internally), which makes them unusable for "how far apart
    are two consecutive fires", a question that must not depend on when it is
    asked. Walking from a fixed, arbitrary reference date instead — 2024-01-01
    is a Monday, matching this function's own day-of-week arithmetic — makes
    the result a pure function of the schedule.
    """
    from datetime import date, datetime as dt

    # No try/except here: the caller (_schedule_period_hours) only reaches
    # this function after isinstance(schedule, crontab), and every real
    # crontab instance sets all five fields in __init__ — there is no path
    # through which one could be missing.
    month_of_year = schedule.month_of_year
    day_of_month = schedule.day_of_month
    day_of_week = schedule.day_of_week
    hour = schedule.hour
    minute = schedule.minute

    occurrences: list[dt] = []
    day = date(2024, 1, 1)
    for _ in range(_CRONTAB_SIMULATION_DAYS):
        # Celery's own convention (crontab.remaining_delta): Sunday is 0.
        if (
            day.month in month_of_year
            and day.day in day_of_month
            and (day.isoweekday() % 7) in day_of_week
        ):
            for h in sorted(hour):
                for m in sorted(minute):
                    occurrences.append(dt(day.year, day.month, day.day, h, m))
                    if len(occurrences) == 2:
                        return (occurrences[1] - occurrences[0]).total_seconds() / 3600
        day += timedelta(days=1)
    return None


def _schedule_period_hours(schedule) -> float | None:
    """Best-effort: how often a ``CELERY_BEAT_SCHEDULE`` entry's ``schedule``
    value fires, in hours. ``None`` when it cannot be determined (an unknown
    schedule type, or a pathological one whose period could not be timed
    within :data:`_CRONTAB_SIMULATION_DAYS`) — the caller must treat that as
    "nothing to warn about", never as a 0-hour period, since a false W010 on
    an unrecognised schedule shape would be worse than staying silent.
    """
    if isinstance(schedule, timedelta):
        return schedule.total_seconds() / 3600
    try:
        from celery.schedules import crontab
    except ImportError:  # pragma: no cover - celery is the [celery] extra
        return None
    if not isinstance(schedule, crontab):
        return None
    return _crontab_period_hours(schedule)


#: Each retention tier and the hours its period spans (a month counted short, so a
#: monthly destination is never told its tier is coarser than it is).
_RETENTION_TIERS = (
    ("SNAPADMIN_BACKUP_KEEP_DAILY", "keep_daily", "daily", 24, "days"),
    ("SNAPADMIN_BACKUP_KEEP_WEEKLY", "keep_weekly", "weekly", 24 * 7, "weeks"),
    ("SNAPADMIN_BACKUP_KEEP_MONTHLY", "keep_monthly", "monthly", 24 * 28, "months"),
)


def _backup_config_for_checks():
    """``get_backup_config()``, or ``None`` when a numeric ``SNAPADMIN_BACKUP_*``
    setting is not a number — ``int()`` would raise and take ``manage.py check``
    down with it, before ``snapadmin.E029`` could say which setting is wrong."""
    from snapadmin.backup import get_backup_config

    if any(
        _number_problem(get_setting(name, None), kind)
        for name, kind in _NUMERIC_SETTINGS.items()
        if name.startswith("SNAPADMIN_BACKUP_")
    ):
        return None
    return get_backup_config()


def check_backup_retention(app_configs, **kwargs):
    """``W036``: a retention value below its floor; ``W037``: a tier finer than a
    destination's own cadence (#EXT3u).

    ``SNAPADMIN_BACKUP_KEEP`` below 1 used to delete every backup, the one just
    written included; the newest run is now always kept, so the value means 1 —
    say so. A negative tier means off. A daily tier on a weekly destination keeps
    one backup per run, so ``KEEP_DAILY = 7`` there spans seven weeks.
    """
    from snapadmin.backup import _INTERVAL_ATTRS, _active_destinations

    config = _backup_config_for_checks()
    if config is None:
        return []  # snapadmin.E029 reports the setting int() cannot read
    messages: list[CheckMessage] = []
    if config.keep < 1:
        messages.append(
            Warning(
                f"SNAPADMIN_BACKUP_KEEP = {config.keep} keeps only the newest backup — it used to "
                "delete every backup, the one just written included.",
                hint="Set it to 1 or more (the default is 7).",
                id="snapadmin.W036",
            )
        )
    for name, attr, _label, _hours, _unit in _RETENTION_TIERS:
        if getattr(config, attr) < 0:
            messages.append(
                Warning(
                    f"{name} = {getattr(config, attr)} is treated as 0 (the tier is off).",
                    hint="Set a tier to the number of periods to keep, or 0 to switch it off.",
                    id="snapadmin.W036",
                )
            )
    if not config.enabled:
        return messages
    for name, attr, label, hours, unit in _RETENTION_TIERS:
        count = getattr(config, attr)
        if count <= 0:
            continue
        for destination in _active_destinations(config):
            every = getattr(config, _INTERVAL_ATTRS[destination])
            if every <= hours:
                continue
            messages.append(
                Warning(
                    f"{name} = {count}, but the {destination!r} destination runs every {every} h "
                    f"— its {label} tier keeps one backup per run: {count} of them span "
                    f"{count * every // 24} days, not {count} {unit}.",
                    hint=f"Run {destination!r} at least every {hours} h for a {label} tier, or "
                    "rely on SNAPADMIN_BACKUP_KEEP and the coarser tiers there.",
                    id="snapadmin.W037",
                )
            )
    return messages


def check_backup_schedule_cadence(app_configs, **kwargs):
    """Warn when Celery Beat checks ``snapadmin.run_db_backups`` less often
    than the shortest configured ``SNAPADMIN_BACKUP_*_EVERY_HOURS`` among the
    active destinations.

    A destination's own interval only ever gets checked when Beat wakes the
    task up — see ``snapadmin/backup.py``'s module docstring and
    ``_is_due()``'s grace margin. A daily destination behind a weekly beat
    entry silently loses six days out of every seven; this check exists so
    that combination is caught at ``manage.py check`` instead of discovered
    the day someone needs a backup that was never taken.
    """
    from snapadmin.backup import _active_destinations, _INTERVAL_ATTRS

    config = _backup_config_for_checks()
    if config is None:
        return []  # snapadmin.E029 reports the setting int() cannot read
    if not config.enabled:
        return []

    beat_schedule = getattr(settings, "CELERY_BEAT_SCHEDULE", None) or {}
    entry = next(
        (info for info in beat_schedule.values() if info.get("task") == "snapadmin.run_db_backups"),
        None,
    )
    if entry is None:
        return []

    beat_hours = _schedule_period_hours(entry.get("schedule"))
    if beat_hours is None:
        return []

    # Read through backup's own destination→interval-attribute table rather
    # than a second copy of it here: the s3 destination was added without this
    # check being updated, and an active bucket then made `manage.py check`
    # die with KeyError('s3') instead of reporting anything at all.
    shortest = min(getattr(config, _INTERVAL_ATTRS[dest]) for dest in _active_destinations(config))
    if beat_hours <= shortest:
        return []
    return [
        Warning(
            f"The 'snapadmin.run_db_backups' Celery Beat entry runs about every "
            f"{beat_hours:.1f}h, less often than the shortest configured backup "
            f"interval ({shortest}h).",
            hint="A destination's own *_EVERY_HOURS check only runs when Beat wakes "
            "the task up, so this combination silently drops days. Schedule "
            "'snapadmin.run_db_backups' at least as often as your shortest "
            "SNAPADMIN_BACKUP_*_EVERY_HOURS setting, or raise that setting to "
            "match the Beat cadence.",
            id="snapadmin.W010",
        )
    ]


def check_backup_s3_configuration(app_configs, **kwargs):
    """Warn about an S3 destination that is configured but incompletely.

    Deliberately advisory, like every other check here: a half-configured S3
    destination should not stop an otherwise-working project from starting,
    just as a malformed AGE recipient (``snapadmin.W008``) does not. No-op
    when ``SNAPADMIN_BACKUP_S3_BUCKET`` is unset — the destination is simply
    off.
    """
    from snapadmin.backup import s3_ambient_credentials_likely

    bucket = get_setting("SNAPADMIN_BACKUP_S3_BUCKET", "") or ""
    if not bucket:
        return []

    warnings = []
    endpoint_url = get_setting("SNAPADMIN_BACKUP_S3_ENDPOINT_URL", "") or ""
    if endpoint_url and not endpoint_url.startswith(("http://", "https://")):
        warnings.append(
            Warning(
                f"SNAPADMIN_BACKUP_S3_ENDPOINT_URL = {endpoint_url!r} does not look like a URL.",
                hint="Set it to a full endpoint URL, e.g. "
                "'https://s3.eu-central-1.wasabisys.com', or leave it unset to use "
                "AWS's own default endpoint.",
                id="snapadmin.W011",
            )
        )

    access_key = get_setting("SNAPADMIN_BACKUP_S3_ACCESS_KEY_ID", "") or ""
    secret_key = get_setting("SNAPADMIN_BACKUP_S3_SECRET_ACCESS_KEY", "") or ""
    if not access_key and not secret_key and not s3_ambient_credentials_likely():
        warnings.append(
            Warning(
                "SNAPADMIN_BACKUP_S3_BUCKET is set, but no SNAPADMIN_BACKUP_S3_ACCESS_KEY_ID / "
                "_SECRET_ACCESS_KEY is configured and no ambient AWS credential source "
                "(environment variables, a shared credentials file, an ECS/IRSA role) was "
                "detected — S3 backups will silently never upload.",
                hint="Set SNAPADMIN_BACKUP_S3_ACCESS_KEY_ID/_SECRET_ACCESS_KEY, or ignore this "
                "warning on a host that authenticates purely through an EC2 instance "
                "profile — that case cannot be detected without a network call, so this "
                "check does not attempt it.",
                id="snapadmin.W011",
            )
        )
    return warnings


def check_snapadmin_profile(app_configs, **kwargs):
    """Error: ``SNAPADMIN_PROFILE`` set to a name the package does not know.

    :func:`snapadmin.conf.get_setting` also refuses this at the first setting
    it resolves after boot (fail closed, not a silent fall-through) — but by
    then the failure is a raised exception deep in whatever imported first.
    This check exists so the same misconfiguration is caught cleanly by
    ``manage.py check`` too, with the valid choices named up front.
    """
    profile = getattr(settings, "SNAPADMIN_PROFILE", None)
    if profile is None or profile in conf.PROFILES:
        return []
    return [
        Error(
            f"SNAPADMIN_PROFILE = {profile!r} is not a recognised profile.",
            hint=f"Choose one of {', '.join(conf.PROFILES)}, or unset it to apply no "
            "profile at all. Note that unset is not the same as 'full': since 1.0 "
            "'full' turns the REST and GraphQL surfaces on, while unset leaves them "
            "at their built-in default of off.",
            id="snapadmin.E006",
        )
    ]


def check_snapadmin_profile_contradiction(app_configs, **kwargs):
    """Warn when an explicit setting silently overrides what the active profile implies.

    Explicit always wins over a profile (documented, deliberate) — but a
    project that opted into ``SNAPADMIN_PROFILE = "admin"`` specifically to
    turn REST/GraphQL off, then left an old ``SNAPADMIN_REST_API_ENABLED =
    True`` from before it adopted profiles, ends up with REST on anyway and
    no signal that the profile's choice was overridden. This is advisory,
    not an error: overriding a profile on purpose is a normal, supported thing
    to do.
    """
    profile = getattr(settings, "SNAPADMIN_PROFILE", None)
    if profile is None or profile not in conf.PROFILES:
        return []
    warnings = []
    for name, preset_value in sorted(conf._PRESETS[profile].items()):
        if hasattr(settings, name) and getattr(settings, name) != preset_value:
            warnings.append(
                Warning(
                    f"{name} = {getattr(settings, name)!r} is set explicitly, overriding "
                    f"what SNAPADMIN_PROFILE = {profile!r} would otherwise set it to "
                    f"({preset_value!r}).",
                    hint="The explicit setting wins — this is allowed and sometimes "
                    "intentional. If it is not, remove the explicit setting to let "
                    "the profile take effect.",
                    id="snapadmin.W009",
                )
            )
    return warnings


def check_retention_purge_scheduled(app_configs, **kwargs):
    """Warn: retention is configured somewhere, but nothing schedules the purge.

    ``SnapModel.purge_expired`` / ``SnapadminAuditLog.purge_expired`` /
    ``purge_expired_export_jobs`` only ever run when something calls them —
    the ``snapadmin.purge_expired_data`` Celery Beat entry, or an operator
    invoking ``manage.py snapadmin_purge_expired_data`` from an external cron.
    Retention is on the books the moment any of the three settings below is
    configured (the audit log always is, by its own 365-day default), so a
    project that never wires up either trigger has a table it believes is
    bounded quietly growing forever — the exact state every #RET2 report was
    actually in. This can only see ``CELERY_BEAT_SCHEDULE`` as Django settings
    define it; a cron entry calling the management command directly is
    invisible here, so ``SNAPADMIN_PURGE_EXTERNAL = True`` declares one.
    """
    from snapadmin.history import retention_window, tracked_models
    from snapadmin.models import SnapadminAuditLog, _retention_configured

    if _number_problem(get_setting("SNAPADMIN_AUDIT_RETENTION_DAYS", None), int):
        return []  # snapadmin.E029 reports it; reading it here would raise
    if _number_problem(get_setting("SNAPADMIN_HISTORY_RETENTION_DAYS", None), int):
        return []

    configured = (
        SnapadminAuditLog.data_retention_days() > 0
        or bool(get_setting("SNAPADMIN_EXPORT_RETENTION_DAYS", None))
        or any(retention_window(model) for model in tracked_models().values())
        or any(_retention_configured(model) for model in apps.get_models() if is_registered(model))
    )
    if not configured:
        return []

    beat_schedule = getattr(settings, "CELERY_BEAT_SCHEDULE", None) or {}
    scheduled_tasks = {
        entry.get("task") for entry in beat_schedule.values() if isinstance(entry, dict)
    }
    if "snapadmin.purge_expired_data" in scheduled_tasks:
        return []
    # An external scheduler (cron, a Kubernetes CronJob, systemd timer) running
    # the management command is invisible from settings — the project says so
    # instead (#EXT2e). Without this, following the hint below kept the warning.
    if get_setting("SNAPADMIN_PURGE_EXTERNAL", False):
        return []

    return [
        Warning(
            "Retention is configured (a model's data_retention_days or "
            "data_retention_date_field, SNAPADMIN_AUDIT_RETENTION_DAYS or "
            "SNAPADMIN_EXPORT_RETENTION_DAYS), "
            "but no CELERY_BEAT_SCHEDULE entry runs snapadmin.purge_expired_data — "
            "the tables it names will keep growing until something calls it.",
            hint="Add a CELERY_BEAT_SCHEDULE entry for the 'snapadmin.purge_expired_data' "
            "task (see docs/index.html#gdpr), or run "
            "'manage.py snapadmin_purge_expired_data' from an external cron and "
            "declare it with SNAPADMIN_PURGE_EXTERNAL = True.",
            id="snapadmin.W012",
        )
    ]


def check_heartbeat_scheduled(app_configs, **kwargs) -> list[CheckMessage]:
    """``snapadmin.W043``: a heartbeat URL is set, but Beat never pings it."""
    if not get_setting("SNAPADMIN_HEARTBEAT_URL", None):
        return []
    beat_schedule = getattr(settings, "CELERY_BEAT_SCHEDULE", None) or {}
    if any(
        isinstance(entry, dict) and entry.get("task") == "snapadmin.send_heartbeat"
        for entry in beat_schedule.values()
    ):
        return []
    return [
        Warning(
            "SNAPADMIN_HEARTBEAT_URL is set, but no CELERY_BEAT_SCHEDULE entry runs "
            "snapadmin.send_heartbeat — the monitor gets no pings.",
            hint="Add a CELERY_BEAT_SCHEDULE entry for the 'snapadmin.send_heartbeat' task "
            "(see docs/index.html#heartbeat). With a database scheduler (django-celery-beat) "
            "create it there and add 'snapadmin.W043' to SILENCED_SYSTEM_CHECKS.",
            id="snapadmin.W043",
        )
    ]


def check_login_guard_proxy(app_configs, **kwargs) -> list[CheckMessage]:
    """``snapadmin.W044``: the admin login guard runs behind a proxy and takes the
    proxy's address for the client's."""
    behind_proxy = getattr(settings, "SECURE_PROXY_SSL_HEADER", None) or getattr(
        settings, "USE_X_FORWARDED_HOST", False
    )
    if (
        not get_setting("SNAPADMIN_LOGIN_GUARD_ADMIN", False)
        or not behind_proxy
        or get_setting("SNAPADMIN_CLIENT_IP_RESOLVER", None)
    ):
        return []
    return [
        Warning(
            "The admin login guard is on and the settings point to a proxy, but "
            "SNAPADMIN_CLIENT_IP_RESOLVER is unset — every client has the proxy's address, "
            "so a few failed logins by anyone refuse everybody's.",
            hint="Set SNAPADMIN_CLIENT_IP_RESOLVER to a callable returning the address your "
            "trusted proxy added (see docs/index.html#login-guard), or add 'snapadmin.W044' "
            "to SILENCED_SYSTEM_CHECKS if REMOTE_ADDR already is the client's.",
            id="snapadmin.W044",
        )
    ]


def check_login_guard_installed(app_configs, **kwargs) -> list[CheckMessage]:
    """``snapadmin.W046``: the admin login guard is on, but the default admin site
    uses a login form without it."""
    if not get_setting("SNAPADMIN_LOGIN_GUARD_ADMIN", False) or not apps.is_installed(
        "django.contrib.admin"
    ):
        return []
    from django.contrib import admin

    from snapadmin.login import LoginGuardMixin

    form = admin.site.login_form
    if form is not None and issubclass(form, LoginGuardMixin):
        return []
    return [
        Warning(
            "SNAPADMIN_LOGIN_GUARD_ADMIN is True, but admin.site.login_form was replaced "
            "after startup by a form without the guard — admin logins are not limited.",
            hint="Put snapadmin.login.LoginGuardMixin first in the bases of that form.",
            id="snapadmin.W046",
        )
    ]


def check_plain_model_retention(app_configs, **kwargs) -> list[CheckMessage]:
    """Retention declared on a plain ``@snap_model`` model that cannot work.

    ``snapadmin.E030``: a retention keyword names a field that is missing or of
    the wrong type — the purge refuses to delete anything for that model.
    ``snapadmin.W038``: ``data_retention_*`` written as class attributes without
    the decorator keywords, which purges nothing.
    """
    from snapadmin.registry import _declared_attributes
    from snapadmin.retention import RETENTION_DEFAULTS, configuration_problems

    messages: list[CheckMessage] = []
    for model in apps.get_models():
        if not is_registered(model) or is_snap_model(model):
            continue
        label = model._meta.label
        entry = meta_for(model)
        if any(name in entry for name in RETENTION_DEFAULTS):
            messages.extend(
                Error(
                    f"{label}: {problem} Nothing is purged for this model.",
                    hint="Fix the @snap_model data_retention_* keywords.",
                    obj=model,
                    id="snapadmin.E030",
                )
                for problem in configuration_problems(model)
            )
        if "data_retention_days" in entry or "data_retention_date_field" in entry:
            continue
        field_names = {field.name for field in model._meta.get_fields()}
        declared = sorted(
            (set(RETENTION_DEFAULTS) & set(_declared_attributes(model))) - field_names
        )
        if declared:
            messages.append(
                Warning(
                    f"{label} declares {', '.join(declared)} as class attribute(s), which do "
                    "nothing on a @snap_model model: its rows are never purged.",
                    hint="Pass data_retention_days or data_retention_date_field to "
                    "@snap_model(...) instead. Rows past the window are deleted permanently.",
                    obj=model,
                    id="snapadmin.W038",
                )
            )
    return messages


def check_snap_model_retention(app_configs, **kwargs) -> list[CheckMessage]:
    """``snapadmin.E031``: ``data_retention_*`` of a ``SnapModel`` subclass that
    cannot work — a wrong type, or a field that is missing or of the wrong kind.
    The purge refuses to delete anything for such a model."""
    from snapadmin.retention import configuration_problems

    return [
        Error(
            f"{model._meta.label}: {problem} Nothing is purged for this model.",
            hint="Fix the data_retention_* attributes of the model (or the decorator keywords).",
            obj=model,
            id="snapadmin.E031",
        )
        for model in apps.get_models()
        if is_registered(model) and is_snap_model(model)
        for problem in configuration_problems(model)
    ]


def check_snap_action_read_only_conflict(app_configs, **kwargs):
    """Error: a ``@snap_action`` declares methods the model's own CRUD policy already blocks.

    ``dispatch_action()`` measures every action's HTTP methods against the
    exact same ``api_read_only``/``api_http_method_names`` policy a regular
    verb is measured against (#RFC1h) — an action whose methods are not a
    subset of that resolved set always answers ``403`` and can never actually
    run. That is dead, misleading configuration: the action exists in code
    and is discoverable via ``GET /api/models/schema/``, yet nothing can ever
    reach it. Caught at boot instead of at first request.
    """
    if not get_setting("SNAPADMIN_REST_API_ENABLED", REST_API_ENABLED_DEFAULT):
        return []
    try:
        from snapadmin.api.views import _SAFE_HTTP_METHOD_NAMES, iter_snap_actions
    except ImportError:
        # The REST API is enabled but its dependencies are missing — urls.py
        # already raises a pointed ImproperlyConfigured for that; this check
        # has nothing further to add.
        return []

    errors = []
    for model in apps.get_models():
        if not is_registered(model):
            continue
        explicit = get_model_meta(model, "api_http_method_names", None)
        if explicit is not None:
            allowed = {str(name).lower() for name in explicit} | {"head", "options"}
        elif get_model_meta(model, "api_read_only", False):
            allowed = set(_SAFE_HTTP_METHOD_NAMES)
        else:
            continue  # full CRUD — no action's methods can conflict
        for spec in iter_snap_actions(model):
            blocked = sorted(spec.methods - allowed)
            if not blocked:
                continue
            errors.append(
                Error(
                    f"{model._meta.label}'s @snap_action {spec.name!r} declares method(s) "
                    f"{blocked} that the model's own api_read_only/api_http_method_names "
                    f"policy already blocks (only {sorted(allowed)} allowed) — this action "
                    "can never be reached and always answers 403.",
                    hint="Widen the model's api_http_method_names, drop the conflicting "
                    "method(s) from the action, or turn off api_read_only if the "
                    "model is meant to accept this action.",
                    id="snapadmin.E008",
                )
            )
    return errors


#: Sentinel for "never declared subject_path at all" — distinct from an
#: explicit ``None`` ("this model carries nothing subject-scoped"), the same
#: trick ``get_model_meta``'s own ``default`` argument is built on.
_SUBJECT_PATH_UNDECLARED = object()


def _resolves_forward(model, segments) -> bool:
    """Whether ``segments`` walks ``model``'s own forward relations to a real field.

    Forward ``ForeignKey``/``OneToOneField`` hops only: the path lives on the
    model that *has* the data, so a reverse accessor or a many-to-many is not a
    way to reach a subject from here.
    """
    from django.core.exceptions import FieldDoesNotExist
    from django.db import models as django_models

    current = model
    for segment in segments[:-1]:
        try:
            field = current._meta.get_field(segment)
        except FieldDoesNotExist:
            return False
        if not isinstance(field, (django_models.ForeignKey, django_models.OneToOneField)):
            return False
        current = field.related_model
    try:
        current._meta.get_field(segments[-1])
    except FieldDoesNotExist:
        return False
    return True


def _subject_path_errors(model) -> list[Error]:
    """Every ``snapadmin.E011``/``E012`` one model's declaration earns.

    Each problem is terminal for that model: a path that is not a string cannot
    also be checked for hop depth, so the first answer is the only answer.
    """
    from snapadmin.models import EsStorageMode

    label = model._meta.label
    path = get_model_meta(model, "subject_path", _SUBJECT_PATH_UNDECLARED)

    if path is _SUBJECT_PATH_UNDECLARED:
        return [
            Error(
                f"{label} is a registered SnapAdmin model but never declares "
                "subject_path (or None) — a GDPR subject-access export/deletion "
                "cannot know whether this model carries personal data reachable "
                "from a subject.",
                hint="Set subject_path to a forward ORM lookup path reaching the "
                "subject's identifying field (e.g. 'customer__email'), or "
                f"subject_path = None if {label} carries nothing subject-scoped.",
                id="snapadmin.E011",
            )
        ]
    if path is None:
        return []

    if get_model_meta(model, "is_data_subject", False):
        identifier = get_model_meta(model, "subject_identifier", None)
        if not identifier:
            return [
                Error(
                    f"{label} sets is_data_subject=True but declares no subject_identifier.",
                    hint="Set subject_identifier to the field name on this model "
                    "holding the raw identifier value, e.g. 'email'.",
                    id="snapadmin.E012",
                )
            ]
        if path != identifier:
            return [
                Error(
                    f"{label} is a subject model (is_data_subject=True) whose "
                    f"subject_path ({path!r}) does not equal its own "
                    f"subject_identifier ({identifier!r}).",
                    hint="A subject model must reach itself by exactly its own "
                    f"identifying field: set subject_path = {identifier!r}.",
                    id="snapadmin.E012",
                )
            ]

    if not isinstance(path, str) or not path:
        return [
            Error(
                f"{label}.subject_path = {path!r} is not a non-empty string.",
                hint="subject_path must be a '__'-joined ORM lookup path string, or None.",
                id="snapadmin.E012",
            )
        ]

    segments = path.split("__")
    hops = segments[:-1]
    if len(hops) > 3:
        return [
            Error(
                f"{label}.subject_path = {path!r} is {len(hops)} relation hops "
                "deep — over the 3-hop cap.",
                hint="Shorten the path, or reconsider the design — a path this "
                "deep is worth a person looking at, not a silent multi-hop "
                "join inside a legally-binding export.",
                id="snapadmin.E012",
            )
        ]

    if not _resolves_forward(model, segments):
        return [
            Error(
                f"{label}.subject_path = {path!r} does not resolve to a real "
                "field via this model's own forward relations.",
                hint="subject_path must be a '__'-joined chain of this model's "
                "own forward ForeignKey/OneToOneField names, ending in a "
                "real field name — never a reverse accessor or a "
                "many-to-many.",
                id="snapadmin.E012",
            )
        ]

    if hops and get_model_meta(model, "es_storage_mode", None) == EsStorageMode.ES_ONLY:
        return [
            Error(
                f"{label} is ES_ONLY and subject_path = {path!r} has relation "
                "hops — EsQuerySet.filter() only matches flat field=value, so a "
                "multi-hop path silently matches nothing at export/deletion time.",
                hint="An ES_ONLY model may only declare a zero-hop subject_path "
                "— a field literally present on the ES document.",
                id="snapadmin.E012",
            )
        ]
    return []


def check_subject_paths(app_configs, **kwargs):
    """GDPR subject-access declaration (#FUT4a/#FUT4b) — loud, not silent, omission.

    Every registered SnapAdmin model must declare ``subject_path`` — a forward
    ORM lookup path to the field carrying the value that identifies a GDPR data
    subject, or ``None`` if the model carries nothing subject-scoped. A model
    that never sets it at all is indistinguishable, from the outside, from one
    whose author considered the question and answered "nothing here" — exactly
    the silence the ``manage.py snapadmin_subject_request`` export/deletion
    command cannot safely assume its way around, since it is a legally-binding
    export. ``snapadmin.E011`` is that omission.

    ``snapadmin.E012`` groups every way a *declared* path can still be wrong —
    mirroring the house style ``check_masking_rules`` already sets (E003 for an
    unresolvable key, E004/E005 for distinct problems within one setting):

    * ``is_data_subject=True`` with no ``subject_identifier``, or with
      ``subject_path != subject_identifier`` — a subject model must reach
      *itself* by exactly its own identifying field, zero hops, never a
      different path (almost always a copy-paste mistake, and silently
      accepting one would defeat the whole point of requiring both).
    * a path over the 3-relation-hop cap — a deliberate ceiling, not a
      measured ceiling: past it is a schema shape worth a person looking at,
      not a silent multi-hop join running inside a legally-binding export.
    * a path that does not resolve via this model's own **forward**
      relations (``ForeignKey``/``OneToOneField`` only — never a reverse
      accessor or a many-to-many, since the path lives on the model that
      *has* the data, not the model being reached) to a real terminal field.
    * an ``ES_ONLY`` model declaring a multi-hop path — confirmed against
      ``EsQuerySet.filter()`` itself, which only ever matches flat
      ``field=value`` (nothing splits on ``__`` there), so a multi-hop path on
      an ``ES_ONLY`` model would silently match nothing rather than erroring,
      the one shape that must be caught here instead of discovered against a
      live index during an actual export run.

    The honest limit this whole mechanism sits on: it only ever walks
    ``apps.get_models()`` filtered by :func:`snapadmin.registry.is_registered`
    — a Django model nobody ever wrapped in ``SnapModel``/``@snap_model`` is
    invisible here before the question is even asked. State that next to the
    subject-request command's own honesty limits, not just here.
    """
    return [
        error
        for model in apps.get_models()
        if is_registered(model)
        for error in _subject_path_errors(model)
    ]


def check_tenant_scoping(app_configs, **kwargs):
    """A ``tenant_scoped = True`` declaration must actually be enforceable (#FUT1b).

    Row-level tenant isolation (:mod:`snapadmin.tenancy`) is opt-in per
    model: a model declares ``tenant_scoped = True`` and adds a tenant
    column. This check is deliberately narrow — it does **not** demand every
    registered model declare tenant scoping (most legitimately should not:
    global reference data, the audit log, API tokens); retrofitting
    isolation onto an existing project's models is not something this
    library may decide for it. What it *does* catch is a **declared but
    broken** opt-in, which would otherwise fail silently: every read through
    the scoped manager would return an empty queryset (never an error) for a
    model whose tenant field cannot actually be resolved, which reads
    exactly like "no data yet" rather than "misconfigured".

    ``snapadmin.E009`` fires when a registered model sets
    ``tenant_scoped = True`` but its resolved tenant column
    (:func:`snapadmin.tenancy.tenant_field_name`) does not exist as a real
    field on the model — the far more common way to reach this than a typo
    is registering the flag on a **plain model (``@snap_model``)**: tenant
    scoping is enforced through :class:`~snapadmin.models.EsManager`, which
    only a :class:`~snapadmin.models.SnapModel` subclass uses as its default
    manager, so the flag is unenforceable there even with a perfectly
    correct field name.
    """
    from django.core.exceptions import FieldDoesNotExist

    from snapadmin.tenancy import is_tenant_scoped, tenant_field_name

    errors = []
    for model in apps.get_models():
        if not is_registered(model):
            continue
        if not is_tenant_scoped(model):
            continue

        label = model._meta.label
        field_name = tenant_field_name(model)

        if not is_snap_model(model):
            # A @snap_model-decorated plain model: EsManager's tenant-scoping
            # hook (EsManager.get_queryset) is never its default manager, so
            # the declaration cannot be enforced regardless of the field.
            errors.append(
                Error(
                    f"{label} sets tenant_scoped = True but is registered via @snap_model, "
                    "not a SnapModel subclass — tenant scoping is enforced through "
                    "SnapModel's EsManager, which a plain registered model never uses as "
                    "its default manager, so this declaration is never actually enforced.",
                    hint=f"Subclass SnapModel instead of decorating a plain model with "
                    f"@snap_model, or drop tenant_scoped on {label} if isolation "
                    "genuinely does not apply to it.",
                    id="snapadmin.E009",
                )
            )
            continue

        try:
            model._meta.get_field(field_name)
        except FieldDoesNotExist:
            errors.append(
                Error(
                    f"{label} sets tenant_scoped = True but has no field named "
                    f"{field_name!r} — its tenant column cannot be resolved.",
                    hint=f"Add {field_name} = snapadmin.tenancy.tenant_field() to {label}, "
                    "or set tenant_field to the name of the column that already "
                    "carries the tenant value (a ForeignKey by its field name or its "
                    "_id column — both work).",
                    id="snapadmin.E009",
                )
            )

    return errors


def _tenant_model():
    """The model SNAPADMIN_TENANT_MODEL names, ``None`` when the setting is unset.

    Raises ``LookupError``/``ValueError`` for a value that names no model.
    """
    value = get_setting("SNAPADMIN_TENANT_MODEL", None)
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(value)
    return apps.get_model(value)


def check_tenant_model_scoping(app_configs, **kwargs) -> list[CheckMessage]:
    """``snapadmin.W040``: a registered model points at the tenant model and never
    says whether it is ``tenant_scoped``, so its rows may be visible across tenants.

    Off unless ``SNAPADMIN_TENANT_MODEL`` is set. Only direct ``ForeignKey`` /
    ``OneToOneField`` relations are seen, not a path through another model.
    """
    from django.db import models as django_models

    from snapadmin.tenancy import _declares_tenant_scoped

    try:
        tenant = _tenant_model()
    except (LookupError, ValueError):
        return []  # snapadmin.E029 reports the setting
    if tenant is None:
        return []

    messages: list[CheckMessage] = []
    for model in apps.get_models():
        if not is_registered(model) or model._meta.app_label == "snapadmin":
            continue
        if issubclass(model, tenant) or _declares_tenant_scoped(model):
            continue
        names = [
            field.name
            for field in model._meta.fields
            if isinstance(field, django_models.ForeignKey)
            and field.related_model._meta.concrete_model is tenant._meta.concrete_model
        ]
        if names:
            messages.append(
                Warning(
                    f"{model._meta.label} points at the tenant model {tenant._meta.label} "
                    f"({', '.join(names)}) but never declares tenant_scoped: its rows are "
                    "not filtered by tenant.",
                    hint="Set tenant_scoped = True (and tenant_field to the relation's name), "
                    "or tenant_scoped = False if every tenant may see these rows.",
                    obj=model,
                    id="snapadmin.W040",
                )
            )
    return messages


#: Above this, SNAPADMIN_FETCH_BY_MAX_VALUES no longer meaningfully bounds the
#: request-size DoS the cap exists to close (see fetch_by in
#: snapadmin.api.views) — a value this high is functionally "no cap" while
#: still looking configured and safe.
FETCH_BY_MAX_VALUES_SANE_CEILING = 100_000


def check_fetch_by_max_values(app_configs, **kwargs):
    """Warn: SNAPADMIN_FETCH_BY_MAX_VALUES set so high it defeats its own purpose.

    The cap exists so an explicit ``values`` list on the ``fetch-by`` route
    can never become an unbounded-query denial-of-service vector. Raising it
    far past any plausible legitimate batch size quietly reopens that door
    while the setting still reads as "configured".
    """
    raw = get_setting("SNAPADMIN_FETCH_BY_MAX_VALUES", 10000)
    try:
        max_values = int(raw)
    except (TypeError, ValueError):
        return []
    if max_values <= FETCH_BY_MAX_VALUES_SANE_CEILING:
        return []
    return [
        Warning(
            f"SNAPADMIN_FETCH_BY_MAX_VALUES = {max_values} is unusually high — it no longer "
            "meaningfully bounds the fetch-by route's request size.",
            hint=f"Values above {FETCH_BY_MAX_VALUES_SANE_CEILING} defeat the purpose of the cap "
            "(an unbounded 'values' list is a denial-of-service vector). Lower it, or confirm "
            "this is genuinely intentional for a trusted, bulk-synchronisation caller.",
            id="snapadmin.W013",
        )
    ]


# snapadmin.W014 ("SNAPADMIN_REST_API_ENABLED/_GRAPHQL_ENABLED left unset while mounted")
# retired at 1.0 (#V1a): its premise — a setting left unset defaults to True and is
# still mounted — became structurally impossible the moment the default flipped to
# False (D4). Never reuse this id.


def check_sharding_config(app_configs, **kwargs):
    """Error: ``SNAPADMIN_SHARDING`` is enabled but its DSNs/shard shape don't resolve.

    ``SnapAdminConfig.ready()`` already guards
    :func:`snapadmin.sharding.registration.configure_sharding` against exactly
    this failure — a bad DSN degrades to sharding staying effectively off
    rather than crashing ``django.setup()`` on every deploy (see
    ``snapadmin/apps.py``'s module docstring). This check exists so the same
    problem is also surfaced loudly through ``manage.py check``/CI, instead of
    only a quiet ``logger.error()`` line.
    """
    from snapadmin.sharding.registration import get_shards, is_sharding_enabled, parse_dsn

    if not is_sharding_enabled():
        return []
    try:
        for shard in get_shards().values():
            parse_dsn(shard.primary_dsn)
            for replica_dsn in shard.replica_dsns:
                parse_dsn(replica_dsn)
    except ImproperlyConfigured as exc:
        return [
            Error(
                f"SNAPADMIN_SHARDING is enabled but could not be resolved: {exc}",
                hint="Fix the DSN(s) or the 'SHARDS'/'DATABASES' shape in "
                "SNAPADMIN_SHARDING. Until this is fixed, sharding stays "
                "effectively off — every query runs on 'default'.",
                id="snapadmin.E013",
            )
        ]
    return []


def check_sharding_strategy(app_configs, **kwargs):
    """Error: ``STRATEGY``/``REPLICA_SELECTION`` not recognised, or a ``'custom'``
    ``STRATEGY`` with no importable ``CUSTOM_ROUTER_FUNC``."""
    from snapadmin.sharding.registration import (
        REPLICA_SELECTIONS,
        STRATEGIES,
        get_sharding_config,
        is_sharding_enabled,
    )

    if not is_sharding_enabled():
        return []
    raw = get_sharding_config()
    errors = []

    strategy = raw.get("STRATEGY", "modulo")
    if strategy not in STRATEGIES:
        errors.append(
            Error(
                f"SNAPADMIN_SHARDING['STRATEGY'] = {strategy!r} is not recognised.",
                hint=f"Choose one of {STRATEGIES}.",
                id="snapadmin.E014",
            )
        )
    elif strategy == "custom":
        func_path = raw.get("CUSTOM_ROUTER_FUNC")
        if not func_path:
            errors.append(
                Error(
                    "SNAPADMIN_SHARDING['STRATEGY'] = 'custom' but 'CUSTOM_ROUTER_FUNC' "
                    "is not set.",
                    hint="Set 'CUSTOM_ROUTER_FUNC' to a dotted path, e.g. "
                    "'my_app.utils.custom_shard_selector'.",
                    id="snapadmin.E014",
                )
            )
        else:
            try:
                import_string(func_path)
            except ImportError as exc:
                errors.append(
                    Error(
                        f"SNAPADMIN_SHARDING['CUSTOM_ROUTER_FUNC'] = {func_path!r} could "
                        f"not be imported: {exc}.",
                        hint="Check the dotted path is correct and importable.",
                        id="snapadmin.E014",
                    )
                )

    selection = raw.get("REPLICA_SELECTION", "round_robin")
    if selection not in REPLICA_SELECTIONS:
        errors.append(
            Error(
                f"SNAPADMIN_SHARDING['REPLICA_SELECTION'] = {selection!r} is not recognised.",
                hint=f"Choose one of {REPLICA_SELECTIONS}.",
                id="snapadmin.E015",
            )
        )
    return errors


def check_sharding_ranges(app_configs, **kwargs):
    """Error: ``STRATEGY == 'range'`` needs a non-overlapping ``RANGE`` on every shard.

    Only meaningful for the explicit ``SHARDS`` mapping (Mode B) — the
    auto-distributed ``DATABASES`` list (Mode A) never sets ``RANGE`` at all,
    so pairing it with ``STRATEGY = 'range'`` always reports every shard as
    missing one.
    """
    from snapadmin.sharding.registration import get_shards, get_sharding_config, is_sharding_enabled

    if not is_sharding_enabled():
        return []
    raw = get_sharding_config()
    if raw.get("STRATEGY", "modulo") != "range":
        return []
    try:
        shards = get_shards()
    except ImproperlyConfigured:
        return []  # already reported by check_sharding_config

    missing = sorted(name for name, shard in shards.items() if shard.value_range is None)
    if missing:
        return [
            Error(
                f"SNAPADMIN_SHARDING['STRATEGY'] = 'range' but shard(s) {missing} declare "
                "no 'RANGE'.",
                hint="Every shard needs a 'RANGE': (low, high) pair when using the range strategy.",
                id="snapadmin.E016",
            )
        ]

    ordered = sorted(
        ((shard.value_range, name) for name, shard in shards.items()),
        key=lambda pair: pair[0][0],
    )
    errors = []
    for (prev_range, prev_name), (curr_range, curr_name) in zip(ordered, ordered[1:], strict=False):
        if curr_range[0] <= prev_range[1]:
            errors.append(
                Error(
                    f"SNAPADMIN_SHARDING ranges overlap: {prev_name!r} {prev_range} and "
                    f"{curr_name!r} {curr_range}.",
                    hint="Each shard's RANGE must be non-overlapping.",
                    id="snapadmin.E016",
                )
            )
    return errors


def check_api_extras_installed(app_configs, **kwargs):
    """Error: a feature is enabled but the extra its packages moved behind (#DEP1e) is absent.

    ``SNAPADMIN_REST_API_ENABLED`` / ``SNAPADMIN_SWAGGER_ENABLED`` need the ``[api]`` extra
    (djangorestframework, drf-spectacular, django-filter) and ``SNAPADMIN_GRAPHQL_ENABLED`` needs
    ``[graphql]`` (graphene-django). All three default to ``False`` since 1.0, so this check is
    silent on an install that never asked for an API — it fires once a project turns one on, or
    selects a profile (``api``/``full``) that does.
    Importing ``snapadmin.urls`` with the setting on and the extra missing already raises
    ``ImproperlyConfigured`` naming the fix — but only once something actually imports the
    URLconf. This gives the same answer through ``manage.py check`` even when nothing has yet,
    using ``find_spec`` so asking the question never risks the very ``ImportError`` this check
    exists to explain ahead of time.
    """
    import importlib.util

    errors = []
    rest_enabled = get_setting("SNAPADMIN_REST_API_ENABLED", REST_API_ENABLED_DEFAULT)
    swagger_enabled = get_setting("SNAPADMIN_SWAGGER_ENABLED", rest_enabled)
    if (rest_enabled or swagger_enabled) and any(
        importlib.util.find_spec(name) is None
        for name in ("rest_framework", "drf_spectacular", "django_filters")
    ):
        errors.append(
            Error(
                "The REST API and/or its OpenAPI schema is enabled but the [api] extra "
                "(djangorestframework, drf-spectacular, django-filter) is not installed.",
                hint="pip install django-snapadmin[api], or turn the feature(s) off: "
                "SNAPADMIN_REST_API_ENABLED = False and SNAPADMIN_SWAGGER_ENABLED = False.",
                id="snapadmin.E010",
            )
        )

    if (
        get_setting("SNAPADMIN_GRAPHQL_ENABLED", GRAPHQL_ENABLED_DEFAULT)
        and importlib.util.find_spec("graphene_django") is None
    ):
        errors.append(
            Error(
                "GraphQL is enabled but the [graphql] extra (graphene-django) is not installed.",
                hint="pip install django-snapadmin[graphql], or set SNAPADMIN_GRAPHQL_ENABLED = False.",
                id="snapadmin.E010",
            )
        )
    return errors


def _generated_admin_would_render(model) -> bool:
    """Whether SnapAdmin's own generated ``ModelAdmin`` is what actually serves ``model``.

    ``register_admin()`` swallows ``AlreadyRegistered``, so a project that got there
    first with ``@admin.register`` and a hand-written ``ModelAdmin`` keeps its own
    class and SnapAdmin's is discarded. ``is_registered(model)`` cannot tell the two
    apart — it only says the model opted into SnapAdmin — so a warning about the
    *generated* form has to consult the live registry instead (#EXT1a).

    A model registered nowhere counts as generated: at ``manage.py check`` time an
    ``AdminSite`` that never autodiscovers has an empty registry, and a check that
    read that as "nothing to warn about" would drop every real case at once.
    ``all_sites`` rather than the default singleton, for the same reason
    :func:`check_nesting_requires_default_site` needs it — a project's models may
    live on an ``AdminSite`` of its own.
    """
    from django.contrib.admin.sites import all_sites

    registered_anywhere = False
    for site in all_sites:
        model_admin = getattr(site, "_registry", {}).get(model)
        if model_admin is None:
            continue
        registered_anywhere = True
        if getattr(model_admin, "snapadmin_generated_admin", False):
            return True
    return not registered_anywhere


# snapadmin.W033 ("a SnapFunctionField ignores an argument") retired in 0.1.0b12 (#V1a):
# the constructor raises TypeError for such an argument now. Never reuse this id.


#: How many field names one snapadmin.I003 message lists before "and N more".
_NULLABILITY_NAMES_SHOWN = 10


def check_snap_field_nullability(app_configs, **kwargs) -> list[CheckMessage]:
    """``snapadmin.I003``: Snap fields that are nullable without anyone saying so.

    ``required`` defaults to ``False``, which makes the column ``null=True,
    blank=True`` — the opposite of a plain Django field. Changing that default
    would put a migration into every project, so the fields that passed none of
    ``required``, ``null`` and ``blank`` are listed instead, one message per
    registered model. Many-to-many fields have no column and are left out.
    """
    messages: list[CheckMessage] = []
    for model in apps.get_models():
        if not is_registered(model) or model._meta.app_label == "snapadmin":
            continue
        names = [
            field.name
            for field in model._meta.local_fields
            if getattr(field, "_snap_nullability_declared", True) is False
        ]
        if not names:
            continue
        shown = ", ".join(names[:_NULLABILITY_NAMES_SHOWN])
        if len(names) > _NULLABILITY_NAMES_SHOWN:
            shown += f" and {len(names) - _NULLABILITY_NAMES_SHOWN} more"
        messages.append(
            Info(
                f"{model._meta.label}: nullable (null=True, blank=True) without saying so: "
                f"{shown}.",
                hint="Unlike plain Django, a Snap field is optional unless required=True. Pass "
                "required=True, or null=True, blank=True to keep it optional (blank=True alone "
                "for a SnapBooleanField with a default, which keeps its checkbox).",
                obj=model,
                id="snapadmin.I003",
            )
        )
    return messages


def check_plain_model_admin_keywords(app_configs, **kwargs) -> list[CheckMessage]:
    """``snapadmin.W042``: admin keywords on a plain model that opts into no admin."""
    from snapadmin.admin_gen import _ADMIN_KEYWORDS

    messages: list[CheckMessage] = []
    for model in apps.get_models():
        if not is_registered(model) or is_snap_model(model):
            continue
        entry = meta_for(model)
        names = [name for name in _ADMIN_KEYWORDS if name in entry]
        if names and not entry.get("admin_enabled"):
            messages.append(
                Warning(
                    f"{model._meta.label}: {', '.join(names)} passed to @snap_model without "
                    "admin_enabled=True, so no admin is generated and they do nothing.",
                    hint="Add admin_enabled=True, or remove these keywords.",
                    obj=model,
                    id="snapadmin.W042",
                )
            )
    return messages


def check_empty_admin_forms(app_configs, **kwargs):
    """Warn: a registered model's generated admin would render an empty change form.

    ``show_in_form`` defaults to ``False`` per field (``SNAPADMIN_SHOW_IN_FORM_DEFAULT``
    can raise that project-wide, but the default of *that* default is still
    ``False``). A model that predates SnapAdmin — or one a project never
    revisited — can end up with no field carrying ``show_in_form=True`` at
    all: ``register_admin()`` then generates ``fields = []`` and the add/
    change form renders with nothing in it, no error, no warning. This
    mirrors :meth:`~snapadmin.models.SnapModel.get_admin_fields`'s
    ``form_fields`` computation — through the same ``_forward_fields`` helper,
    so the two cannot disagree about which fields a form can hold — rather
    than calling it: that
    classmethod also mutates ``admin_overrides`` as a side effect (building
    the generated display callables), which a read-only system check must
    not trigger.

    Only models whose admin SnapAdmin actually generated are considered — see
    :func:`_generated_admin_would_render`. A hand-written ``ModelAdmin`` with its
    own ``fields``/``readonly_fields`` renders a complete form that owes nothing
    to ``show_in_form``, and warning about it is noise a project can only silence
    by hiding the genuine cases along with it.
    """
    from snapadmin.admin_gen import (
        _admin_option,
        _forward_fields,
        _has_no_admin_form,
        _plain_form_fields,
    )

    empty = sorted(
        model._meta.label
        for model in apps.get_models()
        if is_registered(model)
        and _admin_option(model, "admin_enabled")
        # A view-only admin has no form to be empty; it shows the whole row (#EXT3p).
        and not _has_no_admin_form(model)
        and _generated_admin_would_render(model)
        and not (
            any(getattr(f, "show_in_form", None) for f in _forward_fields(model))
            if is_snap_model(model)
            else _plain_form_fields(model)
        )
    )
    if not empty:
        return []
    return [
        Warning(
            f"{len(empty)} registered model(s) would generate an empty admin change form — no field "
            f"sets show_in_form=True: {_format_labels(empty)}.",
            hint="Set show_in_form=True on at least one field, or raise the project-wide "
            "SNAPADMIN_SHOW_IN_FORM_DEFAULT if most fields should appear on the form by default.",
            id="snapadmin.W015",
        )
    ]


def check_admin_read_only(app_configs, **kwargs) -> list[CheckMessage]:
    """``snapadmin.E035``: an ``admin_read_only`` that is neither a bool (or ``None``)
    nor a collection of ``"add"``, ``"change"``, ``"delete"``. Its generated admin
    blocks all three, which is not what was written."""
    from snapadmin.admin_gen import _admin_option, _valid_read_only

    errors: list[CheckMessage] = []
    for model in apps.get_models():
        if not is_registered(model) or not _admin_option(model, "admin_enabled"):
            continue
        value = _admin_option(model, "admin_read_only")
        if value is None or _valid_read_only(value):
            continue
        errors.append(
            Error(
                f"{model._meta.label}.admin_read_only is {value!r} — its admin blocks add, "
                "change and delete.",
                hint='Set True, False, or a collection such as {"add", "delete"}.',
                obj=model,
                id="snapadmin.E035",
            )
        )
    return errors


# ─────────────────────────────────────────────────────────────────────────────
# Field-level encryption (#CRYPT1a)
#
# Encryption is the one feature whose misconfiguration is invisible until it is
# expensive: a column that silently stays plaintext looks exactly like one that
# is protected, and a key that turns out to be SECRET_KEY only fails after the
# next SECRET_KEY rotation, when the data is already unreadable. These three
# checks are what makes the feature fail closed at startup instead.
# ─────────────────────────────────────────────────────────────────────────────


def _encryption_keyset():
    """``(keyset, error_message)`` — resolving a keyset never explodes a check.

    A malformed ``SNAPADMIN_ENCRYPTION`` raises ``ImproperlyConfigured`` by
    design, but ``manage.py check`` exists to *report* that, not to die of it,
    so the error is turned into a message by :func:`check_encryption_keys` and
    the other two checks simply stand down.
    """
    from snapadmin.encryption import keys as encryption_keys

    try:
        return encryption_keys.get_keyset(), None
    except ImproperlyConfigured as exc:
        return None, str(exc)


def check_encryption_keys(app_configs, **kwargs):
    """Validate the configured keyset itself."""
    from snapadmin.encryption import keys as encryption_keys

    keyset, error = _encryption_keyset()
    if error:
        return [
            Error(
                f"SNAPADMIN_ENCRYPTION is misconfigured: {error}",
                hint="Encrypted fields cannot be read or written until this resolves. "
                "Generate a key with `python manage.py snapadmin_encryption_key`.",
                id="snapadmin.E019",
            )
        ]
    if keyset is None:
        return []

    messages = []
    reused = [key.id for key in keyset if encryption_keys.matches_secret_key(key)]
    if reused:
        messages.append(
            Error(
                f"SNAPADMIN_ENCRYPTION key(s) {', '.join(repr(key_id) for key_id in reused)} "
                "reuse Django's SECRET_KEY as encryption key material.",
                hint="SECRET_KEY is rotated for session and CSRF reasons; every rotation would "
                "make every encrypted column permanently unreadable. Generate a dedicated "
                "key with `python manage.py snapadmin_encryption_key`.",
                id="snapadmin.E017",
            )
        )

    if keyset.source is encryption_keys.KeySource.SETTINGS and not settings.DEBUG:
        messages.append(
            Warning(
                "SNAPADMIN_ENCRYPTION['KEYS'] holds key material directly in the settings "
                "module, with DEBUG off.",
                hint=f"A key in a settings module is a key in version control. Move it to the "
                f"{encryption_keys.ENV_KEYS} environment variable, to "
                "SNAPADMIN_ENCRYPTION['KEY_FILE'] (a mounted secret), or to "
                "SNAPADMIN_ENCRYPTION['KEY_PROVIDER'] (a KMS/Vault lookup).",
                id="snapadmin.W017",
            )
        )
    return messages


def check_encryption_key_file(app_configs, **kwargs):
    """Warn when the mounted key file is readable by anyone but its owner."""
    from snapadmin.encryption import keys as encryption_keys

    path = encryption_keys.configured_key_file()
    if not path:
        return []
    _keyset, error = _encryption_keyset()
    if error:
        return []
    try:
        mode = os.stat(path).st_mode
    except OSError:
        # Unreadable/vanished is already reported as E015 by the check above;
        # a permission probe must never be the thing that fails the run.
        return []
    if not mode & (stat.S_IRGRP | stat.S_IROTH):
        return []
    return [
        Warning(
            f"The SnapAdmin encryption key file {path!r} is readable by group or others "
            f"(mode {stat.filemode(mode)}).",
            hint="Every process on the host can read your encryption key. Restrict it to its "
            "owner (chmod 600), and prefer a secret mounted read-only for the "
            "application user.",
            id="snapadmin.W016",
        )
    ]


def check_encryption_required(app_configs, **kwargs):
    """Refuse to start with encrypted fields declared and no key to serve them."""
    from snapadmin.encryption import keys as encryption_keys

    keyset, error = _encryption_keyset()
    if error or keyset is not None:
        return []
    if not encryption_keys.has_encrypted_fields():
        return []

    message = (
        "This project declares encrypted model fields, but no SnapAdmin encryption key "
        "is configured."
    )
    hint = (
        "Generate one with `python manage.py snapadmin_encryption_key` and set it via the "
        f"{encryption_keys.ENV_KEYS} environment variable, SNAPADMIN_ENCRYPTION['KEY_FILE'] "
        "or SNAPADMIN_ENCRYPTION['KEY_PROVIDER']."
    )
    if encryption_keys.is_strict():
        return [Error(message, hint=hint, id="snapadmin.E018")]
    return [
        Warning(
            f"{message} SNAPADMIN_ENCRYPTION['STRICT'] is off, so startup continues — but "
            "every read or write of an encrypted field will still fail.",
            hint=f"{hint} STRICT only relaxes this startup check; it never lets an encrypted "
            "field fall back to storing plaintext.",
            id="snapadmin.W018",
        )
    ]


def _blind_index_field_class():
    """The blind-index sibling class, imported late.

    ``snapadmin.fields`` pulls in Django's model machinery, and this module is
    imported while apps are still loading — the same reason every other
    model-touching import in this file is function-local.
    """
    from snapadmin.fields import SnapBlindIndexField

    return SnapBlindIndexField


def _encrypted_fields_of(model):
    """Every field on *model* carrying the encryption marker."""
    return [f for f in model._meta.get_fields() if getattr(f, "is_snap_encrypted", False)]


def check_encrypted_field_usage(app_configs, **kwargs):
    """Catch declarations an encrypted column cannot honour.

    Every case here is one where the code *looks* right and does something
    quietly wrong, which is why they are startup messages rather than
    documentation:

    ``E021`` ``searchable=True`` without ``blind_index=True``. SnapAdmin builds
    an ``icontains`` over the column for the admin search box and the REST
    ``?search=`` filter; against ciphertext that matches nothing, so the search
    silently reports the row does not exist.

    ``E022`` ``unique=True`` without ``blind_index=True``. Every ciphertext
    carries its own random nonce, so the constraint is satisfied by definition
    and enforces nothing at all — two rows holding the same value pass it.

    ``E023`` ``Meta.ordering`` naming an encrypted field. The database sorts the
    base64url envelope, which is uncorrelated with the value. Unlike a lookup,
    ordering never passes through the field's own guard, so this check is the
    only thing standing between a project and a changelist sorted at random.

    ``E024`` ``filterable=True``. A sidebar filter reads the column's distinct
    values *through the ORM*, which decrypts them — so the admin would print
    every distinct plaintext into the sidebar for anyone who can open the
    changelist, and then fail when the filter is applied. Unlike the others
    this one is not fixable with a blind index: what the filter offers is
    exactly what the encryption is hiding.

    ``W019`` ``db_index=True`` without ``blind_index=True``. Not wrong, just
    dead weight: an index on a column no lookup can use costs writes and disk
    and can never be read.

    ``W020`` a ``SnapBlindIndexField`` whose ``source_field`` names nothing. Its
    value can no longer be derived, so it keeps whatever was last written to it
    while the field it is supposed to track moves on.
    """
    errors = []
    for model in apps.get_models():
        encrypted = _encrypted_fields_of(model)
        for field in encrypted:
            label = f"{model._meta.label}.{field.name}"
            if getattr(field, "searchable", False) and not getattr(field, "blind_index", False):
                errors.append(
                    Error(
                        f"{label} is encrypted and searchable=True, but has no blind index. "
                        "The admin search box and the REST ?search= filter build an icontains "
                        "over the column, which holds ciphertext — the search would match "
                        "nothing and report the row does not exist.",
                        hint="Add blind_index=True for exact-match lookups, or drop "
                        "searchable=True. Substring search on an encrypted column is not "
                        "possible at all.",
                        obj=field,
                        id="snapadmin.E021",
                    )
                )
            if getattr(field, "filterable", False):
                errors.append(
                    Error(
                        f"{label} is encrypted and filterable=True. A sidebar filter reads the "
                        "column's distinct values through the ORM, which decrypts them — so the "
                        "admin would list every distinct plaintext in the sidebar, to every user "
                        "who can open the changelist. Applying the filter then fails outright, "
                        "because the lookup behind it is refused.",
                        hint="Drop filterable=True. A filter over an encrypted column cannot be "
                        "made safe: the values it offers are the values being protected.",
                        obj=field,
                        id="snapadmin.E024",
                    )
                )
            if field.unique and not getattr(field, "blind_index", False):
                errors.append(
                    Error(
                        f"{label} is encrypted and unique=True, but has no blind index. Every "
                        "ciphertext carries its own random nonce, so the constraint is "
                        "satisfied by every row and enforces nothing — two rows with the same "
                        "value would both be accepted.",
                        hint="Add blind_index=True; the constraint then moves to the "
                        f"{field.name}_bi column, where it means what you meant.",
                        obj=field,
                        id="snapadmin.E022",
                    )
                )
            if field.db_index and not getattr(field, "blind_index", False):
                errors.append(
                    Warning(
                        f"{label} is encrypted and db_index=True, but no lookup can use that "
                        "index — the column holds ciphertext and every comparison on it is "
                        "refused.",
                        hint="Drop db_index=True, or add blind_index=True, which creates an "
                        "index on the sibling column that lookups actually use.",
                        obj=field,
                        id="snapadmin.W019",
                    )
                )

        encrypted_names = {f.name for f in encrypted}
        for entry in model._meta.ordering or []:
            name = str(entry).lstrip("-")
            if name in encrypted_names:
                errors.append(
                    Error(
                        f"{model._meta.label}.Meta.ordering sorts by {name!r}, which is "
                        "encrypted. The database would order rows by the base64url envelope, "
                        "which bears no relation to the value — a changelist sorted this way "
                        "looks sorted and is not.",
                        hint="Order by a different column. Ordering an encrypted column is "
                        "not possible, and unlike a filter it cannot be refused at query "
                        "time, which is why this is caught here.",
                        obj=model,
                        id="snapadmin.E023",
                    )
                )

        for field in model._meta.get_fields():
            source = getattr(field, "source_field", None)
            if not source or not isinstance(field, _blind_index_field_class()):
                continue
            try:
                indexed = model._meta.get_field(source)
            except FieldDoesNotExist:
                indexed = None
            if indexed is None or not getattr(indexed, "is_snap_encrypted", False):
                missing = (
                    "is not a field on this model"
                    if indexed is None
                    else ("is not an encrypted field")
                )
                errors.append(
                    Warning(
                        f"{model._meta.label}.{field.name} indexes {source!r}, which {missing}. "
                        "Its value can no longer be derived, so it keeps whatever was last "
                        "written to it.",
                        hint="Point source_field at the encrypted field it indexes, or remove "
                        "the column. It is normally created for you by "
                        "blind_index=True and needs no hand editing.",
                        obj=field,
                        id="snapadmin.W020",
                    )
                )
    return errors


def check_encrypted_fields_not_indexed(app_configs, **kwargs):
    """Refuse to ship an encrypted value to Elasticsearch (``E020``).

    Elasticsearch is a second datastore with an entirely different threat
    model — usually a different host, commonly no authentication inside the
    cluster, frequently no encryption at rest, and it keeps the analysed text
    in its own inverted index. Mirroring a value there undoes the reason the
    column was encrypted in the first place.

    Auto-mapping already skips encrypted fields and ``get_es_document()``
    refuses to emit one regardless, so this cannot leak silently; the check
    exists because an explicit ``es_mapping`` entry is a statement of intent
    that will never be honoured, and failing at startup is friendlier than
    leaving someone to wonder why the field is missing from every document.
    """
    errors = []
    for model in apps.get_models():
        mapping = getattr(model, "es_mapping", None)
        if not mapping:
            continue
        encrypted = {f.name for f in _encrypted_fields_of(model)}
        for name in mapping:
            if name in encrypted:
                errors.append(
                    Error(
                        f"{model._meta.label}.es_mapping maps {name!r}, which is an encrypted "
                        "field. Indexing it would ship the plaintext to Elasticsearch — a "
                        "second datastore with a different threat model, which also keeps the "
                        "value in its own inverted index.",
                        hint=f"Remove {name!r} from es_mapping. SnapAdmin excludes encrypted "
                        "fields from the document anyway, so the entry has no effect "
                        "beyond this error.",
                        obj=model,
                        id="snapadmin.E020",
                    )
                )
    return errors


#: Appended to every ``E026`` hint. An id-only mirror is never useful, but a
#: system check that has no way out turns an upgrade into a dead end, so the
#: escape hatch is named in the message rather than left to be discovered.
_E026_ESCAPE = (
    " If an id-only index is genuinely what you want, add 'snapadmin.E026' to "
    "SILENCED_SYSTEM_CHECKS."
)


def check_es_mirror_models(app_configs, **kwargs) -> list[CheckMessage]:
    """``EsMirrorMixin`` outside ``SnapModel``: no ``ES_ONLY`` (``E033``), and the
    model must be registered (``E034``)."""
    from snapadmin.models import EsStorageMode

    errors: list[CheckMessage] = []
    for model in apps.get_models():
        if not is_es_mirrored(model) or is_snap_model(model):
            continue
        label = model._meta.label
        if getattr(model, "es_storage_mode", None) == EsStorageMode.ES_ONLY:
            errors.append(
                Error(
                    f"{label} uses EsMirrorMixin with es_storage_mode = ES_ONLY, which "
                    "only a SnapModel subclass supports; saving, deleting, reindexing "
                    "and purging it raise ImproperlyConfigured.",
                    hint="Use EsStorageMode.DUAL, or subclass SnapModel.",
                    obj=model,
                    id="snapadmin.E033",
                )
            )
        if not is_registered(model):
            errors.append(
                Error(
                    f"{label} uses EsMirrorMixin but is not registered: it would be "
                    "mirrored, while the reindex and the API do not see it.",
                    hint="Decorate it with @snap_model().",
                    obj=model,
                    id="snapadmin.E034",
                )
            )
    return errors


def check_search_backend(app_configs, **kwargs) -> list[CheckMessage]:
    """``snapadmin.E036``: the configured search backend cannot be used.

    An unknown ``SNAPADMIN_SEARCH_BACKEND``, or ``"opensearch"`` switched on
    without opensearch-py and without a client factory of the project's own.
    """
    try:
        backend = search_backend()
        if (
            backend == "opensearch"
            and getattr(settings, "ELASTICSEARCH_ENABLED", False)
            and not conf.get_setting("SNAPADMIN_ES_CLIENT_FACTORY", None)
        ):
            client_class()
    except ImproperlyConfigured as exc:
        return [Error(str(exc), id="snapadmin.E036")]
    return []


def check_es_mapping_present(app_configs, **kwargs) -> list[CheckMessage]:
    """Refuse an Elasticsearch mirror that would index nothing but the id (``E026``).

    ``get_es_document()`` starts from ``{"id": pk}`` and adds one key per entry
    in the effective mapping (:meth:`~snapadmin.models.SnapModel.get_es_mapping`).
    With no ``es_mapping`` and ``es_auto_mapping`` left at its default ``False``,
    that mapping is empty and every document is the id alone — while everything
    around it reports success: the index is created, each save is mirrored,
    ``es_reindex_all()`` returns the full row count, and every search matches
    nothing. There is no log line to find, because nothing went wrong.

    The failure is worst in ``ES_ONLY``, where Elasticsearch *is* the storage
    layer: the model has no database table, so a field value that never reaches
    a document is not written anywhere at all.

    ``es_auto_mapping`` stays ``False`` by default on purpose — flipping it
    would start shipping every concrete column of every mirrored model to a
    second datastore on upgrade, including columns a project deliberately kept
    out of it — so this check, not the default, is what makes the silent case
    impossible.

    An encrypted field is excluded from auto-derivation by design (``E020``),
    and that is respected here: a model whose *other* fields are mapped is
    never reported, and a model whose fields are *all* encrypted gets a hint
    that names encryption instead of suggesting an option it already set.
    """
    from snapadmin.models import EsStorageMode

    errors: list[CheckMessage] = []
    for model in apps.get_models():
        # ES mirroring is SnapModel's own (it needs get_es_mapping/get_es_document);
        # a plain model registered with @snap_model carries none of it.
        if not (is_registered(model) and hasattr(model, "get_es_mapping")):
            continue

        mode = get_model_meta(model, "es_storage_mode", EsStorageMode.DB_ONLY)
        indexes = mode != EsStorageMode.DB_ONLY or get_model_meta(model, "es_index_enabled", False)
        if not indexes or model.get_es_mapping():
            continue

        mode_name = getattr(mode, "name", str(mode))
        message = (
            f"{model._meta.label} is indexed in Elasticsearch ({mode_name}) but its "
            "effective mapping is empty, so every document written for it contains "
            "nothing but its id. Indexing and reindexing both report success and no "
            "search ever matches."
        )
        if mode == EsStorageMode.ES_ONLY:
            message += (
                " ES_ONLY means there is no database table behind it either, so the "
                "field values are not stored anywhere."
            )

        if not get_model_meta(model, "es_auto_mapping", False):
            hint = (
                "Declare es_mapping = {\"<field>\": {\"type\": \"text\"}, …} for the "
                "fields that must be searchable, or set es_auto_mapping = True to "
                "derive the mapping from the model's concrete fields. Note that "
                "searchable=True feeds the admin search box and the REST ?search= "
                "filter only — it does not build the Elasticsearch mapping."
            )
        elif _encrypted_fields_of(model):
            hint = (
                "es_auto_mapping is on, but every candidate field on this model is "
                "encrypted, and an encrypted value is never shipped to Elasticsearch "
                "(see snapadmin.E020), so nothing can be derived. Index a "
                "non-encrypted column instead, or set es_storage_mode = "
                "EsStorageMode.DB_ONLY."
            )
        else:
            hint = (
                "es_auto_mapping is on, but the model declares no concrete field "
                "whose type maps to Elasticsearch. Add one, declare es_mapping "
                "explicitly, or set es_storage_mode = EsStorageMode.DB_ONLY."
            )

        errors.append(Error(message, hint=hint + _E026_ESCAPE, obj=model, id="snapadmin.E026"))
    return errors


# ─────────────────────────────────────────────────────────────────────────────
# django-extra-settings' EXTRA_SETTINGS_ADMIN_APP (#EXT1e)
#
# ``EXTRA_SETTINGS_ADMIN_APP`` re-homes the ``Setting`` admin into another app.
# django-extra-settings resolves it by plain string membership in
# ``settings.INSTALLED_APPS`` (retrying once with the first dotted segment), and
# on a miss raises ``ImproperlyConfigured("'<value>' application not listed in
# settings.INSTALLED_APPS.")`` — echoing back the value it was handed instead of
# naming the entry it actually wanted. A project whose apps live in a package
# ("myapps.shop", app label "shop") therefore reads "'shop' application not
# listed" and goes looking for a missing app, when the app is installed and only
# the *identifier* is wrong. This check answers the question the upstream
# message dodges: which INSTALLED_APPS entry to write instead.
#
# Reach, stated honestly: with Django's default ``AdminConfig``, admin
# autodiscovery imports ``extra_settings.admin`` during ``django.setup()``, so
# the upstream ``ImproperlyConfigured`` aborts startup *before* any system check
# runs. This check is what a project sees whenever the import is deferred
# instead — ``SimpleAdminConfig`` with an explicit ``admin.autodiscover()`` in
# the URLconf, a custom ``AdminSite``, or ``django.contrib.admin`` left out —
# where ``manage.py check`` is reached and the misconfiguration is otherwise
# silent (the setting is simply ignored) or only fails on the first request.
# ─────────────────────────────────────────────────────────────────────────────

#: What django-extra-settings itself defaults the setting to (its own app).
EXTRA_SETTINGS_DEFAULT_ADMIN_APP = "extra_settings"


def _extra_settings_in_play() -> bool:
    """Whether the optional ``[extra-settings]`` extra is actually installed.

    Mirrors the gate in ``extra_settings_admin.apply_unfold_styling()``: the app
    registry first (an importable but uninstalled django-extra-settings — a
    transitive or leftover install — configures nothing and must not be
    reported on), then the import itself, which still catches a listed-but-
    broken install. Unlike the raising loaders this package uses at call sites
    (``exporting._load_openpyxl()``, ``sanitize._load_nh3()``), absence here
    resolves to a quiet ``False``: ``manage.py check`` exists to report
    problems, never to become one.
    """
    if not apps.is_installed("extra_settings"):
        return False
    try:
        import extra_settings  # noqa: F401
    except ImportError:
        return False
    return True


def _app_config_for(value: str) -> AppConfig | None:
    """The installed app *value* names, by app label or by module path."""
    for app_config in apps.get_app_configs():
        if value in (app_config.label, app_config.name):
            return app_config
    return None


def _installed_apps_entry(app_config: AppConfig) -> str:
    """The literal ``INSTALLED_APPS`` string that brought *app_config* in.

    That string — not the app's label and not necessarily its module path — is
    what ``EXTRA_SETTINGS_ADMIN_APP`` is compared against, so it is the only
    value worth suggesting. A project may list the module path
    (``"myapps.shop"``) or the ``AppConfig`` dotted path
    (``"myapps.shop.apps.ShopConfig"``); both are matched here.
    """
    name = app_config.name
    config_suffix = f".{type(app_config).__name__}"
    return next(
        (
            entry
            for entry in settings.INSTALLED_APPS
            if entry == name or (entry.startswith(f"{name}.") and entry.endswith(config_suffix))
        ),
        name,
    )


def check_extra_settings_admin_app(app_configs, **kwargs) -> list[CheckMessage]:
    """Error: ``EXTRA_SETTINGS_ADMIN_APP`` is not an ``INSTALLED_APPS`` entry."""
    if not _extra_settings_in_play():
        return []

    value = getattr(settings, "EXTRA_SETTINGS_ADMIN_APP", "") or ""
    if not value or value == EXTRA_SETTINGS_DEFAULT_ADMIN_APP:
        return []

    installed = list(settings.INSTALLED_APPS)
    if value in installed:
        return []
    # django-extra-settings retries with the first dotted segment, so a value
    # whose head is itself an INSTALLED_APPS entry boots. Reporting it would be
    # a false positive on a working project.
    if "." in value and value.split(".")[0] in installed:
        return []

    upstream = f"{value!r} application not listed in settings.INSTALLED_APPS."
    app_config = _app_config_for(value)
    if app_config is None:
        return [
            Error(
                f"EXTRA_SETTINGS_ADMIN_APP = {value!r} matches no installed app — "
                f"django-extra-settings will refuse to start with \"{upstream}\"",
                hint="The value is compared against settings.INSTALLED_APPS verbatim. Use the "
                "INSTALLED_APPS entry of the app that should host the Setting admin, or "
                "drop the setting to leave that admin in 'extra_settings'.",
                id="snapadmin.E025",
            )
        ]

    entry = _installed_apps_entry(app_config)
    return [
        Error(
            f"EXTRA_SETTINGS_ADMIN_APP = {value!r} is the {app_config.label!r} app's "
            f"identifier but not its INSTALLED_APPS entry — django-extra-settings will "
            f"refuse to start with \"{upstream}\", naming the value you passed rather than "
            f"the one it wants.",
            hint=f"Set EXTRA_SETTINGS_ADMIN_APP = {entry!r} — the INSTALLED_APPS entry for that "
            f"app. The value is matched against settings.INSTALLED_APPS verbatim, so an app "
            f"nested in a package needs its full dotted path, never the bare label.",
            id="snapadmin.E025",
        )
    ]


# ─────────────────────────────────────────────────────────────────────────────
# Second field report (#EXT2) — integration traps a project cannot see
# ─────────────────────────────────────────────────────────────────────────────


def _shadowed_objects_manager(model: type) -> tuple[type, object] | None:
    """``(base, manager)`` when ``SnapModel.objects`` hides a base's own ``objects``.

    Django resolves a manager name by first match in MRO order, so in
    ``class Order(SnapModel, OwnerScopedMixin)`` the ``EsManager`` that
    :class:`~snapadmin.models.SnapModel` declares wins over the mixin's
    ``objects`` — and a manager that exists to filter rows by owner or tenant
    is dropped without a message. Returns the first base (after the class
    whose manager won) that declares an ``objects`` manager which is not an
    ``EsManager``, or ``None`` when nothing is hidden: the model declares its
    own ``objects``, the mixin comes first in the MRO, or no base declares one.
    """
    from snapadmin.es import EsManager
    from snapadmin.models import SnapModel

    if not (isinstance(model, type) and issubclass(model, SnapModel)):
        return None
    # Django's own resolution order: every class in the MRO that declares an
    # ``objects`` manager, first declaration wins.
    declarations = [
        (base, manager)
        for base in model.__mro__
        for manager in getattr(getattr(base, "_meta", None), "local_managers", ())
        if manager.name == "objects"
    ]
    if not declarations or declarations[0][0] is not SnapModel:
        # The project declared the winning manager itself — a deliberate choice.
        return None
    for base, manager in declarations[1:]:
        if not isinstance(manager, EsManager):
            return base, manager
    return None


def _tenant_scoping_manager_lost(model: type) -> bool:
    """Whether a ``tenant_scoped`` SnapModel's ``objects`` is not an ``EsManager``.

    Tenant scoping is enforced in ``EsManager.get_queryset`` and every generated
    surface reads through ``Model.objects``. Any other manager there — a mixin
    listed before ``SnapModel``, or one declared on the model — serves every
    tenant's rows, which ``snapadmin.E009`` (a claim about the tenant column)
    cannot see.
    """
    from snapadmin.es import EsManager
    from snapadmin.models import SnapModel
    from snapadmin.tenancy import is_tenant_scoped

    if not (isinstance(model, type) and issubclass(model, SnapModel)):
        return False
    if not is_tenant_scoped(model):
        return False
    return not isinstance(model._meta.managers_map.get("objects"), EsManager)


def check_snap_model_manager_shadowing(app_configs, **kwargs) -> list[CheckMessage]:
    """Error: ``SnapModel``'s ``objects`` and a project's own manager replace each other silently.

    Two directions, one cause — Django resolves ``objects`` by first match in
    MRO order: ``SnapModel``'s ``EsManager`` hides a mixin's scoping manager, or,
    on a ``tenant_scoped`` model, another manager hides the ``EsManager`` that
    enforces tenant isolation.

    An **error**, not a warning, on purpose (#EXT2b): the manager being hidden
    is usually a scoping one — raise without a tenant, filter by owner — and
    losing it means every consumer of ``Model.objects``, the generated admin
    and the API sees every scope's rows. Nothing else reports it. The rare
    project that really wants the plain ``EsManager`` there silences
    ``snapadmin.E027``; everyone else re-declares the manager they meant.
    """
    errors: list[CheckMessage] = []
    for model in apps.get_models():
        if _tenant_scoping_manager_lost(model):
            manager_cls = type(model._meta.managers_map["objects"]).__name__
            errors.append(
                Error(
                    f"{model._meta.label} sets tenant_scoped = True, but its 'objects' is "
                    f"{manager_cls}, not an EsManager — tenant scoping is enforced in "
                    "EsManager, so Model.objects, the generated admin and the API serve "
                    "every tenant's rows.",
                    hint=f"Make 'objects' a manager that inherits from both: 'class "
                    f"{model.__name__}Manager({manager_cls}, EsManager): pass' and "
                    f"'objects = {model.__name__}Manager()'.",
                    obj=model,
                    id="snapadmin.E027",
                )
            )
            continue
        found = _shadowed_objects_manager(model)
        if found is None:
            continue
        base, manager = found
        manager_cls = type(manager).__name__
        errors.append(
            Error(
                f"{model._meta.label}: SnapModel's 'objects = EsManager()' shadows "
                f"'objects = {manager_cls}()' declared on {base.__name__}, because "
                f"SnapModel comes first in the MRO. {model.__name__}.objects, the "
                "generated admin and the API use the unfiltered EsManager.",
                hint=f"Declare the manager on {model.__name__} itself (or on an "
                "abstract base listed before SnapModel), e.g. "
                f"'class {model.__name__}Manager({manager_cls}, EsManager): pass' and "
                f"'objects = {model.__name__}Manager()' to keep both behaviours. If the "
                "plain EsManager is really what you want, add 'snapadmin.E027' to "
                "SILENCED_SYSTEM_CHECKS.",
                obj=model,
                id="snapadmin.E027",
            )
        )
    return errors


#: Destination settings whose presence says "this project means to back up".
_BACKUP_INTENT_SETTINGS = (
    "SNAPADMIN_BACKUP_NETWORK_DIR",
    "SNAPADMIN_BACKUP_FTP_HOST",
    "SNAPADMIN_BACKUP_SFTP_HOST",
    "SNAPADMIN_BACKUP_S3_BUCKET",
    "SNAPADMIN_BACKUP_AGE_RECIPIENTS",
)


def check_backup_configured_but_disabled(app_configs, **kwargs) -> list[CheckMessage]:
    """Warn: backups look configured, but ``SNAPADMIN_BACKUP_ENABLED`` is off.

    Every other backup check opens with "backups disabled → nothing to say",
    which is right for a project that never set anything — and exactly wrong
    for one with a Beat entry, destinations and AGE recipients in place: its
    nightly run ends in ``disabled`` and ``manage.py check`` stays silent
    (#EXT2c). The switch defaults to off, so forgetting it is the easy mistake.
    """
    config = _backup_config_for_checks()
    if config is not None and config.enabled:
        return []
    beat_schedule = getattr(settings, "CELERY_BEAT_SCHEDULE", None) or {}
    scheduled = any(
        isinstance(entry, dict) and entry.get("task") == "snapadmin.run_db_backups"
        for entry in beat_schedule.values()
    )
    configured = [name for name in _BACKUP_INTENT_SETTINGS if get_setting(name, None)]
    if not scheduled and not configured:
        return []
    evidence = (
        ["a 'snapadmin.run_db_backups' Celery Beat entry"] if scheduled else []
    ) + configured
    return [
        Warning(
            "SNAPADMIN_BACKUP_ENABLED is off, but backups are configured "
            f"({_format_labels(evidence)}) — every run ends as 'disabled' and nothing is stored.",
            hint="Set SNAPADMIN_BACKUP_ENABLED = True to take backups. If they are off on "
            "purpose (a staging copy of production settings), remove the Beat entry, or "
            "add 'snapadmin.W023' to SILENCED_SYSTEM_CHECKS.",
            id="snapadmin.W023",
        )
    ]


def check_backup_env_file_present(app_configs, **kwargs) -> list[CheckMessage]:
    """Warn: ``env`` is in ``SNAPADMIN_BACKUP_INCLUDE`` but there is no file to bundle.

    ``create_env_bundle`` skips a missing ``.env`` with one log line, so the
    backup reports success without the part the project asked for (#EXT2c).
    Only while backups are enabled — ``snapadmin.W023`` speaks for the rest.
    """
    config = _backup_config_for_checks()
    if config is None:
        return []  # snapadmin.E029 reports the setting int() cannot read
    if not config.enabled or "env" not in config.include:
        return []
    if not config.env_file:
        problem = "SNAPADMIN_BACKUP_ENV_FILE is not set"
    elif not os.path.isfile(config.env_file):
        problem = f"SNAPADMIN_BACKUP_ENV_FILE = {config.env_file!r} is not a file"
    else:
        return []
    return [
        Warning(
            f"SNAPADMIN_BACKUP_INCLUDE names 'env', but {problem} — every backup skips "
            "the env part and still reports success.",
            hint="Point SNAPADMIN_BACKUP_ENV_FILE at the .env file to bundle, or remove "
            "'env' from SNAPADMIN_BACKUP_INCLUDE.",
            id="snapadmin.W024",
        )
    ]


def _guarded_sides(model) -> set[str]:
    """The sides (``read``, ``write``) some field of ``model`` has a permission guard on."""
    from snapadmin.masking import _field_rules

    rules = _field_rules(model)
    if not isinstance(rules, dict):
        return set()
    return {
        side
        for rule in rules.values()
        if isinstance(rule, dict)
        for side, permission in rule.items()
        if permission
    }


def _declared_inlines() -> list[type]:
    """Every inline a check can see: each admin's ``inlines`` and the registered ones."""
    from django.contrib.admin.sites import all_sites

    found: list[type] = []
    for site in all_sites:
        for model_admin in getattr(site, "_registry", {}).values():
            found.extend(getattr(model_admin, "inlines", None) or ())
    for inlines in inline_registrations().values():
        found.extend(inlines)
    return found


def _registration_problem(model: type[models.Model], inline: type) -> str:
    """Why ``inline`` cannot sit on ``model``'s change form; empty when it can."""
    child = getattr(inline, "model", None)
    if child is None:
        return "it names no model"
    if getattr(inline, "ct_field", None):
        return ""  # a generic inline hangs on the content type, not on a foreign key
    try:
        _get_foreign_key(model, child, fk_name=getattr(inline, "fk_name", None))
    except ValueError as exc:
        return str(exc).rstrip(".")
    return ""


def check_registered_inlines(app_configs, **kwargs) -> list[CheckMessage]:
    """``snapadmin.E045`` / ``W056``: a ``register_inline()`` that cannot work, or
    one no admin will show."""
    from django.contrib.admin.sites import all_sites

    from snapadmin.models import SnapSaveMixin

    found: list[CheckMessage] = []
    for label, inlines in sorted(inline_registrations().items()):
        names = _format_labels([f"{i.__module__}.{i.__qualname__}" for i in inlines])
        try:
            model = apps.get_model(label)
        except LookupError:
            found.append(
                Error(
                    f"register_inline() names {label!r}, which is not an installed model "
                    f"({names}).",
                    hint='Name the target as "app_label.Model" of an app in INSTALLED_APPS.',
                    id="snapadmin.E045",
                )
            )
            continue
        for inline in inlines:
            problem = _registration_problem(model, inline)
            if problem:
                found.append(
                    Error(
                        f"{inline.__module__}.{inline.__qualname__} is registered for "
                        f"{model._meta.label}, but {problem}.",
                        hint="Give the inline's model a ForeignKey to the target and set "
                        "fk_name when it has several.",
                        id="snapadmin.E045",
                    )
                )
        admins = [s._registry[model] for s in all_sites if model in getattr(s, "_registry", {})]
        if not admins or not all(isinstance(a, SnapSaveMixin) for a in admins):
            found.append(
                Warning(
                    f"register_inline() for {model._meta.label} has no effect on "
                    f"{'any admin' if not admins else 'a hand-written admin'} ({names}).",
                    hint="Register an admin for the model, with "
                    "snapadmin.models.SnapSaveMixin among its bases.",
                    id="snapadmin.W056",
                )
            )
    return found


def check_save_rows_is_called(app_configs, **kwargs) -> list[CheckMessage]:
    """``snapadmin.W057``: an inline defines ``save_rows`` but its admin lacks
    ``SnapSaveMixin``, so Django saves the rows through the ORM."""
    from django.contrib.admin.sites import all_sites

    from snapadmin.models import SnapSaveMixin

    offenders = sorted(
        {
            f"{inline.__module__}.{inline.__qualname__} ({model._meta.label})"
            for site in all_sites
            for model, model_admin in getattr(site, "_registry", {}).items()
            if not isinstance(model_admin, SnapSaveMixin)
            for inline in getattr(model_admin, "inlines", None) or ()
            if hasattr(inline, "save_rows")
        }
    )
    if not offenders:
        return []
    return [
        Warning(
            f"{_format_labels(offenders)}: save_rows() is never called, because the admin "
            "lacks SnapSaveMixin — the rows are saved through the ORM.",
            hint="Add snapadmin.models.SnapSaveMixin as a base of that ModelAdmin.",
            id="snapadmin.W057",
        )
    ]


def check_inlines_use_field_guards(app_configs, **kwargs) -> list[CheckMessage]:
    """``snapadmin.W045``: an inline edits a model with masked or read-guarded
    fields without the guard, so the parent's form shows them raw.

    Reads each admin's ``inlines`` on every ``AdminSite`` and those added with
    :func:`snapadmin.admin.register_inline`; an inline returned only by a dynamic
    ``get_inlines()`` cannot be seen.
    """
    from snapadmin.masking import _HiddenFieldsAdminMixin, get_masked_fields

    offenders: set[str] = set()
    for inline in _declared_inlines():
        model = getattr(inline, "model", None)
        if model is None or issubclass(inline, _HiddenFieldsAdminMixin):
            continue
        masked = get_masked_fields(model._meta.app_label, str(model._meta.model_name))
        if masked or "read" in _guarded_sides(model):
            offenders.add(f"{inline.__module__}.{inline.__qualname__} ({model._meta.label})")
    if not offenders:
        return []
    return [
        Warning(
            f"{_format_labels(sorted(offenders))}: an inline of a model with masked or "
            "read-guarded fields has no field guard — the parent's change form shows "
            "those values.",
            hint="Add snapadmin.admin.SnapGuardedInlineMixin as the first base of the inline, "
            "or derive it from SnapTabularInline / SnapStackedInline.",
            id="snapadmin.W045",
        )
    ]


def check_masked_models_use_masking_admin(app_configs, **kwargs) -> list[CheckMessage]:
    """Warn: a model with masked or guarded fields is served by an admin that does neither.

    Masking lives in :class:`~snapadmin.models.PIIMaskingAdminMixin`, which
    only generated admins get automatically. A hand-written ``ModelAdmin`` —
    unavoidable for e.g. a custom user model — shows the raw values of every
    field ``SNAPADMIN_MASKED_FIELDS`` / ``SNAPADMIN_MASKING_RULES`` names, and
    every encrypted field, with nothing to say so (#EXT2g). Checked on every
    ``AdminSite`` the project instantiated, not only the default one.
    ``api_field_permissions`` guards live in the same mixin, so they count too.
    """
    from django.contrib.admin.sites import all_sites

    from snapadmin.masking import get_masked_fields
    from snapadmin.models import PIIMaskingAdminMixin

    offenders: list[str] = []
    for model in apps.get_models():
        admins = [
            site._registry[model] for site in all_sites if model in getattr(site, "_registry", {})
        ]
        if not admins or all(isinstance(a, PIIMaskingAdminMixin) for a in admins):
            continue
        masked = get_masked_fields(model._meta.app_label, str(model._meta.model_name))
        if masked or _guarded_sides(model) & {"read", "write"}:
            offenders.append(model._meta.label)
    if not offenders:
        return []
    return [
        Warning(
            "Masked fields or api_field_permissions guards are configured for "
            f"{_format_labels(sorted(offenders))}, but the ModelAdmin serving it is "
            "hand-written without PIIMaskingAdminMixin — the admin shows those values "
            "unmasked and ignores the guards.",
            hint="Add snapadmin.models.PIIMaskingAdminMixin as the first base of that "
            "ModelAdmin (class UserAdmin(PIIMaskingAdminMixin, BaseUserAdmin)).",
            id="snapadmin.W025",
        )
    ]


# snapadmin.W026 ("admin_sections is set but has no effect") retired in 0.1.0b12
# (#V1a): the attribute is removed, and a model still setting it is E032. Never
# reuse this id.


def check_admin_sections_removed(app_configs, **kwargs) -> list[CheckMessage]:
    """Error: a model sets ``admin_sections``, removed in 0.1.0b12.

    Nothing ever read it, so a project that sets it believes it configured
    something; dropping it without a word would leave that belief in place.
    """
    labels = sorted(
        model._meta.label
        for model in apps.get_models()
        if is_registered(model) and getattr(model, "admin_sections", None)
    )
    if not labels:
        return []
    return [
        Error(
            f"admin_sections is set on {_format_labels(labels)}, but the attribute was "
            "removed in 0.1.0b12 and has no effect.",
            hint="Delete it. Group form fields with the per-field 'tab' and 'row' options, "
            "or pass 'fieldsets' through admin_overrides.",
            id="snapadmin.E032",
        )
    ]


# ─────────────────────────────────────────────────────────────────────────────
# Setting values SnapAdmin can never use (#EXT3f)
#
# A value that only fails where it is used fails late and far from its cause:
# SNAPADMIN_THROTTLE_USER = "" (an unset environment variable) answered 500 on
# every throttled request, and an int() over "" crashes a backup run or a list
# endpoint. These checks move each of those to manage.py check.
# ─────────────────────────────────────────────────────────────────────────────

#: Every SNAPADMIN_* setting the package reads through int() or float(). The
#: ``tests/test_settings_validation.py`` ast scan fails when a coerced setting is
#: missing here, so a new one cannot skip validation.
_NUMERIC_SETTINGS: dict[str, type] = {
    "SNAPADMIN_API_MAX_PAGE_SIZE": int,
    "SNAPADMIN_API_PAGE_SIZE": int,
    "SNAPADMIN_API_TOKEN_TOUCH_INTERVAL": int,
    "SNAPADMIN_AUDIT_RETENTION_DAYS": int,
    "SNAPADMIN_HISTORY_RETENTION_DAYS": int,
    "SNAPADMIN_BACKUP_FTP_PORT": int,
    "SNAPADMIN_BACKUP_KEEP": int,
    "SNAPADMIN_BACKUP_KEEP_DAILY": int,
    "SNAPADMIN_BACKUP_KEEP_MONTHLY": int,
    "SNAPADMIN_BACKUP_KEEP_WEEKLY": int,
    "SNAPADMIN_BACKUP_LOCAL_EVERY_HOURS": int,
    "SNAPADMIN_BACKUP_MEDIA_SIZE_WARNING_BYTES": int,
    "SNAPADMIN_BACKUP_NETWORK_EVERY_HOURS": int,
    "SNAPADMIN_BACKUP_REMOTE_EVERY_HOURS": int,
    "SNAPADMIN_BACKUP_S3_EVERY_HOURS": int,
    "SNAPADMIN_BACKUP_SFTP_EVERY_HOURS": int,
    "SNAPADMIN_BACKUP_SFTP_PORT": int,
    "SNAPADMIN_ERROR_ALERT_COOLDOWN_MINUTES": int,
    "SNAPADMIN_ERROR_ALERT_THRESHOLD": int,
    "SNAPADMIN_ERROR_ALERT_WINDOW_MINUTES": int,
    "SNAPADMIN_ERROR_DIGEST_MAX_GROUPS": int,
    "SNAPADMIN_ERROR_RETENTION_DAYS": int,
    "SNAPADMIN_ESTIMATED_COUNT_THRESHOLD": int,
    "SNAPADMIN_EXPORT_CHUNK_SIZE": int,
    "SNAPADMIN_EXPORT_LIMIT_MAX": int,
    "SNAPADMIN_EXPORT_MAX_ROWS": int,
    "SNAPADMIN_FETCH_BY_MAX_VALUES": int,
    "SNAPADMIN_HEALTH_ALERT_COOLDOWN_MINUTES": int,
    "SNAPADMIN_HEARTBEAT_MAX_BACKUP_AGE_HOURS": float,
    "SNAPADMIN_HEARTBEAT_TIMEOUT": float,
    "SNAPADMIN_IMPORT_CHUNK_SIZE": int,
    "SNAPADMIN_RESTORE_SNAPSHOT_KEEP": int,
    "SNAPADMIN_ALERT_WEBHOOK_TIMEOUT": float,
}

#: DRF's own rate grammar: ``<count>/<period>``, the period read by its first
#: letter (s, m, h, d).
_RATE_RE = re.compile(r"^\s*\d+\s*/\s*[smhd]")


def _number_problem(value: object, kind: type) -> bool:
    """Whether the call site's ``int()``/``float()`` would raise on ``value`` —
    ``None`` and real numbers aside, which the call sites handle."""
    if value is None or isinstance(value, (bool, int, float)):
        return False
    try:
        kind(str(value).strip())
    except ValueError:
        return True
    return False


def _clock_problem(value: object) -> bool:
    """Whether ``SNAPADMIN_LIMITS_CLOCK`` is neither unset, a callable nor a path to one."""
    if isinstance(value, str):
        try:
            value = import_string(value)
        except ImportError:
            return True
    return value is not None and not callable(value)


def _bind_hook_problem(value: object) -> str:
    """Why ``SNAPADMIN_TENANT_BIND_HOOK`` can never be called, or ``""``."""
    if not value:
        return ""  # unset: nothing is installed
    if isinstance(value, str):
        try:
            value = import_string(value)
        except Exception as exc:  # a module may raise anything while importing
            return f"cannot be imported ({type(exc).__name__})"
    if not callable(value):
        return "is not callable"
    if inspect.iscoroutinefunction(value) or inspect.iscoroutinefunction(
        vars(type(value)).get("__call__")
    ):
        return "is async, so it would never run"
    try:
        inspect.signature(value).bind(None, None)
    except TypeError:
        return "does not accept (tenant, connection)"
    except ValueError:  # a builtin without a signature: nothing to check
        pass
    return ""


def _token_tenant_resolver_problem(value: object) -> str:
    """Why ``SNAPADMIN_TOKEN_TENANT_RESOLVER`` can never be called, or ``""``."""
    if not value:
        return ""  # unset: every tenant-bound token is refused
    if isinstance(value, str):
        try:
            value = import_string(value)
        except Exception as exc:  # a module may raise anything while importing
            return f"cannot be imported ({type(exc).__name__})"
    if not callable(value):
        return "is not callable"
    if inspect.iscoroutinefunction(value) or inspect.iscoroutinefunction(
        vars(type(value)).get("__call__")
    ):
        return "is async, so no tenant would ever be accepted"
    try:
        inspect.signature(value).bind(None, "")
    except TypeError:
        return "does not accept (user, tenant_id)"
    except ValueError:  # a builtin without a signature: nothing to check
        pass
    return ""


def _heartbeat_url_problem(value: object) -> bool:
    """Whether ``SNAPADMIN_HEARTBEAT_URL`` is set to something no ping can reach."""
    if value is None or value == "":
        return False  # off
    if not isinstance(value, str):
        return True
    try:
        parts = urlparse(value)
        parts.port  # noqa: B018 - raises ValueError on a port that is not a number
    except ValueError:
        return True
    return parts.scheme not in ("http", "https") or not parts.hostname


def _ip_resolver_problem(value: object) -> str:
    """Why ``SNAPADMIN_CLIENT_IP_RESOLVER`` can never name an address, or ``""``."""
    if not value:
        return ""  # unset: REMOTE_ADDR
    if isinstance(value, str):
        try:
            value = import_string(value)
        except Exception as exc:  # a module may raise anything while importing
            return f"cannot be imported ({type(exc).__name__})"
    if not callable(value):
        return "is not callable"
    if inspect.iscoroutinefunction(value):
        return "is async, so it would never run"
    return ""


def _login_setting_errors() -> list[CheckMessage]:
    errors: list[CheckMessage] = []
    limits = get_setting("SNAPADMIN_LOGIN_LIMITS", None)
    problem = "" if limits is None else _login_limits_problem(limits)
    if not problem and limits is not None:
        unknown = sorted(repr(key) for key in limits if key not in DEFAULT_LOGIN_LIMITS)
        if unknown:
            problem = f"has unknown keys: {', '.join(unknown)}"
    if problem:
        errors.append(
            Error(
                f"SNAPADMIN_LOGIN_LIMITS {problem} — the limit you meant does not apply, "
                "or every guarded login fails.",
                hint="Map 'account_ip', 'account' and 'ip' to {period_seconds: count}, or to "
                "None to switch that counter off.",
                id="snapadmin.E029",
            )
        )
    source = get_setting("SNAPADMIN_ALERT_SOURCE_NAME", "")
    if source is not None and not isinstance(source, str):
        errors.append(
            Error(
                f"SNAPADMIN_ALERT_SOURCE_NAME is {type(source).__name__}, not a string — "
                "alerts would not name their source.",
                hint='Set it to a short name such as "prod-eu", or leave it "".',
                id="snapadmin.E029",
            )
        )
    problem = _ip_resolver_problem(get_setting("SNAPADMIN_CLIENT_IP_RESOLVER", None))
    if problem:
        errors.append(
            Error(
                f"SNAPADMIN_CLIENT_IP_RESOLVER {problem} — guarded logins would fail or lose "
                "their per-address limits.",
                hint="Set a callable resolver(request) returning the client address, its "
                "dotted path, or leave it unset.",
                id="snapadmin.E029",
            )
        )
    return errors


def check_setting_values(app_configs, **kwargs) -> list[CheckMessage]:
    """``snapadmin.E029``: a numeric setting ``int()`` cannot read, a throttle
    rate DRF cannot parse, a limits clock, tenant bind hook or client IP resolver that
    cannot be called, malformed login limits, a heartbeat URL that is none, or a
    ``SNAPADMIN_TENANT_MODEL`` that names no model — all would otherwise fail at
    use time (or silently do nothing), far from their cause."""
    errors: list[CheckMessage] = _login_setting_errors()
    if _heartbeat_url_problem(get_setting("SNAPADMIN_HEARTBEAT_URL", None)):
        errors.append(
            Error(  # the value is a secret: never print it
                "SNAPADMIN_HEARTBEAT_URL is not an http(s) URL with a host — every "
                "heartbeat would fail.",
                hint="Set the monitor's ping URL (http:// or https://), or leave it unset.",
                id="snapadmin.E029",
            )
        )
    clock = get_setting("SNAPADMIN_LIMITS_CLOCK", None)
    if _clock_problem(clock):
        errors.append(
            Error(
                f"SNAPADMIN_LIMITS_CLOCK is {clock!r}, which is not a callable — every "
                "snapadmin.limits.reserve() with a window would fail.",
                hint="Set a callable returning epoch seconds, its dotted path, or leave it unset.",
                id="snapadmin.E029",
            )
        )
    problem = _bind_hook_problem(get_setting("SNAPADMIN_TENANT_BIND_HOOK", None))
    if problem:
        errors.append(
            Error(
                f"SNAPADMIN_TENANT_BIND_HOOK {problem} — every database query would fail, "
                "or the database would never be told the tenant.",
                hint="Set a callable hook(tenant, connection), its dotted path, or leave it unset.",
                id="snapadmin.E029",
            )
        )
    problem = _token_tenant_resolver_problem(get_setting("SNAPADMIN_TOKEN_TENANT_RESOLVER", None))
    if problem:
        errors.append(
            Error(
                f"SNAPADMIN_TOKEN_TENANT_RESOLVER {problem} — requests with a tenant-bound "
                "API token would fail.",
                hint="Set a callable resolver(user, tenant_id), its dotted path, or leave it "
                "unset.",
                id="snapadmin.E029",
            )
        )
    try:
        _tenant_model()
    except (LookupError, ValueError):
        errors.append(
            Error(
                f"SNAPADMIN_TENANT_MODEL is {get_setting('SNAPADMIN_TENANT_MODEL', None)!r}, "
                "which names no installed model — snapadmin.W040 cannot look for unscoped models.",
                hint="Write 'app_label.ModelName', or leave it unset to switch the check off.",
                id="snapadmin.E029",
            )
        )
    for name, kind in sorted(_NUMERIC_SETTINGS.items()):
        value = get_setting(name, None)
        if _number_problem(value, kind):
            errors.append(
                Error(
                    f"{name} is {value!r}, which is not a number — SnapAdmin cannot use it: "
                    "most code paths that read it fail when they run, the rest fall back to "
                    "the default without saying so.",
                    hint=f"Set {name} to a number, or leave it unset for the default. An unset "
                    "environment variable read with os.getenv() arrives here as an empty string.",
                    id="snapadmin.E029",
                )
            )
    for name in sorted(conf._THROTTLE_SETTINGS):
        value = get_setting(name, None)
        malformed_text = isinstance(value, str) and value.strip() and not _RATE_RE.match(value)
        if malformed_text or (value is not None and not isinstance(value, str)):
            errors.append(
                Error(
                    f"{name} is {value!r}, which is not a rate — every throttled API request "
                    "would answer 500.",
                    hint="Write <count>/<period> with the period second, minute, hour or day "
                    "(e.g. '600/min'), or None to switch the throttle off.",
                    id="snapadmin.E029",
                )
            )
    return errors


def check_throttle_rates(app_configs, **kwargs) -> list[CheckMessage]:
    """``W029``: a blank throttle rate (it falls back); ``W028``: a DRF
    ``user``/``anon`` rate that differs from what SnapAdmin's endpoints enforce."""
    drf_config = getattr(settings, "REST_FRAMEWORK", {}) or {}
    drf_rates = drf_config.get("DEFAULT_THROTTLE_RATES") or {}
    warnings: list[CheckMessage] = []
    for name, (scope, _default) in sorted(conf._THROTTLE_SETTINGS.items()):
        effective = conf._resolve_throttle_rate(name, drf_rates)
        configured = get_setting(name, None)
        if isinstance(configured, str) and not configured.strip():
            warnings.append(
                Warning(
                    f"{name} is blank, so SnapAdmin's endpoints use {effective!r} instead.",
                    hint="Set a rate, or None to switch the throttle off. A blank value is "
                    "what an unset environment variable becomes — it does not disable anything.",
                    id="snapadmin.W029",
                )
            )
        drf_scope = scope.removeprefix("snapadmin_")
        drf_rate = drf_rates.get(drf_scope)
        if drf_rate and drf_rate != effective:
            warnings.append(
                Warning(
                    f"REST_FRAMEWORK['DEFAULT_THROTTLE_RATES'][{drf_scope!r}] is {drf_rate!r}, but "
                    f"SnapAdmin's API endpoints enforce {effective!r} — that DRF rate applies to "
                    "your own views only.",
                    hint=f"Set {name} = {drf_rate!r} (or DEFAULT_THROTTLE_RATES[{scope!r}]) to "
                    "apply it to SnapAdmin's endpoints too.",
                    id="snapadmin.W028",
                )
            )
    return warnings


#: Removed from Django 5.1 and ignored without a word since.
_REMOVED_STORAGE_SETTINGS = ("DEFAULT_FILE_STORAGE", "STATICFILES_STORAGE")


def check_removed_storage_settings(app_configs, **kwargs) -> list[CheckMessage]:
    """``snapadmin.W030``: a storage setting Django no longer reads.

    SnapAdmin's file features — retention file deletion, file cleanup, exports,
    media backups — use ``STORAGES["default"]``. A project still configuring the
    old name runs them against a storage it did not choose; the test settings of
    this very project did, for a year.
    """
    return [
        Warning(
            f"{name} is set, but Django removed it in 5.1 and ignores it — SnapAdmin's file "
            "features use STORAGES instead.",
            hint="Move the backend into STORAGES['default'] (or ['staticfiles']) and delete "
            f"{name}.",
            id="snapadmin.W030",
        )
        for name in _REMOVED_STORAGE_SETTINGS
        if hasattr(settings, name)
    ]


def check_builtin_admins_registered(app_configs, **kwargs) -> list[CheckMessage]:
    """``snapadmin.W031``: the error monitor records errors no admin page shows.

    The built-in admins used to be reachable only through
    ``SnapModel.register_all_admins()``; a project without SnapModels never calls
    it, so ``SnapErrorMonitorMiddleware`` filled a table nobody could open (#EXT3i).
    """
    middleware = getattr(settings, "MIDDLEWARE", None) or []
    if "snapadmin.middleware.SnapErrorMonitorMiddleware" not in middleware:
        return []
    if not get_setting("SNAPADMIN_ERROR_MONITOR_ENABLED", True):
        return []
    from django.contrib import admin as django_admin

    from snapadmin.models import ErrorEvent

    if django_admin.site.is_registered(ErrorEvent):
        return []
    return [
        Warning(
            "SnapErrorMonitorMiddleware records errors, but no admin page shows them — "
            "ErrorEvent is not registered on admin.site.",
            hint="Call snapadmin.admin.register_builtin_admins() from one of your admin.py "
            "files (SnapModel.register_all_admins() does it for you).",
            id="snapadmin.W031",
        )
    ]


def check_startup_report_setting(app_configs, **kwargs) -> list[CheckMessage]:
    """Warn: ``SNAPADMIN_STARTUP_REPORT`` is not ``"auto"``, ``True`` or ``False``.

    Any other value is read as ``"auto"`` (#DX1) — a project that wrote ``"on"``
    meaning "always" would otherwise get the development-only default and never
    learn why its staging logs stay silent.
    """
    value = get_setting("SNAPADMIN_STARTUP_REPORT", "auto")
    if value is True or value is False or value == "auto":
        return []
    return [
        Warning(
            f"SNAPADMIN_STARTUP_REPORT = {value!r} is not one of \"auto\", True, False; "
            "it is treated as \"auto\" (the report prints for runserver under DEBUG only).",
            hint='Set "auto" (the default), True (every process) or False (never).',
            id="snapadmin.W027",
        )
    ]


def check_export_dir_exposed(app_configs, **kwargs) -> list[CheckMessage]:
    """``snapadmin.W039``: export files are written where the web serves them.

    An export holds a model's rows; under ``MEDIA_ROOT`` or ``STATIC_ROOT`` a
    server publishing that directory hands them to anyone who knows the URL,
    past the download endpoint's permission check. Symlinks are resolved.
    """
    from snapadmin.exporting import _effective_export_dir, export_enabled

    if not export_enabled():
        return []
    export_path = os.path.realpath(_effective_export_dir())
    for name in ("MEDIA_ROOT", "STATIC_ROOT"):
        root = getattr(settings, name, None)
        if not root:
            continue
        served = os.path.realpath(str(root))
        if Path(export_path).is_relative_to(served):
            return [
                Warning(
                    f"The export directory {export_path} is inside {name}: export files "
                    "can be downloaded by URL without a permission check.",
                    hint="Set SNAPADMIN_EXPORT_DIR to a private directory outside MEDIA_ROOT "
                    "and STATIC_ROOT, and move or delete the files already there.",
                    id="snapadmin.W039",
                )
            ]
    return []


def check_api_throttle_classes(app_configs, **kwargs):
    """``snapadmin.E037``: an entry of ``SNAPADMIN_API_THROTTLE_CLASSES`` cannot throttle."""
    configured = get_setting("SNAPADMIN_API_THROTTLE_CLASSES", None) or []
    if not configured:
        return []
    try:
        from rest_framework.throttling import BaseThrottle

        from snapadmin.api.throttling import SnapLimitThrottle
    except ImportError:  # no REST framework: nothing serves the API
        return []

    def problem(entry: object) -> str:
        try:
            throttle = import_string(entry) if isinstance(entry, str) else entry
        except ImportError as exc:
            return f"cannot be imported: {exc}"
        if not (isinstance(throttle, type) and issubclass(throttle, BaseThrottle)):
            return "is not a BaseThrottle subclass"
        if (
            issubclass(throttle, SnapLimitThrottle)
            and throttle.windows is None
            and throttle.limit_windows is SnapLimitThrottle.limit_windows
        ):
            return "sets no windows and does not override limit_windows()"
        return ""

    if not isinstance(configured, (list, tuple)):
        found = [f"SNAPADMIN_API_THROTTLE_CLASSES must be a list, not {configured!r}."]
    else:
        found = [
            f"SNAPADMIN_API_THROTTLE_CLASSES entry {entry!r} {reason}."
            for entry in configured
            if (reason := problem(entry))
        ]
    return [Error(message, id="snapadmin.E037") for message in found]


_EXPORT_SOURCE_KEYS = frozenset({"factory", "model", "permission", "label", "admin", "masks_pii"})


def _export_factory_problem(factory: object) -> str:
    try:
        loaded = import_string(factory) if isinstance(factory, str) else factory
    except ImportError as exc:
        return f"has a factory that cannot be imported: {exc}"
    return "" if callable(loaded) else "has a factory that is not callable"


def check_export_sources(app_configs, **kwargs) -> list[CheckMessage]:
    """``snapadmin.E038``: a dict entry of ``SNAPADMIN_EXPORT_SOURCES`` is unusable.

    Plain (factory-only) entries are not checked: they cannot be started over the
    web, and a broken one fails its job.
    """
    registry = get_setting("SNAPADMIN_EXPORT_SOURCES", None) or {}
    if not isinstance(registry, dict):
        return [Error("SNAPADMIN_EXPORT_SOURCES must be a dict.", id="snapadmin.E038")]

    def problems(name: object, entry: dict) -> Iterator[str]:
        # SnapExportJob.source holds 64 characters.
        if len(str(name)) > 64:
            yield "has a name longer than 64 characters"
        for key in sorted(map(str, set(entry) - _EXPORT_SOURCE_KEYS)):
            yield f"has the unknown key {key!r}"
        for key in ("factory", "model", "permission"):
            if not entry.get(key):
                yield f"has no {key!r}"
        for key in ("admin", "masks_pii"):
            if not isinstance(entry.get(key, False), bool):
                yield f"needs True or False for {key!r}"
        if entry.get("factory") and (problem := _export_factory_problem(entry["factory"])):
            yield problem
        model = entry.get("model")
        if model:
            try:
                apps.get_model(model)
            except (LookupError, ValueError, AttributeError):
                yield f"names the unknown model {model!r}"
        permission = entry.get("permission")
        if permission and not re.fullmatch(r"\w+\.\w+", str(permission)):
            yield f"needs 'app_label.codename' as its permission, not {permission!r}"

    return [
        Error(f"SNAPADMIN_EXPORT_SOURCES[{name!r}] {problem}.", id="snapadmin.E038")
        for name, entry in registry.items()
        if isinstance(entry, dict)
        for problem in problems(name, entry)
    ]


# ── Object history (snapadmin.history) ────────────────────────────────────────


def check_history_configuration(app_configs, **kwargs) -> list[CheckMessage]:
    """``snapadmin.E043``: a ``track_history`` declaration that cannot be applied."""
    from snapadmin.history import configuration_problems

    return [
        Error(
            f"{model._meta.label}: {problem}",
            hint="History is not recorded for this model until this is fixed.",
            obj=model,
            id="snapadmin.E043",
        )
        for model in apps.get_models()
        if is_registered(model)
        for problem in configuration_problems(model)
    ]


def check_history_middleware(app_configs, **kwargs) -> list[CheckMessage]:
    """``snapadmin.W058``: history is tracked but no version can name its actor."""
    from snapadmin.history import SnapHistoryMiddleware, tracked_models

    if not tracked_models():
        return []
    for path in getattr(settings, "MIDDLEWARE", None) or []:
        try:
            middleware = import_string(path)
        except ImportError:
            logger.warning("middleware_not_importable", path=path)
            continue
        if isinstance(middleware, type) and issubclass(middleware, SnapHistoryMiddleware):
            return []
    return [
        Warning(
            "A model has track_history, but SnapHistoryMiddleware is not installed, so "
            "versions written during a request name no actor.",
            hint='Add "snapadmin.history.SnapHistoryMiddleware" to MIDDLEWARE, after '
            "authentication.",
            id="snapadmin.W058",
        )
    ]


def check_history_subject_path(app_configs, **kwargs) -> list[CheckMessage]:
    """``snapadmin.W059``: a subject request may not reach all of a tracked model's
    history: its ``subject_path`` crosses a to-many relation, or leads to a
    data-subject model that is not tracked itself."""
    from snapadmin.history import tracked_model, tracked_models

    messages: list[CheckMessage] = []
    for model in tracked_models().values():
        path = get_model_meta(model, "subject_path", None)
        current = model
        for part in (path or "").split("__"):
            try:
                field = current._meta.get_field(part)
            except FieldDoesNotExist:
                break
            if field.many_to_many or field.one_to_many:
                messages.append(
                    Warning(
                        f"{model._meta.label}: subject_path {path!r} crosses a to-many "
                        "relation, so a subject request may not find the history of deleted "
                        "rows.",
                        obj=model,
                        id="snapadmin.W059",
                    )
                )
                break
            if not field.is_relation or field.related_model is None:
                break
            current = field.related_model
        if (
            current is not model
            and is_registered(current)
            and get_model_meta(current, "is_data_subject", False)
            and tracked_model(current) is None
        ):
            messages.append(
                Warning(
                    f"{model._meta.label}: subject_path {path!r} leads to "
                    f"{current._meta.label}, which has no track_history: after its "
                    "identifier changes, a subject request cannot find the history of "
                    "rows deleted before.",
                    hint=f"Set track_history on {current._meta.label}.",
                    obj=model,
                    id="snapadmin.W059",
                )
            )
    return messages


def check_reports(app_configs, **kwargs) -> list[CheckMessage]:
    """``snapadmin.E044``: a ``snap_reports`` declaration that cannot be run."""
    from snapadmin.reports import configuration_problems

    return [
        Error(
            f"{model._meta.label}: {problem}",
            hint="A broken report is neither listed nor served.",
            obj=model,
            id="snapadmin.E044",
        )
        for model in apps.get_models()
        if is_registered(model)
        for problem in configuration_problems(model)
    ]


ALL_CHECKS = [
    check_export_sources,
    check_api_throttle_classes,
    check_analytics_db_alias,
    check_masked_fields,
    check_masking_rules,
    check_nested_apps,
    check_nesting_active_site,
    check_sso_providers,
    check_api_write_fields,
    check_api_read_only,
    check_backup_age_recipients,
    check_backup_env_requires_encryption,
    check_backup_offsite_requires_encryption,
    check_backup_s3_configuration,
    check_backup_sftp_dir,
    check_backup_schedule_cadence,
    check_retention_purge_scheduled,
    check_heartbeat_scheduled,
    check_login_guard_proxy,
    check_login_guard_installed,
    check_plain_model_retention,
    check_snap_action_read_only_conflict,
    check_subject_paths,
    check_fetch_by_max_values,
    check_unfold_theme,
    check_snapadmin_profile,
    check_snapadmin_profile_contradiction,
    check_api_extras_installed,
    check_empty_admin_forms,
    check_admin_read_only,
    check_plain_model_admin_keywords,
    check_tenant_scoping,
    check_sharding_config,
    check_sharding_strategy,
    check_sharding_ranges,
    check_encryption_keys,
    check_encryption_key_file,
    check_encryption_required,
    check_encrypted_field_usage,
    check_encrypted_fields_not_indexed,
    check_es_mapping_present,
    check_es_mirror_models,
    check_search_backend,
    check_extra_settings_admin_app,
    check_snap_model_manager_shadowing,
    check_backup_configured_but_disabled,
    check_backup_env_file_present,
    check_masked_models_use_masking_admin,
    check_inlines_use_field_guards,
    check_admin_sections_removed,
    check_startup_report_setting,
    check_setting_values,
    check_throttle_rates,
    check_removed_storage_settings,
    check_builtin_admins_registered,
    check_snap_field_nullability,
    check_snap_model_retention,
    check_tenant_model_scoping,
    check_masking_pending_apps,
    check_pii_access_check,
    check_backup_retention,
    check_export_dir_exposed,
    check_registered_inlines,
    check_save_rows_is_called,
    check_reports,
]


def register_checks():
    """Register every SnapAdmin check (idempotent — safe to call from ready())."""
    from django.core.checks import register

    for check in ALL_CHECKS:
        register(check)
