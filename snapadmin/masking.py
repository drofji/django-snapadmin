"""
snapadmin/masking.py

PII data masking.

Obfuscates sensitive fields (emails, phone numbers, IDs, …) in both the admin
and the auto-generated REST API. Which fields are sensitive is declared once, in
settings::

    SNAPADMIN_MASKED_FIELDS = {
        "users.UserModel": ["email", "phone_number"],
        "customers.Profile": ["passport_number", "billing_address"],
    }

*How* a field is obfuscated is the built-in, type-driven masker by default. A
second, optional setting overrides that per field — a regex rewrite, a constant
redaction, and/or the permission that unlocks this one field::

    SNAPADMIN_MASKING_RULES = {
        "customers.Profile": {
            # keep the last 4 digits, star the rest
            "passport_number": {"pattern": r"\\d(?=\\d{4})", "replacement": "*"},
            # never show it, to anyone below the field permission
            "billing_address": {"replacement": "[redacted]",
                                "permission": "customers.view_profile_address"},
        },
    }

A field named in ``SNAPADMIN_MASKING_RULES`` is masked whether or not it also
appears in ``SNAPADMIN_MASKED_FIELDS`` — the rule *is* the declaration. Listing a
field in the old setting alone keeps the exact behaviour it always had, so no
existing configuration changes meaning.

Who sees raw data is a permission decision, evaluated per request:

* superusers                            → always raw
* holders of ``snapadmin.view_raw_pii`` → raw
* holders of a rule's ``permission``    → raw, for that one field
* everyone else                         → masked

The same rules drive the admin (list view + change form + the audit-log diff),
the API serializer, GraphQL and background exports, so an external frontend
consuming the API receives already-masked data.

A second, orthogonal concept lives here too: field-level *permission* guards
(#FUT3), declared with ``api_field_permissions`` (model-level metadata, not a
setting)::

    class Employee(SnapModel):
        salary = SnapDecimalField(...)
        api_field_permissions = {
            "salary": {"read": "hr.view_salary", "write": "hr.change_salary"},
        }

Where masking decides *how* a visible field is displayed, this decides
*whether it is visible/writable at all* — :func:`user_can_access_field` is the
gate, checked upstream of masking on every enforcement point (REST, GraphQL;
see #FUT3b's roadmap entry for the full precedence table and which surfaces
are wired up this round).
"""

from __future__ import annotations

import inspect
import re
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Callable, Protocol

from snapadmin.conf import get_setting
from snapadmin.logging_config import get_logger


class PermissionUser(Protocol):
    """What the permission checks actually use from a user object.

    Django's ``AbstractBaseUser`` defines neither ``is_superuser`` nor
    ``has_perm`` (``PermissionsMixin`` does); ``AnonymousUser`` defines both. A
    structural type states the real requirement instead of a base class that
    does not carry it.
    """

    is_active: bool
    is_superuser: bool

    def has_perm(self, perm: str, obj: object = ...) -> bool: ...


if TYPE_CHECKING:  # pragma: no cover - typing only
    UserLike = PermissionUser | None

logger = get_logger(__name__)

#: The custom permission that unlocks raw PII. Declared on APIToken.Meta so it is
#: created for the ``snapadmin`` app; assign it to trusted staff groups.
PII_PERMISSION = "snapadmin.view_raw_pii"

#: Longest value a configured regex is allowed to run against. Catastrophic
#: backtracking needs a long subject to blow up, and no PII field is legitimately
#: this big, so anything larger is masked by the built-in masker instead. Paired
#: with the nested-quantifier rejection in :func:`_compiled`, this keeps a
#: mistyped pattern from turning a page render into a hang.
MAX_REGEX_INPUT = 4096

#: Compiled patterns, keyed by pattern text: ``None`` marks one that was rejected
#: or failed to compile, so a bad rule is reported once and then costs nothing.
#: Bounded by the number of distinct patterns in settings.
_PATTERN_CACHE: dict[str, re.Pattern[str] | None] = {}


def _model_entry(setting: str, app_label: str, model_name: str):
    """Look up ``app_label.model_name`` in a model-keyed setting, or ``None``.

    Keys are matched case-insensitively on both halves, so ``"demo.Customer"``
    and ``"demo.customer"`` resolve identically.
    """
    raw = get_setting(setting, None) or {}
    if not isinstance(raw, dict):
        # A list or a string where the model map belongs names no model this
        # lookup could match; snapadmin.E028 reports it instead of every
        # masked request raising AttributeError.
        return None
    wanted = f"{app_label}.{model_name}".lower()
    for key, value in raw.items():
        if str(key).lower() == wanted:
            return value
    return None


def _field_names(entry: object) -> list[str]:
    """The field names a model's masking entry lists, whatever shape it was written in.

    The documented shape is a list of names. Two mistakes are read the way they
    were evidently meant, because the alternative fails *open*: a bare string is
    one field name (iterating it would mask the fields ``"e"``, ``"m"``, …), and
    a mapping contributes its keys. Anything else names no field, and a
    non-string item inside a list is skipped — ``snapadmin.E028`` reports each
    of these so the deploy stops rather than going out unmasked.
    """
    if isinstance(entry, str):
        return [entry]
    if isinstance(entry, (list, tuple, set, frozenset, dict)):
        return [name for name in entry if isinstance(name, str)]
    return []


