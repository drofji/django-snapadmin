"""
snapadmin/limits.py

A reusable, cache-backed quota primitive.

``SnapAnonRateThrottle`` / ``SnapUserRateThrottle`` (:mod:`snapadmin.api.views`)
give a project global, DRF-level throttling — one rate for every anonymous
caller, one for every authenticated caller. What projects keep rebuilding on
top of that is something narrower: a **per-tenant or per-token quota across
several time windows at once** (a cap per second *and* per minute *and* per
day), a **concurrency cap** (no more than N of this key's operations in
flight at once), and a **cooldown** after an upstream service answers 429 —
including for calls the project makes *outbound* to a third party, which DRF's
request-scoped throttles have no way to express at all. This module is that
primitive, with no opinion about what ``key`` means, so it serves both an
inbound API guard and an outbound client alike::

    from snapadmin.limits import reserve

    with reserve(f"tenant:{tenant_id}", windows={60: 100, 3600: 1000}, concurrency=5) as slot:
        if not slot.allowed:
            return too_many_requests(retry_after=slot.retry_after)
        call_the_upstream_api()

:func:`login_guard` builds the failed-login limits on the same counters (the
form using it is :mod:`snapadmin.login`). :func:`release`, :func:`reset` and
:func:`login_unlock` undo counting from outside the process that counted.

Design notes
------------
* **Fixed windows, not a sliding log.** Each ``(period_seconds, limit)`` pair
  in ``windows`` keys a counter to the current ``period_seconds``-wide bucket
  (``now // period_seconds``) via the project's cache — the same
  increment-with-a-timeout idiom DRF's own ``SimpleRateThrottle`` uses, just
  generalised to arbitrary keys and any number of simultaneous windows. A
  fixed window can under- or over-count by up to ``limit`` right at a bucket
  boundary (the classic trade-off of this shape); a true sliding-window log
  would cost one cache entry per request instead of one per window, which is
  the wrong trade for a primitive meant to be cheap enough to call on every
  request.
* **``sliding=True``** is for limits that protect something (logins, tokens,
  codes). It counts in :data:`SLIDING_BUCKETS` sub-buckets per period and sums
  the current one and the previous ten, so no window of the period's length ever
  grants more than the limit; an attempt expires up to a tenth of the period
  late, never early. Refused attempts are not counted. It costs one increment and
  one ``get_many`` per window.
* **Concurrency is a counted semaphore**, incremented on a successful
  :func:`reserve` and decremented when the returned :class:`Reservation` is
  released (``with reserve(...):`` releases automatically). The counter
  itself carries a timeout (:data:`CONCURRENCY_TIMEOUT_SECONDS`) so a holder
  that crashes before releasing does not leak its slot forever.
* **Cooldown is a separate, explicit signal** (:func:`cooldown`) — nothing in
  :func:`reserve` ever sets one on its own, because only the caller knows an
  upstream actually answered 429. :func:`reserve` checks it first and fails
  fast, before touching either a window or the concurrency counter.
* **Honest about the cache it runs on.** Every counter here is exactly as
  reliable as the configured cache backend and *nothing* more:

  * **Counters are per-process unless ``CACHES`` points at a shared backend**
    (Redis, Memcached, a database cache — anything reachable from every
    worker). The default ``LocMemCache`` is private to one process, so four
    Gunicorn workers on ``LocMemCache`` each enforce the configured limit
    independently — the *effective* ceiling for the key is four times what
    was configured, not the number in ``windows``. Point ``SNAPADMIN_LIMITS_CACHE_ALIAS``
    at a shared cache before trusting this in a multi-process deployment.
  * **A cache that evicts a counter under memory pressure fails open, not
    closed.** An evicted window counter is indistinguishable from one that
    never existed, so the next :func:`reserve` call sees a fresh bucket and
    allows the request. This is the same trade-off any cache-backed rate
    limiter makes (including DRF's own throttles); the alternative — treating
    a missing counter as "limit reached" — would turn ordinary cache pressure
    into an outage.
  * **Atomicity is the backend's.** Redis, Memcached and ``LocMemCache`` (within
    one process) increment atomically. Django's database and file caches read and
    then write, so concurrent requests can lose counts there. With atomic
    increments, concurrent ``sliding=True`` calls never exceed the limit (given
    synchronised clocks, within one sub-bucket of each other); they can refuse
    each other at the limit.
* **The clock** is ``SNAPADMIN_LIMITS_CLOCK`` (default ``time.time``), for tests.
  It drives window counting only; cache expiry, hence the concurrency timeout and
  cooldowns, follows the cache's own clock.
"""

