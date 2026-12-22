"""
snapadmin/es/backend.py

The one place that knows which search client is in use.

``SNAPADMIN_SEARCH_BACKEND`` picks ``"elasticsearch"`` (default) or
``"opensearch"``; ``ELASTICSEARCH_ENABLED``, ``ELASTICSEARCH_URL`` and
``ELASTICSEARCH_KWARGS`` serve both. The two clients differ in two places only,
and both are handled here: the constructor's option names and the argument that
carries an indexed document. Both clients are optional extras, so they are
imported inside the functions, and nothing else in ``snapadmin`` imports them
(``tests/test_search_backend.py`` guards that).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured

from snapadmin.conf import get_setting

BACKENDS = ("elasticsearch", "opensearch")

# Options elasticsearch-py understands and opensearch-py silently drops, which
# would connect without the credentials they carry.
_REFUSED_FOR_OPENSEARCH = ("api_key", "bearer_auth", "cloud_id")
_RENAMED_FOR_OPENSEARCH = {"request_timeout": "timeout", "basic_auth": "http_auth"}


def search_backend() -> str:
    """The configured backend; an unknown value raises ``ImproperlyConfigured``."""
    backend = get_setting("SNAPADMIN_SEARCH_BACKEND", "elasticsearch")
    if backend not in BACKENDS:
        raise ImproperlyConfigured(
            f"SNAPADMIN_SEARCH_BACKEND must be 'elasticsearch' or 'opensearch', not {backend!r}."
        )
    return backend


def backend_label() -> str:
    """The product name to show. Never raises: status pages call it, and
    ``snapadmin.E036`` is what reports an unknown value."""
    configured = get_setting("SNAPADMIN_SEARCH_BACKEND", "elasticsearch")
    return "OpenSearch" if configured == "opensearch" else "Elasticsearch"


def client_class() -> type:
    """The client class of the configured backend."""
    if search_backend() == "opensearch":
        try:
            from opensearchpy import OpenSearch
        except ImportError as exc:
            raise ImproperlyConfigured(
                "SNAPADMIN_SEARCH_BACKEND='opensearch' needs opensearch-py: "
                "pip install 'django-snapadmin[opensearch]'."
            ) from exc
        return OpenSearch

    from elasticsearch import Elasticsearch

    return Elasticsearch


def client_kwargs(kwargs: Mapping[str, Any]) -> dict[str, Any]:
    """``kwargs`` for the configured client's constructor.

    Written in elasticsearch-py's names. For OpenSearch ``request_timeout`` and
    ``basic_auth`` are renamed (a native ``timeout`` / ``http_auth`` wins), and
    options it would ignore are refused. The error names the key, never its value.
    """
    result = dict(kwargs)
    if search_backend() != "opensearch":
        return result
    for key in _REFUSED_FOR_OPENSEARCH:
        if key in result:
            raise ImproperlyConfigured(
                f"ELASTICSEARCH_KWARGS[{key!r}] is not supported by the OpenSearch client and "
                "would be ignored. Use 'http_auth' or 'headers', or "
                "SNAPADMIN_ES_CLIENT_FACTORY (for example for AWS request signing)."
            )
    for name, native in _RENAMED_FOR_OPENSEARCH.items():
        if name in result:
            result.setdefault(native, result.pop(name))
    return result


def _factory_client() -> Any:
    """The client from ``SNAPADMIN_ES_CLIENT_FACTORY``, or ``None`` when unset."""
    factory_path = get_setting("SNAPADMIN_ES_CLIENT_FACTORY", None)
    if not factory_path:
        return None
    from django.utils.module_loading import import_string

    factory = import_string(factory_path) if isinstance(factory_path, str) else factory_path
    return factory()


def probe_client(request_timeout: float) -> Any:
    """A short-timeout client for a status ping, with the project's credentials."""
    client = _factory_client()
    if client is not None:
        return client
    url = getattr(settings, "ELASTICSEARCH_URL", "http://localhost:9200")
    kwargs = client_kwargs(getattr(settings, "ELASTICSEARCH_KWARGS", {}))
    timeout_key = "timeout" if search_backend() == "opensearch" else "request_timeout"
    kwargs[timeout_key] = request_timeout
    return client_class()([url], **kwargs)


def is_opensearch_client(client: Any) -> bool:
    """Decided by the client's own class, so a factory needs no setting; anything
    else (a custom wrapper) follows ``SNAPADMIN_SEARCH_BACKEND``."""
    for klass in type(client).__mro__:
        root = klass.__module__.split(".")[0]
        if root == "opensearchpy":
            return True
        if root == "elasticsearch":
            return False
    return search_backend() == "opensearch"


def bulk_helpers(client: Any) -> Any:
    """The ``helpers`` module (``bulk``, ``parallel_bulk``) that matches ``client``."""
    if is_opensearch_client(client):
        from opensearchpy import helpers as opensearch_helpers

        return opensearch_helpers
    from elasticsearch import helpers

    return helpers


def index_document(client: Any, *, index: str, id: Any, document: dict) -> Any:
    """Write one document: elasticsearch-py takes ``document=``, opensearch-py ``body=``."""
    if is_opensearch_client(client):
        return client.index(index=index, id=id, body=document)
    return client.index(index=index, id=id, document=document)
