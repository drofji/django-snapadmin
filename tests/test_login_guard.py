"""
tests/test_login_guard.py

:func:`snapadmin.limits.login_guard`: failed-login limits per account+IP,
account and IP.
"""

import threading
from unittest import mock

import pytest
from django.core.cache import cache as default_cache
from django.core.cache import caches
from django.core.exceptions import ImproperlyConfigured
from django.test import RequestFactory, override_settings

from snapadmin.limits import login_guard, reserve

START = 1_000_000.0

#: Only one counter on, so each test names the limit it exercises.
ONLY_PAIR = {"account_ip": {300: 2}, "account": None, "ip": None}
ONLY_ACCOUNT = {"account_ip": None, "account": {3600: 2}, "ip": None}
ONLY_IP = {"account_ip": None, "account": {}, "ip": {300: 2}}


@pytest.fixture(autouse=True)
def _frozen_clock_and_empty_cache():
    default_cache.clear()
    with override_settings(SNAPADMIN_LIMITS_CLOCK=lambda: START):
        yield
    default_cache.clear()


def request_from(ip="203.0.113.7", **extra):
    return RequestFactory().post("/login/", REMOTE_ADDR=ip, **extra)


def fail(identifier="alice", request=None, limits=None, times=1):
    """``times`` attempts that are never reported as successful."""
    request = request or request_from()
    return [login_guard(request, identifier, limits=limits).allowed for _ in range(times)]


def fixed_resolver(request):
    return request.META.get("HTTP_X_REAL_IP")


def broken_resolver(request):
    raise RuntimeError("resolver down")


class TestDefaults:
    def test_five_attempts_per_account_and_ip(self):
        assert fail(times=6) == [True] * 5 + [False]

    def test_refusal_says_how_long_to_wait(self):
        fail(times=5)
        attempt = login_guard(request_from(), "alice")
        assert not attempt.allowed
        assert 0 < attempt.retry_after <= 330

    def test_granted_attempt_has_no_wait(self):
        assert login_guard(request_from(), "alice").retry_after is None

    def test_fifty_per_account_across_addresses(self):
        results = [fail(request=request_from(f"198.51.100.{i}"))[0] for i in range(51)]
        assert results == [True] * 50 + [False]

    def test_thirty_per_address_across_accounts(self):
        results = [fail(f"user{i}")[0] for i in range(31)]
        assert results == [True] * 30 + [False]


class TestEachLimitAlone:
    def test_account_ip(self):
        assert fail(limits=ONLY_PAIR, times=3) == [True, True, False]
        assert fail(limits=ONLY_PAIR, request=request_from("192.0.2.1")) == [True]
        assert fail("bob", limits=ONLY_PAIR) == [True]

    def test_account(self):
        assert fail(limits=ONLY_ACCOUNT, times=2) == [True, True]
        assert fail(limits=ONLY_ACCOUNT, request=request_from("192.0.2.1")) == [False]
        assert fail("bob", limits=ONLY_ACCOUNT) == [True]

    def test_ip(self):
        assert fail(limits=ONLY_IP, times=2) == [True, True]
        assert fail("bob", limits=ONLY_IP) == [False]
        assert fail("bob", limits=ONLY_IP, request=request_from("192.0.2.1")) == [True]

    def test_the_setting_applies_and_a_missing_key_keeps_its_default(self):
        with override_settings(SNAPADMIN_LOGIN_LIMITS={"account_ip": {300: 1}}):
            assert fail(times=2) == [True, False]
        with override_settings(SNAPADMIN_LOGIN_LIMITS={"account_ip": None}):
            default_cache.clear()
            results = [fail(f"user{i}")[0] for i in range(31)]
            assert results[-1] is False

    def test_a_setting_of_none_keeps_the_defaults(self):
        with override_settings(SNAPADMIN_LOGIN_LIMITS=None):
            assert fail(times=6)[-1] is False

    def test_the_argument_replaces_the_setting(self):
        with override_settings(SNAPADMIN_LOGIN_LIMITS={"account_ip": {300: 1}}):
            assert fail(limits={"account_ip": {300: 2}}, times=3) == [True, True, False]

    @pytest.mark.parametrize(
        "limits",
        [
            [("ip", {300: 1})],
            {"ip": 5},
            {"ip": {0: 5}},
            {"ip": {-300: 5}},
            {"ip": {300: 0}},
            {"ip": {300: "5"}},
            {"ip": {"300": 5}},
            {"ip": {300: True}},
        ],
    )
    def test_malformed_limits_refuse_to_run(self, limits):
        with override_settings(SNAPADMIN_LOGIN_LIMITS=limits):
            with pytest.raises(ImproperlyConfigured):
                login_guard(request_from(), "alice")