from __future__ import annotations

import ipaddress
import math
import time
import unicodedata
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Optional

from django.core.cache import BaseCache, caches
from django.core.exceptions import ImproperlyConfigured
from django.http import HttpRequest
from django.utils.crypto import salted_hmac
from django.utils.module_loading import import_string

from snapadmin.conf import get_setting
from snapadmin.logging_config import get_logger

logger = get_logger(__name__)

#: How long a concurrency slot survives with no matching release before it
#: expires on its own — the safety valve against a crashed holder leaking a
#: slot forever. Overridable per call via ``reserve(..., concurrency_timeout=...)``.
CONCURRENCY_TIMEOUT_SECONDS = 300

#: Sub-buckets per period of a ``sliding=True`` window.
SLIDING_BUCKETS = 10

#: Cache-key prefix, namespacing this module's keys away from anything else a
#: project stores in the same cache.
_PREFIX = "snapadmin:limits"

#: Failed logins allowed per ``{period_seconds: count}``, per counter of
#: :func:`login_guard`. ``account_ip`` is the tight one; ``account`` is loose so
#: that guessing from elsewhere does not easily lock a user out.
DEFAULT_LOGIN_LIMITS: dict[str, dict[int, int]] = {
    "account_ip": {300: 5},
    "account": {3600: 50},
    "ip": {300: 30},
}


def _cache_alias() -> str:
    return str(get_setting("SNAPADMIN_LIMITS_CACHE_ALIAS", "default"))


def _cache() -> BaseCache:
    return caches[_cache_alias()]


def _now() -> float:
    clock: str | Callable[[], float] | None = get_setting("SNAPADMIN_LIMITS_CLOCK", None)
    if clock is None:
        return time.time()
    if isinstance(clock, str):
        clock = import_string(clock)
    return float(clock())


