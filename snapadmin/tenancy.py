"""
snapadmin/tenancy.py

Row-level multi-tenancy (#FUT1). The verdict (see the project's own decision
record) is a nullable ``tenant_id`` column plus a manager/queryset filter —
not schema-per-tenant — because SnapAdmin is an ORM-level layer bolted onto a
project it does not own, and a filter is the one mechanism every surface it
generates (the admin, REST, GraphQL, Elasticsearch routing, exports, imports,
the offline cache) can apply identically.

**Opt-in, per model.** A model declares ``tenant_scoped = True`` and adds a
tenant column (:func:`tenant_field`) — retrofitting isolation onto every
model in an existing project is not something this library may decide for
it. A model that never sets ``tenant_scoped`` is entirely unaffected: every
function here is a no-op for it.

**Default-deny.** For a model that *did* opt in, an unfiltered queryset must
be unreachable, not merely discouraged: no tenant bound in the current
context means an empty result, never every row. The one deliberate exception
is :func:`use_all_tenants`, an explicit, audited escape hatch for background
code whose job is inherently cross-tenant (the retention purge, the
Elasticsearch reindex) — application code must never reach for it to work
around a scoping failure.

**The honest limitation.** This is *logical* isolation: one query path that
forgets to go through :func:`scope_queryset` (or the manager/queryset methods
built on it) leaks. It is not physical separation the way a separate schema
or database would be — see ``SECURITY.md`` for where that limitation is
stated for an integrator, not just here for a reader of this module.

**A ``NULL`` tenant column is unassigned data, not shared data.** It matches
no tenant's filter (ordinary SQL equality semantics — ``tenant_id = 'a'``
never matches a ``NULL`` row), so it needs no special case anywhere in this
module; it is simply invisible to every tenant until something assigns it.
"""

from __future__ import annotations

import contextvars
import inspect
from collections.abc import Iterable, Iterator
from contextlib import AbstractContextManager, ExitStack, contextmanager
from typing import TYPE_CHECKING, Any

from asgiref.sync import iscoroutinefunction, markcoroutinefunction, sync_to_async
from django.core.exceptions import PermissionDenied
from django.db import connections
from django.db import models as django_models
from django.db.backends.signals import connection_created
from django.utils.module_loading import import_string
from django.utils.translation import gettext_lazy as _

from snapadmin.conf import get_setting
from snapadmin.logging_config import get_logger
from snapadmin.registry import get_model_meta, meta_for

logger = get_logger(__name__)

#: Distinguishes "nothing has bound a tenant context at all" from a context
#: explicitly bound to ``None`` (a resolver that ran and found no tenant for
#: this caller). Both fail closed identically in :func:`scope_queryset`; the
#: distinction exists for :func:`tenant_context_bound`, which diagnostics and
#: tests use to tell "nobody asked" apart from "asked, got nothing".
_UNSET = object()

#: Sentinel bound by :func:`use_all_tenants` — the one explicit, audited
#: bypass of tenant scoping. Never set implicitly by any resolver.
ALL_TENANTS = object()

_current_tenant: contextvars.ContextVar[Any] = contextvars.ContextVar(
    "snapadmin_current_tenant", default=_UNSET
)


def get_current_tenant() -> Any:
    """The tenant value bound to this request or task.

    Returns :data:`ALL_TENANTS` inside a :func:`use_all_tenants` block, the
    bound value inside a :func:`use_tenant` block, or ``None`` when nothing
    is bound — including a context explicitly bound to ``None``. Use
    :func:`tenant_context_bound` to tell those last two apart.
    """
    value = _current_tenant.get()
    return None if value is _UNSET else value


def tenant_context_bound() -> bool:
    """Whether a tenant context has been entered at all, bound-to-``None`` included."""
    return _current_tenant.get() is not _UNSET


@contextmanager
def use_tenant(value: Any) -> Iterator[None]:
    """Bind the current tenant for the duration of the ``with`` block.

    :class:`SnapTenantMiddleware` calls this once per request. Background
    code that replays a submitter's tenant outside any request — an export
    or import job running on a Celery worker — calls it around the work it
    does on that submitter's behalf, using the tenant captured on the job at
    submission time.
    """
    token = _current_tenant.set(value)
    try:
        yield
    finally:
        _current_tenant.reset(token)