def get_masking_rules(app_label: str, model_name: str) -> dict[str, dict]:
    """Return the ``{field: rule}`` map configured for ``app_label.model_name``.

    Reads ``SNAPADMIN_MASKING_RULES``. Each rule is a dict with any of:

    * ``pattern`` — a regex applied to the value with :func:`re.sub`;
    * ``replacement`` — the substitution text (default ``"*"``); with no
      ``pattern`` it replaces the whole value, which is how a constant
      redaction like ``"[redacted]"`` is written;
    * ``permission`` — a permission string that unlocks the raw value for this
      field alone (see :func:`user_can_view_pii`).

    A rule that is not a dict is ignored — a malformed entry falls back to the
    built-in masker rather than silently revealing anything.
    """
    rules = _model_entry("SNAPADMIN_MASKING_RULES", app_label, model_name) or {}
    if not isinstance(rules, dict):
        # Field names written as a list (or one as a string) rather than as a
        # field -> rule map: each one is still declared sensitive, so it is
        # masked with the built-in masker (an empty rule) rather than not at
        # all. snapadmin.E028 reports the shape.
        return {name: {} for name in _field_names(rules)}
    return {str(field): rule for field, rule in rules.items() if isinstance(rule, dict)}


def _encrypted_fields(app_label: str, model_name: str) -> list[str]:
    """Every encrypted field on a model — masked without being configured.

    An encrypted field decrypts transparently, so by the time a serializer, an
    exporter or a changelist column sees it, it is an ordinary string. Treating
    it as masked by default means all six masking surfaces get the right
    behaviour from one place, using the permission concept the project already
    has, rather than each growing its own encryption-aware branch.

    Each field's ``<field>_bi`` blind-index sibling is included too — it is a
    deterministic function of the value, so serving it to a caller who is
    denied the column itself hands them an offline equality oracle over it.

    A project that genuinely wants a role to read one of these fields writes
    the same per-field rule it would write for any other sensitive column::

        SNAPADMIN_MASKING_RULES = {
            "clinic.Patient": {"ssn": {"permission": "clinic.view_ssn"}},
        }

    Resolution failures are silent by design: masking settings are free-text
    and may name a model that does not exist, and this helper must not turn a
    typo in an unrelated setting into an exception on every request. The
    settings-resolution checks (``snapadmin.E001``/``E002``) report those.
    """
    from django.apps import apps
    from django.core.exceptions import AppRegistryNotReady

    try:
        model = apps.get_model(app_label, model_name)
    except (LookupError, ValueError, AppRegistryNotReady):
        return []
    names: list[str] = []
    for field in model._meta.get_fields():
        if getattr(field, "is_snap_encrypted", False):
            names.append(field.name)
            # The <field>_bi sibling is exactly as sensitive as the column it
            # indexes: it is deterministic, so anyone holding it can test a
            # guess offline and can tell which rows share a value. Serving it
            # to a caller who is denied the column itself would hand them an
            # equality oracle over the very thing being protected.
            sibling = getattr(field, "blind_index_name", None)
            if sibling:
                names.append(sibling)
    return names


def get_masked_fields(app_label: str, model_name: str) -> list[str]:
    """Return the masked field names configured for ``app_label.model_name``.

    The union of ``SNAPADMIN_MASKED_FIELDS`` (in its declared order), any
    field carrying a rule in ``SNAPADMIN_MASKING_RULES`` — declaring a rule is
    itself a declaration that the field is sensitive — and every
    ``SnapEncrypted*Field`` on the model, which is sensitive by construction
    (see :func:`_encrypted_fields`). Keys in both settings are matched
    case-insensitively on both the app label and the model name, so
    ``"demo.Customer"`` and ``"demo.customer"`` resolve identically.
    """
    fields = _field_names(_model_entry("SNAPADMIN_MASKED_FIELDS", app_label, model_name))
    for field in get_masking_rules(app_label, model_name):
        if field not in fields:
            fields.append(field)
    for field in _encrypted_fields(app_label, model_name):
        if field not in fields:
            fields.append(field)
    return fields


def _rule_for(field: str | None, app_label: str | None, model_name: str | None) -> dict | None:
    """Resolve one field's rule from either an explicit model or a dotted name.

    ``field`` is a plain field name when ``app_label``/``model_name`` are given,
    or the fully qualified ``"app_label.ModelName.field"`` when they are not.
    """
    if not field:
        return None
    name = str(field)
    if not (app_label and model_name):
        parts = name.split(".")
        if len(parts) != 3:
            return None
        app_label, model_name, name = parts
    return get_masking_rules(app_label, model_name).get(name)


def _resolve_pii_access_check(value: object) -> Callable[[object], object]:
    """``SNAPADMIN_PII_ACCESS_CHECK`` as the callable it names (#EXT3t).

    Raises ``ImproperlyConfigured`` for a dotted path that does not import or a
    value that is not callable; ``snapadmin.W035`` reports both at startup.
    """
    from django.core.exceptions import ImproperlyConfigured
    from django.utils.module_loading import import_string

    try:
        check = import_string(value) if isinstance(value, str) else value
    except ImportError as exc:
        raise ImproperlyConfigured(f"SNAPADMIN_PII_ACCESS_CHECK does not import: {exc}") from exc
    if not callable(check):
        raise ImproperlyConfigured(
            f"SNAPADMIN_PII_ACCESS_CHECK must be callable, got {type(check).__name__}"
        )
    # An instance whose __call__ is async is as truthy-for-everyone as an async def.
    call_method = vars(type(check)).get("__call__")
    if inspect.iscoroutinefunction(check) or inspect.iscoroutinefunction(call_method):
        # Its coroutine is truthy whatever it would answer — every user unmasked.
        raise ImproperlyConfigured("SNAPADMIN_PII_ACCESS_CHECK must be a plain function, not async")
    return check


