"""
snapadmin/es/errors.py

Exceptions raised by the Elasticsearch integration.
"""

from __future__ import annotations


class SnapEsUnavailable(Exception):
    """Raised when Elasticsearch cannot do what was asked and no other answer is safe.

    * A ``DUAL`` model's query method when the caller has opted out of the database
      fallback (``db_fallback=False`` or ``SNAPADMIN_ES_DB_FALLBACK=False``).
    * An ``ES_ONLY`` model's ``save()``, ``delete()``, ``EsQuerySet.get()``,
      ``es_search`` (and so every read through its manager), ``es_filter``,
      ``es_aggregate``, ``es_count``, ``es_scan`` and ``es_reindex_all`` when
      Elasticsearch fails: it holds the only copy. ``es_search`` answers empty while
      the index does not exist yet, and ``ELASTICSEARCH_ENABLED=False`` raises nothing.

    The original Elasticsearch error, when there was one, is chained as
    ``__cause__``. ``DB_ONLY`` models never raise it.
    """


def is_not_found(exc: BaseException | None) -> bool:
    """Whether ``exc`` is the client's 404 — without importing the client, which is
    the optional ``[elasticsearch]`` extra."""
    return any(
        klass.__name__ == "NotFoundError" and klass.__module__.split(".")[0] == "elasticsearch"
        for klass in type(exc).__mro__
    )