def bind_tenant(value: Any) -> contextvars.Token:
    """Manually bind the current tenant, returning a token for :func:`unbind_tenant`.

    Prefer :func:`use_tenant`'s ``with`` block wherever "bind" and "unbind"
    happen in the same Python scope. This pair exists for a caller whose
    framework only ever gives a "before" and an "after" hook as two
    *separate* methods, with no scope spanning both — DRF's ``initial()`` /
    ``finalize_response()`` (see :class:`~snapadmin.api.authentication.
    SnapAPIAuthMixin`) is exactly that shape, and it needs this rebind
    because DRF's own authentication (token auth in particular) resolves
    ``request.user`` lazily, inside ``initial()`` — after
    :class:`SnapTenantMiddleware` already ran and bound whatever
    ``request.user`` was at the *Django* middleware layer (correct for
    session auth, always anonymous for token auth at that point). Every
    caller of this function **must** call :func:`unbind_tenant` with the
    returned token — an unmatched bind leaks one request's tenant into
    whatever runs next on the same thread/task.
    """
    return _current_tenant.set(value)


def unbind_tenant(token: contextvars.Token) -> None:
    """Undo one :func:`bind_tenant` call. See its docstring."""
    _current_tenant.reset(token)


@contextmanager
def use_all_tenants() -> Iterator[None]:
    """The one explicit, audited escape hatch from tenant scoping.

    Every tenant-scoped queryset built inside this block sees every tenant's
    rows. Reserved for background code whose job is inherently cross-tenant:
    the retention purge (a row's age decides whether it is purged, not its
    tenant) and the Elasticsearch reindex (the index must stay complete
    across every tenant, or :func:`snapadmin.reindexing.verify_index`'s
    count comparison would mismatch by construction). Application code must
    never reach for this to work around a scoping failure — that is exactly
    the default-deny guarantee this module exists to hold.
    """
    token = _current_tenant.set(ALL_TENANTS)
    try:
        yield
    finally:
        _current_tenant.reset(token)


# ── SNAPADMIN_TENANT_BIND_HOOK (#26) ─────────────────────────────────────────

_SIGNAL_UID = "snapadmin.tenant_bind_hook"
#: "No value applied to this connection" — distinct from an applied ``None``.
_NOTHING = object()
#: Transaction control carries no data, and a rollback must get through even when
#: the hook cannot run (an aborted transaction, or the hook itself failing).
_TRANSACTION_SQL = ("BEGIN", "SAVEPOINT ", "RELEASE SAVEPOINT ", "ROLLBACK TO SAVEPOINT ")


class _TenantHookWrapper:
    """One connection's ``execute_wrappers`` entry: tell the database the bound tenant.

    Lazy by design: nothing happens at bind or reset. Before a query the context's
    tenant is compared with what this connection was last told, and the hook runs
    only on a difference. A hook that raises stops the query.
    """

    def __init__(self) -> None:
        self._busy = False
        self.forget()

    def forget(self) -> None:
        self._value: Any = _NOTHING
        # The on_commit entry that tracks the transaction the value was applied in.
        self._marker: Any = None

    def __call__(
        self, execute: Any, sql: Any, params: Any, many: bool, context: dict[str, Any]
    ) -> Any:
        if not self._busy and not str(sql).startswith(_TRANSACTION_SQL):
            self._apply(context["connection"])
        return execute(sql, params, many, context)

    def _is_current(self, connection: Any, value: Any) -> bool:
        old = self._value
        # Type as well as value: 1, "1" and True are three different tenants.
        if old is not value and not (type(old) is type(value) and old == value):
            return False
        if not connection.in_atomic_block:
            # A value applied inside a transaction may have ended with it.
            return self._marker is None and connection.get_autocommit()
        # Django drops the entry on commit, rollback, savepoint rollback and close.
        # Manual transaction management ends transactions without dropping it.
        return connection.commit_on_exit and any(
            entry[1] is self._marker for entry in connection.run_on_commit
        )

    def _apply(self, connection: Any) -> None:
        hook = get_setting("SNAPADMIN_TENANT_BIND_HOOK", None)
        if not hook:
            return
        value = get_current_tenant()
        if self._is_current(connection, value):
            return
        self.forget()
        marker = None
        if connection.in_atomic_block:

            def marker() -> None:
                pass

            # Registered before the hook, so it lives and dies with the same savepoints.
            connection.on_commit(marker)
        self._busy = True
        try:
            (import_string(hook) if isinstance(hook, str) else hook)(value, connection)
        finally:
            self._busy = False
        self._value, self._marker = value, marker