def _pii_access_check_allows(value: object, user: UserLike) -> bool:
    """Ask the project's check — fail closed: only ``True`` itself unlocks; anything
    else masks, and an error, an async check or an awaitable answer is logged."""
    from django.core.exceptions import ImproperlyConfigured

    try:
        answer = _resolve_pii_access_check(value)(user)
        if inspect.isawaitable(answer):
            close = getattr(answer, "close", None)
            if close is not None:
                close()  # never awaited: do not leave a "never awaited" warning behind
            raise ImproperlyConfigured("SNAPADMIN_PII_ACCESS_CHECK returned an awaitable")
        return answer is True
    except Exception as exc:
        logger.warning(
            "snapadmin.pii_access_check_failed",
            error=str(exc),
            user=getattr(user, "pk", None),
        )
        return False


def user_can_view_pii(
    user: UserLike,
    field: str | None = None,
    *,
    app_label: str | None = None,
    model_name: str | None = None,
) -> bool:
    """Whether ``user`` is allowed to see unmasked PII.

    True for authenticated, active superusers and holders of
    ``snapadmin.view_raw_pii``; anonymous / inactive users always get masked.
    ``SNAPADMIN_PII_ACCESS_CHECK`` — a callable ``(user) -> bool`` or its dotted
    path — replaces the permission step when set (#EXT3t); one that raises or
    cannot be imported answers ``False`` (masked) and is logged.

    Called with a ``field`` the answer becomes per-field: a rule declaring a
    ``permission`` in ``SNAPADMIN_MASKING_RULES`` also unlocks *that* field for
    whoever holds it, without granting the blanket ``view_raw_pii``. Name the
    field either as ``field="email", app_label="demo", model_name="Customer"``
    or as the single dotted ``field="demo.Customer.email"``. The argument is
    additive — omitted, the check behaves exactly as it always has.
    """
    if user is None or not getattr(user, "is_authenticated", False):
        return False
    if not user.is_active:
        return False
    if user.is_superuser:
        return True
    check = get_setting("SNAPADMIN_PII_ACCESS_CHECK", None)
    if check in (None, ""):
        if user.has_perm(PII_PERMISSION):
            return True
    elif _pii_access_check_allows(check, user):
        return True
    permission = (_rule_for(field, app_label, model_name) or {}).get("permission")
    return bool(permission) and bool(user.has_perm(str(permission)))


def user_can_access_field(
    user: UserLike,
    model: type,
    field: str,
    *,
    write: bool = False,
) -> bool:
    """Whether ``user`` may read (or write) ``field`` on ``model`` at all.

    Reads the model's ``api_field_permissions`` mapping (#FUT3a/#FUT3b) via
    :func:`snapadmin.registry.get_model_meta` — a plain dict declared once,
    identically for a :class:`~snapadmin.models.SnapModel` subclass (class
    attribute) or a ``@snap_model``-decorated model (registry entry)::

        api_field_permissions = {
            "salary": {"read": "hr.view_salary", "write": "hr.change_salary"},
        }

    A field absent from the mapping, or missing the side being checked
    (``"read"``/``"write"``), is unrestricted by this mechanism — ``True``.
    A field *with* a rule for that side requires the named permission:
    anonymous or inactive users are denied (fail closed), superusers and
    holders of the permission are allowed.

    This is deliberately the **same shape** as :func:`user_can_view_pii` — a
    permission grant unlocks one field — but gates something upstream of it:
    whether the field is present/writable at all, not whether its *display*
    is raw or masked. The two compose in one fixed order (this function
    first, masking second) — see ``mask_field``'s callers, which only ever
    run once a field has already passed this gate.
    """
    from snapadmin.registry import get_model_meta

    rules = get_model_meta(model, "api_field_permissions", {}) or {}
    rule = rules.get(str(field))
    if not isinstance(rule, dict):
        return True
    permission = rule.get("write" if write else "read")
    if not permission:
        return True
    if user is None or not getattr(user, "is_authenticated", False):
        return False
    if not user.is_active:
        return False
    if user.is_superuser:
        return True
    return bool(user.has_perm(str(permission)))


def _field_rules(model_class) -> dict:
    """The model's ``api_field_permissions`` mapping, empty when it declares none."""
    from snapadmin.registry import get_model_meta

    return get_model_meta(model_class, "api_field_permissions", {}) or {}


def _unreadable_fields(user: UserLike, model_class) -> set[str]:
    """Names whose ``api_field_permissions`` read guard ``user`` fails."""
    return {
        name
        for name in _field_rules(model_class)
        if not user_can_access_field(user, model_class, name)
    }


def _with_attnames(model_class, names) -> set[str]:
    """``names`` plus, for each model field among them, its name and column name."""
    from django.core.exceptions import FieldDoesNotExist

    result = set(names)
    for name in names:
        try:
            field = model_class._meta.get_field(name)
        except FieldDoesNotExist:
            continue
        result |= {field.name, getattr(field, "attname", None) or field.name}
    return result


