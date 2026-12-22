"""
Auto-generated GraphQL API for SnapAdmin.

Builds a Graphene schema from the registered ``SnapModel`` subclasses — one
``DjangoObjectType`` and query field per model — with the same guarantees as the
REST layer: authentication and per-model ``view`` permission enforced on every
resolved relation (``SNAPADMIN_GRAPHQL_REQUIRE_AUTH``), and PII masking applied to
resolved field values unless the caller holds PII access. Served at ``/graphql/``
(GraphiQL gated by ``SNAPADMIN_GRAPHIQL_ENABLED``). Graphene is an optional extra;
this module is imported only when the GraphQL feature is enabled.
"""

import copy
from typing import cast

import graphene
from graphene_django import DjangoObjectType
from graphene_django import converter as graphene_converter
from graphene_django.views import GraphQLView
from django.core.exceptions import PermissionDenied
from django.http import JsonResponse
from django.apps import apps
from django.db import models
from django.db.models import Model, QuerySet
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_exempt
from graphql import GraphQLError, GraphQLResolveInfo

from snapadmin.conf import get_setting
from snapadmin.logging_config import get_logger
from snapadmin.masking import (
    get_masked_fields,
    mask_field,
    user_can_access_field,
    user_can_view_pii,
)
from snapadmin.registry import get_model_meta, is_registered

logger = get_logger(__name__)


@graphene_converter.convert_django_field.register(models.GeneratedField)
def _convert_generated_field(field: models.GeneratedField, registry=None):
    """A database-generated column, exposed as its ``output_field``'s type (#EXT3h).

    graphene-django has no converter for it, and the schema builder used to drop
    the whole model over that one field. The schema is read-only, so nothing
    more is needed than the type; nullability follows the generated field.
    """
    # output_field is a required keyword of GeneratedField; the stubs type it Optional.
    output = copy.copy(cast(models.Field, field.output_field))
    output.name, output.attname, output.null = field.name, field.attname, field.null
    output.model = field.model
    return graphene_converter.convert_django_field(output, registry)


def _unconvertible_fields(model: type[Model]) -> dict[str, str]:
    """Each concrete field graphene cannot convert, with the reason — asked only
    after building a type failed, to drop those fields instead of the model."""
    failures: dict[str, str] = {}
    for field in model._meta.concrete_fields:
        try:
            graphene_converter.convert_django_field(field, None)
        except Exception as exc:
            failures[field.name] = str(exc)
    return failures


def _search(model, user, term: str, limit: int | None):
    """``all_*(search: …)`` by the REST API's ``?search=`` rules (#EXT3a sweep).

    Routed to Elasticsearch exactly when REST routes it there. Either way it
    matches only the fields the caller may search in — never a masked or
    read-guarded one, whose match/no-match would reveal the hidden value — and a
    term with no such field is an error, never the whole table.
    """
    from snapadmin.api.filters import _search_es, _visible_search_fields
    from snapadmin.api.views import DynamicModelViewSet
    from snapadmin.models import EsStorageMode

    mode = get_model_meta(model, "es_storage_mode", EsStorageMode.DB_ONLY)
    if mode == EsStorageMode.ES_ONLY or (
        mode == EsStorageMode.DUAL and DynamicModelViewSet._es_routing_enabled(model)
    ):
        results, searchable = _search_es(user, model, "snap_search", term, limit)
        if not searchable:
            raise GraphQLError("search is not available on this model.")
        return results
    fields = list(
        _visible_search_fields(user, model, DynamicModelViewSet._db_search_fields(model) or ())
    )
    if not fields:
        raise GraphQLError("search is not available on this model.")
    # DRF's own SearchFilter over the same fields, so a term is split and matched
    # (``^``/``=``/``@``/``$`` prefixes included) exactly as ``?search=`` does.
    from types import SimpleNamespace

    from rest_framework.filters import SearchFilter
    from rest_framework.settings import api_settings

    request = SimpleNamespace(query_params={api_settings.SEARCH_PARAM: term})
    return SearchFilter().filter_queryset(
        request, model.objects.all(), SimpleNamespace(search_fields=fields)
    )


def _check_access(info, model) -> None:
    """Enforce authentication + per-model ``view`` permission on a resolver.

    Mirrors the REST API contract: the caller must be authenticated (admin
    session or API token) and hold Django's ``view`` permission for the model;
    when an APIToken authenticated the request, its ``allowed_models`` scope
    applies on top. Disable with ``SNAPADMIN_GRAPHQL_REQUIRE_AUTH = False``
    (not recommended — it exposes every SnapModel to anonymous callers).
    """
    if not get_setting("SNAPADMIN_GRAPHQL_REQUIRE_AUTH", True):
        return

    request = info.context
    user = getattr(request, "user", None)
    if user is None or not user.is_authenticated:
        raise GraphQLError("Authentication required.")

    from snapadmin.models import APIToken

    token = getattr(request, "auth", None)
    if isinstance(token, APIToken) and not token.can_access_model(
        model._meta.app_label, model.__name__
    ):
        raise GraphQLError("Permission denied.")

    perm = f"{model._meta.app_label}.view_{model._meta.model_name}"
    if not user.has_perm(perm):
        raise GraphQLError("Permission denied.")


