"""``SNAPADMIN_ALERT_SOURCE_NAME`` and the Slack attachment payload."""

import pytest
from django.core import mail
from django.core.cache import cache

from snapadmin import alerts
from snapadmin.alerts import Alert, JsonWebhookChannel, SlackChannel, TeamsChannel, with_source_name
from snapadmin.health import send_health_alert
from snapadmin.models import ErrorEvent
from snapadmin.monitoring import maybe_send_spike_alert, send_error_digest

SLACK_URL = "https://hooks.slack.com/services/T0/B0/x"


def _alert(**overrides):
    values = {"kind": "health", "subject": "S", "summary": "a <b> & c", "lines": ("one",)}
    return Alert(**{**values, **overrides})


class TestSourceName:
    def test_default_leaves_the_prefix_and_json_payload_alone(self):
        assert alerts.source_name() == ""
        assert with_source_name("x") == "[SnapAdmin] x"
        assert "source_name" not in JsonWebhookChannel(url=SLACK_URL).payload(_alert())

    def test_set_name(self, settings):
        settings.SNAPADMIN_ALERT_SOURCE_NAME = "prod"
        assert with_source_name("x") == "[SnapAdmin · prod] x"
        assert JsonWebhookChannel(url=SLACK_URL).payload(_alert())["source_name"] == "prod"

    @pytest.mark.parametrize(
        ("configured", "expected"),
        [
            ("shop\r\nBcc: a@b.c", "shop Bcc: a@b.c"),
            ("a\x00b\x1bc\u202ed", "abcd"),
            ("one\u2028two", "one two"),
            ("x" * 100, "x" * 64),
            ("  \n ", ""),
            (42, ""),
            (None, ""),
        ],
    )
    def test_is_sanitised(self, settings, configured, expected):
        settings.SNAPADMIN_ALERT_SOURCE_NAME = configured
        assert alerts.source_name() == expected

    @pytest.mark.django_db
    def test_every_alert_subject_carries_it(self, settings):
        cache.clear()
        settings.SNAPADMIN_ALERT_SOURCE_NAME = "eu\nwest"
        settings.SNAPADMIN_ERROR_MONITOR_ENABLED = True
        settings.SNAPADMIN_ERROR_ALERT_THRESHOLD = 1
        settings.SNAPADMIN_ERROR_ALERT_EMAILS = ["ops@example.com"]
        settings.SNAPADMIN_ERROR_DIGEST_EMAILS = ["ops@example.com"]
        settings.SNAPADMIN_ERROR_DIGEST_ENABLED = True
        settings.SNAPADMIN_HEALTH_ALERT_ENABLED = True
        settings.SNAPADMIN_HEALTH_ALERT_EMAILS = ["ops@example.com"]
        monkey = [{"name": "database", "title": "Database", "ok": False, "data": {}}]
        ErrorEvent.objects.create(path="/x/", method="GET", exception_class="E", status_code=500)
        assert maybe_send_spike_alert()
        send_error_digest()
        from unittest.mock import patch

        with patch("snapadmin.health.run_health_probes", return_value=monkey):
            send_health_alert(force=True)
        assert len(mail.outbox) == 3
        assert all(m.subject.startswith("[SnapAdmin · eu west] ") for m in mail.outbox)
        cache.clear()


class TestSlack:
    def test_title_in_text_body_once_in_a_coloured_attachment(self):
        payload = SlackChannel(url=SLACK_URL).payload(_alert(severity="warning", subject="<!here>"))
        assert payload["text"] == "*&lt;!here&gt;*"
        (attachment,) = payload["attachments"]
        assert attachment["color"] == "#" + TeamsChannel.THEME_COLORS["warning"]
        assert attachment["text"] == "a &lt;b&gt; &amp; c\n• one"
        assert attachment["fallback"] == attachment["text"]
        assert attachment["mrkdwn_in"] == ["text"]

    def test_unknown_severity_is_an_error(self):
        payload = SlackChannel(url=SLACK_URL).payload(_alert(severity="?"))
        assert payload["attachments"][0]["color"] == "#" + TeamsChannel.THEME_COLORS["error"]

    def test_no_body_means_no_attachment(self):
        payload = SlackChannel(url=SLACK_URL).payload(_alert(summary="", lines=()))
        assert payload == {"text": "*S*"}

    def test_body_is_truncated_before_escaping(self):
        payload = SlackChannel(url=SLACK_URL).payload(_alert(summary="&" * 5000))
        text = payload["attachments"][0]["text"]
        assert text.endswith("… (truncated)")
        assert text.split("\n")[0].replace("&amp;", "") == ""


@pytest.mark.parametrize(("value", "expected"), [(42, ["snapadmin.E029"]), ("eu", []), ("", []), (None, [])])
def test_a_source_name_that_is_no_string_is_an_error(settings, value, expected):
    from snapadmin import checks

    settings.SNAPADMIN_ALERT_SOURCE_NAME = value
    assert [m.id for m in checks._login_setting_errors()] == expected