def _read_guarded_fields(model_class) -> set[str]:
    """Every name under which a field with a read guard can appear, whoever asks."""
    rules = _field_rules(model_class)
    if not isinstance(rules, dict):
        return set()
    return _with_attnames(
        model_class,
        [name for name, rule in rules.items() if isinstance(rule, dict) and rule.get("read")],
    )


def _redact_read_guarded(
    app_label: str, model_name: str, changes: dict | None
) -> tuple[dict | None, bool]:
    """An audit diff for a reader nobody can be asked about, and whether the model
    has a read guard (its ``object_repr`` may then quote the guarded value).

    A model that is no longer installed has no rules to read: unchanged.
    """
    from django.apps import apps

    from snapadmin.audit import REDACTED

    try:
        model = apps.get_model(app_label, model_name)
    except (LookupError, ValueError):
        return changes, False
    guarded = _read_guarded_fields(model)
    if not guarded or not changes:
        return changes, bool(guarded)
    redacted = {
        name: {"old": REDACTED, "new": REDACTED} if name in guarded else diff
        for name, diff in changes.items()
    }
    return redacted, True


def _unreadable_path(user: UserLike, model_class, path: str) -> bool:
    """Whether ``path`` (a column or lookup, possibly across relations) reaches a
    field ``user`` may not read. A name that is no model field is not guarded."""
    from django.core.exceptions import FieldDoesNotExist

    current = model_class
    for part in path.lstrip("-^=@$").split("__"):
        if part == "pk":
            part = current._meta.pk.name
        try:
            field = current._meta.get_field(part)
        except FieldDoesNotExist:
            return part in _unreadable_fields(user, current)
        # ``customer_id`` and ``customer`` are one column under two names.
        if {part, field.name} & _unreadable_fields(user, current):
            return True
        if not field.is_relation or field.related_model is None:
            return False
        current = field.related_model
    return False


def _hidden_fields(user: UserLike, model_class, *, admin: bool = False) -> set[str]:
    """Names a caller may neither filter, order nor search by on ``model_class``.

    Two independent reasons feed the set: PII masking (unless the caller holds
    ``view_raw_pii``) and an ``api_field_permissions`` read guard the caller fails.
    A hidden foreign key is hidden under its column name too (``customer`` and
    ``customer_id``), because the generated filters expose a foreign key by its
    column — matching on the field name alone left ``?customer_id=`` as an oracle.

    ``admin=True`` answers for the Django admin, where a masking rule's own
    ``permission`` unlocks its field, as it does in the changelist column.
    """
    from django.core.exceptions import FieldDoesNotExist

    app_label, model_name = model_class._meta.app_label, model_class._meta.model_name or ""
    hidden: set[str] = set()
    if not user_can_view_pii(user):
        hidden = set(get_masked_fields(app_label, model_name))
    if admin:
        hidden = {
            name
            for name in hidden
            if not user_can_view_pii(user, name, app_label=app_label, model_name=model_name)
        }
    hidden |= _unreadable_fields(user, model_class)
    for name in list(hidden):
        try:
            field = model_class._meta.get_field(name)
        except FieldDoesNotExist:
            continue
        attname = getattr(field, "attname", None)
        if attname:
            hidden.add(attname)
    return hidden


def _search_path_hidden(user: UserLike, model_class, path: str, *, admin: bool = False) -> bool:
    """Whether ``path`` — a search field or query lookup — reaches a hidden field.

    It may carry a search prefix (``^name``, ``=code``, ``@body``, ``$re``), follow
    relations (``customer__email``) and end in a lookup (``email__startswith``):
    a related model's hidden field is as hidden as one of the model's own.
    """
    from django.core.exceptions import FieldDoesNotExist

    current = model_class
    for part in path.lstrip("^=@$").split("__"):
        if part == "pk":
            part = current._meta.pk.name
        if part in _hidden_fields(user, current, admin=admin):
            return True
        try:
            field = current._meta.get_field(part)
        except FieldDoesNotExist:
            return False  # a lookup name, not a field
        if not field.is_relation or field.related_model is None:
            return False
        current = field.related_model
    return False


def _visible_search_fields(
    user: UserLike, model_class, search_fields, *, admin: bool = False
) -> tuple[str, ...]:
    """The search fields ``user`` may match a term against on ``model_class``."""
    return tuple(
        name
        for name in search_fields
        if not _search_path_hidden(user, model_class, name, admin=admin)
    )


def _has_nested_quantifier(pattern: str) -> bool:
    """Heuristic: does ``pattern`` quantify a group that is itself quantified?

    ``(a+)+``, ``(a*)*`` and friends are the classic catastrophic-backtracking
    shape — the one that turns a 30-character input into minutes of CPU. Static
    detection is necessarily approximate (``re`` has no timeout to fall back
    on), and it errs towards rejection: a false positive costs a configured
    rule its regex and falls back to the built-in masker, never raw data. A
    literal ``{`` reads as a quantifier here, so escape it as ``\\{``.
    """
    stack: list[bool] = []
    quantified = False  # does the group currently being scanned hold a quantifier?
    in_class = False
    index = 0
    while index < len(pattern):
        char = pattern[index]
        if char == "\\":
            index += 2
            continue
        if in_class:
            in_class = char != "]"
        elif char == "[":
            in_class = True
        elif char == "(":
            stack.append(quantified)
            quantified = False
        elif char == ")":
            inner = quantified
            outer = stack.pop() if stack else False
            if pattern[index + 1 : index + 2] in ("*", "+", "{"):
                if inner:
                    return True
                quantified = True
            else:
                # Not quantified itself, but a quantifier inside it still counts
                # towards whichever group encloses this one.
                quantified = outer or inner
        elif char in ("*", "+", "{"):
            quantified = True
        index += 1
    return False


