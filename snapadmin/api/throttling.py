"""
snapadmin/api/throttling.py

DRF throttles keyed however a project needs: per token, tenant or scope.

:class:`SnapLimitThrottle` counts through :mod:`snapadmin.limits`, so it needs a
shared cache (``SNAPADMIN_LIMITS_CACHE_ALIAS``) once more than one process serves
the API. Add a subclass to ``SNAPADMIN_API_THROTTLE_CLASSES`` to run it on the
model, token, export, user and reindex endpoints::

    class TenantThrottle(SnapLimitThrottle):
        scope = "tenant"
        windows = {60: 600, 86400: 50_000}

        def limit_key(self, request, view):
            tenant = self.request_tenant(request)
            return None if tenant is None else f"tenant:{tenant}"
"""

from collections.abc import Mapping
from hashlib import sha256
from typing import Any

from django.core.exceptions import ImproperlyConfigured
from django.utils.module_loading import import_string
from rest_framework.throttling import BaseThrottle

from snapadmin import limits
from snapadmin.conf import get_setting
from snapadmin.models import APIToken
from snapadmin.tenancy import resolve_tenant_for_request

_UNSET = object()


def get_api_throttle_classes() -> list[type]:
    """The classes in ``SNAPADMIN_API_THROTTLE_CLASSES`` (dotted paths or classes)."""
    configured = get_setting("SNAPADMIN_API_THROTTLE_CLASSES", None) or []
    return [import_string(entry) if isinstance(entry, str) else entry for entry in configured]


class SnapLimitThrottle(BaseThrottle):
    """A throttle over :func:`snapadmin.limits.reserve`.

    Set ``windows`` (``{period_seconds: max_count}``) or override
    :meth:`limit_windows`; override :meth:`limit_key` to choose who shares a
    counter. ``{}``, or ``None`` returned by an override, means unlimited.

    DRF runs throttles before SnapAdmin binds the tenant of a token, so
    ``get_current_tenant()`` is not the token's tenant here: use
    :meth:`request_tenant`.
    """

    scope = "snapadmin_limit"
    windows: Mapping[int, int] | None = None
    sliding = False
    _retry_after: float | None = None

    def limit_key(self, request, view) -> str | None:
        """Who is counted: the token, else the user, else the client address.

        ``None`` means this throttle does not apply to the request.
        """
        token = self.request_token(request)
        if token is not None:
            return f"token:{token.pk}"
        user = getattr(request, "user", None)
        if user is not None and user.is_authenticated:
            return f"user:{user.pk}"
        return f"ip:{limits._client_ip(request) or 'unknown'}"

    def limit_windows(self, request, view) -> Mapping[int, int] | None:
        """The windows for this caller."""
        if self.windows is None:
            raise ImproperlyConfigured(
                f"{type(self).__name__} sets no windows and does not override limit_windows()."
            )
        return self.windows

    def request_token(self, request) -> APIToken | None:
        """The ``APIToken`` that authenticated the request, or ``None``."""
        token = getattr(request, "auth", None)
        return token if isinstance(token, APIToken) else None

    def request_tenant(self, request) -> Any:
        """The request's tenant, as SnapAdmin will bind it; resolved once."""
        tenant = getattr(request, "_snap_throttle_tenant", _UNSET)
        if tenant is _UNSET:
            tenant = resolve_tenant_for_request(request)
            request._snap_throttle_tenant = tenant
        return tenant

    @classmethod
    def counter_key(cls, key: str) -> str:
        """The :mod:`snapadmin.limits` key of ``key``, for ``reset()``/``cooldown()``.

        ``key`` is hashed, so no address or token id is stored in the cache.
        """
        return f"api:{cls.scope}:{sha256(str(key).encode()).hexdigest()}"

    def allow_request(self, request, view) -> bool:
        key = self.limit_key(request, view)
        if key is None:
            return True
        windows = self.limit_windows(request, view)
        if not windows:
            return True
        reservation = limits.reserve(
            self.counter_key(key), windows=dict(windows), sliding=self.sliding
        )
        self._retry_after = reservation.retry_after
        return reservation.allowed

    def wait(self) -> float | None:
        return self._retry_after
