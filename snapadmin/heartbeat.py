"""
snapadmin/heartbeat.py

Dead man's switch: a small ping to an external monitor which raises the alarm
when the pings *stop*. It therefore still works when Celery, Beat, the broker or
the whole host is dead, which no alert sent from inside the project can.

Schedule the ``snapadmin.send_heartbeat`` task with Celery Beat. With
``SNAPADMIN_HEARTBEAT_MAX_BACKUP_AGE_HOURS`` set, the ping is withheld while
the newest backup of any destination is older than that, or unknown.

The ping URL is a credential: it never appears in log events, exception text,
exception chains or task results.
"""

from __future__ import annotations

import json
from urllib import request as urllib_request
from urllib.parse import urlsplit

from django.utils import timezone

from snapadmin import alerts
from snapadmin.backup import (
    BackupConfig,
    _active_destinations,
    _last_backup_time,
    _load_state,
    get_backup_config,
)
from snapadmin.conf import get_setting
from snapadmin.logging_config import get_logger

logger = get_logger("snapadmin.heartbeat")

DEFAULT_HEARTBEAT_TIMEOUT_SECONDS = 5.0


class _NoRedirect(urllib_request.HTTPRedirectHandler):
    """Refuse every redirect: following one would hand the token to another URL."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def last_backup_age_seconds(config: BackupConfig | None = None) -> int | None:
    """Age of the newest backup of the worst active destination.

    ``None`` when backups are off, when a destination never succeeded, or when
    the state file cannot be read: unknown is never reported as fresh.
    """
    config = config or get_backup_config()
    if not config.enabled:
        return None
    try:
        state = _load_state(config)
        now = timezone.now()
        ages = []
        for dest in _active_destinations(config):
            last = _last_backup_time(state, dest)
            if last is None:
                return None
            ages.append(int((now - last).total_seconds()))
    except Exception as exc:
        logger.warning("heartbeat_backup_state_unreadable", error=type(exc).__name__)
        return None
    return max(0, max(ages))


def _timeout() -> float:
    try:
        return float(get_setting("SNAPADMIN_HEARTBEAT_TIMEOUT", DEFAULT_HEARTBEAT_TIMEOUT_SECONDS))
    except (TypeError, ValueError):
        logger.warning("heartbeat_timeout_invalid")
        return DEFAULT_HEARTBEAT_TIMEOUT_SECONDS


def _is_stale(age: int | None) -> bool:
    """Whether the configured maximum backup age forbids the ping."""
    configured = get_setting("SNAPADMIN_HEARTBEAT_MAX_BACKUP_AGE_HOURS", None)
    if configured is None:
        return False
    try:
        limit = float(configured) * 3600
    except (TypeError, ValueError):
        limit = float("nan")
    if not limit >= 0:  # also catches NaN
        logger.warning("heartbeat_max_age_invalid")
        return True
    return age is None or age > limit


def _post(url: str, payload: dict) -> None:
    if urlsplit(url).scheme not in ("http", "https"):
        raise alerts.AlertDeliveryError("heartbeat URL must use http or https")
    request = urllib_request.Request(  # noqa: S310 - scheme restricted to http(s) above
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": alerts.USER_AGENT},
        method="POST",
    )
    opener = urllib_request.build_opener(_NoRedirect)
    with opener.open(request, timeout=_timeout()) as response:
        status = int(getattr(response, "status", 0) or 0)
    if not 200 <= status < 300:
        raise alerts.AlertDeliveryError(f"HTTP {status}")


def send_heartbeat() -> dict:
    """Ping ``SNAPADMIN_HEARTBEAT_URL`` once.

    Returns ``{"status": "disabled"}`` without a URL, ``status="partial"`` with
    ``reason="backup_stale"`` when the ping is withheld, else ``status="ok"``.
    Raises ``AlertDeliveryError`` when the ping fails; there is no retry, the
    next scheduled run is the retry.
    """
    url = get_setting("SNAPADMIN_HEARTBEAT_URL", None)
    if not url:
        return {"status": "disabled"}
    config = get_backup_config()
    facts = {
        "backups_enabled": config.enabled,
        "last_backup_age_seconds": last_backup_age_seconds(config),
    }
    if config.enabled and _is_stale(facts["last_backup_age_seconds"]):
        logger.warning("heartbeat_withheld", reason="backup_stale", **facts)
        return {"status": "partial", "reason": "backup_stale", **facts}

    detail = None
    try:
        _post(url, {"source": "snapadmin", "status": "ok", **facts})
    except alerts.AlertDeliveryError as exc:
        detail = str(exc)
    except Exception as exc:
        detail = alerts._error_detail(exc)
    if detail is not None:
        # Raised outside the ``except`` block, so that the original exception,
        # whose text may quote the URL, is not attached as cause or context.
        target = alerts.mask_webhook_url(url) if isinstance(url, str) else "…"
        logger.warning("heartbeat_failed", target=target, error=detail)
        del url
        raise alerts.AlertDeliveryError(detail) from None
    return {"status": "ok", **facts}
