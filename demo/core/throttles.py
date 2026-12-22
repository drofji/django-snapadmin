"""
demo/core/throttles.py

Example API throttles built on ``snapadmin.api.throttling.SnapLimitThrottle``,
enabled through ``SNAPADMIN_API_THROTTLE_CLASSES``. The limits are generous on
purpose: they show the shape, they are not meant to be hit.
"""

from snapadmin.api.throttling import SnapLimitThrottle


class DemoTenantThrottle(SnapLimitThrottle):
    """One counter per tenant, shared by all of its users and tokens."""

    scope = "demo_tenant"
    windows = {60: 1200}

    def limit_key(self, request, view):
        tenant = self.request_tenant(request)
        return None if tenant is None else f"tenant:{tenant}"


class DemoScopeThrottle(SnapLimitThrottle):
    """A tighter limit for tokens that may grant discounts."""

    scope = "demo_discount"

    def limit_key(self, request, view):
        token = self.request_token(request)
        return None if token is None else f"token:{token.pk}"

    def limit_windows(self, request, view):
        if "orders:discount" in (self.request_token(request).allowed_scopes or []):
            return {60: 300}
        return None