def _make_relation_guard(model: type[Model]) -> classmethod:
    """Build a ``get_queryset`` classmethod that permission- and tenant-checks relations.

    graphene_django calls ``DjangoObjectType.get_queryset(queryset, info)``
    whenever it resolves a type through a relation — directly for to-many
    relations (reverse FK / M2M via ``DjangoListField``) and, once the method
    is overridden, for to-one relations too (FK / O2O are routed through
    ``get_node`` → ``get_queryset``). Attaching this guard to every generated
    type extends the top-level ``_check_access`` contract to *every* traversed
    relation, so a caller cannot read a related model it lacks ``view``
    permission on (or that falls outside its API-token scope). On denial it
    raises the same ``GraphQLError`` the top-level resolvers raise, rather than
    returning the related object.

    Also applies :func:`snapadmin.tenancy.scope_queryset` (#FUT1b) — a
    no-op for a model that never opted into tenant scoping, and belt-and-
    suspenders for one that did: Django's default relation-traversal
    manager (``_base_manager``) already resolves through the same
    tenant-scoped :class:`~snapadmin.models.EsManager` a top-level query
    does, but this guard is the one place every traversed relation — direct
    or nested — is guaranteed to pass through, so it enforces the guarantee
    itself rather than relying on that manager detail staying true.
    """

    def get_queryset(
        cls: type[DjangoObjectType], queryset: QuerySet, info: GraphQLResolveInfo
    ) -> QuerySet:
        from snapadmin.tenancy import scope_queryset

        _check_access(info, model)
        return scope_queryset(model, queryset)

    return classmethod(get_queryset)


def _make_masked_resolver(field_name: str):
    """Build a field resolver applying both the field-permission gate and PII masking.

    Two orthogonal guards, composed in the fixed order #FUT3a's design
    requires (permission gate first, masking second — a field that should not
    be visible at all is never a candidate for "visible but starred"):

    1. **Field-permission gate** (#FUT3b, :func:`snapadmin.masking.
       user_can_access_field`) — a field named in the model's
       ``api_field_permissions`` whose caller lacks the declared ``"read"``
       permission resolves to ``None``. This is a **documented asymmetry**
       with REST: the GraphQL schema is built once, at import time
       (``schema = get_dynamic_graphql_schema()`` below, module level), while
       field permissions vary per request (per role) — a resolver can null a
       field's value but cannot remove it from the response *shape* the way
       REST's ``to_representation`` pops a dict key. Absence is REST's
       contract; null is GraphQL's, because that is what its architecture can
       actually deliver.
    2. **PII masking**, unchanged from before this gate existed: the raw
       attribute is returned only when the requesting user may view raw PII
       (:func:`snapadmin.masking.user_can_view_pii`), otherwise the value is
       passed through :func:`snapadmin.masking.mask_field`, so a field's own
       ``SNAPADMIN_MASKING_RULES`` entry applies here exactly as it does in
       REST.

    Attached to every field named in either ``get_masked_fields()`` or an
    ``api_field_permissions`` ``"read"`` entry (see the call site below) — a
    field with neither never gets a resolver here at all. **Masking itself
    only applies when the field is actually in ``get_masked_fields()``** —
    a field reached only through the permission gate (no masking rule at
    all) returns its raw value once the gate passes, rather than falling
    through to the default masker just because a resolver happens to be
    attached; the two guards are independent; one being configured must
    never imply the other. Fails closed on both — an absent or anonymous
    user gets the permission-denied/masked outcome, never the raw value.
    """

    def resolve_masked(root: Model, info: GraphQLResolveInfo) -> object:
        user = getattr(info.context, "user", None)
        model = type(root)
        if not user_can_access_field(user, model, field_name, write=False):
            return None
        value = getattr(root, field_name)
        opts = root._meta
        model_name = str(opts.model_name)
        if field_name not in get_masked_fields(opts.app_label, model_name):
            return value
        if user_can_view_pii(user):
            return value
        return mask_field(opts.app_label, model_name, field_name, value, user)

    return resolve_masked


class SnapGraphQLView(GraphQLView):
    """GraphQLView that also accepts SnapAdmin API tokens.

    Session-authenticated users (e.g. GraphiQL inside the admin) pass through
    unchanged; when the request is anonymous but carries an ``Authorization:
    Token`` header, it is validated with the same backend the REST API uses.
    CSRF is exempted because token clients carry no cookies — the schema is
    read-only (no mutations) and every resolver enforces auth itself.
    """

    @method_decorator(csrf_exempt)
    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            from rest_framework.exceptions import AuthenticationFailed
            from snapadmin.api.authentication import APITokenAuthentication

            try:
                result = APITokenAuthentication().authenticate(request)
            except AuthenticationFailed:
                result = None
            if result is not None:
                request.user, request.auth = result

        # #FUT1b: rebind the current tenant from request.user as resolved
        # just above — SnapTenantMiddleware already bound one from the
        # Django-middleware-layer request.user, stale for a token-
        # authenticated GraphQL caller (correct already for session auth,
        # e.g. GraphiQL inside the admin). A single `with` suffices here,
        # unlike the REST viewsets (see SnapAPIAuthMixin.initial /
        # finalize_response) — this dispatch() is one Python scope.
        from snapadmin.tenancy import resolve_tenant_for_request, use_tenant

        try:
            tenant = resolve_tenant_for_request(request)
        except PermissionDenied as exc:
            # A tenant-bound token whose owner lost the tenant: the GraphQL error
            # shape, not Django's HTML page.
            return JsonResponse({"errors": [{"message": str(exc)}]}, status=403)
        with use_tenant(tenant):
            return super().dispatch(request, *args, **kwargs)


