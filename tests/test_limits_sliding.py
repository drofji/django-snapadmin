"""
tests/test_limits_sliding.py

The sliding window of :func:`snapadmin.limits.reserve` and the
``SNAPADMIN_LIMITS_CLOCK`` hook.
"""

import uuid
from unittest import mock

import pytest
from django.core.cache import cache as default_cache
from django.test import override_settings
from hypothesis import given, settings
from hypothesis import strategies as st

from snapadmin.checks import check_setting_values
from snapadmin.limits import reserve

START = 1_000_000.0


@pytest.fixture(autouse=True)
def _clear_cache():
    default_cache.clear()
    yield
    default_cache.clear()


def at(seconds):
    return mock.patch("snapadmin.limits.time.time", return_value=START + seconds)


def fixed_clock():
    return 4242.0


class TestSliding:
    def test_no_double_burst_across_a_boundary(self):
        with at(59):
            assert all(reserve("a", {60: 3}, sliding=True).allowed for _ in range(3))
        with at(61):
            assert reserve("a", {60: 3}, sliding=True).allowed is False

    def test_retry_after_is_exact(self):
        with at(0):
            reserve("b", {60: 2}, sliding=True)
        with at(30):
            reserve("b", {60: 2}, sliding=True)
        with at(31):
            refused = reserve("b", {60: 2}, sliding=True)
        assert refused.reason == "rate_limited"
        # START is 40 s into a minute but on a 6 s sub-bucket boundary only by
        # accident of the numbers, so compare against the behaviour itself.
        with at(31 + refused.retry_after - 0.01):
            assert reserve("b", {60: 2}, sliding=True).allowed is False
        with at(31 + refused.retry_after):
            assert reserve("b", {60: 2}, sliding=True).allowed is True

    def test_refused_attempts_do_not_extend_the_lock(self):
        with at(0):
            reserve("c", {10: 1}, sliding=True)
        for second in range(1, 10):
            with at(second):
                assert reserve("c", {10: 1}, sliding=True).allowed is False
        with at(11):
            assert reserve("c", {10: 1}, sliding=True).allowed is True

    def test_period_below_ten_seconds(self):
        with at(0.05):
            assert reserve("d", {1: 1}, sliding=True).allowed
        with at(0.95):
            assert not reserve("d", {1: 1}, sliding=True).allowed
        with at(1.15):
            assert reserve("d", {1: 1}, sliding=True).allowed

    def test_all_windows_must_clear_and_the_longest_wait_is_returned(self):
        windows = {10: 1, 100: 1}
        with at(0):
            assert reserve("e", windows, sliding=True).allowed
        with at(1):
            refused = reserve("e", windows, sliding=True)
        assert refused.retry_after > 90
        with at(20):
            assert not reserve("e", windows, sliding=True).allowed
        with at(20):
            assert reserve("e", {10: 1}, sliding=True).allowed

    def test_a_concurrency_refusal_is_not_counted(self):
        with at(0):
            first = reserve("f", {60: 2}, concurrency=1, sliding=True)
            assert reserve("f", {60: 2}, concurrency=1, sliding=True).reason == "concurrency"
            first.release()
            assert reserve("f", {60: 2}, concurrency=1, sliding=True).allowed

    def test_a_zero_limit_never_grants(self):
        with at(0):
            refused = reserve("g", {60: 0}, sliding=True)
        assert not refused.allowed
        assert refused.retry_after == 60

    def test_fixed_and_sliding_keys_do_not_collide(self):
        with at(0):
            assert reserve("h", {60: 1}).allowed
            assert reserve("h", {60: 1}, sliding=True).allowed
            assert default_cache.get(f"snapadmin:limits:window:60:{int(START // 60)}:h") == 1

    @settings(max_examples=150, deadline=None)
    @given(
        gaps=st.lists(st.integers(0, 3000), min_size=1, max_size=60),
        period=st.sampled_from([1, 7, 60]),
        limit=st.integers(1, 4),
    )
    def test_no_window_ever_holds_more_than_the_limit(self, gaps, period, limit):
        key = uuid.uuid4().hex
        now, granted = 0, []
        for gap in gaps:
            now += gap * period  # milliseconds: up to three periods apart
            with at(now / 1000):
                if reserve(key, {period: limit}, sliding=True).allowed:
                    granted.append(now)
        for start in granted:
            inside = [t for t in granted if start <= t < start + period * 1000]
            assert len(inside) <= limit


class TestClock:
    @pytest.mark.parametrize("clock", [fixed_clock, f"{__name__}.fixed_clock"])
    def test_the_clock_setting_drives_the_window(self, clock):
        with override_settings(SNAPADMIN_LIMITS_CLOCK=clock):
            reserve("i", {60: 1})
            assert reserve("i", {60: 1}).retry_after == pytest.approx(60 - 4242 % 60)
        assert default_cache.get("snapadmin:limits:window:60:70:i") == 2

    @pytest.mark.parametrize("value", [None, fixed_clock, f"{__name__}.fixed_clock"])
    def test_valid_values_pass_the_check(self, value):
        with override_settings(SNAPADMIN_LIMITS_CLOCK=value):
            assert check_setting_values(None) == []

    @pytest.mark.parametrize("value", [5, "", "no.such.clock", f"{__name__}.START"])
    def test_invalid_values_fail_the_check(self, value):
        with override_settings(SNAPADMIN_LIMITS_CLOCK=value):
            (message,) = check_setting_values(None)
        assert message.id == "snapadmin.E029"
        assert "SNAPADMIN_LIMITS_CLOCK" in message.msg
