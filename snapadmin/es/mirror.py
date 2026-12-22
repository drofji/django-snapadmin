"""
snapadmin/es/mirror.py

The Elasticsearch mirror of a model: :class:`EsMirrorMixin` and the process-wide
state behind it. ``SnapModel`` inherits it, so every name here stays reachable
from ``snapadmin.models`` — the public import path.

Not imported by ``snapadmin.es`` itself: it declares a model, which needs the app
registry. It must not import ``snapadmin.models`` at module level.
"""

import os
import secrets
import threading
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from datetime import timedelta
from typing import Any, NoReturn, cast

from django.conf import settings
from django.core.exceptions import FieldDoesNotExist, FieldError, ImproperlyConfigured
from django.core.signals import setting_changed
from django.db import models, router

from snapadmin import retention
from snapadmin.conf import get_setting
from snapadmin.es.backend import (
    _factory_client,
    bulk_helpers,
    client_class,
    client_kwargs,
    index_document,
)
from snapadmin.es.errors import SnapEsBulkError, SnapEsUnavailable, is_not_found
from snapadmin.es.query import compile_es_query
from snapadmin.es.queryset import EsQuerySet
from snapadmin.es.storage import EsStorageMode
from snapadmin.logging_config import get_logger
from snapadmin.registry import get_model_meta, is_snap_model

# The name log filters match on: these records came from snapadmin.models.
logger = get_logger("snapadmin.models")


# ES field types that support exact (term/terms) matching directly. Analysed
# ``text`` is deliberately excluded — a term query against it matches individual
# analysed tokens, not the stored value, which is almost never what a caller of
# es_filter() intends; text fields are routed to their keyword sub-field instead.
_ES_EXACT_FILTER_TYPES = frozenset(
    {
        "keyword",
        "constant_keyword",
        "wildcard",
        "boolean",
        "long",
        "integer",
        "short",
        "byte",
        "double",
        "float",
        "half_float",
        "scaled_float",
        "unsigned_long",
        "date",
        "date_nanos",
        "ip",
        "version",
    }
)
# Sub-field types under a ``text`` field's ``fields`` that a term filter can use.
_ES_KEYWORD_SUBFIELD_TYPES = frozenset({"keyword", "constant_keyword", "wildcard"})
# Default number of buckets returned per ``es_aggregate`` facet (ES's own
# ``terms`` aggregation default), overridable per call via ``size=``.
_ES_DEFAULT_AGG_SIZE = 10
# "query= was not passed": ``None`` can be a term value.
_NO_QUERY: Any = object()


# ===========================================================================
# Process-wide Elasticsearch state (#EXT3k)
# ===========================================================================

#: One client per cluster configuration, and the indices already ensured. Every
#: save used to build a fresh ``Elasticsearch`` (a new connection pool and TLS
#: handshake) and re-send ``indices.exists`` + ``put_mapping`` — a cluster-state
#: update — before indexing one document. Keyed by pid, so a forked worker
#: (Celery prefork, gunicorn ``--preload``) never shares its parent's sockets.
_ES_CLIENTS: dict[tuple, Any] = {}
_ES_ENSURED: set[tuple[int, str]] = set()
_ES_STATE_LOCK = threading.Lock()

#: Settings that point at a different cluster or client: changing one forgets
#: every cached client and ensured index.
_ES_STATE_SETTINGS = frozenset(
    {
        "ELASTICSEARCH_URL",
        "ELASTICSEARCH_KWARGS",
        "ELASTICSEARCH_ENABLED",
        "SNAPADMIN_ES_CLIENT_FACTORY",
        "SNAPADMIN_SEARCH_BACKEND",
    }
)


def _forget_es_state(**kwargs: Any) -> None:
    """Drop every cached client and ensured index (a settings change, a test)."""
    with _ES_STATE_LOCK:
        _ES_CLIENTS.clear()
        _ES_ENSURED.clear()


def _forget_es_state_on_setting_change(*, setting: str, **kwargs: Any) -> None:
    if setting in _ES_STATE_SETTINGS:
        _forget_es_state()


setting_changed.connect(_forget_es_state_on_setting_change, dispatch_uid="snapadmin.es_state")


#: Per-thread "the caller is clearing the mirror itself" flag — see
#: :func:`suppress_es_delete_receiver`. Thread-local because a request/worker
#: thread running a bulk purge must not silence the receiver for every other
#: thread deleting rows at the same time.
_es_delete_state = threading.local()


@contextmanager
def suppress_es_delete_receiver() -> Iterator[None]:
    """Stand the per-row ``post_delete`` mirror cleanup down inside this block.

    For a caller that clears the mirror itself in one bulk call
    (:meth:`SnapModel.delete_pks_from_es`) and would otherwise pay for the same
    documents twice — once per row through the receiver, once in bulk::

        pks = list(qs.values_list("pk", flat=True))
        with suppress_es_delete_receiver():
            qs.delete()
        Product.delete_pks_from_es(pks)

    Nothing is lost by skipping it: the block's deletes are cleared by the bulk
    call instead. Leaving it out is safe too — the two overlap harmlessly, since
    removing an already-removed document is a no-op — it is only wasted work.

    Suppression is per thread and restored on exit (including on an exception),
    so a worker running a bulk purge never silences the mirror for another
    thread deleting rows at the same time. It does not reach a delete performed
    in *another* thread, process or Celery worker, which is the point.
    """
    previous = getattr(_es_delete_state, "suppressed", False)
    _es_delete_state.suppressed = True
    try:
        yield
    finally:
        _es_delete_state.suppressed = previous


def _es_key_mapping(field: Any) -> dict:
    """The mapping of a primary or foreign key, taken from the key it holds.

    Integer keys are ``long``; everything else (UUID, char, …) is ``keyword``,
    which Elasticsearch would otherwise reject document by document.
    """
    while field.is_relation:
        field = field.target_field
    return {"type": "long" if isinstance(field, models.IntegerField) else "keyword"}


