"""release(), reset(), login_unlock() and ``snapadmin_login_unlock``."""

import pytest
from django.core.cache import cache
from django.core.exceptions import ImproperlyConfigured
from django.core.management import CommandError, call_command
from django.test import RequestFactory

from snapadmin import limits
from snapadmin.limits import cooldown, in_cooldown, login_guard, login_unlock, release, reserve, reset
from snapadmin.models import SnapadminAuditLog


@pytest.fixture(autouse=True)
def _clear_cache():
    cache.clear()
    yield
    cache.clear()


def _request(ip):
    return RequestFactory().post("/", REMOTE_ADDR=ip)


class TestRelease:
    def test_gives_back_one_slot(self):
        reserve("k", concurrency=1)
        release("k")
        assert reserve("k", concurrency=1).allowed

    def test_never_goes_below_zero(self):
        holder = reserve("k", concurrency=1)
        release("k")
        release("k")
        holder.release()
        assert reserve("k", concurrency=1).allowed
        assert not reserve("k", concurrency=1).allowed

    def test_unknown_key_is_a_no_op(self):
        release("never-seen", cache_alias="default")
        assert reserve("never-seen", concurrency=1).allowed


class TestReset:
    @pytest.mark.parametrize("sliding", [False, True])
    def test_clears_windows_concurrency_and_cooldown(self, sliding):
        options = {"windows": {60: 1, 3600: 1}, "concurrency": 1, "sliding": sliding}
        assert reserve("k", **options).allowed
        cooldown("k", 60)
        reset("k", periods=(60, 3600))
        assert not in_cooldown("k")
        assert reserve("k", **options).allowed

    def test_clears_earlier_sliding_buckets(self, settings):
        clock = [1000.0]
        settings.SNAPADMIN_LIMITS_CLOCK = lambda: clock[0]
        reserve("k", windows={100: 1}, sliding=True)
        clock[0] += 90
        reset("k", periods=[100], cache_alias="default")
        assert reserve("k", windows={100: 1}, sliding=True).allowed

    def test_leaves_other_keys_and_unnamed_periods(self):
        reserve("k", windows={60: 1})
        reserve("other", windows={60: 1})
        reset("k")
        assert not reserve("k", windows={60: 1}).allowed
        reset("k", periods=(60,))
        assert not reserve("other", windows={60: 1}).allowed

    def test_a_bad_period_clears_nothing(self):
        reserve("k", concurrency=1)
        with pytest.raises(ZeroDivisionError):
            reset("k", periods=(0,))
        assert not reserve("k", concurrency=1).allowed


def _exhaust(identifier, ip, limits_=None):
    while login_guard(_request(ip), identifier, limits=limits_).allowed:
        pass


class TestLoginUnlock:
    def test_clears_the_account_counter_only_without_ip(self, settings):
        settings.SNAPADMIN_LOGIN_LIMITS = {"account_ip": {300: 2}, "account": {3600: 2}, "ip": None}
        _exhaust("Ann", "10.0.0.1")
        login_unlock(" ann ")
        assert login_guard(_request("10.0.0.2"), "ann").allowed
        assert not login_guard(_request("10.0.0.1"), "ann").allowed

    def test_with_ip_clears_the_address_counters(self, settings):
        settings.SNAPADMIN_LOGIN_LIMITS = {"account_ip": {300: 2}, "ip": {300: 2}}
        _exhaust("ann", "2001:db8::1")
        login_unlock("ann", ip="2001:db8::ffff")  # same /64
        assert login_guard(_request("2001:db8::1"), "ann").allowed

    def test_without_ip_leaves_the_ip_counter(self, settings):
        settings.SNAPADMIN_LOGIN_LIMITS = {"account_ip": None, "ip": {300: 1}}
        _exhaust("ann", "10.0.0.1")
        login_unlock("ann")
        assert not login_guard(_request("10.0.0.1"), "bob").allowed

    def test_default_periods_are_cleared_even_if_now_switched_off(self, settings):
        _exhaust("ann", "10.0.0.1", {"account": None, "ip": None})
        settings.SNAPADMIN_LOGIN_LIMITS = {"account_ip": None}
        login_unlock("ann", ip="10.0.0.1")
        settings.SNAPADMIN_LOGIN_LIMITS = None
        assert login_guard(_request("10.0.0.1"), "ann").allowed

    def test_an_unreadable_address_is_refused(self):
        with pytest.raises(ValueError, match="IP address"):
            login_unlock("ann", ip="nope")

    def test_a_broken_setting_is_reported(self, settings):
        settings.SNAPADMIN_LOGIN_LIMITS = "nope"
        with pytest.raises(ImproperlyConfigured):
            login_unlock("ann")


@pytest.mark.django_db
class TestCommand:
    def test_unlocks_and_audits_without_the_identifier(self, settings, capsys):
        settings.SNAPADMIN_LOGIN_LIMITS = {"account_ip": {300: 1}}
        _exhaust("secret@example.com", "10.0.0.1")
        call_command("snapadmin_login_unlock", "secret@example.com", "--ip", "10.0.0.1")
        assert login_guard(_request("10.0.0.1"), "secret@example.com").allowed
        out = capsys.readouterr().out
        assert "secret@example.com" not in out
        entry = SnapadminAuditLog.objects.get(model="login_unlock")
        stored = f"{entry.object_repr} {entry.changes} {entry.actor_repr} {entry.object_id}"
        assert "secret" not in stored and "10.0.0.1" not in stored

    def test_output_is_the_same_for_any_identifier(self, capsys, django_user_model):
        django_user_model.objects.create_user("real", password="x")
        call_command("snapadmin_login_unlock", "real")
        first = capsys.readouterr().out
        call_command("snapadmin_login_unlock", "ghost")
        assert capsys.readouterr().out == first

    def test_fingerprint_is_keyed_and_ignores_spelling(self):
        call_command("snapadmin_login_unlock", "Ann")
        call_command("snapadmin_login_unlock", " ann ")
        reprs = set(SnapadminAuditLog.objects.values_list("object_repr", flat=True))
        assert len(reprs) == 1

    def test_invalid_ip_is_a_command_error(self):
        with pytest.raises(CommandError, match="IP address"):
            call_command("snapadmin_login_unlock", "ann", "--ip", "nope")
        assert not SnapadminAuditLog.objects.filter(model="login_unlock").exists()