def _attach_tenant_hook(connection: Any, **kwargs: Any) -> None:
    """``connection_created`` receiver. Never queries."""
    for wrapper in connection.execute_wrappers:
        if isinstance(wrapper, _TenantHookWrapper):
            wrapper.forget()
            return
    # First, not last: ``execute_wrapper()`` pops the last entry on exit, and a
    # connection may be opened inside such a block.
    connection.execute_wrappers.insert(0, _TenantHookWrapper())


def _install_tenant_bind_hook() -> None:
    """Wire ``SNAPADMIN_TENANT_BIND_HOOK`` into every connection; no-op when unset."""
    if not get_setting("SNAPADMIN_TENANT_BIND_HOOK", None):
        return
    connection_created.connect(_attach_tenant_hook, dispatch_uid=_SIGNAL_UID)
    for connection in connections.all(initialized_only=True):
        _attach_tenant_hook(connection)


def _iterate_as(tenant: Any, iterable: Iterable[Any]) -> Iterable[Any]:
    """``iterable`` with ``tenant`` bound while each item is produced.

    For a streaming response, consumed after the request's binding is gone. Bound
    around each ``next()``, not around the whole generator, whose context would
    leak into the consumer between steps. With no tenant there is nothing to rebind.
    """
    if tenant is None:
        return iterable
    return _bound_steps(tenant, iterable)


def _bound_steps(tenant: Any, iterable: Iterable[Any]) -> Iterator[Any]:
    iterator = iter(iterable)
    done = object()
    while True:
        with use_tenant(tenant):
            item = next(iterator, done)
        if item is done:
            return
        yield item


#: What a cross-tenant background job tells :func:`_background_context` it is.
BACKGROUND_PURPOSES: tuple[str, ...] = ("retention", "reindex", "subject_request")


def _background_context(
    model: type[django_models.Model], purpose: str
) -> AbstractContextManager[None]:
    """The context every cross-tenant background job runs ``model``'s reads in (#EXT3r).

    The model's ``snap_background_context(purpose)`` hook when it has one — every
    ``SnapModel``, or a plain model that declares the classmethod — otherwise
    :func:`use_all_tenants`. One door, so a project whose own manager refuses to
    run without its tenant context (or whose database enforces row-level
    security) can supply that context to the purge, the reindex and the subject
    request alike.
    """
    if purpose not in BACKGROUND_PURPOSES:
        raise ValueError(
            f"Unknown background purpose {purpose!r}; expected one of {BACKGROUND_PURPOSES}."
        )
    hook = getattr(model, "snap_background_context", None)
    if hook is None:
        return use_all_tenants()
    if not is_tenant_scoped(model):
        return hook(purpose)
    # A tenant_scoped model also needs SnapAdmin's own bypass: a hook returning only
    # the project's context would leave the scoping manager with no tenant, and
    # every job would silently see no rows. Entered lazily, on ``with`` — a context
    # built and never entered must bind nothing.
    return _nested(use_all_tenants(), hook(purpose))


@contextmanager
def _nested(*contexts: AbstractContextManager[Any]) -> Iterator[None]:
    with ExitStack() as stack:
        for context in contexts:
            stack.enter_context(context)
        yield


def _declares_tenant_scoped(model: type[django_models.Model]) -> bool:
    """Whether the project said anything about ``tenant_scoped`` for ``model``.

    ``SnapModel`` itself carries ``tenant_scoped = False``, so the value alone
    cannot tell "declared False" (an opt-out of ``snapadmin.W040``) from silence.
    """
    from snapadmin.models import SnapModel

    if "tenant_scoped" in meta_for(model):
        return True
    return any("tenant_scoped" in vars(klass) for klass in model.__mro__ if klass is not SnapModel)


