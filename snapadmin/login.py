"""
snapadmin/login.py

Login forms guarded by :func:`snapadmin.limits.login_guard`.

Use :class:`GuardedAuthenticationForm` in a ``LoginView``, or put
:class:`LoginGuardMixin` before your own ``AuthenticationForm`` subclass.
``SNAPADMIN_LOGIN_GUARD_ADMIN = True`` guards the default ``admin.site``; a
custom ``AdminSite`` sets ``login_form`` itself.

Not covered: ``authenticate()`` called directly, DRF ``BasicAuthentication``,
other login views and single sign-on.

This module imports Django's auth forms, so import it only once apps are ready.
"""

from __future__ import annotations

from typing import Any

from django.contrib.auth.forms import AuthenticationForm
from django.core.exceptions import ValidationError
from django.utils.translation import gettext_lazy as _

from snapadmin.limits import login_guard


class LoginGuardMixin:
    """Guard ``clean()`` of an ``AuthenticationForm``; goes before it in the bases.

    A refused attempt never reaches ``authenticate()``. The message names neither
    the limit nor the wait, and is the same whether the account exists or not.
    """

    def clean(self) -> dict[str, Any]:
        form: Any = super()
        username = self.cleaned_data.get("username")  # type: ignore[attr-defined]
        password = self.cleaned_data.get("password")  # type: ignore[attr-defined]
        if username is None or not password:
            return form.clean()  # nothing to authenticate, so nothing to count
        attempt = login_guard(self.request, username)  # type: ignore[attr-defined]
        if not attempt.allowed:
            raise ValidationError(
                _("Too many failed login attempts. Please try again later."),
                code="login_throttled",
            )
        cleaned = form.clean()
        attempt.succeeded()
        return cleaned


class GuardedAuthenticationForm(LoginGuardMixin, AuthenticationForm):
    """Django's ``AuthenticationForm`` with the failed-login limits."""


def install_admin_login_guard() -> None:
    """Guard the login form of the default ``admin.site``, keeping its class.

    The theme's or project's ``site.login_form`` stays the base. Safe to call
    twice. Called at startup when ``SNAPADMIN_LOGIN_GUARD_ADMIN`` is true.
    """
    from django.contrib import admin
    from django.contrib.admin.forms import AdminAuthenticationForm

    site: Any = admin.site
    base = site.login_form or AdminAuthenticationForm
    if issubclass(base, LoginGuardMixin):
        return
    site.login_form = type("GuardedAdminLoginForm", (LoginGuardMixin, base), {})
