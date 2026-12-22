"""
tests/test_heartbeat.py

The dead man's switch ping (#24), the Celery worker probe and the log-safety of
delivery errors. Network traffic only ever goes to a local ``http.server``.
"""

import http.client
import json
import sys
import threading
import traceback
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib import error as urllib_error

import pytest
from django.utils import timezone
from structlog.testing import capture_logs

from snapadmin import alerts, heartbeat, tasks
from snapadmin.alerts import AlertDeliveryError
from snapadmin.backup import STATE_FILENAME
from snapadmin.diagnostics import get_collector, startup

SECRET = "T0SECRETTOKEN"


class _Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        self.server.received.append((self.path, json.loads(self.rfile.read(length) or b"null")))
        self.send_response(self.server.status)
        if self.server.location:
            self.send_header("Location", self.server.location)
        self.send_header("Content-Length", "0")
        self.end_headers()

    do_GET = do_POST

    def log_message(self, *args):
        pass


def _serve():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.received, server.status, server.location = [], 200, None
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    server.url = f"http://127.0.0.1:{server.server_address[1]}/ping/{SECRET}"
    return server


@pytest.fixture
def server(monkeypatch):
    monkeypatch.setenv("no_proxy", "*")
    servers = []

    def make():
        servers.append(_serve())
        return servers[-1]

    yield make
    for item in servers:
        item.shutdown()
        item.server_close()


@pytest.fixture
def backups(settings, tmp_path):
    settings.SNAPADMIN_BACKUP_ENABLED = True
    settings.SNAPADMIN_BACKUP_LOCAL_DIR = str(tmp_path)
    settings.SNAPADMIN_BACKUP_NETWORK_DIR = str(tmp_path / "network")

    def write(state):
        text = state if isinstance(state, str) else json.dumps(state)
        (tmp_path / STATE_FILENAME).write_text(text)

    return write


def _ago(**kwargs):
    return (timezone.now() - timedelta(**kwargs)).isoformat()


def _no_network(monkeypatch):
    def _boom(*args, **kwargs):
        raise AssertionError("a request was made")

    monkeypatch.setattr(heartbeat.urllib_request, "build_opener", _boom)


# ── disabled / payload / transport ───────────────────────────────────────────


@pytest.mark.parametrize("url", [None, ""])
def test_disabled_without_url(settings, monkeypatch, url):
    settings.SNAPADMIN_HEARTBEAT_URL = url
    _no_network(monkeypatch)
    assert heartbeat.send_heartbeat() == {"status": "disabled"}


def test_posts_exactly_the_documented_payload(settings, server):
    target = server()
    settings.SNAPADMIN_HEARTBEAT_URL = target.url
    settings.SNAPADMIN_BACKUP_ENABLED = False
    with capture_logs() as logs:
        result = heartbeat.send_heartbeat()
    assert result == {"status": "ok", "backups_enabled": False, "last_backup_age_seconds": None}
    assert target.received == [
        (
            f"/ping/{SECRET}",
            {
                "source": "snapadmin",
                "status": "ok",
                "backups_enabled": False,
                "last_backup_age_seconds": None,
            },
        )
    ]
    assert SECRET not in str(logs)


def test_redirect_is_refused_and_target_never_contacted(settings, server):
    first, second = server(), server()
    first.status, first.location = 302, second.url
    settings.SNAPADMIN_HEARTBEAT_URL = first.url
    with capture_logs() as logs, pytest.raises(AlertDeliveryError) as caught:
        heartbeat.send_heartbeat()
    assert str(caught.value) == "HTTP 302"
    assert second.received == []
    assert SECRET not in str(logs)


def test_non_2xx_without_urllib_error_is_a_failure(settings, monkeypatch):
    class _Response:
        status = 0

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class _Opener:
        def open(self, request, timeout):
            return _Response()

    monkeypatch.setattr(heartbeat.urllib_request, "build_opener", lambda *a: _Opener())
    settings.SNAPADMIN_HEARTBEAT_URL = "https://monitor.invalid/x"
    with pytest.raises(AlertDeliveryError, match="HTTP 0"):
        heartbeat.send_heartbeat()


@pytest.mark.parametrize(
    "configured, expected", [(None, 5.0), (1.5, 1.5), ("2", 2.0), ("soon", 5.0)]
)
def test_timeout_is_passed(settings, monkeypatch, configured, expected):
    seen = []

    class _Opener:
        def open(self, request, timeout):
            seen.append(timeout)
            raise TimeoutError

    monkeypatch.setattr(heartbeat.urllib_request, "build_opener", lambda *a: _Opener())
    settings.SNAPADMIN_HEARTBEAT_URL = "https://monitor.invalid/x"
    if configured is not None:
        settings.SNAPADMIN_HEARTBEAT_TIMEOUT = configured
    with pytest.raises(AlertDeliveryError, match="TimeoutError"):
        heartbeat.send_heartbeat()
    assert seen == [expected]