class TestSuccess:
    def test_success_is_not_counted(self):
        for _ in range(5):
            login_guard(request_from(), "alice", limits=ONLY_PAIR).succeeded()
        assert fail(limits=ONLY_PAIR, times=3) == [True, True, False]

    def test_refund_only_its_own_attempt_and_only_once(self):
        fail(limits=ONLY_PAIR)
        attempt = login_guard(request_from(), "alice", limits=ONLY_PAIR)
        attempt.succeeded()
        attempt.succeeded()
        assert fail(limits=ONLY_PAIR, times=2) == [True, False]

    def test_own_account_login_does_not_reset_the_address_counter(self):
        fail("victim", limits=ONLY_IP)
        login_guard(request_from(), "mallory", limits=ONLY_IP).succeeded()
        assert fail("victim", limits=ONLY_IP, times=2) == [True, False]

    def test_succeeded_on_a_refused_attempt_frees_nothing(self):
        fail(limits=ONLY_PAIR, times=2)
        refused = login_guard(request_from(), "alice", limits=ONLY_PAIR)
        refused.succeeded()
        assert fail(limits=ONLY_PAIR) == [False]

    def test_a_refused_attempt_leaves_the_other_counters_alone(self):
        limits = {"account_ip": {300: 1}, "account": {3600: 2}, "ip": {300: 2}}
        fail(limits=limits, times=5)  # one counted, four refused by account_ip
        assert fail(limits=limits, request=request_from("192.0.2.1")) == [True]
        assert fail("bob", limits=limits) == [True]

    def test_the_longest_wait_wins(self):
        limits = {"account_ip": {300: 1}, "account": {3600: 1}, "ip": None}
        fail(limits=limits)
        assert login_guard(request_from(), "alice", limits=limits).retry_after > 3000


class TestReservationRefund:
    def test_refund_returns_a_sliding_grant(self):
        slot = reserve("k", windows={60: 1}, sliding=True)
        slot._refund()
        slot._refund()
        assert reserve("k", windows={60: 1}, sliding=True).allowed
        assert not reserve("k", windows={60: 1}, sliding=True).allowed

    def test_refund_of_a_refused_reservation_does_nothing(self):
        reserve("k", windows={60: 1}, sliding=True)
        reserve("k", windows={60: 1}, sliding=True)._refund()
        assert not reserve("k", windows={60: 1}, sliding=True).allowed

    def test_release_keeps_the_count(self):
        reserve("k", windows={60: 1}, sliding=True).release()
        assert not reserve("k", windows={60: 1}, sliding=True).allowed

    def test_concurrency_grant_remembers_its_windows(self):
        with reserve("k", windows={60: 1}, concurrency=1, sliding=True) as slot:
            slot._refund()
        assert reserve("k", windows={60: 1}, concurrency=1, sliding=True).allowed


