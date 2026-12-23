"""
tests/test_login_checks.py

System checks for the heartbeat (``W043``, ``E029``) and the login guard
(``W044``, ``E029``).
"""

import pytest
from django.test import override_settings

from snapadmin import checks
from snapadmin.checks import (
    ALL_CHECKS,
    check_heartbeat_scheduled,
    check_login_guard_proxy,
    check_setting_values,
)

URL = "https://monitor.example/ping/S3CRET-token"
BEAT = {"beat": {"task": "snapadmin.send_heartbeat", "schedule": 300.0}}


def ids(messages):
    return [message.id for message in messages]


def resolver(request):
    return None


async def async_resolver(request):
    return None


class TestHeartbeatSchedule:
    def test_registered(self):
        assert check_heartbeat_scheduled in ALL_CHECKS

    @override_settings(SNAPADMIN_HEARTBEAT_URL=None, CELERY_BEAT_SCHEDULE={})
    def test_off(self):
        assert check_heartbeat_scheduled(None) == []

    @override_settings(SNAPADMIN_HEARTBEAT_URL=URL, CELERY_BEAT_SCHEDULE={"x": "not a dict"})
    def test_unscheduled_warns_without_the_url(self):
        messages = check_heartbeat_scheduled(None)
        assert ids(messages) == ["snapadmin.W043"]
        assert "S3CRET" not in repr(messages)

    @override_settings(SNAPADMIN_HEARTBEAT_URL=URL, CELERY_BEAT_SCHEDULE=BEAT)
    def test_scheduled(self):
        assert check_heartbeat_scheduled(None) == []


class TestHeartbeatUrl:
    @pytest.mark.parametrize("value", [None, "", URL, "http://10.0.0.5:8000/x"])
    def test_accepted(self, value):
        with override_settings(SNAPADMIN_HEARTBEAT_URL=value):
            assert check_setting_values(None) == []

    @pytest.mark.parametrize(
        "value",
        [
            "ftp://host/S3CRET",
            "monitor.example/S3CRET",
            "https:///S3CRET",
            "https://[S3CRET",
            "https://host:S3CRET/x",
            b"https://host/S3CRET",
            123,
        ],
    )
    def test_rejected_without_printing_it(self, value):
        with override_settings(SNAPADMIN_HEARTBEAT_URL=value):
            messages = check_setting_values(None)
        assert ids(messages) == ["snapadmin.E029"]
        assert "S3CRET" not in messages[0].msg + messages[0].hint

    def test_max_backup_age_is_numeric(self):
        with override_settings(SNAPADMIN_HEARTBEAT_MAX_BACKUP_AGE_HOURS=""):
            assert ids(check_setting_values(None)) == ["snapadmin.E029"]
        with override_settings(SNAPADMIN_HEARTBEAT_MAX_BACKUP_AGE_HOURS=None):
            assert check_setting_values(None) == []


class TestLoginProxy:
    @pytest.mark.parametrize(
        "proxy",
        [
            {"SECURE_PROXY_SSL_HEADER": ("HTTP_X_FORWARDED_PROTO", "https")},
            {"USE_X_FORWARDED_HOST": True},
        ],
    )
    def test_behind_a_proxy_without_resolver(self, proxy):
        with override_settings(SNAPADMIN_LOGIN_GUARD_ADMIN=True, **proxy):
            assert ids(check_login_guard_proxy(None)) == ["snapadmin.W044"]
        with override_settings(
            SNAPADMIN_LOGIN_GUARD_ADMIN=True, SNAPADMIN_CLIENT_IP_RESOLVER=resolver, **proxy
        ):
            assert check_login_guard_proxy(None) == []
        with override_settings(SNAPADMIN_LOGIN_GUARD_ADMIN=False, **proxy):
            assert check_login_guard_proxy(None) == []

    @override_settings(
        SNAPADMIN_LOGIN_GUARD_ADMIN=True,
        SECURE_PROXY_SSL_HEADER=None,
        USE_X_FORWARDED_HOST=False,
    )
    def test_no_proxy(self):
        assert check_login_guard_proxy(None) == []

    def test_registered(self):
        assert check_login_guard_proxy in ALL_CHECKS


class TestLoginSettings:
    @pytest.mark.parametrize(
        "limits",
        [None, {}, {"ip": None}, {"account": {}}, {"account_ip": {60: 3, 3600: 10}}],
    )
    def test_good_limits(self, limits):
        with override_settings(SNAPADMIN_LOGIN_LIMITS=limits):
            assert check_setting_values(None) == []

    @pytest.mark.parametrize(
        "limits",
        ["5/min", {"acount": {60: 1}}, {"ip": 5}, {"ip": {0: 1}}, {"ip": {60: "1"}}],
    )
    def test_bad_limits(self, limits):
        with override_settings(SNAPADMIN_LOGIN_LIMITS=limits):
            assert ids(check_setting_values(None)) == ["snapadmin.E029"]

    @pytest.mark.parametrize("value", [None, resolver, f"{__name__}.resolver"])
    def test_good_resolver(self, value):
        with override_settings(SNAPADMIN_CLIENT_IP_RESOLVER=value):
            assert check_setting_values(None) == []

    @pytest.mark.parametrize("value", ["no.such.function", f"{__name__}.URL", 5, async_resolver])
    def test_bad_resolver(self, value):
        with override_settings(SNAPADMIN_CLIENT_IP_RESOLVER=value):
            assert ids(check_setting_values(None)) == ["snapadmin.E029"]


class TestLoginGuardInstalled:
    def test_off(self):
        assert checks.check_login_guard_installed(None) == []

    @override_settings(SNAPADMIN_LOGIN_GUARD_ADMIN=True)
    def test_a_replaced_form_warns(self, monkeypatch):
        from django.contrib import admin
        from django.contrib.admin.forms import AdminAuthenticationForm

        # The site behind the lazy proxy: monkeypatch cannot undo a proxied
        # attribute that lives on the class, as it does on Django's stock site.
        assert admin.site.name  # resolves the proxy
        site = getattr(admin.site, "_wrapped", admin.site)
        for form in (None, AdminAuthenticationForm):
            monkeypatch.setattr(site, "login_form", form)
            assert ids(checks.check_login_guard_installed(None)) == ["snapadmin.W046"]

    @override_settings(SNAPADMIN_LOGIN_GUARD_ADMIN=True)
    def test_a_guarded_form_is_fine(self, monkeypatch):
        from django.contrib import admin

        from snapadmin.login import install_admin_login_guard

        monkeypatch.setattr(admin.site, "login_form", None)
        install_admin_login_guard()
        assert checks.check_login_guard_installed(None) == []

    def test_registered(self):
        assert checks.check_login_guard_installed in ALL_CHECKS