@pytest.mark.parametrize(
    "failure, detail",
    [
        (urllib_error.HTTPError(f"http://h/{SECRET}", 500, SECRET, {}, None), "HTTP 500"),
        (urllib_error.URLError("no route to host"), "URLError: no route to host"),
        (
            http.client.InvalidURL(f"URL can't contain control characters. '/{SECRET} x'"),
            "InvalidURL",
        ),
        (ValueError(f"unknown url type: '{SECRET}'"), "ValueError"),
    ],
)
def test_secret_never_leaves_through_errors(settings, monkeypatch, failure, detail):
    class _Opener:
        def open(self, request, timeout):
            raise failure

    monkeypatch.setattr(heartbeat.urllib_request, "build_opener", lambda *a: _Opener())
    settings.SNAPADMIN_HEARTBEAT_URL = f"https://monitor.invalid/{SECRET}"
    with capture_logs() as logs, pytest.raises(AlertDeliveryError) as caught:
        heartbeat.send_heartbeat()
    error = caught.value
    assert str(error) == detail
    assert error.__cause__ is None and error.__context__ is None
    assert SECRET not in "".join(traceback.format_exception(error))
    assert SECRET not in str(logs)
    assert logs[-1]["target"] == "https://monitor.invalid/…"


@pytest.mark.parametrize(
    "url",
    [
        f"ftp://monitor.invalid/{SECRET}",
        f"http://user:{SECRET}/x",
        f"http://[{SECRET}/x",
        f"http://127.0.0.1:1/{SECRET} with space",
        SECRET,
        12345,
    ],
)
def test_unusable_url_fails_without_leaking(settings, url):
    settings.SNAPADMIN_HEARTBEAT_URL = url
    with capture_logs() as logs, pytest.raises(AlertDeliveryError) as caught:
        heartbeat.send_heartbeat()
    assert caught.value.__context__ is None
    assert SECRET not in str(caught.value) + str(logs)


def test_mask_webhook_url_survives_a_bad_port():
    assert alerts.mask_webhook_url(f"http://user:{SECRET}/x") == "…"


@pytest.mark.parametrize(
    "exc, detail",
    [
        (http.client.InvalidURL(f"'/services/{SECRET} X'"), "InvalidURL"),
        (AlertDeliveryError("HTTP 204"), "AlertDeliveryError: HTTP 204"),
    ],
)
def test_alert_error_detail_hides_third_party_text(exc, detail):
    assert alerts._error_detail(exc) == detail


# ── backup age ───────────────────────────────────────────────────────────────


def test_age_is_that_of_the_worst_destination(backups):
    backups({"local": _ago(hours=1), "network": {"last_run": _ago(hours=5), "planned": None}})
    assert heartbeat.last_backup_age_seconds() == pytest.approx(5 * 3600, abs=60)


def test_newer_ad_hoc_run_counts(backups):
    backups(
        {"local": _ago(hours=1), "network": _ago(hours=50), "ad_hoc": {"network": _ago(hours=2)}}
    )
    assert heartbeat.last_backup_age_seconds() == pytest.approx(2 * 3600, abs=60)


def test_future_timestamp_is_clamped(backups):
    backups({"local": _ago(hours=-3), "network": _ago(hours=-3)})
    assert heartbeat.last_backup_age_seconds() == 0


@pytest.mark.parametrize(
    "state",
    [
        {},
        {"local": "2026-01-01T00:00:00+00:00"},
        "not json",
        "[1]",
        {"local": "yesterday", "network": "yesterday"},
        {"local": "2026-01-01T00:00:00", "network": "2026-01-01T00:00:00"},
    ],
)
def test_never_ran_or_unreadable_state_is_unknown(backups, state):
    backups(state)
    assert heartbeat.last_backup_age_seconds() is None


def test_age_is_unknown_with_backups_off(settings):
    settings.SNAPADMIN_BACKUP_ENABLED = False
    assert heartbeat.last_backup_age_seconds() is None


@pytest.mark.parametrize("limit", [24, "24", "often", float("nan")])
def test_stale_or_unjudgeable_backup_withholds_the_ping(settings, monkeypatch, backups, limit):
    backups({"local": _ago(hours=25), "network": _ago(hours=1)})
    settings.SNAPADMIN_HEARTBEAT_URL = f"https://monitor.invalid/{SECRET}"
    settings.SNAPADMIN_HEARTBEAT_MAX_BACKUP_AGE_HOURS = limit
    _no_network(monkeypatch)
    with capture_logs() as logs:
        result = heartbeat.send_heartbeat()
    assert result["status"] == "partial" and result["reason"] == "backup_stale"
    assert "heartbeat_withheld" in [entry["event"] for entry in logs]
    assert SECRET not in str(logs)


def test_unknown_age_withholds_the_ping(settings, monkeypatch, backups):
    backups("corrupt")
    settings.SNAPADMIN_HEARTBEAT_URL = "https://monitor.invalid/x"
    settings.SNAPADMIN_HEARTBEAT_MAX_BACKUP_AGE_HOURS = 24
    _no_network(monkeypatch)
    assert heartbeat.send_heartbeat()["status"] == "partial"


