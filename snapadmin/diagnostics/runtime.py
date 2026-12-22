"""
Celery / broker collector for ``snapadmin_info``.

Celery is an optional extra, so the section collapses to ``disabled`` when it isn't installed.
When present it reports the broker and result-backend URLs (**with any password redacted**), the
number of online workers and the configured Beat schedule. It is *not* a health probe — a project
can be perfectly healthy with no worker running — so a missing worker never fails ``--health-check``.

The separate ``celery_workers`` section *is* a health probe, off unless
``SNAPADMIN_HEALTH_CELERY_PROBE`` is set. Exceptions are reported by type name only: broker
errors quote connection URLs.
"""

from __future__ import annotations

from urllib.parse import urlsplit, urlunsplit

from snapadmin.conf import get_setting
from snapadmin.diagnostics.registry import register
from snapadmin.logging_config import get_logger

logger = get_logger("snapadmin.diagnostics")


def _mask_url(url: str) -> str:
    """Redact the password in a broker/backend URL, keeping scheme/host/port/path."""
    parts = urlsplit(url)
    try:
        port = parts.port
    except ValueError:  # its message quotes the text after ":", maybe a password
        return "…"
    if "@" in f"{parts.path}?{parts.query}#{parts.fragment}":
        # An unescaped "/", "?" or "#" in the password ends the host part early.
        return "…"
    if parts.password is None:
        return url
    host = parts.hostname or ""
    if port:
        host = f"{host}:{port}"
    userinfo = f"{parts.username}:***" if parts.username else "***"
    return urlunsplit(parts._replace(netloc=f"{userinfo}@{host}"))


def _worker_names(app, **inspect_options) -> list[str]:
    """Names of the Celery workers currently answering a control ping."""
    ping = app.control.inspect(**inspect_options).ping()
    return sorted(ping) if ping else []


@register("celery", title="Celery & Broker", icon="⚙", order=40)
def collect(*, verbose: bool) -> dict:
    """Collect the Celery/broker section."""
    try:
        from celery import current_app
    except ImportError:
        return {"enabled": False}

    conf = current_app.conf
    data: dict = {
        "enabled": True,
        "broker": _mask_url(str(conf.broker_url)) if conf.broker_url else None,
        "result_backend": _mask_url(str(conf.result_backend)) if conf.result_backend else None,
        "scheduled_tasks": sorted((conf.beat_schedule or {}).keys()),
    }
    try:
        workers = _worker_names(current_app)
        data["workers_online"] = len(workers)
        if verbose and workers:
            data["workers"] = workers
    except Exception as exc:
        data["workers_online"] = 0
        data["error"] = type(exc).__name__
    return data


@register("celery_workers", title="Celery workers", icon="⚙", order=41, health_probe=True)
def collect_workers(*, verbose: bool) -> dict:
    """Probe for at least one answering worker; opt-in, else no broker contact."""
    if not get_setting("SNAPADMIN_HEALTH_CELERY_PROBE", False):
        return {"enabled": False}
    try:
        from celery import current_app
    except ImportError:
        logger.warning("celery_probe_unavailable", reason="celery is not installed")
        return {"enabled": False}

    data: dict = {"enabled": True, "ok": False, "workers_online": 0}
    try:
        workers = _worker_names(current_app, timeout=2)
    except Exception as exc:
        data["error"] = type(exc).__name__
        return data
    data.update(ok=bool(workers), workers_online=len(workers))
    if verbose and workers:
        data["workers"] = workers
    return data