def is_tenant_scoped(model: type[django_models.Model]) -> bool:
    """Whether ``model`` opted into row-level tenant isolation."""
    return bool(get_model_meta(model, "tenant_scoped", False))


def tenant_field_name(model: type[django_models.Model]) -> str:
    """The column ``model`` stores its tenant value in.

    ``model.tenant_field`` (or a decorator/registry override of the same
    name) when set, otherwise ``"tenant_id"``.
    """
    return get_model_meta(model, "tenant_field", None) or "tenant_id"


def _tenant_attname(model: type[django_models.Model]) -> str:
    """The concrete column a tenant value is written to — the field's ``attname``.

    ``tenant_field`` may name a plain column (``tenant_id = tenant_field()``) or a
    ``ForeignKey``, by its field name (``organisation``) or by its column
    (``organisation_id``); all three resolve to the column the resolver's raw value
    can be assigned to. Assigning a raw value to a foreign key's *field name* raises
    ``ValueError`` (it expects a model instance), which is how every create on such a
    model used to fail (#EXT3b). A name that resolves to no field is returned as
    written — ``snapadmin.E009`` reports it.
    """
    from django.core.exceptions import FieldDoesNotExist

    name = tenant_field_name(model)
    try:
        field = model._meta.get_field(name)
    except FieldDoesNotExist:
        return name
    # A reverse relation has no column of its own — a misconfiguration E009 reports.
    return getattr(field, "attname", None) or name


def _tenant_model_field_name(model: type[django_models.Model]) -> str:
    """The tenant column's model-field ``name`` — ``organisation`` even when
    ``tenant_field`` is spelled as the column ``organisation_id``. A serializer
    and an Elasticsearch document both key a field by this name."""
    from django.core.exceptions import FieldDoesNotExist

    declared = tenant_field_name(model)
    try:
        return model._meta.get_field(declared).name
    except FieldDoesNotExist:
        return declared


def _tenant_field_names(model: type[django_models.Model]) -> set[str]:
    """Every name the tenant column answers to: as declared, the field's name and
    its column (``{"organisation", "organisation_id"}`` for a foreign key)."""
    from django.core.exceptions import FieldDoesNotExist

    declared = tenant_field_name(model)
    try:
        field = model._meta.get_field(declared)
    except FieldDoesNotExist:
        return {declared}
    return {declared, field.name, getattr(field, "attname", None) or declared}


def _tenant_value(value: Any) -> Any:
    """A tenant column's value in the resolver's terms: a related row reduced to
    its primary key, anything else unchanged — so a validated foreign key can be
    compared with the bound tenant."""
    return getattr(value, "pk", value)


def scope_queryset(model: type[django_models.Model], queryset: Any) -> Any:
    """Apply tenant scoping to ``queryset`` for a tenant-scoped ``model``.

    A no-op — ``queryset`` returned unchanged — for a model that never set
    ``tenant_scoped = True``. For one that did:

    * inside :func:`use_all_tenants`, ``queryset`` is returned unfiltered;
    * with a tenant bound (:func:`use_tenant`), ``queryset.filter(**{field:
      tenant})``;
    * with **no** tenant bound — including a resolver that explicitly
      resolved to ``None`` — ``queryset.none()``, never every row. This is
      the default-deny guarantee: a caller for whom no tenant could be
      determined sees nothing, not everything.

    Works for anything exposing ``.filter()``/``.none()`` with the same
    contract as a Django ``QuerySet`` — including
    :class:`snapadmin.models.EsQuerySet`, whose ``.filter()`` only ever
    matches flat ``field=value`` equality, which is exactly what a tenant
    filter is.
    """
    if not is_tenant_scoped(model):
        return queryset
    current = _current_tenant.get()
    if current is ALL_TENANTS:
        return queryset
    if current is _UNSET or current is None:
        return queryset.none()
    return queryset.filter(**{tenant_field_name(model): current})