class TestThreads:
    def test_parallel_guesses_never_exceed_the_limit(self):
        barrier = threading.Barrier(20)
        allowed = []

        def guess():
            barrier.wait()
            if login_guard(request_from(), "alice").allowed:
                allowed.append(1)

        threads = [threading.Thread(target=guess) for _ in range(20)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert len(allowed) <= 5


class TestIdentity:
    @pytest.mark.parametrize("variant", ["ALICE", "  Alice  ", "ａｌｉｃｅ"])
    def test_case_and_unicode_variants_share_a_counter(self, variant):
        fail(limits=ONLY_ACCOUNT, times=2)
        assert fail(variant, limits=ONLY_ACCOUNT) == [False]

    def test_no_raw_identifier_or_address_in_keys_or_logs(self):
        keys = []
        real_add = default_cache.add

        def spy(key, *args, **kwargs):
            keys.append(key)
            return real_add(key, *args, **kwargs)

        with (
            mock.patch.object(type(caches["default"]), "add", side_effect=spy, autospec=False),
            mock.patch("snapadmin.limits.logger") as logger,
        ):
            fail("Alice@Example.org", times=6)
        assert keys and any("login:account:" in key for key in keys)
        logged = repr(logger.mock_calls)
        for text in [*keys, logged]:
            assert "alice" not in text.lower()
            assert "203.0.113" not in text
        logger.warning.assert_called_once_with("login_throttled", kind="account_ip")


class TestClientAddress:
    def test_forwarded_header_is_ignored(self):
        for i in range(2):
            fail(limits=ONLY_IP, request=request_from(HTTP_X_FORWARDED_FOR=f"192.0.2.{i}"))
        assert fail(limits=ONLY_IP, request=request_from(HTTP_X_FORWARDED_FOR="192.0.2.9")) == [
            False
        ]

    @pytest.mark.parametrize("resolver", [fixed_resolver, f"{__name__}.fixed_resolver"])
    def test_resolver_decides(self, resolver):
        with override_settings(SNAPADMIN_CLIENT_IP_RESOLVER=resolver):
            fail(limits=ONLY_IP, request=request_from(HTTP_X_REAL_IP="192.0.2.1"), times=2)
            assert fail(limits=ONLY_IP, request=request_from(HTTP_X_REAL_IP="192.0.2.1")) == [False]
            assert fail(limits=ONLY_IP, request=request_from(HTTP_X_REAL_IP="192.0.2.2")) == [True]

    def test_resolver_error_propagates(self):
        with override_settings(SNAPADMIN_CLIENT_IP_RESOLVER=broken_resolver):
            with pytest.raises(RuntimeError):
                login_guard(request_from(), "alice")

    def test_ipv6_is_grouped_by_64(self):
        fail(limits=ONLY_IP, request=request_from("2001:db8:1:2::1"), times=2)
        assert fail(limits=ONLY_IP, request=request_from("2001:db8:1:2:ffff::9")) == [False]
        assert fail(limits=ONLY_IP, request=request_from("2001:db8:1:3::1")) == [True]

    def test_mapped_ipv4_is_the_ipv4_address(self):
        fail(limits=ONLY_IP, request=request_from("::ffff:192.0.2.5"), times=2)
        assert fail(limits=ONLY_IP, request=request_from("192.0.2.5")) == [False]
        assert fail(limits=ONLY_IP, request=request_from("::ffff:192.0.2.6")) == [True]

    def test_zone_id_does_not_make_a_new_address(self):
        fail(limits=ONLY_IP, request=request_from("fe80::1%eth0"), times=2)
        assert fail(limits=ONLY_IP, request=request_from("fe80::1%eth1")) == [False]

    @pytest.mark.parametrize("bad", ["", "not-an-ip", None])
    def test_unknown_address_keeps_only_the_account_counter(self, bad):
        limits = {"account_ip": {300: 1}, "account": {3600: 2}, "ip": {300: 1}}
        with override_settings(SNAPADMIN_CLIENT_IP_RESOLVER=lambda request: bad):
            assert fail(limits=limits, times=3) == [True, True, False]
            assert fail("bob", limits=limits) == [True]

    def test_no_request(self):
        assert [login_guard(None, "alice", limits=ONLY_ACCOUNT).allowed for _ in range(3)] == [
            True,
            True,
            False,
        ]


class TestCache:
    def test_cache_outage_propagates(self):
        with mock.patch.object(type(caches["default"]), "incr", side_effect=ConnectionError("down")):
            with pytest.raises(ConnectionError):
                login_guard(request_from(), "alice")

    def test_named_cache_alias(self):
        with mock.patch("snapadmin.limits.reserve", wraps=reserve) as spy:
            login_guard(request_from(), "alice", cache_alias="default")
        assert {call.kwargs["cache_alias"] for call in spy.call_args_list} == {"default"}