def _window_cache_key(key: str, period_seconds: int) -> str:
    bucket = int(_now() // period_seconds)
    return f"{_PREFIX}:window:{period_seconds}:{bucket}:{key}"


def _concurrency_cache_key(key: str) -> str:
    return f"{_PREFIX}:concurrency:{key}"


def _cooldown_cache_key(key: str) -> str:
    return f"{_PREFIX}:cooldown:{key}"


def _increment(cache: BaseCache, cache_key: str, *, timeout: float) -> int:
    """Atomically increment ``cache_key``, creating it at 0 first if absent.

    Mirrors DRF's ``SimpleRateThrottle.cache.incr`` idiom: ``incr()`` is the
    atomic path on a backend that supports it, and ``add()`` only runs on the
    (rare, and racy for one request in a tight window) path where the key does
    not exist yet — a lost race there costs at most one under-count, never a
    crash, which is the same trade-off DRF itself accepts.

    The key is left with ``timeout`` to live on a backend without its own
    ``incr()`` as well, see :func:`_keep_expiry`.
    """
    try:
        count = cache.incr(cache_key)
    except ValueError:
        cache.add(cache_key, 0, timeout)
        try:
            count = cache.incr(cache_key)
        except ValueError:
            # Evicted between the add() and the incr() (a cache under enough
            # pressure to drop a key it just wrote) — start this caller's
            # count at 1 rather than raising. Fails open, per the module's
            # documented cache-pressure trade-off.
            cache.set(cache_key, 1, timeout)
            return 1
    _keep_expiry(cache, cache_key, timeout)
    return count


def _keep_expiry(cache: BaseCache, cache_key: str, timeout: float) -> None:
    """Set ``timeout`` again where ``incr``/``decr`` replaced it.

    ``BaseCache.incr()`` (database and file caches) rewrites the key with the
    cache's *default* timeout. A backend with its own ``incr`` (Redis,
    Memcached, ``LocMemCache``) keeps the expiry and costs nothing extra. A
    fixed window's key names its bucket, so living longer does no harm.
    """
    if type(cache).incr is BaseCache.incr:
        cache.touch(cache_key, timeout)


def _decrement(
    cache: BaseCache, cache_key: str, *, timeout: float = CONCURRENCY_TIMEOUT_SECONDS
) -> None:
    try:
        if cache.decr(cache_key) < 0:
            cache.incr(cache_key)  # released twice: a slot count never goes negative
    except ValueError:
        return  # Already expired/evicted — nothing to release.
    _keep_expiry(cache, cache_key, timeout)


def _sliding_timeout(period_seconds: int) -> int:
    return math.ceil(period_seconds + 2 * period_seconds / SLIDING_BUCKETS) + 1


def _sliding_cache_key(key: str, period_seconds: int, bucket: int) -> str:
    return f"{_PREFIX}:sliding:{period_seconds}:{bucket}:{key}"


def _count_sliding(
    cache: BaseCache, key: str, period_seconds: int, limit: int
) -> tuple[str, Optional[float]]:
    """Count one attempt; return its cache key and, if over ``limit``, the wait.

    Increments before reading, so two concurrent callers cannot both miss each
    other. The next bucket is read too, for a caller that crossed the boundary
    a moment earlier.
    """
    now = _now()
    width = period_seconds / SLIDING_BUCKETS
    current = int(now * SLIDING_BUCKETS // period_seconds)
    own_key = _sliding_cache_key(key, period_seconds, current)
    own = _increment(cache, own_key, timeout=_sliding_timeout(period_seconds))

    keys = {
        _sliding_cache_key(key, period_seconds, bucket): bucket
        for bucket in range(current - SLIDING_BUCKETS, current + 2)
    }
    counts = {keys[k]: int(v) for k, v in cache.get_many(list(keys)).items()}
    counts[current] = own
    total = sum(counts.values())
    if total <= limit:
        return own_key, None

    remaining = total - 1  # without this attempt
    counts[current] -= 1
    for bucket in sorted(counts):
        remaining -= counts[bucket]
        if remaining < limit:
            return own_key, (bucket + SLIDING_BUCKETS + 1) * width - now
    return own_key, float(period_seconds)  # a limit below 1 never clears


@dataclass
class Reservation:
    """The outcome of one :func:`reserve` call.

    ``allowed`` is the only field a caller must check. ``reason`` and
    ``retry_after`` exist to build a useful response (a ``429`` with
    ``Retry-After``, a backoff before retrying an outbound call) — both are
    ``None`` when ``allowed`` is true. Used as a context manager so a held
    concurrency slot is always released, even if the wrapped work raises::

        with reserve(key, concurrency=5) as slot:
            if slot.allowed:
                do_the_work()
    """

    allowed: bool
    reason: Optional[str] = None
    retry_after: Optional[float] = None
    _cache: Optional[BaseCache] = field(default=None, repr=False, compare=False)
    _concurrency_key: Optional[str] = field(default=None, repr=False, compare=False)
    _released: bool = field(default=False, repr=False, compare=False)
    _concurrency_timeout: float = field(
        default=CONCURRENCY_TIMEOUT_SECONDS, repr=False, compare=False
    )
    #: Sliding counters a granted reservation incremented, with their timeout.
    _counted: list[tuple[str, int]] = field(default_factory=list, repr=False, compare=False)

    def __enter__(self) -> "Reservation":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.release()

    def release(self) -> None:
        """Free this reservation's concurrency slot, if it holds one.

        Idempotent — calling it twice (explicitly, then again via ``__exit__``)
        decrements only once.
        """
        if self._released or self._cache is None or self._concurrency_key is None:
            return
        _decrement(self._cache, self._concurrency_key, timeout=self._concurrency_timeout)
        self._released = True

    def _refund(self) -> None:
        """Take a granted ``sliding=True`` reservation out of its windows, once."""
        if self._cache is None:
            return
        while self._counted:
            cache_key, timeout = self._counted.pop()
            _decrement(self._cache, cache_key, timeout=timeout)


def in_cooldown(key: str, *, cache_alias: Optional[str] = None) -> bool:
    """Whether ``key`` is currently in a cooldown set by :func:`cooldown`."""
    cache = caches[cache_alias] if cache_alias else _cache()
    return bool(cache.get(_cooldown_cache_key(key)))


def cooldown(key: str, seconds: float, *, cache_alias: Optional[str] = None) -> None:
    """Block every :func:`reserve` for ``key`` for the next ``seconds``.

    For the case :func:`reserve` cannot see on its own: an upstream call this
    key represents just answered ``429`` (or any other "back off entirely for
    a while" signal). Nothing in this module sets a cooldown automatically —
    only the caller that made the failing call knows it happened.
    """
    cache = caches[cache_alias] if cache_alias else _cache()
    cache.set(_cooldown_cache_key(key), True, seconds)


def release(key: str, *, cache_alias: Optional[str] = None) -> None:
    """Give back one concurrency slot of ``key``, never going below zero.

    For a process that no longer holds the :class:`Reservation` (a task that
    finishes what a request started). A holder of the reservation uses
    :meth:`Reservation.release`; calling both gives back two slots.
    """
    cache = caches[cache_alias] if cache_alias else _cache()
    _decrement(cache, _concurrency_cache_key(key))


def reset(key: str, *, periods: Iterable[int] = (), cache_alias: Optional[str] = None) -> None:
    """Forget everything counted under ``key``.

    Clears the concurrency counter and the cooldown and, for each period in
    seconds named in ``periods``, the fixed window and every live sliding window
    counter. A cache cannot be searched, so a period not named stays counted.
    ``key`` and the periods are read as :func:`reserve` reads them.
    """
    cache = caches[cache_alias] if cache_alias else _cache()
    cache_keys = [_concurrency_cache_key(key), _cooldown_cache_key(key)]
    for period_seconds in periods:
        cache_keys.append(_window_cache_key(key, period_seconds))
        current = int(_now() * SLIDING_BUCKETS // period_seconds)
        cache_keys.extend(
            _sliding_cache_key(key, period_seconds, bucket)
            for bucket in range(current - SLIDING_BUCKETS, current + 2)
        )
    cache.delete_many(cache_keys)


def reserve(
    key: str,
    windows: Optional[dict[int, int]] = None,
    concurrency: Optional[int] = None,
    *,
    cache_alias: Optional[str] = None,
    concurrency_timeout: float = CONCURRENCY_TIMEOUT_SECONDS,
    sliding: bool = False,
) -> Reservation:
    """Ask for one operation's worth of quota under ``key``.

    ``windows`` is ``{period_seconds: max_count}`` — e.g.
    ``{1: 5, 60: 100, 3600: 1000}`` caps ``key`` at 5/second *and* 100/minute
    *and* 1000/hour simultaneously; every window must clear for the
    reservation to succeed. ``concurrency``, if given, additionally caps how
    many reservations for ``key`` may be held at once — release the returned
    :class:`Reservation` (or use it as a context manager) when the work
    finishes so the slot frees up.

    Checks run cheapest-first: a cooldown blocks immediately with no window
    or concurrency counters touched; the first window that is already over
    its limit stops the rest from being incremented too (a caller who is
    already rate-limited on the per-second window should not also burn a
    count against their per-day budget for the same rejected call).

    ``sliding=True`` counts in a sliding window instead of fixed buckets (see the
    module notes): use it for security limits. It checks every window, returns
    the longest wait, and counts only granted reservations.
    """
    cache = caches[cache_alias] if cache_alias else _cache()

    if in_cooldown(key, cache_alias=cache_alias):
        return Reservation(allowed=False, reason="cooldown", retry_after=None)

    counted: list[tuple[str, int]] = []  # sliding keys to roll back, with their timeout
    waits: list[float] = []
    for period_seconds, limit in (windows or {}).items():
        if sliding:
            own_key, wait = _count_sliding(cache, key, period_seconds, limit)
            counted.append((own_key, _sliding_timeout(period_seconds)))
            if wait is not None:
                waits.append(wait)
            continue
        cache_key = _window_cache_key(key, period_seconds)
        count = _increment(cache, cache_key, timeout=period_seconds)
        if count > limit:
            elapsed = _now() % period_seconds
            return Reservation(
                allowed=False,
                reason="rate_limited",
                retry_after=period_seconds - elapsed,
            )

    if waits:
        for own_key, timeout in counted:
            _decrement(cache, own_key, timeout=timeout)
        return Reservation(allowed=False, reason="rate_limited", retry_after=max(waits))

    if concurrency:
        concurrency_key = _concurrency_cache_key(key)
        count = _increment(cache, concurrency_key, timeout=concurrency_timeout)
        if count > concurrency:
            _decrement(cache, concurrency_key, timeout=concurrency_timeout)
            for own_key, timeout in counted:
                _decrement(cache, own_key, timeout=timeout)
            return Reservation(allowed=False, reason="concurrency", retry_after=None)
        return Reservation(
            allowed=True,
            _cache=cache,
            _concurrency_key=concurrency_key,
            _concurrency_timeout=concurrency_timeout,
            _counted=counted,
        )

    return Reservation(allowed=True, _cache=cache, _counted=counted)


def _is_positive_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _login_limits_problem(limits: object) -> str:
    """Why ``limits`` cannot be read as login limits, or ``""``. Unknown keys aside."""
    if not isinstance(limits, Mapping):
        return "is not a mapping"
    for kind in DEFAULT_LOGIN_LIMITS:
        windows = limits.get(kind)
        if windows is None:
            continue
        if not isinstance(windows, Mapping) or not all(
            _is_positive_int(period) and _is_positive_int(count)
            for period, count in windows.items()
        ):
            return f"[{kind!r}] is not a {{period_seconds: count}} mapping of positive integers"
    return ""


def _login_limits(limits: Optional[Mapping]) -> dict[str, Mapping[int, int]]:
    """The windows of every counter that is on."""
    if limits is None:
        limits = get_setting("SNAPADMIN_LOGIN_LIMITS", None)
    if limits is None:
        limits = {}
    problem = _login_limits_problem(limits)
    if problem:
        raise ImproperlyConfigured(f"SNAPADMIN_LOGIN_LIMITS {problem}.")
    merged = {kind: limits.get(kind, default) for kind, default in DEFAULT_LOGIN_LIMITS.items()}
    return {kind: windows for kind, windows in merged.items() if windows}


def _client_ip(request: Optional[HttpRequest]) -> Optional[str]:
    """The caller's address as counted, or ``None`` when it is unknown.

    ``X-Forwarded-For`` is never read here: the client writes it. A project behind
    a proxy names the address with ``SNAPADMIN_CLIENT_IP_RESOLVER``. An IPv6
    address counts as its /64, which is what one subscriber usually holds.
    """
    if request is None:
        return None
    resolver = get_setting("SNAPADMIN_CLIENT_IP_RESOLVER", None)
    if resolver:
        if isinstance(resolver, str):
            resolver = import_string(resolver)
        raw = resolver(request)
    else:
        raw = request.META.get("REMOTE_ADDR")
    return _counted_address(raw)


def _counted_address(raw: object) -> Optional[str]:
    """``raw`` in the form the counters use, or ``None`` if it is no IP address."""
    try:
        address = ipaddress.ip_address(str(raw).split("%")[0].strip())
    except ValueError:
        return None
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped is None:
            return str(ipaddress.ip_network((address, 64), strict=False))
        address = address.ipv4_mapped
    return str(address)


def _login_account(identifier: str) -> str:
    return unicodedata.normalize("NFKC", str(identifier)).strip().casefold()


def _login_key(kind: str, value: str) -> str:
    digest = salted_hmac("snapadmin.login_guard", value, algorithm="sha256").hexdigest()
    return f"login:{kind}:{digest}"


@dataclass
class LoginAttempt:
    """The outcome of one :func:`login_guard` call.

    ``retry_after`` is the longest wait in seconds of the limits that refused,
    ``None`` when ``allowed``.
    """

    allowed: bool
    retry_after: Optional[float] = None
    _reservations: list[Reservation] = field(default_factory=list, repr=False, compare=False)

    def succeeded(self) -> None:
        """Take back this attempt, and only this one: the password was right.

        Counters are never cleared, or logging in to an own account would reset
        the limit on guessing other people's.
        """
        for reservation in self._reservations:
            reservation._refund()


def login_guard(
    request: Optional[HttpRequest],
    identifier: str,
    *,
    limits: Optional[Mapping] = None,
    cache_alias: Optional[str] = None,
) -> LoginAttempt:
    """Count a login attempt **before** the password is checked::

        attempt = login_guard(request, username)
        if not attempt.allowed:
            return too_many_attempts()
        user = authenticate(request, username=username, password=password)
        if user is not None:
            attempt.succeeded()

    Counting first is what stops parallel guesses; :meth:`LoginAttempt.succeeded`
    gives the count back. Refused attempts are not counted.

    ``identifier`` is what the caller typed (no user is looked up, so unknown and
    existing accounts behave alike). ``limits`` replaces
    ``SNAPADMIN_LOGIN_LIMITS`` (default :data:`DEFAULT_LOGIN_LIMITS`): a missing
    key keeps its default, ``None`` or ``{}`` switches that counter off. Without a
    usable client address only the ``account`` counter applies. Only keyed hashes
    of the identifier and address reach the cache. Cache errors propagate.
    """
    account = _login_account(identifier)
    address = _client_ip(request)
    values = {
        "account_ip": None if address is None else f"{account}\0{address}",
        "account": account,
        "ip": address,
    }
    granted: list[Reservation] = []
    waits: list[float] = []
    for kind, windows in _login_limits(limits).items():
        value = values[kind]
        if value is None:
            continue
        reservation = reserve(
            _login_key(kind, value),
            windows=dict(windows),
            cache_alias=cache_alias,
            sliding=True,
        )
        if reservation.allowed:
            granted.append(reservation)
        else:
            logger.warning("login_throttled", kind=kind)
            waits.append(reservation.retry_after or 0.0)
    attempt = LoginAttempt(allowed=not waits, _reservations=granted)
    if waits:
        attempt.succeeded()  # nothing was tried, so nothing stays counted
        attempt.retry_after = max(waits)
    return attempt


def login_unlock(
    identifier: str, *, ip: Optional[str] = None, cache_alias: Optional[str] = None
) -> None:
    """Clear the :func:`login_guard` counters of one account.

    Without ``ip`` only the ``account`` counter is cleared. ``account_ip`` cannot
    be cleared without the address, because its key contains it, and the ``ip``
    counter belongs to everyone behind that address. With ``ip`` all three are
    cleared; an IPv6 address stands for its /64.

    The windows cleared are those of ``SNAPADMIN_LOGIN_LIMITS`` and of
    :data:`DEFAULT_LOGIN_LIMITS`. A period passed only as ``login_guard(limits=...)``
    is not known here.

    Raises ``ValueError`` if ``ip`` is not an IP address.
    """
    address = None
    if ip is not None:
        address = _counted_address(ip)
        if address is None:
            raise ValueError(f"{ip!r} is not an IP address.")
    account = _login_account(identifier)
    values = {"account": account}
    if address is not None:
        values["account_ip"] = f"{account}\0{address}"
        values["ip"] = address
    configured = _login_limits(None)
    for kind, value in values.items():
        periods = set(DEFAULT_LOGIN_LIMITS[kind]) | set(configured.get(kind, {}))
        reset(_login_key(kind, value), periods=periods, cache_alias=cache_alias)