def _compiled(pattern: str) -> re.Pattern[str] | None:
    """Compile ``pattern`` once, or return ``None`` if it is unusable.

    Unusable means it does not compile, or it carries a nested quantifier that
    could backtrack catastrophically against production data. Either way the
    reason is logged once (patterns come from settings, never from a request,
    so logging one is not a data leak) and the caller masks with the built-in
    masker instead.
    """
    if pattern in _PATTERN_CACHE:
        return _PATTERN_CACHE[pattern]
    compiled: re.Pattern[str] | None = None
    if _has_nested_quantifier(pattern):
        logger.warning(
            "snapadmin.masking.pattern_rejected",
            pattern=pattern,
            reason="nested quantifier risks catastrophic backtracking",
        )
    else:
        try:
            compiled = re.compile(pattern)
        except re.error as exc:
            logger.warning("snapadmin.masking.pattern_invalid", pattern=pattern, error=str(exc))
    _PATTERN_CACHE[pattern] = compiled
    return compiled


def _mask_string(s: str) -> str:
    if not s:
        return s
    if "@" in s:
        local, _, domain = s.partition("@")
        # One or two characters: the first one *is* the local part, or half
        # of it — reveal nothing (#EXT2j).
        masked_local = (local[0] + "***") if len(local) > 2 else "***"
        return f"{masked_local}@{domain}" if domain else f"{masked_local}@"
    if len(s) < 6:
        return "*" * len(s)
    head = tail = 2
    return s[:head] + "*" * (len(s) - head - tail) + s[-tail:]


def mask_value(value):
    """Obfuscate a single value, revealing just enough to stay recognisable.

    * ``None`` → returned unchanged.
    * ``str`` → emails become first char of the local part + ``***`` +
      ``@domain`` (e.g. ``a***@example.com``), or just ``***@domain`` when the
      local part is one or two characters long; strings under 6 chars are
      fully starred; longer strings keep a 2-char head/tail (e.g.
      ``+3********78``).
    * ``bool``, ``int``, ``float``, ``Decimal`` → the fixed sentinel
      ``"***"``, never coerced to a digit-revealing star pattern (``bool``
      is checked before ``int``, since it is a subclass of it).
    * ``list`` / ``dict`` → a new collection of the same shape, with
      ``mask_value`` applied recursively to elements / values (dict keys are
      left untouched).
    * Anything else → falls back to the string treatment above, applied to
      ``str(value)``.

    This is the default policy. A field with an entry in
    ``SNAPADMIN_MASKING_RULES`` goes through :func:`apply_masking_rule` instead.
    """
    if value is None:
        return value
    if isinstance(value, bool):
        return "***"
    if isinstance(value, (int, float, Decimal)):
        return "***"
    if isinstance(value, str):
        return _mask_string(value)
    if isinstance(value, list):
        return [mask_value(item) for item in value]
    if isinstance(value, dict):
        return {key: mask_value(item) for key, item in value.items()}
    return _mask_string(str(value))


def apply_masking_rule(value, rule: dict | None):
    """Obfuscate ``value`` with one configured rule from ``SNAPADMIN_MASKING_RULES``.

    * no rule, or a rule that is not a dict → the built-in :func:`mask_value`;
    * ``replacement`` alone → that constant, whatever the value was;
    * ``pattern`` (+ optional ``replacement``, default ``"*"``) →
      ``re.sub(pattern, replacement, str(value))``; a non-empty value the
      pattern does not match at all falls back to :func:`mask_value` rather
      than being returned unchanged;
    * ``list`` / ``dict`` → the rule applied to each element / value.

    ``None`` is never masked (there is nothing to reveal), matching
    :func:`mask_value`. Every failure path — an unusable pattern, a replacement
    referencing a group the pattern does not have, a value too long to run a
    regex against safely — falls back to :func:`mask_value`, so a broken rule
    degrades to the default masking rather than to raw data.
    """
    if value is None:
        return None
    if not isinstance(rule, dict):
        return mask_value(value)
    if isinstance(value, list):
        return [apply_masking_rule(item, rule) for item in value]
    if isinstance(value, dict):
        return {key: apply_masking_rule(item, rule) for key, item in value.items()}

    pattern = rule.get("pattern")
    replacement = str(rule.get("replacement", "*"))
    if not pattern:
        return replacement if "replacement" in rule else mask_value(value)

    regex = _compiled(str(pattern))
    if regex is None:
        return mask_value(value)
    text = value if isinstance(value, str) else str(value)
    if len(text) > MAX_REGEX_INPUT:
        logger.warning(
            "snapadmin.masking.value_too_long_for_regex",
            pattern=str(pattern),
            length=len(text),
            limit=MAX_REGEX_INPUT,
        )
        return mask_value(value)
    try:
        masked, substitutions = regex.subn(replacement, text)
    except re.error as exc:
        logger.warning(
            "snapadmin.masking.replacement_invalid",
            pattern=str(pattern),
            error=str(exc),
        )
        return mask_value(value)
    if not substitutions and text:
        # A pattern that matches nothing — "keep the first three characters"
        # against a two-character value — would hand the value back raw.
        # Masking fails closed: the built-in masker takes over (#EXT2j).
        return mask_value(value)
    return masked


