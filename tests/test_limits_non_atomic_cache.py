"""
tests/test_limits_non_atomic_cache.py  –  quotas keep their expiry on database and file caches

``BaseCache.incr()`` (what the database and file caches use) stores the new value
with the cache's *default* timeout, so a long window was forgotten early and
granted its quota again.
"""

from unittest.mock import patch

import pytest
from django.core.cache import caches
from django.core.management import call_command
from django.test import override_settings

from snapadmin import limits

pytestmark = pytest.mark.django_db

DEFAULT_TIMEOUT = 300
DAY = 86400
START = 1_000_000_000.0


@pytest.fixture(params=["database", "file"])
def cache(request, tmp_path):
    """A real non-atomic backend, with a fake wall clock shared with ``limits``."""
    backend = {
        "database": {
            "BACKEND": "django.core.cache.backends.db.DatabaseCache",
            "LOCATION": "snap_limits_cache",
        },
        "file": {
            "BACKEND": "django.core.cache.backends.filebased.FileBasedCache",
            "LOCATION": str(tmp_path / "cache"),
        },
    }[request.param]
    clock = [START]
    settings = {"default": {**backend, "TIMEOUT": DEFAULT_TIMEOUT}}
    with override_settings(CACHES=settings, SNAPADMIN_LIMITS_CLOCK=lambda: clock[0]):
        if request.param == "database":
            call_command("createcachetable", verbosity=0)
        with _wall_clock(clock):
            yield clock


def _wall_clock(clock):
    """Both backends judge expiry by ``time.time`` / ``timezone.now``."""
    from contextlib import ExitStack
    from datetime import datetime, timezone

    class _Now(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromtimestamp(clock[0], tz or timezone.utc)

    stack = ExitStack()
    stack.enter_context(patch("time.time", lambda: clock[0]))
    stack.enter_context(patch("django.utils.timezone.datetime", _Now))
    stack.enter_context(patch("django.core.cache.backends.db.tz_now", _Now.now))
    return stack


def test_a_long_fixed_window_outlives_the_default_timeout(cache):
    for _ in range(3):
        assert limits.reserve("k", windows={DAY: 3}).allowed

    cache[0] += DEFAULT_TIMEOUT + 100

    assert limits.reserve("k", windows={DAY: 3}).reason == "rate_limited"


def test_a_concurrency_slot_lives_for_its_own_timeout(cache):
    assert limits.reserve("k", concurrency=1, concurrency_timeout=3600).allowed

    cache[0] += DEFAULT_TIMEOUT + 100

    assert limits.reserve("k", concurrency=1, concurrency_timeout=3600).reason == "concurrency"


def test_a_release_does_not_shorten_the_remaining_slots(cache):
    limits.reserve("k", concurrency=2, concurrency_timeout=3600)
    second = limits.reserve("k", concurrency=2, concurrency_timeout=3600)
    second.release()
    cache[0] += DEFAULT_TIMEOUT + 100

    assert limits.reserve("k", concurrency=2, concurrency_timeout=3600).allowed
    assert limits.reserve("k", concurrency=2, concurrency_timeout=3600).reason == "concurrency"


def test_a_refused_call_does_not_shorten_a_sliding_window(cache):
    assert limits.reserve("k", windows={DAY: 1}, sliding=True).allowed
    assert not limits.reserve("k", windows={DAY: 1}, sliding=True).allowed

    cache[0] += DEFAULT_TIMEOUT + 100

    assert not limits.reserve("k", windows={DAY: 1}, sliding=True).allowed


def test_an_atomic_backend_pays_no_extra_round_trip():
    """LocMem (like Redis and Memcached) overrides ``incr`` and keeps the expiry."""
    local = caches["default"]
    with patch.object(local, "touch") as touch:
        slot = limits.reserve("atomic", windows={60: 5}, concurrency=1)
        slot.release()

    assert slot.allowed
    touch.assert_not_called()


def test_locmem_incr_keeps_the_expiry():
    clock = [START]
    with patch("time.time", lambda: clock[0]):
        local = caches["default"]
        local.set("n", 0, 3600)
        local.incr("n")
        clock[0] += DEFAULT_TIMEOUT + 100

        assert local.get("n") == 1