def tenant_field(**kwargs: Any) -> django_models.CharField:
    """A pre-configured tenant-id column for a tenant-scoped model.

    Usage::

        class Order(SnapModel):
            tenant_id = tenant_field()
            tenant_scoped = True

    Nullable by default so the migration this column adds never breaks an
    existing row — see the module docstring for why a ``NULL`` value needs
    no special handling in :func:`scope_queryset`. Every keyword here is
    just a default: pass ``max_length=``, or ``to=``/``on_delete=`` (via
    ``models.ForeignKey`` kwargs are not accepted here — declare a real
    ``ForeignKey`` by hand instead when the tenant is itself a project model)
    to fit a project's own tenant identifier shape.
    """
    opts: dict[str, Any] = {
        "max_length": 64,
        "null": True,
        "blank": True,
        "db_index": True,
        "verbose_name": _("Tenant"),
        "help_text": _("Row-level tenant isolation key — see SnapModel.tenant_scoped."),
    }
    opts.update(kwargs)
    return django_models.CharField(**opts)


def _bound_api_token(request: Any) -> Any:
    """The tenant-bound ``APIToken`` that authenticated ``request``, or ``None``.

    Never triggers authentication: a DRF request authenticates lazily on the first
    read of ``.auth``, so only what it has already stored is looked at.
    """
    attributes = getattr(request, "__dict__", {})
    if "_request" in attributes:
        auth = attributes.get("_auth")
    else:
        auth = getattr(request, "auth", None)
    if auth is None:
        return None
    from snapadmin.models import APIToken

    return auth if isinstance(auth, APIToken) and auth.tenant_id else None


def resolve_token_tenant(user: Any, tenant_id: str) -> Any:
    """The value to bind for an API token of ``user`` bound to ``tenant_id``, or ``None``.

    The setting ``SNAPADMIN_TOKEN_TENANT_RESOLVER`` is ``resolver(user, tenant_id)
    -> tenant value | None``, or its dotted path: whether this user may work in
    that tenant *now*, and if so the value to bind. ``None`` means no. So does
    anything that is not one tenant: an unset setting, :data:`ALL_TENANTS`, an
    empty string, a bool (a predicate is not a resolver) or an awaitable.
    """
    path = get_setting("SNAPADMIN_TOKEN_TENANT_RESOLVER", None)
    if not path:
        return None
    resolver = import_string(path) if isinstance(path, str) else path
    value = resolver(user, tenant_id)
    if inspect.isawaitable(value):
        if inspect.iscoroutine(value):
            value.close()
        return None
    if value is ALL_TENANTS or isinstance(value, bool) or value == "":
        return None
    return value


def resolve_tenant_for_request(request: Any) -> Any:
    """The current tenant for an HTTP request, via ``SNAPADMIN_TENANT_RESOLVER``.

    A request authenticated by an ``APIToken`` with a ``tenant_id`` is the
    exception: the token's tenant decides, checked by
    :func:`resolve_token_tenant` on every request, and
    ``SNAPADMIN_TENANT_RESOLVER`` is not asked. A refusal raises
    ``PermissionDenied`` — never a fall-back to the owner's own tenant.

    The setting is a dotted path to ``resolver(request) -> tenant value |
    None``. Unset (the default) resolves every request to ``None`` — every
    tenant-scoped model is then unreachable through any request-driven
    surface, the correct fail-closed posture until a project configures a
    resolver of its own (typically reading a claim off ``request.user``, a
    subdomain, or a header validated upstream).
    """
    token = _bound_api_token(request)
    if token is not None:
        value = resolve_token_tenant(token.user, token.tenant_id)
        if value is None:
            raise PermissionDenied("This token's tenant is not available to its owner.")
        return value
    path = get_setting("SNAPADMIN_TENANT_RESOLVER", None)
    if not path:
        return None
    resolver = import_string(path) if isinstance(path, str) else path
    return resolver(request)