def mask_field(
    app_label: str,
    model_name: str,
    field: str,
    value,
    user: UserLike = None,
):
    """Obfuscate ``value`` for one field, honouring its configured rule.

    The single choke point every masking surface goes through — the admin, the
    REST serializer, GraphQL, background exports and the audit trail — so a rule
    cannot apply on one of them and not another.

    It answers *how* to mask, not *whether* to: callers decide that with
    :func:`get_masked_fields`. Passing ``user`` additionally lets a rule's own
    ``permission`` hand that user the raw value for this field; omitted, the
    value is always masked.
    """
    if user is not None and user_can_view_pii(
        user, field, app_label=app_label, model_name=model_name
    ):
        return value
    return apply_masking_rule(value, get_masking_rules(app_label, model_name).get(str(field)))


def mask_changes(
    app_label: str,
    model_name: str,
    changes: dict | None,
    user: UserLike = None,
) -> dict | None:
    """Mask configured PII fields within an audit-trail ``changes`` diff.

    ``changes`` has the shape written by :func:`snapadmin.audit.record_audit` —
    ``{field_name: {"old": ..., "new": ...}, ...}``. Only keys naming a masked
    field for this model are touched (both sides of the diff, each through
    :func:`mask_field`); everything else, including a falsy ``changes``, is
    returned unchanged. Pass ``user`` to honour a rule's per-field
    ``permission``; without one every masked field is masked.

    The single choke point used by the audit-log admin display, the per-object
    diff view and the ``snapadmin_audit_export`` command, so those surfaces can
    never drift out of sync on what counts as masked.
    """
    if not changes:
        return changes
    masked_names = set(get_masked_fields(app_label, model_name))
    if not masked_names:
        return changes
    return {
        field: (
            {
                side: mask_field(app_label, model_name, field, value, user)
                for side, value in diff.items()
            }
            if field in masked_names and isinstance(diff, dict)
            else diff
        )
        for field, diff in changes.items()
    }


def object_repr_hidden(app_label: str, model_name: str, user: UserLike = None) -> bool:
    """Whether an audit row's ``object_repr`` must be withheld from ``user``.

    ``object_repr`` is ``str(instance)`` at the moment of the change — for a
    customer, typically a name or an email: the very data masking hides on every
    other surface, printed by whatever the model's ``__str__`` returns. Which of
    the model's fields it contains is unknowable from here, so on a model with
    at least one masked field it is treated as covering all of them: shown only
    to a viewer who may see *every* masked field of that model raw. Without a
    viewer in hand the answer is always "hidden". A model with no masked field
    has nothing to hide.
    """
    masked = get_masked_fields(app_label, model_name)
    if not masked:
        return False
    if user is None:
        return True
    return not all(
        user_can_view_pii(user, name, app_label=app_label, model_name=model_name) for name in masked
    )


def mask_object_repr(
    app_label: str,
    model_name: str,
    object_id: str,
    object_repr: str,
    user: UserLike = None,
) -> str:
    """An audit row's object label as ``user`` may see it.

    ``object_repr`` itself when :func:`object_repr_hidden` allows it, otherwise
    the neutral ``"<Model> #<pk>"`` (``"Customer #12"``) — the model's verbose
    name when it is still installed, the stored model name when it is not. The
    primary key identifies *which* row without saying anything about it, and the
    row itself stays behind its own admin permissions.

    The single choke point for every surface that shows an audit row's label:
    the audit changelist, change form and search, the per-object timeline, the
    row's own ``__str__`` and ``snapadmin_audit_export``.
    """
    if not object_repr_hidden(app_label, model_name, user):
        return object_repr
    return _neutral_object_repr(app_label, model_name, object_id)


def _neutral_object_repr(app_label: str, model_name: str, object_id: str) -> str:
    """``"<Model> #<pk>"``: which row, saying nothing about it."""
    from django.apps import apps
    from django.core.exceptions import AppRegistryNotReady
    from django.utils.text import capfirst

    try:
        label = str(capfirst(apps.get_model(app_label, model_name)._meta.verbose_name))
    except (LookupError, ValueError, AppRegistryNotReady):
        label = model_name
    return f"{label} #{object_id}" if object_id else label


def _models_with_masked_fields() -> set[tuple[str, str]]:
    """``(app_label, model_name)`` of every model that may have a masked field.

    Every installed model carrying one, plus every model the two masking
    settings name — including one no longer installed, whose audit rows still
    hold the labels it wrote. Both halves lower-cased, as the settings are
    matched.
    """
    from django.apps import apps

    candidates = {
        (model._meta.app_label.lower(), model._meta.model_name or "") for model in apps.get_models()
    }
    for setting in ("SNAPADMIN_MASKED_FIELDS", "SNAPADMIN_MASKING_RULES"):
        raw = get_setting(setting, None) or {}
        if isinstance(raw, dict):
            for key in raw:
                app_label, _, model_name = str(key).lower().partition(".")
                if model_name:
                    candidates.add((app_label, model_name))
    return {pair for pair in candidates if get_masked_fields(*pair)}


