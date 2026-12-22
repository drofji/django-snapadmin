"""
tests/test_login_form.py

The guarded login form, its installation on the admin site and the demo's
landing page using it.
"""

from unittest import mock

import pytest
from django.contrib import admin
from django.contrib.admin.forms import AdminAuthenticationForm
from django.contrib.auth.forms import AuthenticationForm
from django.core.cache import cache as default_cache
from django.test import RequestFactory, override_settings
from django.urls import reverse

from snapadmin.apps import SnapAdminConfig
from snapadmin.login import (
    GuardedAuthenticationForm,
    LoginGuardMixin,
    install_admin_login_guard,
)

pytestmark = pytest.mark.django_db

PASSWORD = "pw12345"
MESSAGE = "Too many failed login attempts. Please try again later."
ONE = {"account_ip": {300: 1}, "account": None, "ip": None}


@pytest.fixture(autouse=True)
def _empty_cache():
    default_cache.clear()
    with override_settings(SNAPADMIN_LIMITS_CLOCK=lambda: 1_000_000.0):
        yield
    default_cache.clear()


@pytest.fixture
def alice(django_user_model):
    return django_user_model.objects.create_user(username="alice", password=PASSWORD)


def attempt(username="alice", password="wrong", form_class=GuardedAuthenticationForm):
    request = RequestFactory().post("/login/", REMOTE_ADDR="203.0.113.7")
    form = form_class(request, data={"username": username, "password": password})
    form.is_valid()
    return form


def codes(form):
    return [error.code for error in form.non_field_errors().as_data()]


class TestForm:
    @override_settings(SNAPADMIN_LOGIN_LIMITS=ONE)
    def test_refused_without_calling_authenticate(self, alice):
        attempt()
        with mock.patch("django.contrib.auth.forms.authenticate") as authenticate:
            form = attempt(password=PASSWORD)
        authenticate.assert_not_called()
        assert codes(form) == ["login_throttled"]
        assert form.non_field_errors() == [MESSAGE]
        assert form.get_user() is None

    @override_settings(SNAPADMIN_LOGIN_LIMITS=ONE)
    def test_known_and_unknown_users_look_the_same(self, alice):
        known = [attempt("alice").errors for _ in range(2)]
        unknown = [attempt("nobody").errors for _ in range(2)]
        assert known == unknown
        assert known[1]["__all__"] == [MESSAGE]

    @override_settings(SNAPADMIN_LOGIN_LIMITS=ONE)
    def test_successful_logins_are_not_counted(self, alice):
        for _ in range(3):
            assert attempt(password=PASSWORD).is_valid()

    @pytest.mark.parametrize("data", [{"username": "alice"}, {"password": "x"}])
    def test_incomplete_input_is_not_counted(self, alice, data):
        request = RequestFactory().post("/login/")
        with mock.patch("snapadmin.login.login_guard") as guard:
            assert not GuardedAuthenticationForm(request, data=data).is_valid()
        guard.assert_not_called()

    @override_settings(SNAPADMIN_LOGIN_LIMITS=ONE)
    def test_inactive_user_is_counted(self, alice):
        alice.is_active = False
        alice.save()
        attempt(password=PASSWORD)
        assert codes(attempt(password=PASSWORD)) == ["login_throttled"]

    @override_settings(SNAPADMIN_LOGIN_LIMITS=ONE)
    def test_non_staff_user_is_counted_on_the_admin_form(self, alice):
        form_class = type("Guarded", (LoginGuardMixin, AdminAuthenticationForm), {})
        assert not attempt(password=PASSWORD, form_class=form_class).is_valid()
        assert codes(attempt(password=PASSWORD, form_class=form_class)) == ["login_throttled"]


class TestAdminSite:
    @pytest.fixture(autouse=True)
    def _restore_login_form(self):
        site = admin.site
        before = site.login_form
        yield
        site.login_form = before

    def test_off_by_default(self):
        assert not issubclass(admin.site.login_form or AdminAuthenticationForm, LoginGuardMixin)

    def test_ready_does_nothing_without_the_setting(self):
        before = admin.site.login_form
        SnapAdminConfig.ready(self._config())
        assert admin.site.login_form is before

    @override_settings(SNAPADMIN_LOGIN_GUARD_ADMIN=True)
    def test_ready_installs_with_the_setting(self):
        SnapAdminConfig.ready(self._config())
        assert issubclass(admin.site.login_form, LoginGuardMixin)

    @override_settings(SNAPADMIN_LOGIN_GUARD_ADMIN=True)
    def test_ready_without_the_admin_app(self):
        before = admin.site.login_form
        with mock.patch("snapadmin.apps.apps.is_installed", return_value=False):
            SnapAdminConfig.ready(self._config())
        assert admin.site.login_form is before

    @pytest.mark.parametrize("theme", ["current", "stock", "custom"])
    def test_the_sites_own_form_class_survives(self, theme):
        class Custom(AdminAuthenticationForm):
            pass

        if theme == "stock":
            admin.site.login_form = None
        elif theme == "custom":
            admin.site.login_form = Custom
        base = admin.site.login_form or AdminAuthenticationForm
        install_admin_login_guard()
        installed = admin.site.login_form
        assert issubclass(installed, LoginGuardMixin)
        assert issubclass(installed, base)
        install_admin_login_guard()
        assert admin.site.login_form is installed

    @override_settings(SNAPADMIN_LOGIN_LIMITS=ONE)
    def test_admin_login_view_is_throttled(self, client, django_user_model):
        django_user_model.objects.create_superuser("root", "root@example.org", PASSWORD)
        install_admin_login_guard()
        url = reverse("admin:login")
        client.post(url, {"username": "root", "password": "wrong"})
        response = client.post(url, {"username": "root", "password": PASSWORD})
        assert response.status_code == 200
        assert MESSAGE in response.content.decode()

    @staticmethod
    def _config():
        from django.apps import apps

        return apps.get_app_config("snapadmin")


class TestDemoLandingPage:
    @override_settings(SNAPADMIN_LOGIN_LIMITS=ONE)
    def test_landing_login_is_throttled(self, client, alice):
        url = reverse("landing")
        client.post(url, {"username": "alice", "password": "wrong"})
        response = client.post(url, {"username": "alice", "password": PASSWORD})
        assert response.status_code == 200
        assert not response.context["user"].is_authenticated
        assert MESSAGE in response.content.decode()

    def test_anonymous_page_uses_the_guarded_form(self, client):
        form = client.get(reverse("landing")).context["login_form"]
        assert isinstance(form, GuardedAuthenticationForm)
        assert isinstance(form, AuthenticationForm)