def test_fresh_backup_is_pinged(settings, server, backups):
    backups({"local": _ago(hours=1), "network": _ago(hours=2)})
    target = server()
    settings.SNAPADMIN_HEARTBEAT_URL = target.url
    settings.SNAPADMIN_HEARTBEAT_MAX_BACKUP_AGE_HOURS = 24
    assert heartbeat.send_heartbeat()["status"] == "ok"
    assert target.received[0][1]["backups_enabled"] is True


def test_limit_is_ignored_with_backups_off(settings, server):
    target = server()
    settings.SNAPADMIN_HEARTBEAT_URL = target.url
    settings.SNAPADMIN_BACKUP_ENABLED = False
    settings.SNAPADMIN_HEARTBEAT_MAX_BACKUP_AGE_HOURS = 1
    assert heartbeat.send_heartbeat()["status"] == "ok"


# ── task outcomes ────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "summary, failed, marker",
    [
        ({"status": "ok"}, [], "snapadmin_task_ok"),
        ({"status": "disabled"}, [], "snapadmin_task_disabled"),
        (
            {"status": "partial", "reason": "backup_stale"},
            ["backup_stale"],
            "snapadmin_task_partial",
        ),
    ],
)
def test_task_outcomes(monkeypatch, summary, failed, marker):
    monkeypatch.setattr(heartbeat, "send_heartbeat", lambda: dict(summary))
    with capture_logs() as logs:
        result = tasks.send_heartbeat.apply().get()
    assert result == {**summary, "failed": failed}
    assert logs[-1]["event"] == marker
    assert tasks.send_heartbeat.name == "snapadmin.send_heartbeat"


def test_task_failure_raises_without_the_secret(settings, server):
    target = server()
    target.status = 500
    settings.SNAPADMIN_HEARTBEAT_URL = target.url
    with capture_logs() as logs:
        outcome = tasks.send_heartbeat.apply(throw=False)
    assert outcome.failed()
    assert str(outcome.result) == "HTTP 500"
    assert SECRET not in str(logs) + str(outcome.traceback)
    assert logs[-1]["event"] == "snapadmin_task_failed"


# ── Celery worker probe ──────────────────────────────────────────────────────


def _probe():
    return get_collector("celery_workers").collect(verbose=False)


def _fake_inspect(monkeypatch, ping):
    from celery import current_app

    calls = []

    class _Inspect:
        def ping(self):
            return ping()

    def inspect(**kwargs):
        calls.append(kwargs)
        return _Inspect()

    monkeypatch.setattr(current_app.control, "inspect", inspect)
    return calls


def test_probe_off_never_contacts_the_broker(monkeypatch):
    calls = _fake_inspect(monkeypatch, lambda: {})
    assert _probe() == {"enabled": False}
    assert calls == []
    assert get_collector("celery_workers").health_probe is True


def test_probe_without_celery(settings, monkeypatch):
    settings.SNAPADMIN_HEALTH_CELERY_PROBE = True
    monkeypatch.setitem(sys.modules, "celery", None)
    assert _probe() == {"enabled": False}


@pytest.mark.parametrize(
    "answer, ok, count", [({"w@h": {}}, True, 1), ({}, False, 0), (None, False, 0)]
)
def test_probe_with_and_without_workers(settings, monkeypatch, answer, ok, count):
    settings.SNAPADMIN_HEALTH_CELERY_PROBE = True
    calls = _fake_inspect(monkeypatch, lambda: answer)
    assert _probe() == {"enabled": True, "ok": ok, "workers_online": count}
    assert calls == [{"timeout": 2}]


@pytest.mark.parametrize("name", ["celery_workers", "celery"])
def test_broker_errors_are_reduced_to_their_type(settings, monkeypatch, name):
    settings.SNAPADMIN_HEALTH_CELERY_PROBE = True

    def ping():
        raise ConnectionError(f"amqp://u:{SECRET}@broker refused")

    _fake_inspect(monkeypatch, ping)
    data = get_collector(name).collect(verbose=False)
    assert data["error"] == "ConnectionError"
    assert SECRET not in str(data)


def test_startup_block_omits_a_switched_off_probe(monkeypatch):
    results = [
        (type("C", (), {"name": "off"}), {"enabled": False}),
        (type("C", (), {"name": "up"}), {"ok": True}),
        (type("C", (), {"name": "down"}), {"enabled": False, "ok": False}),
        (type("C", (), {"name": "silent"}), {}),
    ]
    monkeypatch.setattr("snapadmin.diagnostics.collect", lambda **kwargs: results)
    facts = startup.startup_facts(probes=True)
    assert facts["health"] == {"up": True, "down": False, "silent": False}


def test_without_a_limit_a_stale_backup_is_still_pinged(settings, server, backups):
    backups({})
    target = server()
    settings.SNAPADMIN_HEARTBEAT_URL = target.url
    assert heartbeat.send_heartbeat()["status"] == "ok"
    assert target.received[0][1]["last_backup_age_seconds"] is None


def test_probe_lists_workers_under_verbose(settings, monkeypatch):
    settings.SNAPADMIN_HEALTH_CELERY_PROBE = True
    _fake_inspect(monkeypatch, lambda: {"w@h": {}})
    assert get_collector("celery_workers").collect(verbose=True)["workers"] == ["w@h"]