def resolve_tenant_for_user(user: Any) -> Any:
    """A tenant for background code acting on a user's behalf, no request in hand.

    Threads a job's submitter through to the worker that actually runs it
    (an async export or import): the tenant is resolved once, from the
    submitter, when the job is created, and stamped onto the job row so the
    worker can replay it via :func:`use_tenant` regardless of which process
    or how much later it runs. The setting is a dotted path to
    ``resolver(user) -> tenant value | None``; unset resolves to ``None`` —
    the same fail-closed posture as an unconfigured
    ``SNAPADMIN_TENANT_RESOLVER``, so a tenant-scoped model's export/import
    jobs simply cannot be created until a project configures this.
    """
    path = get_setting("SNAPADMIN_TENANT_USER_RESOLVER", None)
    if not path:
        return None
    resolver = import_string(path) if isinstance(path, str) else path
    return resolver(user)


class SnapTenantMiddleware:
    """Bind the current tenant (see :func:`use_tenant`) for one request's lifetime.

    Resolves via :func:`resolve_tenant_for_request` on every request and
    always clears the binding when the response leaves this middleware —
    including on an exception — so a context var never outlives the request
    that set it and leaks one caller's tenant into whatever runs next on the
    same worker thread/task.

    Add it to ``MIDDLEWARE``, anywhere after authentication has populated
    ``request.user`` if a resolver reads that (Django's
    ``AuthenticationMiddleware`` normally sits well above where a project
    adds its own middleware, so this is rarely a real ordering concern).
    """

    sync_capable = True
    async_capable = True

    def __init__(self, get_response: Any) -> None:
        self.get_response = get_response
        # Sync and async capable (#EXT3m): under ASGI the chain stays async.
        if iscoroutinefunction(get_response):
            markcoroutinefunction(self)

    def __call__(self, request: Any) -> Any:
        if iscoroutinefunction(self):
            return self.__acall__(request)
        tenant = resolve_tenant_for_request(request)
        with use_tenant(tenant):
            return self.get_response(request)

    async def __acall__(self, request: Any) -> Any:
        # The resolver may read the database (a membership table): off the loop.
        tenant = await sync_to_async(resolve_tenant_for_request, thread_sensitive=True)(request)
        with use_tenant(tenant):
            return await self.get_response(request)


if TYPE_CHECKING:  # pragma: no cover - typing only
    from rest_framework.views import APIView as _ViewBase
else:
    _ViewBase = object


#: What the mixin below is mixed *into*. At runtime it stays a plain mixin
#: (``object``); for the type checker it is the DRF class whose hooks it calls
#: through ``super()``, which is what makes those calls checkable instead of
#: silently untyped.
class SnapTenantRebindMixin(_ViewBase):
    """DRF mixin: rebind the current tenant once DRF's own authentication has
    actually resolved ``request.user``/``request.auth`` (#FUT1b).

    :class:`SnapTenantMiddleware` already binds a tenant from *Django*'s own
    middleware-layer ``request.user`` — correct for session auth
    (``AuthenticationMiddleware`` resolves the session before any view runs)
    but stale for token auth: DRF's authentication is lazy, only actually run
    when ``initial()`` below calls ``perform_authentication()``. Mix this
    into any DRF view or viewset that reads tenant-scoped rows and may be
    reached by a token-authenticated caller — every such view in this
    package does (:class:`~snapadmin.api.authentication.SnapAPIAuthMixin`
    composes it for the token-scoped viewsets; ``snapadmin.api.offline``'s
    ``OfflineModelDataView`` uses it directly, since it deliberately keeps
    DRF's project-wide default authentication rather than SnapAdmin's own
    per-request-resolved classes).

    ``initial()`` and ``finalize_response()`` bracket exactly one request —
    the same guarantee :class:`SnapTenantMiddleware` gives with a single
    ``with`` block, just split across DRF's two separate hook points, since
    nothing else spans both.
    """

    def initial(self, request: Any, *args: Any, **kwargs: Any) -> None:
        super().initial(request, *args, **kwargs)
        self._snapadmin_tenant_token = bind_tenant(resolve_tenant_for_request(request))

    def finalize_response(self, request: Any, response: Any, *args: Any, **kwargs: Any) -> Any:
        response = super().finalize_response(request, response, *args, **kwargs)
        token = getattr(self, "_snapadmin_tenant_token", None)
        if token is not None:
            unbind_tenant(token)
        return response