def hidden_object_repr_models(user: UserLike = None) -> list[tuple[str, str]]:
    """The ``(app_label, model_name)`` pairs whose audit labels ``user`` may not read.

    What a query needs to apply :func:`object_repr_hidden` to many rows at once —
    the audit changelist's search and its label column. Sorted, so the filter
    built from it is stable.
    """
    return sorted(
        pair for pair in _models_with_masked_fields() if object_repr_hidden(*pair, user=user)
    )


class _HiddenFieldsAdminMixin:
    """Keeps a ``ModelAdmin`` from showing or matching what the viewer may not read.

    A match or no-match reveals a value as surely as printing it, so a masked field
    is dropped from the search (changelist and autocomplete), the list filters, the
    ``?field=value`` lookups and the date drill-down, and from the change form.

    A field whose ``api_field_permissions`` read guard the viewer fails is dropped
    from all of those and from the list columns, ordering and history too. One they
    may read but not write is shown read-only.

    Part of :class:`~snapadmin.models.PIIMaskingAdminMixin`; used on its own by
    SnapAdmin's built-in admins and inlines.
    """

    # Supplied by the ModelAdmin this is mixed into.
    model: Any
    admin_site: Any

    def _snap_hidden(self, request, path: str) -> bool:
        return _search_path_hidden(getattr(request, "user", None), self.model, path, admin=True)

    def _snap_blocked(self, request) -> tuple[set[str], set[str]]:
        """``(hidden, locked)`` form fields: not to be shown, not to be written."""
        rules = _field_rules(self.model)
        opts = self.model._meta
        masked = set(get_masked_fields(opts.app_label, str(opts.model_name)))
        if getattr(request, "_snap_unguarded", False) or not (rules or masked):
            return set(), set()
        user = getattr(request, "user", None)
        hidden = _unreadable_fields(user, self.model)
        if masked and not user_can_view_pii(user):
            hidden |= masked
        locked = {
            name for name in rules if not user_can_access_field(user, self.model, name, write=True)
        }
        return hidden, locked - hidden

    def _snap_column_hidden(self, request, entry) -> bool:
        """Whether a column (field name, method name or callable) shows or sorts
        by a field the viewer may not read."""
        if isinstance(entry, str):
            names = [entry]
            attr = getattr(self, entry, None) or getattr(self.model, entry, None)
        else:
            names, attr = [], entry
        for marker in ("snap_field", "admin_order_field"):
            value = getattr(attr, marker, None)
            if isinstance(value, str):
                names.append(value)
        user = getattr(request, "user", None)
        return any(_unreadable_path(user, self.model, name) for name in names)

    def _snap_prune(self, request, form) -> None:
        """Take hidden and locked fields off a form class, so none of them is
        rendered or bound and the stored value stays as it is."""
        hidden, locked = self._snap_blocked(request)
        if hidden or locked:
            form.base_fields = {
                name: field
                for name, field in form.base_fields.items()
                if name not in hidden | locked
            }

    def get_form(self, request, obj=None, change=False, **kwargs):
        form = super().get_form(request, obj, change, **kwargs)
        self._snap_prune(request, form)
        return form

    def get_formset(self, request, obj=None, **kwargs):  # inlines
        formset = super().get_formset(request, obj, **kwargs)
        self._snap_prune(request, formset.form)
        return formset

    def get_changelist_formset(self, request, **kwargs):  # list_editable
        formset = super().get_changelist_formset(request, **kwargs)
        self._snap_prune(request, formset.form)
        return formset

    def _snap_guard_readonly(self, request, fields):
        """``fields`` without the hidden ones, plus the ones the viewer may not write."""
        hidden, locked = self._snap_blocked(request)
        if not (hidden or locked):
            return fields
        kept = [
            entry
            for entry in fields
            if entry not in hidden and not self._snap_column_hidden(request, entry)
        ]
        editable = {
            field.name
            for field in (*self.model._meta.fields, *self.model._meta.many_to_many)
            if field.editable and field.name not in (self.exclude or ())
        }
        return [*kept, *sorted((locked & editable) - set(kept))]

    def get_readonly_fields(self, request, obj=None):
        return self._snap_guard_readonly(request, super().get_readonly_fields(request, obj))

    def get_fieldsets(self, request, obj=None):
        from snapadmin.admin_gen import _drop_masked_fields, _flat_names

        fieldsets = super().get_fieldsets(request, obj)
        hidden, locked = self._snap_blocked(request)
        if not (hidden or locked):
            return fieldsets
        readonly = self.get_readonly_fields(request, obj)
        dropped = {
            name
            for _title, options in fieldsets
            for name in _flat_names(options.get("fields", []))
            if name in hidden
            or (name in locked and name not in readonly)
            or self._snap_column_hidden(request, name)
        }
        return _drop_masked_fields(fieldsets, dropped, drop_emptied=True)

    def get_prepopulated_fields(self, request, obj=None):
        declared = super().get_prepopulated_fields(request, obj)
        hidden, locked = self._snap_blocked(request)
        blocked = hidden | locked
        if not blocked:
            return declared
        return {
            name: sources
            for name, sources in declared.items()
            if name not in blocked and not blocked.intersection(sources)
        }

    def _snap_unfillable(self, request) -> list[str]:
        """Labels of required fields with no default that this admin's add form
        would ask for, but the viewer may not fill in."""
        from django.db.models import NOT_PROVIDED

        from snapadmin.admin_gen import _flat_names

        if getattr(request, "_snap_unguarded", False):
            return []  # asked again while building the unguarded form below
        hidden = _unreadable_fields(getattr(request, "user", None), self.model)
        locked = {
            name
            for name in _field_rules(self.model)
            if not user_can_access_field(
                getattr(request, "user", None), self.model, name, write=True
            )
        }
        required = [
            field
            for field in (*self.model._meta.fields, *self.model._meta.many_to_many)
            if field.name in hidden | locked
            and field.editable
            and not field.blank
            and not field.has_default()
            and getattr(field, "db_default", NOT_PROVIDED) is NOT_PROVIDED
        ]
        if not required:
            return []
        # The form as it would be without the guards.
        request._snap_unguarded = True
        try:
            shown = {
                name
                for _title, options in self.get_fieldsets(request, None)
                for name in _flat_names(options.get("fields", []))
            } - set(self.get_readonly_fields(request, None))
        finally:
            request._snap_unguarded = False
        return [str(field.verbose_name) for field in required if field.name in shown]

    def changeform_view(self, request, object_id=None, form_url="", extra_context=None):
        if object_id is None or "_saveasnew" in request.POST:
            missing = self._snap_unfillable(request)
            if missing and self.has_add_permission(request):
                from django.contrib import messages
                from django.http import HttpResponseRedirect
                from django.urls import reverse
                from django.utils.translation import gettext

                self.message_user(
                    request,
                    gettext(
                        "You cannot add this object: you may not fill in the required "
                        "field(s) %(fields)s."
                    )
                    % {"fields": ", ".join(missing)},
                    messages.ERROR,
                )
                opts = self.model._meta
                return HttpResponseRedirect(
                    reverse(f"{self.admin_site.name}:{opts.app_label}_{opts.model_name}_changelist")
                )
        return super().changeform_view(request, object_id, form_url, extra_context)

    def history_view(self, request, object_id, extra_context=None):
        from snapadmin.audit import REDACTED

        response = super().history_view(request, object_id, extra_context)
        context = getattr(response, "context_data", None) or {}
        if _unreadable_fields(request.user, self.model):
            for entry in context.get("action_list", ()):
                # Django's own messages are JSON and name fields only; a plain-text
                # one carries values, and which field each came from is not stored.
                if not entry.change_message.startswith("["):
                    entry.change_message = REDACTED
        return response

    def get_list_display(self, request):
        declared = super().get_list_display(request)
        kept = [entry for entry in declared if not self._snap_column_hidden(request, entry)]
        return declared if len(kept) == len(declared) else kept

    def get_sortable_by(self, request):
        declared = super().get_sortable_by(request)
        kept = [entry for entry in declared if not self._snap_column_hidden(request, entry)]
        return declared if len(kept) == len(declared) else kept

    def get_ordering(self, request):
        declared = super().get_ordering(request)
        user = getattr(request, "user", None)

        def readable(entry) -> bool:
            expression = getattr(entry, "expression", entry)
            name = expression if isinstance(expression, str) else getattr(expression, "name", None)
            return not (name and _unreadable_path(user, self.model, name))

        # With nothing declared here the changelist falls back to Meta.ordering.
        effective = declared or self.model._meta.ordering
        kept = [entry for entry in effective if readable(entry)]
        if len(kept) == len(effective):
            return declared
        return kept or ["-pk"]

    def get_search_fields(self, request):
        declared = super().get_search_fields(request)
        return list(_visible_search_fields(request.user, self.model, declared, admin=True))

    def get_search_results(self, request, queryset, search_term):
        # Django returns every row when there is nothing to search; with all
        # search fields hidden that would read as "every row matched".
        if (
            search_term
            and super().get_search_fields(request)
            and not self.get_search_fields(request)
        ):
            return queryset.none(), False
        return super().get_search_results(request, queryset, search_term)

    def get_list_filter(self, request):
        entries = super().get_list_filter(request)
        return [
            entry
            for entry in entries
            # A custom SimpleListFilter class names no field to check.
            if isinstance(entry, type)
            or not self._snap_hidden(
                request, entry[0] if isinstance(entry, (list, tuple)) else entry
            )
        ]

    def lookup_allowed(self, lookup, value, request):
        from django.contrib.admin.widgets import url_params_from_lookup_dict

        # The one pair a relation's limit_choices_to declares stays usable: the
        # raw-id popup sends it, and the developer fixed its value.
        declared = any(
            (lookup, value)
            in url_params_from_lookup_dict(limit() if callable(limit) else limit).items()
            for limit in self.model._meta.related_fkey_lookups
        )
        if not declared and self._snap_hidden(request, lookup):
            return False
        return super().lookup_allowed(lookup, value, request)

    def get_changelist_instance(self, request):
        changelist = super().get_changelist_instance(request)
        if changelist.date_hierarchy and self._snap_hidden(request, changelist.date_hierarchy):
            changelist.date_hierarchy = None
        # filter_title=: every list filter class renders its heading from .title.
        for spec in changelist.filter_specs:
            title = getattr(getattr(spec, "field", None), "filter_title", None)
            if title:
                spec.title = title
        return changelist