class EsMirrorMixin(models.Model):
    """Abstract base that mirrors a model's rows into Elasticsearch.

    ``SnapModel`` includes it. A plain model gets the same mirror by inheriting
    it next to ``@snap_model``, which is what registers the model for reindexing
    and the API (``snapadmin.E034``)::

        @snap_model(search_fields=["sku"])
        class Stock(EsMirrorMixin, models.Model):
            sku = models.CharField(max_length=64)

            es_storage_mode = EsStorageMode.DUAL
            es_auto_mapping = True

    The ``es_*`` class attributes are those of ``SnapModel``; the decorator takes
    none of them. ``EsStorageMode.ES_ONLY`` needs ``SnapModel``
    (``snapadmin.E033``). ``es_count``, ``es_aggregate`` and ``es_scan(source=False)``
    answer from the index alone, so a filtering default manager does not apply to
    them. ``bulk_create``, ``bulk_update`` and ``QuerySet.update`` are not mirrored.
    """

    class Meta:
        abstract = True

    @classmethod
    def _es_mirrors(cls) -> bool:
        """Whether this model's rows have documents in Elasticsearch."""
        return bool(cls.es_index_enabled or cls.es_storage_mode != EsStorageMode.DB_ONLY)

    @classmethod
    def _es_manager(cls) -> Any:
        """The manager rows are read back through, so its filtering applies."""
        return cls._default_manager

    @classmethod
    def _require_es_only_support(cls) -> None:
        """Refuse ``ES_ONLY`` outside ``SnapModel``: it needs ``EsManager``."""
        if cls.es_storage_mode == EsStorageMode.ES_ONLY and not is_snap_model(cls):
            raise ImproperlyConfigured(
                f"{cls.__name__}: es_storage_mode = ES_ONLY requires SnapModel "
                "(snapadmin.E033); use DUAL."
            )

    @classmethod
    def _es_fallback_search_fields(cls) -> list[str]:
        """The fields the database answers a search with when Elasticsearch cannot."""
        declared = get_model_meta(cls, "search_fields", None) or ()
        return [name.lstrip("^=@$") for name in declared]

    # Elasticsearch integration
    es_index_enabled = False
    es_storage_mode = EsStorageMode.DB_ONLY
    es_index_name = None
    es_mapping = None

    # Optional index-level settings applied when the ES index is first created —
    # e.g. custom analyzers under "analysis", "number_of_shards", "number_of_replicas".
    # Existing indexes are never altered (most index settings are static in ES);
    # to apply a change, delete the index and run es_reindex_all().
    es_index_settings: dict | None = None

    # Automatic ES mapping derivation. When True, the index mapping is derived
    # from the model's concrete fields — Char/Text → text with a ".raw" keyword
    # subfield (exact match / aggregations), Email/Slug/URL/UUID/IP/File →
    # keyword, integers/FK → long, Float → double, Decimal → scaled_float,
    # Date/DateTime → date, Boolean → boolean, JSON → object. Entries declared
    # in es_mapping override or extend the derived ones, so you only write
    # mappings for the fields that need something special.
    es_auto_mapping: bool = False

    # Automatic ES query routing for the REST API (DUAL mode only).
    # When True (default) and the model's data is mirrored in Elasticsearch
    # (es_storage_mode = DUAL), full-text `?search=` API requests are executed
    # against ES (fuzzy, relevance-ranked) instead of DB `icontains` — plain
    # listings and filters stay on the database. Set False to keep every API
    # query on the DB for this model; the global kill-switch is the
    # SNAPADMIN_ES_QUERY_ROUTING setting.
    es_query_routing: bool = True

    @classmethod
    def get_es_index_name(cls) -> str:
        return (
            cls.es_index_name
            or f"snap_{cls._meta.app_label}_{cast(str, cls._meta.model_name).lower()}"
        )

    @classmethod
    def get_es_client(cls):
        """Build the Elasticsearch client for this model.

        Connection is configurable beyond the URL:

        ``SNAPADMIN_SEARCH_BACKEND`` picks the client (see
        :mod:`snapadmin.es.backend`); both backends use these settings:

        - ``ELASTICSEARCH_KWARGS`` — dict merged into the ``Elasticsearch(...)``
          constructor (``api_key``, ``basic_auth``, ``ca_certs``,
          ``verify_certs``, ``retry_on_timeout``, ``max_retries``,
          ``request_timeout`` — overrides the default 5s — etc.).
        - ``SNAPADMIN_ES_CLIENT_FACTORY`` — dotted path to a zero-argument
          callable returning a ready client; takes precedence over everything
          else for fully custom setups (cloud_id, sniffing, custom transport).
        """
        client = _factory_client()
        if client is not None:
            return client

        client_type = client_class()
        url = getattr(settings, "ELASTICSEARCH_URL", "http://localhost:9200")
        kwargs = client_kwargs(
            {"request_timeout": 5, **getattr(settings, "ELASTICSEARCH_KWARGS", {})}
        )
        # One client per process and configuration (#EXT3k); the factory path
        # above is the project's own and is called as written — it owns caching.
        key = (os.getpid(), client_type, url, repr(sorted(kwargs.items())))
        with _ES_STATE_LOCK:
            client = _ES_CLIENTS.get(key)
            if client is None:
                client = _ES_CLIENTS[key] = client_type([url], **kwargs)
        return client

    @staticmethod
    def _derive_es_field_mapping(field) -> dict | None:
        """Best-fit ES mapping for one Django model field (es_auto_mapping).

        An encrypted field is never mapped. Indexing it would ship the
        plaintext to a second datastore — usually a different host, commonly
        with weaker access control and no encryption at rest — which is the
        opposite of what declaring the column encrypted asked for. Excluding it
        here is the default; ``snapadmin.E020`` catches an explicit
        ``es_mapping`` that names one anyway.
        """
        if getattr(field, "is_snap_encrypted", False):
            return None
        # Most-specific classes first — Email/Slug/URL subclass CharField,
        # DateTimeField subclasses DateField, ImageField subclasses FileField.
        if isinstance(
            field,
            (
                models.EmailField,
                models.SlugField,
                models.URLField,
                models.UUIDField,
                models.GenericIPAddressField,
                models.FileField,
                models.DurationField,
                models.TimeField,
            ),
        ):
            return {"type": "keyword"}
        if isinstance(field, (models.CharField, models.TextField)):
            return {
                "type": "text",
                "fields": {"raw": {"type": "keyword", "ignore_above": 256}},
            }
        if isinstance(field, models.BooleanField):
            return {"type": "boolean"}
        if isinstance(field, models.DecimalField):
            return {"type": "scaled_float", "scaling_factor": 100}
        if isinstance(field, models.FloatField):
            return {"type": "double"}
        if isinstance(field, models.ForeignKey):  # covers OneToOneField
            return _es_key_mapping(field)
        if isinstance(field, models.IntegerField):
            return {"type": "long"}
        if isinstance(field, models.DateTimeField) or isinstance(field, models.DateField):
            return {"type": "date"}
        if isinstance(field, models.JSONField):
            return {"type": "object"}
        return None

    @classmethod
    def get_es_mapping(cls) -> dict | None:
        """The effective ES mapping: explicit ``es_mapping``, optionally merged
        on top of the mapping auto-derived from model fields (``es_auto_mapping``)."""
        if not cls.es_auto_mapping:
            return cls.es_mapping

        derived: dict = {}
        for field in cls._meta.get_fields():
            if not getattr(field, "concrete", False) or field.many_to_many:
                continue
            if getattr(field, "primary_key", False):
                continue  # "id" is always mapped explicitly as the document id
            mapping = cls._derive_es_field_mapping(field)
            if mapping:
                derived[field.name] = mapping
        if cls.es_mapping:
            derived.update(cls.es_mapping)
        return derived

    def get_es_document(self) -> dict:
        doc = {"id": self.pk}
        model = type(self)
        mapping = model.get_es_mapping()
        if mapping:
            for field_name in mapping.keys():
                # Defence in depth behind snapadmin.E020: a check is a message,
                # and a message can be silenced. An encrypted value never leaves
                # for Elasticsearch regardless of what the mapping says.
                from snapadmin import audit

                if audit.field_is_encrypted(model, field_name):
                    continue
                val: Any = getattr(self, field_name, None)
                if hasattr(val, "pk"):
                    val = val.pk
                elif isinstance(val, (timedelta,)):
                    val = str(val)
                doc[field_name] = val
        return doc

    @classmethod
    def es_reindex_only_fields(cls) -> list[str] | None:
        """Field names a reindex queryset can ``.only(*fields)`` down to.

        :meth:`get_es_document` reads only the primary key plus the keys of
        :meth:`get_es_mapping`, so a bulk reindex has no need to fetch every column
        (a wide table's large ``TEXT`` bodies are dead weight). This returns the
        concrete local field names to load — the pk plus each mapped field — so the
        runner can restrict the queryset with ``.only()``.

        Returns ``None`` when the restriction can't be proven safe: a mapping key
        that isn't a concrete local field (a property, a relation-spanning path, a
        many-to-many) may itself read columns that ``.only()`` would defer, turning
        every row into an extra query. In that case the caller fetches all columns
        (today's behaviour). An empty mapping yields just the pk.
        """
        fields = [cls._meta.pk.name]
        mapping = cls.get_es_mapping()
        if not mapping:
            return fields
        for key in mapping:
            try:
                field = cls._meta.get_field(key)
            except FieldDoesNotExist:
                return None
            if not getattr(field, "concrete", False) or field.many_to_many:
                return None
            fields.append(field.name)
        return fields

    @classmethod
    def _ensure_es_index_and_mapping(cls) -> bool:
        """Create the index, or add new fields to its mapping — ``True`` on success.

        Run by ``post_migrate``, the reindex paths, and — at most once per process
        and index, see :meth:`_ensure_es_index_once` — before a document is indexed.
        A success is remembered, so the next save does not repeat the round-trips.
        """
        if not (cls.es_index_enabled or cls.es_storage_mode != EsStorageMode.DB_ONLY):
            return False
        if not getattr(settings, "ELASTICSEARCH_ENABLED", False):
            return False

        try:
            es = cls.get_es_client()
            index_name = cls.get_es_index_name()
            # An integer id is "long": ES_ONLY ids use the whole BigAutoField range.
            body = {"mappings": {"properties": {"id": _es_key_mapping(cls._meta.pk)}}}
            effective_mapping = cls.get_es_mapping()
            if effective_mapping:
                body["mappings"]["properties"].update(effective_mapping)
            if cls.es_index_settings:
                # Index-level settings (analyzers, shards, …) apply on creation
                # only — put_mapping below cannot change them on a live index.
                body["settings"] = cls.es_index_settings

            if not es.indices.exists(index=index_name):
                es.indices.create(index=index_name, body=body)
            else:
                # Update existing mapping (only adds new fields)
                # Only the project's own entries: an index created before
                # 0.1.0b12 maps "id" as integer, a type ES cannot change in
                # place, and asking it to would fail every mapping update.
                es.indices.put_mapping(
                    index=index_name,
                    body={"properties": dict(effective_mapping or {})},
                )
        except Exception as exc:
            logger.warning(
                "es_ensure_index_failed",
                model=cls.__name__,
                index=cls.get_es_index_name(),
                error=str(exc),
            )
            return False
        with _ES_STATE_LOCK:
            _ES_ENSURED.add((os.getpid(), index_name))
        return True

    @classmethod
    def _ensure_es_index_once(cls) -> None:
        """Ensure the index unless this process already did (#EXT3k).

        An index deleted behind SnapAdmin's back is not noticed until an indexing
        call fails (which forgets it again) — after deleting one by hand, run
        ``snapadmin_reindex``, or ES may auto-create it with a dynamic mapping.
        """
        with _ES_STATE_LOCK:
            if (os.getpid(), cls.get_es_index_name()) in _ES_ENSURED:
                return
        cls._ensure_es_index_and_mapping()

    def index_in_es(self) -> None:
        """Write this row's document to the index.

        With ``ELASTICSEARCH_ENABLED=False`` nothing is written and nothing is
        raised — for an ``ES_ONLY`` model too, so its ``save()`` stores nothing.
        A failure is logged for a model with a database table; an ``ES_ONLY``
        model has no other copy and raises :class:`SnapEsUnavailable`.
        """
        if not (
            self.es_index_enabled or self.es_storage_mode != EsStorageMode.DB_ONLY
        ) or not getattr(settings, "ELASTICSEARCH_ENABLED", False):
            return
        index_name = self.get_es_index_name()
        try:
            es = self.get_es_client()
            self._ensure_es_index_once()
            index_document(es, index=index_name, id=self.pk, document=self.get_es_document())
        except Exception as exc:
            # The index may be gone or broken: ensure it again on the next save.
            with _ES_STATE_LOCK:
                _ES_ENSURED.discard((os.getpid(), index_name))
            logger.warning(
                "es_index_document_failed",
                model=type(self).__name__,
                pk=self.pk,
                error=str(exc),
            )
            if self.es_storage_mode == EsStorageMode.ES_ONLY:
                raise SnapEsUnavailable(
                    f"{type(self).__name__}: Elasticsearch could not store the document; "
                    "nothing was saved."
                ) from exc

    def delete_from_es(self) -> None:
        if not (
            self.es_index_enabled or self.es_storage_mode != EsStorageMode.DB_ONLY
        ) or not getattr(settings, "ELASTICSEARCH_ENABLED", False):
            return
        try:
            es = self.get_es_client()
            response = es.delete(index=self.get_es_index_name(), id=self.pk, ignore=[404])
            # An already-absent document answers "not_found" without an "error";
            # a missing index answers with one, and nothing is known to be gone.
            if self.es_storage_mode == EsStorageMode.ES_ONLY and "error" in response:
                raise SnapEsUnavailable(str(response["error"]))
        except Exception as exc:
            logger.warning(
                "es_delete_document_failed",
                model=type(self).__name__,
                pk=self.pk,
                error=str(exc),
            )
            if self.es_storage_mode == EsStorageMode.ES_ONLY:
                raise SnapEsUnavailable(
                    f"{type(self).__name__}: Elasticsearch could not delete the document; "
                    "it may still be stored."
                ) from exc

    @classmethod
    def _generate_es_only_pk(cls) -> int:
        # ES_ONLY models have no DB sequence, so we mint the id ourselves. A small
        # random range collides quickly (and would silently overwrite an existing ES
        # document), so we draw from the full 63-bit BigAutoField space and, when ES
        # is reachable, re-roll on the rare chance the id already exists.
        max_id = 9223372036854775807
        candidate = secrets.randbelow(max_id) + 1
        if not getattr(settings, "ELASTICSEARCH_ENABLED", False):
            return candidate
        try:
            es = cls.get_es_client()
            index_name = cls.get_es_index_name()
            for _attempt in range(5):
                if not es.exists(index=index_name, id=candidate):
                    return candidate
                candidate = secrets.randbelow(max_id) + 1
        except Exception as exc:
            logger.warning(
                "es_pk_existence_check_failed",
                model=cls.__name__,
                error=str(exc),
            )
        return candidate

    def save(self, *args, **kwargs):
        self._require_es_only_support()
        if self.es_storage_mode == EsStorageMode.ES_ONLY:
            # Skip DB save for ES_ONLY models
            if not self.pk:
                # Mint a collision-resistant id (no DB sequence exists for ES_ONLY).
                self.pk = self._generate_es_only_pk()
            self.index_in_es()
            return

        super().save(*args, **kwargs)
        if self.es_storage_mode == EsStorageMode.DUAL:
            self.index_in_es()

    def delete(self, *args, **kwargs):
        self._require_es_only_support()
        if self.es_storage_mode == EsStorageMode.ES_ONLY:
            # Skip DB delete for ES_ONLY models
            self.delete_from_es()
            return

        self.delete_from_es()  # For DUAL mode, ensure ES sync
        # The DB delete below fires post_delete, whose receiver clears the ES
        # mirror for rows that never pass through here (QuerySet.delete(), a
        # cascade). This row already went through it, so mark it done — the
        # receiver must not spend a second round trip re-deleting the document.
        self._snap_es_mirror_cleared = True
        return super().delete(*args, **kwargs)

    @classmethod
    def _es_search_fields(cls) -> list[str]:
        """Text-capable fields from ``es_mapping`` for full-text queries.

        Restricting the ``multi_match`` to text fields avoids ES parse errors
        when the mapping mixes in numeric/date/boolean fields. Falls back to
        ``["*"]`` when the mapping declares no text fields (or there is no
        mapping at all) so search keeps working on loosely-mapped indexes.
        """
        text_types = {"text", "match_only_text", "search_as_you_type"}
        fields = [
            name
            for name, mapping in (cls.get_es_mapping() or {}).items()
            if isinstance(mapping, dict) and mapping.get("type") in text_types
        ]
        return fields or ["*"]

    @staticmethod
    def _tag_search_backend(qs, backend: str):
        """Mark a search result with the backend that actually produced it.

        Read by the REST viewset for the ``X-Snap-Query-Backend`` header, so
        the header reflects reality even when ES failed and the DB fallback
        answered the query.
        """
        qs._snap_search_backend = backend
        return qs

    @classmethod
    def _raise_unless_index_missing(cls, exc: Exception) -> None:
        """A failed ``ES_ONLY`` search raises; with no index yet, nothing was stored."""
        if not is_not_found(exc):
            raise SnapEsUnavailable(
                f"{cls.__name__} is ES_ONLY and Elasticsearch could not be searched."
            ) from exc

    @classmethod
    def es_search(cls, query_string=None, limit=None, fields=None):
        """
        Search for records. Uses Elasticsearch if enabled, falls back to DB.

        ``fields`` is an optional allowlist of field names the term may match,
        applied to the Elasticsearch ``multi_match`` and to the database
        fallback's search fields alike; ``None`` searches all of them. A term
        with no field left matches nothing. Without a term it has no effect.
        Narrow it for a caller who may not see every field: a match or no-match
        on a hidden one reveals its value.

        A failed search is logged as ``es_search_failed``. An ``ES_ONLY`` model
        has no database to fall back to and raises :class:`SnapEsUnavailable`,
        except when its index does not exist yet: then the result is empty.
        """
        limit = limit or 20
        use_es = (cls.es_index_enabled or cls.es_storage_mode != EsStorageMode.DB_ONLY) and getattr(
            settings, "ELASTICSEARCH_ENABLED", False
        )

        allowed = None if fields is None or not query_string else set(fields)

        if use_es:
            es_fields = cls._es_search_fields() if query_string else []
            if allowed is not None:
                es_fields = [name for name in es_fields if name in allowed]
                if not es_fields:
                    # Never send an empty list: Elasticsearch then searches its
                    # default fields.
                    empty = (
                        EsQuerySet(cls, [])
                        if cls.es_storage_mode == EsStorageMode.ES_ONLY
                        else cls._es_manager().none()
                    )
                    return cls._tag_search_backend(empty, "elasticsearch")
            try:
                es = cls.get_es_client()
                query = (
                    {
                        "multi_match": {
                            "query": query_string,
                            "fields": es_fields,
                            "fuzziness": "AUTO",
                            # Ignore type-mismatch parse errors (e.g. a text query
                            # hitting a numeric field) instead of failing the search.
                            "lenient": True,
                        }
                    }
                    if query_string
                    else {"match_all": {}}
                )
                query = cls._with_tenant_es_scope(query)
                response = es.search(
                    index=cls.get_es_index_name(),
                    body={
                        "query": query,
                        "size": limit,
                    },
                )
                hits = response.get("hits", {}).get("hits", [])

                if cls.es_storage_mode == EsStorageMode.ES_ONLY:
                    # Return EsQuerySet built from ES data
                    results = []
                    for hit in hits:
                        data = hit["_source"]
                        obj = cls(**{k: v for k, v in data.items() if k != "id"})
                        obj.pk = data.get("id")
                        results.append(obj)
                    return cls._tag_search_backend(EsQuerySet(cls, results), "elasticsearch")

                pks = [hit["_source"]["id"] for hit in hits]
                preserved = models.Case(
                    *[models.When(pk=pk, then=pos) for pos, pk in enumerate(pks)]
                )
                return cls._tag_search_backend(
                    cls._es_manager().filter(pk__in=pks).order_by(preserved), "elasticsearch"
                )
            except Exception as exc:
                logger.warning(
                    "es_search_failed",
                    model=cls.__name__,
                    query=query_string,
                    fallback="none" if cls.es_storage_mode == EsStorageMode.ES_ONLY else "db",
                    error=str(exc),
                )
                if cls.es_storage_mode == EsStorageMode.ES_ONLY:
                    cls._raise_unless_index_missing(exc)

        # Fallback to DB search using search_fields (only for non-ES_ONLY)
        if cls.es_storage_mode == EsStorageMode.ES_ONLY:
            return cls._tag_search_backend(EsQuerySet(cls, []), "elasticsearch")

        query_string = query_string or ""
        search_fields = cls._es_fallback_search_fields()
        if allowed is not None:
            search_fields = [name for name in search_fields if name in allowed]
        q_objects = models.Q()
        for field in search_fields:
            if field == "id":
                try:
                    q_objects |= models.Q(id=int(query_string))
                except ValueError:
                    pass
                continue
            q_objects |= models.Q(**{f"{field}__icontains": query_string})

        if q_objects:
            return cls._tag_search_backend(
                cls._es_manager().filter(q_objects).distinct(), "database"
            )
        if query_string:
            # A term with no field to match it against matches nothing — returning
            # every row made a search look like it found the whole table (#EXT3a sweep).
            return cls._tag_search_backend(cls._es_manager().none(), "database")
        return cls._tag_search_backend(cls._es_manager().all(), "database")

    @classmethod
    def snap_search(cls, query_string=None, limit=None, fields=None):
        """Public alias for es_search — preferred entry point for external callers."""
        if fields is None:
            # An override of es_search written without ``fields`` keeps working.
            return cls.es_search(query_string=query_string, limit=limit)
        return cls.es_search(query_string=query_string, limit=limit, fields=fields)

    @classmethod
    def _resolve_es_term_field(cls, key: str) -> str:
        """Resolve an ``es_filter`` term key to its ES field path.

        Walks the effective ES mapping (:meth:`get_es_mapping`): a ``__`` in the
        key descends into an ``object``/``nested`` field's ``properties`` (so a
        JSON-mapped column can be filtered by key path, e.g. ``payload__status``),
        an exact-type leaf (keyword/boolean/numeric/date/ip) filters directly,
        and a ``text`` leaf is redirected to its keyword sub-field. Raises
        ``ValueError`` for an unknown field, a container without the requested
        sub-field, or an analysed ``text`` field that has no keyword sub-field.
        """
        node = cls.get_es_mapping() or {}
        *parents, leaf = key.split("__")
        path: list[str] = []

        def entry(container: object, part: str) -> dict:
            if not isinstance(container, dict) or part not in container:
                resolved = ".".join(path + [part])
                raise ValueError(
                    f"{cls.__name__}.es_filter: unknown ES field {key!r} "
                    f"(no mapping for {resolved!r})"
                )
            return container[part]

        for part in parents:
            node = entry(node, part).get("properties")  # type: ignore[assignment]
            path.append(part)
            if node is None:
                raise ValueError(
                    f"{cls.__name__}.es_filter: {'.'.join(path)!r} has no "
                    f"sub-fields to resolve {key!r}"
                )
        field_def = entry(node, leaf)
        path.append(leaf)
        ftype = field_def.get("type")
        if ftype in _ES_EXACT_FILTER_TYPES:
            return ".".join(path)
        if ftype == "text":
            subfields = field_def.get("fields") or {}
            for sub_name, sub_def in subfields.items():
                if isinstance(sub_def, dict) and sub_def.get("type") in _ES_KEYWORD_SUBFIELD_TYPES:
                    return ".".join(path + [sub_name])
            raise ValueError(
                f"{cls.__name__}.es_filter: field {key!r} is an analysed text "
                f"field with no keyword sub-field; term filters need a keyword "
                f"mapping (add fields={{'raw': {{'type': 'keyword'}}}} to its es_mapping)"
            )
        raise ValueError(
            f"{cls.__name__}.es_filter: field {key!r} of ES type {ftype!r} is not term-filterable"
        )

    @classmethod
    def _tenant_es_term(cls) -> tuple[str, Any] | None:
        """``(es_field, value)`` enforcing this model's tenant scope on a direct
        Elasticsearch query, or ``None`` when nothing needs enforcing.

        The ES-native query methods (:meth:`es_search`, :meth:`es_filter`,
        :meth:`es_aggregate`, :meth:`es_count`, :meth:`es_scan`) build their
        own query body and, for ``ES_ONLY`` models, reconstruct objects
        straight from the ES response — they never reach
        :meth:`EsManager.get_queryset`'s scoping hook the way ``cls.objects``
        does. So the tenant constraint has to be forced into the query body
        itself here.

        ``None`` when :meth:`~snapadmin.tenancy.is_tenant_scoped` is false,
        or inside :func:`~snapadmin.tenancy.use_all_tenants`. With **no**
        tenant bound — including a tenant field this model's ES mapping does
        not carry at all — resolves to a term that can never match a real
        document (Elasticsearch's own ``_id`` field against a value no
        document will ever have), so Elasticsearch itself enforces the empty
        result: one fail-closed shape, not a second "return nothing" branch
        duplicated in every caller.
        """
        from snapadmin.tenancy import (
            ALL_TENANTS,
            get_current_tenant,
            is_tenant_scoped,
            _tenant_model_field_name,
        )

        if not is_tenant_scoped(cls):
            return None
        current = get_current_tenant()
        if current is ALL_TENANTS:
            return None
        if current is None:
            return ("_id", "__snapadmin_no_tenant_context__")
        # The document keys a foreign key by its field name, however tenant_field spells it.
        field_name = _tenant_model_field_name(cls)
        try:
            es_field = cls._resolve_es_term_field(field_name)
        except ValueError:
            logger.warning("tenant_field_not_es_mapped", model=cls.__name__, field=field_name)
            return ("_id", "__snapadmin_no_tenant_context__")
        return (es_field, current)

    @classmethod
    def _with_tenant_es_scope(cls, query: dict) -> dict:
        """Wrap a full-text ``query`` body (:meth:`es_search`'s shape) in the
        tenant filter clause from :meth:`_tenant_es_term`, unchanged when
        there is nothing to enforce."""
        term = cls._tenant_es_term()
        if term is None:
            return query
        field, value = term
        return {"bool": {"must": [query], "filter": [{"term": {field: value}}]}}

    @classmethod
    def _resolve_es_terms(cls, terms: dict) -> dict:
        """``**terms`` resolved through :meth:`_resolve_es_term_field`, with
        this model's tenant term (see :meth:`_tenant_es_term`) forced in —
        shared by :meth:`es_filter`, :meth:`es_aggregate`, :meth:`es_count`
        and :meth:`es_scan`. A caller-supplied term for the same ES field is
        overridden, never merged: tenant scoping is not something a query's
        own terms can widen.
        """
        resolved = {cls._resolve_es_term_field(key): value for key, value in terms.items()}
        tenant_term = cls._tenant_es_term()
        if tenant_term is not None:
            resolved[tenant_term[0]] = tenant_term[1]
        return resolved

    @classmethod
    def _take_es_query(cls, terms: dict, query: Any) -> dict | None:
        """The compiled ``query=`` mapping. Anything else is what it always was, a
        term on the field ``query``, and is put back into ``terms``."""
        if query is _NO_QUERY:
            return None
        if isinstance(query, Mapping):
            return compile_es_query(cls, query)
        if query is None and "query" not in (cls.get_es_mapping() or {}):
            return None
        terms["query"] = query
        return None

    @classmethod
    def _raise_es_query_unavailable(cls, method: str, cause: Exception | None) -> NoReturn:
        """``query=`` has no database equivalent: an approximation would look exact."""
        raise SnapEsUnavailable(
            f"{cls.__name__}.{method}: Elasticsearch is unavailable and query= has no database "
            "fallback."
        ) from cause

    @classmethod
    def _es_db_fallback(cls, db_fallback: bool | None) -> bool:
        """Resolve the effective ES→DB fallback posture for a query method.

        ``None`` (the per-call default) defers to the project-wide
        ``SNAPADMIN_ES_DB_FALLBACK`` setting (itself defaulting to ``True`` =
        today's silent-fallback behaviour); an explicit ``bool`` overrides it.
        """
        if db_fallback is None:
            return bool(get_setting("SNAPADMIN_ES_DB_FALLBACK", True))
        return db_fallback

    @classmethod
    def _raise_es_unavailable(cls, method: str, cause: Exception | None) -> NoReturn:
        """Raise :class:`SnapEsUnavailable`, chaining the ES error when present."""
        raise SnapEsUnavailable(
            f"{cls.__name__}.{method}: Elasticsearch is unavailable and db_fallback is "
            f"disabled, so the database fallback was refused (pass db_fallback=True or set "
            f"SNAPADMIN_ES_DB_FALLBACK=True to allow it)"
        ) from cause

    @classmethod
    def _raise_es_only_failure(cls, method: str, cause: Exception) -> NoReturn:
        """An ``ES_ONLY`` query failed: there is no other source, and an empty
        answer would read as "no data" (and be written into counters as ``0``)."""
        raise SnapEsUnavailable(
            f"{cls.__name__}.{method}: Elasticsearch could not answer the query."
        ) from cause

    @classmethod
    def es_filter(
        cls,
        *,
        query_string: str | None = None,
        limit: int | None = None,
        db_fallback: bool | None = None,
        query: Any = _NO_QUERY,
        **terms,
    ):
        """Structured Elasticsearch term filter — the counterpart to es_search().

        Each keyword argument is a term constraint on an ES-mapped field: a
        scalar builds a ``term`` clause, a list/tuple/set a ``terms`` clause, and
        every constraint runs in ES *filter* context (no relevance scoring,
        cacheable). Field names resolve through :meth:`_resolve_es_term_field`,
        so a ``text`` field targets its keyword sub-field automatically and a
        ``__`` path reaches into a JSON/``object`` mapping. An optional
        ``query_string`` is added as a scored ``must`` full-text ``multi_match``.

        Results mirror :meth:`es_search`: a pk-ordered database queryset for
        DUAL models, an :class:`EsQuerySet` of reconstructed objects for
        ES_ONLY. When Elasticsearch is disabled or the query fails, a DUAL model
        falls back to the equivalent database filter (failing closed to an empty
        result if a term field has no backing column). An ES_ONLY model raises
        :class:`SnapEsUnavailable` when the query fails, and returns an empty
        result only when ``ELASTICSEARCH_ENABLED`` is off.

        Set ``db_fallback=False`` to refuse that silent database fallback and
        raise :class:`SnapEsUnavailable` instead when Elasticsearch can't answer
        — the safe posture on a large, DB-unindexable table where the fallback
        scan is worse than a clear failure. ``None`` (the default) defers to the
        project-wide ``SNAPADMIN_ES_DB_FALLBACK`` setting (default ``True``).
        ES_ONLY models ignore it (no database to fall back to).

        ``query=`` takes a mapping, an allowlisted part of the Elasticsearch query
        DSL (see :func:`snapadmin.es.query.compile_es_query`), added as one more
        filter clause, so it can only narrow the result. It has no database
        equivalent: a model that cannot use Elasticsearch raises
        :class:`SnapEsUnavailable`. Anything but a mapping is a term on the field
        ``query``. Pass it from application code only; for user input run it
        through :func:`snapadmin.es.query.guard_es_query` first.

        Raises ``ValueError`` for an unknown or non-term-filterable field or a
        refused query, and :class:`SnapEsUnavailable` when ES is unavailable and
        the fallback is disabled.
        """
        # Resolve/validate every term up-front so a bad field raises regardless
        # of which backend ends up answering the query.
        compiled = cls._take_es_query(terms, query)
        resolved = cls._resolve_es_terms(terms)

        limit = limit or get_setting("SNAPADMIN_ES_SEARCH_LIMIT", 1000)
        fallback = compiled is None and cls._es_db_fallback(db_fallback)
        es_intended = cls.es_index_enabled or cls.es_storage_mode != EsStorageMode.DB_ONLY
        use_es = es_intended and getattr(settings, "ELASTICSEARCH_ENABLED", False)
        es_error: Exception | None = None

        if use_es:
            try:
                es = cls.get_es_client()
                response = es.search(
                    index=cls.get_es_index_name(),
                    body={
                        "query": cls._build_es_term_query(resolved, query_string, compiled),
                        "size": limit,
                    },
                )
                hits = response.get("hits", {}).get("hits", [])

                if cls.es_storage_mode == EsStorageMode.ES_ONLY:
                    results = []
                    for hit in hits:
                        data = hit["_source"]
                        obj = cls(**{k: v for k, v in data.items() if k != "id"})
                        obj.pk = data.get("id")
                        results.append(obj)
                    return cls._tag_search_backend(EsQuerySet(cls, results), "elasticsearch")

                pks = [hit["_source"]["id"] for hit in hits]
                preserved = models.Case(
                    *[models.When(pk=pk, then=pos) for pos, pk in enumerate(pks)]
                )
                return cls._tag_search_backend(
                    cls._es_manager().filter(pk__in=pks).order_by(preserved), "elasticsearch"
                )
            except Exception as exc:
                logger.warning(
                    "es_filter_failed",
                    model=cls.__name__,
                    terms=list(terms),
                    fallback="raise"
                    if cls.es_storage_mode == EsStorageMode.ES_ONLY or not fallback
                    else "db",
                    error=str(exc),
                )
                if cls.es_storage_mode == EsStorageMode.ES_ONLY:
                    cls._raise_es_only_failure("es_filter", exc)
                es_error = exc

        # Database fallback — only meaningful for models with a table.
        if cls.es_storage_mode == EsStorageMode.ES_ONLY:
            return cls._tag_search_backend(EsQuerySet(cls, []), "elasticsearch")

        if compiled is not None:
            cls._raise_es_query_unavailable("es_filter", es_error)
        if es_intended and not fallback:
            cls._raise_es_unavailable("es_filter", es_error)

        try:
            qs = cls._es_manager().filter(**cls._es_orm_terms(terms))
            # Force field resolution now so an ES-only field (no DB column) fails
            # closed here rather than surprising the caller on later evaluation.
            str(qs.query)
        except FieldError:
            qs = cls._es_manager().none()
        return cls._tag_search_backend(qs, "database")

    @classmethod
    def _build_es_term_query(
        cls, resolved_terms: dict, query_string: str | None, query: dict | None = None
    ) -> dict:
        """Assemble the ES query body shared by es_filter/es_aggregate.

        ``resolved_terms`` maps already-resolved ES field paths to scalar (→
        ``term``) or list/tuple/set (→ ``terms``) values, run in filter context.
        A non-empty ``query_string`` is added as a scored ``must`` multi_match, and
        a compiled ``query`` as one more filter clause beside the tenant term.
        """
        clauses = [
            (
                {"terms": {field: list(value)}}
                if isinstance(value, (list, tuple, set))
                else {"term": {field: value}}
            )
            for field, value in resolved_terms.items()
        ]
        if query is not None:
            clauses.append(query)
        if query_string:
            return {
                "bool": {
                    "filter": clauses,
                    "must": [
                        {
                            "multi_match": {
                                "query": query_string,
                                "fields": cls._es_search_fields(),
                                "fuzziness": "AUTO",
                                "lenient": True,
                            }
                        }
                    ],
                }
            }
        if clauses:
            return {"bool": {"filter": clauses}}
        return {"match_all": {}}

    @classmethod
    def es_aggregate(
        cls,
        *fields: str,
        size: int | None = None,
        query_string: str | None = None,
        db_fallback: bool | None = None,
        **terms,
    ) -> dict[str, list[dict[str, object]]]:
        """Faceted ``terms`` aggregations — the counterpart to es_filter().

        For each positional ``fields`` name, run one Elasticsearch ``terms``
        aggregation and return its buckets as ``[{"key": …, "count": …}, …]``,
        keyed in the result by the original field name::

            Product.es_aggregate("status", "region", available=True)
            # {"status": [{"key": "paid", "count": 12}, …],
            #  "region": [{"key": "eu", "count": 30}, …]}

        Aggregation fields (and any ``**terms`` used to narrow the document set
        in filter context) resolve through :meth:`_resolve_es_term_field`, so a
        ``text`` field aggregates on its keyword sub-field and a ``__`` path
        reaches into a JSON/``object`` mapping. ``size`` caps the number of
        buckets per field (default :data:`_ES_DEFAULT_AGG_SIZE`); an optional
        ``query_string`` adds a scored full-text constraint.

        When Elasticsearch is disabled or the query fails, a DUAL model
        recomputes each facet over the database
        (``values(field).annotate(Count)``), failing closed to empty buckets for
        a field (or filter term) with no backing column. An ES_ONLY model raises
        :class:`SnapEsUnavailable` when the query fails, and returns empty
        buckets only when ``ELASTICSEARCH_ENABLED`` is off.

        Set ``db_fallback=False`` to refuse that database recompute (a full-table
        ``GROUP BY`` on an unindexed column) and raise :class:`SnapEsUnavailable`
        instead when Elasticsearch can't answer; ``None`` (the default) defers to
        ``SNAPADMIN_ES_DB_FALLBACK`` (default ``True``). ES_ONLY models
        ignore it.

        Raises ``ValueError`` if no field is given, if ``size`` is not positive,
        or for an unknown / non-term-filterable field, and
        :class:`SnapEsUnavailable` when ES is unavailable and the fallback is
        disabled.
        """
        if not fields:
            raise ValueError(f"{cls.__name__}.es_aggregate: at least one field is required")
        size = _ES_DEFAULT_AGG_SIZE if size is None else size
        if size < 1:
            raise ValueError(
                f"{cls.__name__}.es_aggregate: size must be a positive integer, got {size!r}"
            )
        # Resolve/validate every field and term up-front so a bad field raises
        # regardless of which backend ends up answering the query.
        resolved_fields = {name: cls._resolve_es_term_field(name) for name in fields}
        resolved_terms = cls._resolve_es_terms(terms)

        fallback = cls._es_db_fallback(db_fallback)
        es_intended = cls.es_index_enabled or cls.es_storage_mode != EsStorageMode.DB_ONLY
        use_es = es_intended and getattr(settings, "ELASTICSEARCH_ENABLED", False)
        es_error: Exception | None = None

        if use_es:
            try:
                aggs = {
                    name: {"terms": {"field": path, "size": size}}
                    for name, path in resolved_fields.items()
                }
                es = cls.get_es_client()
                response = es.search(
                    index=cls.get_es_index_name(),
                    body={
                        "query": cls._build_es_term_query(resolved_terms, query_string),
                        "size": 0,
                        "aggs": aggs,
                    },
                )
                aggregations = response.get("aggregations", {})
                return {
                    name: [
                        {"key": bucket["key"], "count": bucket["doc_count"]}
                        for bucket in aggregations.get(name, {}).get("buckets", [])
                    ]
                    for name in resolved_fields
                }
            except Exception as exc:
                logger.warning(
                    "es_aggregate_failed",
                    model=cls.__name__,
                    fields=list(fields),
                    fallback="raise"
                    if cls.es_storage_mode == EsStorageMode.ES_ONLY or not fallback
                    else "db",
                    error=str(exc),
                )
                if cls.es_storage_mode == EsStorageMode.ES_ONLY:
                    cls._raise_es_only_failure("es_aggregate", exc)
                es_error = exc

        # Database fallback — only meaningful for models with a table.
        if cls.es_storage_mode == EsStorageMode.ES_ONLY:
            return {name: [] for name in resolved_fields}

        if es_intended and not fallback:
            cls._raise_es_unavailable("es_aggregate", es_error)

        try:
            base_qs = cls._es_manager().filter(**cls._es_orm_terms(terms))
            # Force field resolution now so an ES-only filter field (no DB
            # column) fails closed to empty facets rather than raising later.
            str(base_qs.query)
        except FieldError:
            return {name: [] for name in resolved_fields}

        result: dict[str, list[dict[str, object]]] = {}
        for name in resolved_fields:
            try:
                rows = (
                    base_qs.values(name)
                    .annotate(_snap_count=models.Count("pk"))
                    .order_by("-_snap_count", name)[:size]
                )
                result[name] = [{"key": row[name], "count": row["_snap_count"]} for row in rows]
            except FieldError:
                result[name] = []
        return result

    @classmethod
    def es_count(
        cls,
        *,
        query_string: str | None = None,
        db_fallback: bool | None = None,
        query: Any = _NO_QUERY,
        **terms,
    ) -> int:
        """Exact number of documents matching a structured ES term query.

        The counting counterpart to :meth:`es_filter`: every keyword argument is
        a term constraint (scalar → ``term``, list/tuple/set → ``terms``) run in
        ES *filter* context, and an optional ``query_string`` adds a scored
        full-text ``multi_match``. Field names resolve through
        :meth:`_resolve_es_term_field`, so a ``text`` field targets its keyword
        sub-field and a ``__`` path reaches into a JSON/``object`` mapping.

        Unlike :meth:`es_filter` — which caps its queryset at
        ``SNAPADMIN_ES_SEARCH_LIMIT`` and can never see past ES's
        ``index.max_result_window`` — ``es_count`` calls the Elasticsearch
        ``_count`` API, so it returns the *true* match total no matter how large
        the result set::

            Product.es_count(available=True)              # every in-stock product
            Product.es_count(query_string="laptop")       # matches, unbounded

        When Elasticsearch is disabled or the query fails, a DUAL model falls
        back to the equivalent database ``count()`` (failing closed to ``0`` if a
        term field has no backing column). An ES_ONLY model raises
        :class:`SnapEsUnavailable` when the query fails, and returns ``0`` only when
        ``ELASTICSEARCH_ENABLED`` is off.

        Set ``db_fallback=False`` to refuse that database ``count()`` and raise
        :class:`SnapEsUnavailable` instead when Elasticsearch can't answer;
        ``None`` (the default) defers to ``SNAPADMIN_ES_DB_FALLBACK`` (default
        ``True``). ES_ONLY models ignore it.

        ``query=`` is the same as for :meth:`es_filter`, with no database fallback.

        Raises ``ValueError`` for an unknown or non-term-filterable field or a
        refused query, and :class:`SnapEsUnavailable` when ES is unavailable and
        the fallback is disabled.
        """
        # Resolve/validate every term up-front so a bad field raises regardless
        # of which backend ends up answering the query.
        compiled = cls._take_es_query(terms, query)
        resolved = cls._resolve_es_terms(terms)

        fallback = compiled is None and cls._es_db_fallback(db_fallback)
        es_intended = cls.es_index_enabled or cls.es_storage_mode != EsStorageMode.DB_ONLY
        use_es = es_intended and getattr(settings, "ELASTICSEARCH_ENABLED", False)
        es_error: Exception | None = None

        if use_es:
            try:
                es = cls.get_es_client()
                response = es.count(
                    index=cls.get_es_index_name(),
                    body={"query": cls._build_es_term_query(resolved, query_string, compiled)},
                )
                return int(response.get("count", 0))
            except Exception as exc:
                logger.warning(
                    "es_count_failed",
                    model=cls.__name__,
                    terms=list(terms),
                    fallback="raise"
                    if cls.es_storage_mode == EsStorageMode.ES_ONLY or not fallback
                    else "db",
                    error=str(exc),
                )
                if cls.es_storage_mode == EsStorageMode.ES_ONLY:
                    cls._raise_es_only_failure("es_count", exc)
                es_error = exc

        # Database fallback — only meaningful for models with a table.
        if cls.es_storage_mode == EsStorageMode.ES_ONLY:
            return 0

        if compiled is not None:
            cls._raise_es_query_unavailable("es_count", es_error)
        if es_intended and not fallback:
            cls._raise_es_unavailable("es_count", es_error)

        try:
            qs = cls._es_manager().filter(**cls._es_orm_terms(terms))
            # Force field resolution now so an ES-only term (no DB column) fails
            # closed to 0 rather than raising when count() hits the database.
            str(qs.query)
        except FieldError:
            return 0
        return qs.count()

    @classmethod
    def _es_orm_terms(cls, terms: dict) -> dict:
        """Translate es_filter/es_scan ``**terms`` to ORM filter kwargs.

        A list/tuple/set value becomes an ``__in`` lookup; a scalar stays an
        exact match. Shared by the database fallbacks of the ES query methods.
        """
        return {
            (f"{key}__in" if isinstance(value, (list, tuple, set)) else key): (
                list(value) if isinstance(value, (list, tuple, set)) else value
            )
            for key, value in terms.items()
        }

    @classmethod
    def es_scan(
        cls,
        *,
        query_string: str | None = None,
        page_size: int | None = None,
        db_fallback: bool | None = None,
        source: bool | None = None,
        limit: int | None = None,
        query: Any = _NO_QUERY,
        **terms,
    ) -> Iterator["EsMirrorMixin"] | Iterator[Any]:
        """Deep-scan iterator — yield every matching document, no ``from`` paging.

        Elasticsearch refuses a ``from + size`` deeper than
        ``index.max_result_window`` (10,000), so :meth:`es_search` /
        :meth:`es_filter` can never return more than that many hits. ``es_scan``
        walks the whole result set instead by paging with ``search_after`` over a
        stable ``id`` sort — one request of ``page_size`` documents per
        round-trip (default ``SNAPADMIN_ES_SEARCH_LIMIT``), lazily, so memory
        stays bounded no matter how large the match is. The ``id`` sort is kept
        deliberately: it is the cheapest *stable* ``search_after`` order because
        the primary key is unique, so no separate tiebreak is needed.

        Filtering is identical to :meth:`es_filter`: scalar/list ``**terms`` run
        in ES filter context (resolved through :meth:`_resolve_es_term_field`),
        and an optional ``query_string`` adds a scored full-text constraint.
        DUAL models yield database instances in cursor (``id``-ascending) order;
        ES_ONLY models yield objects reconstructed from the index.

        Pass ``source=False`` to stream **primary keys only**: the request sends
        ``"_source": false`` (ES never ships the document body), and each pk comes
        straight from the sort cursor — so a DUAL model skips the per-page
        ``in_bulk`` round-trip entirely (a pk indexed in ES but missing from the
        table is still yielded, since the database is never consulted). This is
        the cheap way to walk the pks of millions of matches. ``source=None`` (the
        default) or ``source=True`` keeps full object hydration, byte-identical to
        before.

        Pass ``limit=N`` to stop after ``N`` results; the ES request size is
        capped to what remains, so a limit below ``page_size`` never over-fetches.
        ``None`` (the default) streams the whole match.

        Fails safe: a DUAL model whose Elasticsearch is disabled — or unreachable
        *before* any document is streamed — walks the equivalent database filter
        with ``.iterator()`` instead (failing closed to nothing if a term has no
        backing column; ``source=False`` streams pks via ``values_list`` and
        ``limit`` still applies). If ES fails *after* streaming has begun, a DUAL
        scan stops where it was rather than restarting on the database and
        double-emitting. An ES_ONLY model raises :class:`SnapEsUnavailable`
        whenever the query fails, mid-stream included, and yields nothing only
        when ``ELASTICSEARCH_ENABLED`` is off.

        Set ``db_fallback=False`` to refuse the database ``.iterator()`` fallback
        and raise :class:`SnapEsUnavailable` (during iteration) when Elasticsearch
        is unavailable *before* streaming begins; ``None`` (the default) defers to
        ``SNAPADMIN_ES_DB_FALLBACK`` (default ``True``). A *mid-stream* ES failure
        of a DUAL scan still stops rather than raising — the ``search_after`` cursor is already
        gone, so there is no database scan to suppress there. ES_ONLY models ignore
        ``db_fallback``.

        ``query=`` is the same as for :meth:`es_filter`, with no database fallback:
        a failure raises :class:`SnapEsUnavailable`, mid-stream included.

        Raises ``ValueError`` (eagerly, before iteration) for a non-positive
        ``page_size`` / ``limit`` or an unknown / non-term-filterable field, and
        :class:`SnapEsUnavailable` (lazily, on iteration) when ES is unavailable
        and the fallback is disabled.
        """
        if page_size is not None and page_size < 1:
            raise ValueError(
                f"{cls.__name__}.es_scan: page_size must be a positive integer, got {page_size!r}"
            )
        if limit is not None and limit < 1:
            raise ValueError(
                f"{cls.__name__}.es_scan: limit must be a positive integer, got {limit!r}"
            )
        # Resolve/validate every term up-front so a bad field raises on the call,
        # not lazily on the first `next()` of the returned generator.
        compiled = cls._take_es_query(terms, query)
        resolved = cls._resolve_es_terms(terms)
        page_size = page_size or get_setting("SNAPADMIN_ES_SEARCH_LIMIT", 1000)
        fallback = compiled is None and cls._es_db_fallback(db_fallback)
        pk_only = source is False
        return cls._es_scan_iter(
            resolved,
            terms,
            query_string,
            page_size,
            fallback,
            pk_only,
            limit,
            compiled,
        )

    @classmethod
    def _es_scan_iter(
        cls,
        resolved: dict,
        terms: dict,
        query_string: str | None,
        page_size: int,
        fallback: bool,
        pk_only: bool,
        limit: int | None,
        compiled: dict | None = None,
    ) -> Iterator["EsMirrorMixin"] | Iterator[Any]:
        es_intended = cls.es_index_enabled or cls.es_storage_mode != EsStorageMode.DB_ONLY
        use_es = es_intended and getattr(settings, "ELASTICSEARCH_ENABLED", False)
        es_error: Exception | None = None
        if use_es:
            produced = False
            try:
                for obj in cls._es_scan_via_es(
                    resolved, query_string, page_size, pk_only, limit, compiled
                ):
                    produced = True
                    yield obj
                return
            except Exception as exc:
                logger.warning(
                    "es_scan_failed",
                    model=cls.__name__,
                    terms=list(terms),
                    produced=produced,
                    fallback="none"
                    if produced and compiled is None
                    else (
                        "raise"
                        if cls.es_storage_mode == EsStorageMode.ES_ONLY or not fallback
                        else "db"
                    ),
                    error=str(exc),
                )
                # Once any document has been streamed the search_after position
                # is gone, so a DB restart would double-emit — stop instead.
                # An ES_ONLY scan that stops early must not pass for a complete one.
                if cls.es_storage_mode == EsStorageMode.ES_ONLY:
                    cls._raise_es_only_failure("es_scan", exc)
                # Nor may one with ``query=``: its contract is an exact answer or an error.
                if produced and compiled is None:
                    return
                es_error = exc

        # Database fallback — only meaningful for models with a table.
        if cls.es_storage_mode == EsStorageMode.ES_ONLY:
            return
        if compiled is not None:
            cls._raise_es_query_unavailable("es_scan", es_error)
        if es_intended and not fallback:
            cls._raise_es_unavailable("es_scan", es_error)
        try:
            qs = cls._es_manager().filter(**cls._es_orm_terms(terms)).order_by("pk")
            if pk_only:
                qs = qs.values_list("pk", flat=True)
            if limit is not None:
                qs = qs[:limit]
            # Force field resolution now so an ES-only term (no DB column) fails
            # closed to an empty scan rather than raising during iteration.
            str(qs.query)
        except FieldError:
            return
        yield from qs.iterator()

    @classmethod
    def _es_scan_via_es(
        cls,
        resolved: dict,
        query_string: str | None,
        page_size: int,
        pk_only: bool,
        limit: int | None,
        compiled: dict | None = None,
    ) -> Iterator["EsMirrorMixin"] | Iterator[Any]:
        es = cls.get_es_client()
        index_name = cls.get_es_index_name()
        query = cls._build_es_term_query(resolved, query_string, compiled)
        search_after: list | None = None
        produced = 0
        while True:
            size = page_size
            if limit is not None:
                remaining = limit - produced
                if remaining <= 0:
                    return
                size = min(page_size, remaining)
            body: dict = {"query": query, "size": size, "sort": [{"id": "asc"}]}
            if pk_only:
                # Skip the document body — the pk is read from the sort cursor.
                body["_source"] = False
            if search_after is not None:
                body["search_after"] = search_after
            response = es.search(index=index_name, body=body)
            hits = response.get("hits", {}).get("hits", [])
            if not hits:
                return
            # A page can exceed `size` only if ES ignored it; keep the stream at
            # the requested width so `limit` is exact.
            hits = hits[:size]

            if pk_only:
                for hit in hits:
                    # The sole sort key is `id`, so its value is the pk.
                    key = hit["sort"][0]
                    if cls.es_storage_mode != EsStorageMode.ES_ONLY:
                        key = cast(Any, cls._meta.pk).to_python(key)
                    yield key
                    produced += 1
            elif cls.es_storage_mode == EsStorageMode.ES_ONLY:
                for hit in hits:
                    data = hit["_source"]
                    obj = cls(**{k: v for k, v in data.items() if k != "id"})
                    obj.pk = data.get("id")
                    yield obj
                    produced += 1
            else:
                # A non-integer key comes back as a string; in_bulk answers by value.
                to_python = cast(Any, cls._meta.pk).to_python
                pks = [to_python(hit["_source"]["id"]) for hit in hits]
                by_pk = cls._es_manager().in_bulk(pks)
                for pk in pks:
                    if pk in by_pk:
                        yield by_pk[pk]
                        produced += 1

            search_after = hits[-1].get("sort")
            # A short page (fewer than requested) means the index is exhausted;
            # a missing cursor would make the next request restart from the top.
            if search_after is None or len(hits) < size:
                return

    @classmethod
    def _es_keyset_iter(cls, qs: models.QuerySet, chunk_size: int) -> Iterator["EsMirrorMixin"]:
        """Stream ``qs`` in bounded memory by paging a ``pk__gt`` keyset cursor.

        ``QuerySet.iterator()`` buffers the *entire* result set client-side on the
        mysqlclient backend (it has no true server-side cursor), so it can OOM a
        large table. Paging by ``pk__gt`` instead holds at most ``chunk_size`` rows
        at a time on every backend. Ordering is by primary key; each document is
        written under ``_id = pk``, so iteration order doesn't affect the result.
        """
        pk_attname = cls._meta.pk.attname
        qs = qs.order_by("pk")
        cursor = None
        while True:
            page = qs.filter(pk__gt=cursor) if cursor is not None else qs
            batch = list(page[:chunk_size])
            if not batch:
                return
            yield from batch
            cursor = getattr(batch[-1], pk_attname)

    @classmethod
    def es_reindex_all(cls, *, chunk_size: int = 500) -> dict:
        """Synchronise all records to the Elasticsearch index.

        Uses the bulk API (one round-trip per ``chunk_size`` documents). DB-backed
        models are streamed with a ``pk__gt`` keyset cursor (:meth:`_es_keyset_iter`)
        rather than ``QuerySet.iterator()``, so re-indexing millions of rows holds
        bounded memory on every backend — including mysqlclient, where
        ``.iterator()`` would buffer the whole result set client-side and OOM.
        """
        cls._require_es_only_support()
        if not getattr(settings, "ELASTICSEARCH_ENABLED", False):
            return {"skipped": True, "reason": "Elasticsearch not available"}

        es = cls.get_es_client()
        helpers = bulk_helpers(es)
        cls._ensure_es_index_and_mapping()
        index_name = cls.get_es_index_name()

        from snapadmin.tenancy import _background_context

        # Every tenant's rows, read inside the model's own cross-tenant context
        # (#EXT3r): the admin reindex API ran this under the caller's tenant and a
        # worker under none, so a tenant-scoped model's index held one tenant's
        # rows, or nothing.
        with _background_context(cls, "reindex"):
            qs = cls._es_manager().all()
            # EsQuerySet (ES_ONLY models) is already materialised hits, single pass;
            # DB querysets stream in bounded memory via the keyset paginator.
            rows = iter(qs) if isinstance(qs, EsQuerySet) else cls._es_keyset_iter(qs, chunk_size)

            def actions():
                for obj in rows:
                    yield {
                        "_index": index_name,
                        "_id": obj.pk,
                        "_source": obj.get_es_document(),
                    }

            try:
                indexed, errors = helpers.bulk(
                    es, actions(), chunk_size=chunk_size, raise_on_error=False
                )
            except Exception as exc:
                logger.warning("es_bulk_reindex_failed", model=cls.__name__, error=str(exc))
                if cls.es_storage_mode == EsStorageMode.ES_ONLY:
                    raise SnapEsUnavailable(
                        f"{cls.__name__}: Elasticsearch could not rewrite the documents."
                    ) from exc
                return {"indexed": 0, "errors": [str(exc)]}

        if errors:
            logger.warning(
                "es_bulk_reindex_partial",
                model=cls.__name__,
                indexed=indexed,
                error_count=len(cast(list, errors)),
            )
            if cls.es_storage_mode == EsStorageMode.ES_ONLY:
                raise SnapEsUnavailable(
                    f"{cls.__name__}: Elasticsearch rejected {len(cast(list, errors))} document(s)."
                )
            return {"indexed": indexed, "errors": errors}
        return {"indexed": indexed}

    # ------------------------------------------------------------------
    # GDPR / data-retention purge
    # ------------------------------------------------------------------

    @staticmethod
    def _es_delete_failures(response: object) -> int:
        """See :func:`snapadmin.retention.es_delete_failures`."""
        return retention.es_delete_failures(response)

    @classmethod
    def index_pks_in_es(cls, pks, *, using: str | None = None, chunk_size: int = 500) -> bool:
        """Write the documents of the rows ``pks`` names, in bulk.

        For writes that are not mirrored by themselves (``bulk_create``,
        ``bulk_update``, ``QuerySet.update``)::

            Product.objects.filter(category=old).update(category=new)
            Product.index_pks_in_es(pks)

        Rows are read through the base manager across every tenant, from
        ``using`` (default: the database the model is written to); a key with no
        row is skipped. Returns ``True`` when everything was written or
        ``ELASTICSEARCH_ENABLED`` is off, ``False`` (logged as
        ``es_index_rows_failed``) when it was not. ``ES_ONLY`` models have no
        rows to read and raise ``ValueError``: use :meth:`bulk_upsert`.
        """
        if cls.es_storage_mode == EsStorageMode.ES_ONLY:
            raise ValueError(
                f"{cls.__name__}.index_pks_in_es: ES_ONLY has no rows; use bulk_upsert."
            )
        if chunk_size < 1:
            raise ValueError(f"{cls.__name__}.index_pks_in_es: chunk_size must be positive.")
        pks = list(pks)
        if (
            not pks
            or not cls._es_mirrors()
            or not getattr(settings, "ELASTICSEARCH_ENABLED", False)
        ):
            return True

        from snapadmin.tenancy import _background_context

        try:
            es = cls.get_es_client()
            cls._ensure_es_index_once()
            index_name = cls.get_es_index_name()
            with _background_context(cls, "reindex"):
                rows = cls._base_manager.using(using or router.db_for_write(cls))
                only = cls.es_reindex_only_fields()
                if only is not None:
                    rows = rows.only(*only)

                def actions():
                    for start in range(0, len(pks), chunk_size):
                        for obj in rows.filter(pk__in=pks[start : start + chunk_size]):
                            yield {
                                "_index": index_name,
                                "_id": obj.pk,
                                "_source": obj.get_es_document(),
                            }

                _indexed, errors = bulk_helpers(es).bulk(
                    es, actions(), chunk_size=chunk_size, raise_on_error=False
                )
        except Exception as exc:
            logger.warning(
                "es_index_rows_failed",
                model=cls.__name__,
                pk_count=len(pks),
                error_type=type(exc).__name__,
            )
            return False
        if errors:
            logger.warning(
                "es_index_rows_failed",
                model=cls.__name__,
                pk_count=len(pks),
                error_count=len(cast(list, errors)),
            )
            return False
        return True

    # ------------------------------------------------------------------
    # ES_ONLY bulk write and multi-get
    # ------------------------------------------------------------------

    @classmethod
    def bulk_upsert(
        cls, objects: Iterable, *, chunk_size: int = 500, refresh: bool | str = False
    ) -> int:
        """Store many ``ES_ONLY`` objects with one bulk request per ``chunk_size``.

        An object with a ``pk`` is indexed under it, replacing what is there. One
        without gets a random 63-bit id and is *created*: a collision is an
        error, never an overwrite. Like ``save()`` it runs no ``full_clean``, and
        with ``ELASTICSEARCH_ENABLED=False`` it stores nothing and returns ``0``.
        ``refresh`` is passed to the bulk request (``True`` or ``"wait_for"``).

        For a tenant-scoped model a tenant must be bound: a blank tenant is
        stamped, another tenant's value, or an id another tenant's document holds,
        raises ``ValueError`` before anything is written. Under
        ``use_all_tenants()`` every object must carry a tenant. The check of the
        existing ids is not atomic with the write.

        Returns the number stored. Raises :class:`SnapEsBulkError` when some were
        refused and :class:`SnapEsUnavailable` when the request itself failed
        (some chunks may already be stored).
        """
        if cls.es_storage_mode != EsStorageMode.ES_ONLY:
            raise ImproperlyConfigured(
                f"{cls.__name__}.bulk_upsert is for ES_ONLY models; use bulk_create() and then "
                "index_pks_in_es()."
            )
        cls._require_es_only_support()
        if chunk_size < 1:
            raise ValueError(f"{cls.__name__}.bulk_upsert: chunk_size must be positive.")
        objects = list(objects)
        if not all(isinstance(obj, cls) for obj in objects):
            raise TypeError(f"{cls.__name__}.bulk_upsert takes {cls.__name__} instances only.")
        owner = cls._claim_es_tenant(objects)
        if not objects or not getattr(settings, "ELASTICSEARCH_ENABLED", False):
            return 0

        index_name = cls.get_es_index_name()
        try:
            es = cls.get_es_client()
        except Exception as exc:
            raise SnapEsUnavailable(f"{cls.__name__}: Elasticsearch is not available.") from exc
        if owner is not None:
            cls._refuse_foreign_es_ids(es, [o.pk for o in objects if o.pk not in (None, "")], owner)

        actions: list[dict] = []
        minted: dict[str, Any] = {}
        by_id: dict[str, Any] = {}
        for obj in objects:
            op = "index"
            if obj.pk in (None, ""):
                op = "create"
                obj.pk = secrets.randbelow(9223372036854775807) + 1
                minted[str(obj.pk)] = obj
            by_id[str(obj.pk)] = obj.pk
            actions.append(
                {
                    "_op_type": op,
                    "_index": index_name,
                    "_id": obj.pk,
                    "_source": obj.get_es_document(),
                }
            )

        try:
            cls._ensure_es_index_once()
            options: dict[str, Any] = {"refresh": refresh} if refresh else {}
            stored, errors = bulk_helpers(es).bulk(
                es, actions, chunk_size=chunk_size, raise_on_error=False, **options
            )
        except Exception as exc:
            with _ES_STATE_LOCK:
                _ES_ENSURED.discard((os.getpid(), index_name))
            logger.warning(
                "es_bulk_upsert_failed",
                model=cls.__name__,
                object_count=len(actions),
                error_type=type(exc).__name__,
            )
            raise SnapEsUnavailable(
                f"{cls.__name__}: Elasticsearch could not store the documents."
            ) from exc

        if not errors:
            return stored
        failed = []
        for item in cast(list, errors):
            (result,) = item.values()
            error = result.get("error")
            key = str(result.get("_id"))
            failed.append(
                (
                    by_id.get(key, result.get("_id")),
                    error.get("type", "unknown") if isinstance(error, dict) else "unknown",
                )
            )
            # A retry must not "index" over the document a minted id collided with.
            if key in minted:
                minted[key].pk = None
        logger.warning(
            "es_bulk_upsert_failed",
            model=cls.__name__,
            stored=stored,
            error_count=len(failed),
        )
        raise SnapEsBulkError(
            f"{cls.__name__}: {len(failed)} document(s) were not stored.",
            stored=stored,
            failed=failed,
        )

    @classmethod
    def _claim_es_tenant(cls, objects: list) -> Any:
        """Check and stamp the tenant of ``objects``; the bound tenant, or ``None``
        when existing documents need no ownership check."""
        from snapadmin.tenancy import (
            ALL_TENANTS,
            _tenant_attname,
            _tenant_model_field_name,
            get_current_tenant,
            is_tenant_scoped,
        )

        if not is_tenant_scoped(cls):
            return None
        current = get_current_tenant()
        if current is None:
            raise ValueError(f"{cls.__name__}.bulk_upsert: no tenant is bound.")
        # An unmapped tenant would not be stored, and the document would be nobody's.
        if _tenant_model_field_name(cls) not in (cls.get_es_mapping() or {}):
            raise ValueError(f"{cls.__name__}.bulk_upsert: the tenant field is not ES-mapped.")
        attname = _tenant_attname(cls)
        values = [getattr(obj, attname) for obj in objects]
        if current is ALL_TENANTS:
            if any(value in (None, "") for value in values):
                raise ValueError(f"{cls.__name__}.bulk_upsert: every object must carry a tenant.")
            return None
        if any(value not in (None, "") and value != current for value in values):
            raise ValueError(f"{cls.__name__}.bulk_upsert: an object belongs to another tenant.")
        for obj in objects:
            setattr(obj, attname, current)
        return current

    @classmethod
    def _es_mget_docs(cls, method: str, es: Any, body_of, ids: list) -> Iterator[dict]:
        """The found documents of ``ids``, 1000 per request; a missing index has none."""
        for start in range(0, len(ids), 1000):
            try:
                response = es.mget(
                    index=cls.get_es_index_name(), body=body_of(ids[start : start + 1000])
                )
            except Exception as exc:
                if is_not_found(exc):
                    return
                logger.warning("es_mget_failed", model=cls.__name__, error_type=type(exc).__name__)
                cls._raise_es_only_failure(method, exc)
            for doc in response.get("docs", []):
                error = doc.get("error")
                if error:
                    if isinstance(error, dict) and error.get("type") == "index_not_found_exception":
                        continue
                    raise SnapEsUnavailable(
                        f"{cls.__name__}.{method}: Elasticsearch could not answer the query."
                    )
                if doc.get("found"):
                    yield doc

    @classmethod
    def _refuse_foreign_es_ids(cls, es: Any, pks: list, tenant: Any) -> None:
        from snapadmin.tenancy import _tenant_model_field_name

        field = _tenant_model_field_name(cls)

        def body(chunk: list) -> dict:
            return {"docs": [{"_id": str(pk), "_source": [field]} for pk in chunk]}

        for doc in cls._es_mget_docs("bulk_upsert", es, body, pks):
            stored = doc.get("_source", {}).get(field)
            if stored is None or str(stored) != str(tenant):
                raise ValueError(
                    f"{cls.__name__}.bulk_upsert: an id is held by another tenant's document."
                )

    @classmethod
    def es_mget(cls, pks: Iterable) -> dict:
        """``{pk: object}`` for the keys that exist and the bound tenant may see.

        ``ES_ONLY`` reads the documents (one request per 1000 keys); ``DUAL`` and
        ``DB_ONLY`` ask the database, which is the authority. Missing keys are
        left out, and so is everything while the index does not exist or
        ``ELASTICSEARCH_ENABLED`` is off. Any other failure of an ``ES_ONLY``
        read raises :class:`SnapEsUnavailable`.
        """
        if cls.es_storage_mode != EsStorageMode.ES_ONLY:
            return cls._es_manager().in_bulk(list(pks))
        ids = list(dict.fromkeys(str(pk) for pk in pks))
        if not ids or not getattr(settings, "ELASTICSEARCH_ENABLED", False):
            return {}

        from snapadmin.tenancy import scope_queryset

        try:
            es = cls.get_es_client()
        except Exception as exc:
            raise SnapEsUnavailable(f"{cls.__name__}: Elasticsearch is not available.") from exc
        found = []
        for doc in cls._es_mget_docs("es_mget", es, lambda chunk: {"ids": chunk}, ids):
            data = doc["_source"]
            obj = cls(**{k: v for k, v in data.items() if k != "id"})
            obj.pk = data.get("id")
            found.append(obj)
        return {obj.pk: obj for obj in scope_queryset(cls, EsQuerySet(cls, found))}

    @classmethod
    def delete_pks_from_es(cls, pks: list) -> bool:
        """Remove the given primary keys from the ES index via a single bulk call.

        The bulk counterpart of the per-row ``post_delete`` receiver
        (:func:`connect_es_delete_receivers`). ``QuerySet.delete()`` is a bulk
        SQL DELETE that never calls ``Model.delete()``, so the receiver is what
        keeps the mirror honest for code that does not know ES is involved — at
        one ``es.delete()`` round trip per row. Code that *does* know, and that
        deletes more rows than that is worth, collects the pks before the DB
        delete and clears them here instead with one bulk ``delete_by_query``
        (an ``ids`` filter). That is what :meth:`purge_expired` and
        :func:`snapadmin.etl.stale_sync` do, and it is the documented path for
        a project doing its own large bulk delete::

            pks = list(qs.values_list("pk", flat=True))
            with suppress_es_delete_receiver():
                qs.delete()
            Product.delete_pks_from_es(pks)

        :func:`suppress_es_delete_receiver` is what keeps the per-row receiver
        from doing the same work again on the way through; both built-in callers
        wrap their delete in it. Leaving it out is safe, just wasteful — removing
        an already-removed document is a no-op (``ignore=[404]``).

        Returns ``True`` when the ES mirror was cleared (or there was nothing to
        do), ``False`` when the ES delete failed. Unlike the receiver — which
        follows the package-wide "an ES outage never breaks the write" policy
        and only logs — this reports the outcome, so callers can treat ``False``
        as a purge failure for this model's secondary store rather than as
        success: the data may still be live and searchable via ES.
        """
        if not pks or not getattr(settings, "ELASTICSEARCH_ENABLED", False):
            return True
        try:
            es = cls.get_es_client()
            index_name = cls.get_es_index_name()
            response = es.delete_by_query(
                index=index_name,
                body={"query": {"ids": {"values": list(pks)}}},
                ignore=[404],
            )
        except Exception as exc:
            logger.warning(
                "es_purge_delete_failed",
                model=cls.__name__,
                pk_count=len(pks),
                error=str(exc),
            )
            return False
        failed = cls._es_delete_failures(response)
        if failed:
            logger.warning(
                "es_purge_delete_failed",
                model=cls.__name__,
                pk_count=len(pks),
                error=f"{failed} document(s) reported in the response's failures",
            )
            return False
        return True
