"""
snapadmin/es/errors.py

Exceptions raised by the Elasticsearch integration.
"""

from __future__ import annotations


class SnapEsUnavailable(Exception):
    """Raised when the search cluster cannot do what was asked and no other answer is safe.

    "Elasticsearch" here means whichever backend ``SNAPADMIN_SEARCH_BACKEND`` names.

    * A ``DUAL`` model's query method when the caller has opted out of the database
      fallback (``db_fallback=False`` or ``SNAPADMIN_ES_DB_FALLBACK=False``).
    * An ``ES_ONLY`` model's ``save()``, ``delete()``, ``EsQuerySet.get()``,
      ``es_search`` (and so every read through its manager), ``es_filter``,
      ``es_aggregate``, ``es_count``, ``es_scan`` and ``es_reindex_all`` when
      Elasticsearch fails: it holds the only copy. ``es_search`` answers empty while
      the index does not exist yet, and ``ELASTICSEARCH_ENABLED=False`` raises nothing.

    The original client error, when there was one, is chained as
    ``__cause__``. ``DB_ONLY`` models never raise it.
    """


class SnapEsBulkError(SnapEsUnavailable):
    """Some documents of a bulk write were not stored.

    ``stored`` is how many were; ``failed`` lists ``(pk, error type)`` for the
    rest. The cluster's reason text is left out: it can quote the values.
    """

    def __init__(self, message: str, *, stored: int, failed: list[tuple]) -> None:
        super().__init__(message)
        self.stored = stored
        self.failed = failed


def is_not_found(exc: BaseException | None) -> bool:
    """Whether ``exc`` is the client's 404, from either backend — without importing
    a client: both are optional extras (``[elasticsearch]``, ``[opensearch]``)."""
    return any(
        klass.__name__ == "NotFoundError"
        and klass.__module__.split(".")[0] in ("elasticsearch", "opensearchpy")
        for klass in type(exc).__mro__
    )