def _build_object_type(model: type[Model], type_name: str, type_attrs: dict, excluded: list[str]):
    """Build one model's ``DjangoObjectType``; a field graphene cannot convert costs
    that field, not the model (#EXT3h) — dropped, logged as
    ``graphql_field_skipped``, and the type built again without it."""
    try:
        return type(type_name, (DjangoObjectType,), type_attrs)
    except Exception:
        unconvertible = _unconvertible_fields(model)
        if not unconvertible:
            raise
    for skipped_field, reason in sorted(unconvertible.items()):
        logger.warning(
            "graphql_field_skipped", model=model.__name__, field=skipped_field, error=reason
        )
        type_attrs.pop(f"resolve_{skipped_field}", None)
    type_attrs["Meta"] = type(
        "Meta", (), {"model": model, "exclude": sorted({*excluded, *unconvertible})}
    )
    return type(type_name, (DjangoObjectType,), type_attrs)


def get_dynamic_graphql_schema():
    # graphene.ObjectType collects its fields/resolvers via a metaclass at
    # class-creation time, so attributes must be passed in the namespace dict
    # rather than added later with setattr() (setattr does NOT register fields).
    query_attrs: dict = {}

    for model in apps.get_models():
        if is_registered(model):
            try:
                type_name = f"{model._meta.app_label.capitalize()}{model.__name__}Type"

                # Create the DjangoObjectType dynamically, honouring the model's
                # API field exposure control (same exclusion as REST serializers).
                excluded = list(get_model_meta(model, "api_exclude_fields", []) or [])
                if excluded:
                    meta_attr = type('Meta', (), {'model': model, 'exclude': excluded})
                else:
                    meta_attr = type('Meta', (), {'model': model, 'fields': "__all__"})

                # Namespace for the DjangoObjectType. get_queryset extends the
                # per-model view-permission check to every relation traversed
                # from this type; per-field resolvers mask configured PII and
                # enforce api_field_permissions reads (#FUT3b) so neither ever
                # leaves GraphQL unguarded (mirroring the REST serializer).
                type_attrs: dict = {'Meta': meta_attr, 'get_queryset': _make_relation_guard(model)}
                guarded_fields = set(
                    get_masked_fields(model._meta.app_label, model._meta.model_name)
                )
                guarded_fields |= {
                    field
                    for field, rule in (
                        get_model_meta(model, "api_field_permissions", {}) or {}
                    ).items()
                    if isinstance(rule, dict) and rule.get("read")
                }
                for guarded_field in guarded_fields:
                    if guarded_field not in excluded:
                        type_attrs[f"resolve_{guarded_field}"] = _make_masked_resolver(
                            guarded_field
                        )
                object_type = _build_object_type(model, type_name, type_attrs, excluded)

                # Add fields to Query
                field_name = f"{model._meta.app_label}_{model.__name__.lower()}"
                list_field_name = f"all_{model._meta.app_label}_{model.__name__.lower()}s"

                # Use factories for resolvers to correctly bind the model class
                def make_single_resolver(m):
                    def resolve_single(self, info, id):
                        _check_access(info, m)
                        # objects.get is ES-aware for ES_ONLY models (EsManager)
                        return m.objects.get(pk=id)

                    return resolve_single

                def make_list_resolver(m):
                    def resolve_list(self, info, search=None, first=None, offset=None):
                        _check_access(info, m)
                        if search:
                            qs = _search(m, info.context.user, search, first)
                        else:
                            qs = m.objects.all()
                        offset = offset or 0
                        if first is not None:
                            return qs[offset : offset + first]
                        if offset:
                            return qs[offset:]
                        return qs

                    return resolve_list

                query_attrs[field_name] = graphene.Field(object_type, id=graphene.ID(required=True))
                query_attrs[f"resolve_{field_name}"] = make_single_resolver(model)

                query_attrs[list_field_name] = graphene.List(
                    object_type,
                    search=graphene.String(),
                    first=graphene.Int(),
                    offset=graphene.Int(),
                )
                query_attrs[f"resolve_{list_field_name}"] = make_list_resolver(model)
            except Exception as exc:
                # Skip models that can't be introspected (e.g. no DB table for non-managed)
                logger.warning(
                    "graphql_model_skipped",
                    model=model.__name__,
                    error=str(exc),
                )
                continue

    Query = type("Query", (graphene.ObjectType,), query_attrs)
    return graphene.Schema(query=Query)


schema = get_dynamic_graphql_schema()
