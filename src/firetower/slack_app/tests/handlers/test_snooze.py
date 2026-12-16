from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from firetower.incidents.models import Incident, IncidentStatus
from firetower.slack_app.bolt import handle_command
from firetower.slack_app.handlers.snooze import (
    handle_snooze_command,
    handle_snooze_submission,
)

from .conftest import CHANNEL_ID

NOW = datetime(2026, 11, 18, 14, 0, tzinfo=UTC)


def _view(
    days: str | None = "7", reason: str | None = "Waiting on customer"
) -> dict[str, Any]:
    return {
        "private_metadata": CHANNEL_ID,
        "state": {
            "values": {
                "days_block": {"days": {"value": days}},
                "reason_block": {"reason": {"value": reason}},
            }
        },
    }


@pytest.mark.django_db
class TestSnoozeCommand:
    def test_opens_modal(self, incident: Incident):
        ack = MagicMock()
        respond = MagicMock()

        with patch("firetower.slack_app.bolt.get_bolt_app") as mock_app:
            handle_snooze_command(
                ack,
                {"channel_id": CHANNEL_ID, "trigger_id": "T123"},
                {"command": "/inc"},
                respond,
            )

        ack.assert_called_once()
        view = mock_app.return_value.client.views_open.call_args[1]["view"]
        assert view["callback_id"] == "snooze_incident_modal"
        assert view["private_metadata"] == CHANNEL_ID
        days_element = view["blocks"][1]["element"]
        assert days_element["type"] == "number_input"
        assert days_element["is_decimal_allowed"] is False
        assert days_element["initial_value"] == "7"
        assert days_element["min_value"] == "1"
        assert "max_value" not in days_element
        assert "optional" not in view["blocks"][2]

    def test_routed_from_slash_command(self, incident: Incident):
        with patch("firetower.slack_app.bolt.handle_snooze_command") as mock_handler:
            handle_command(
                MagicMock(),
                {"text": "snooze", "channel_id": CHANNEL_ID},
                {"command": "/inc"},
                MagicMock(),
            )

        mock_handler.assert_called_once()

    def test_no_incident_responds_error(self, db: None):
        respond = MagicMock()

        handle_snooze_command(
            MagicMock(), {"channel_id": "C_UNKNOWN"}, {"command": "/inc"}, respond
        )

        assert "Could not find" in respond.call_args[0][0]

    @pytest.mark.parametrize(
        "status",
        [IncidentStatus.POSTMORTEM, IncidentStatus.DONE, IncidentStatus.CANCELED],
    )
    def test_rejects_incidents_without_quiet_channel_reminders(
        self, incident: Incident, status: IncidentStatus
    ):
        incident.status = status
        incident.save()
        respond = MagicMock()

        with patch("firetower.slack_app.bolt.get_bolt_app") as mock_app:
            handle_snooze_command(
                MagicMock(),
                {"channel_id": CHANNEL_ID, "trigger_id": "T123"},
                {"command": "/inc"},
                respond,
            )

        mock_app.return_value.client.views_open.assert_not_called()
        assert (
            "doesn't get quiet-channel reminders to snooze" in respond.call_args[0][0]
        )


@pytest.mark.django_db
class TestSnoozeSubmission:
    def test_snoozes_and_posts_reason(self, incident: Incident):
        ack = MagicMock()
        client = MagicMock()

        with patch("firetower.slack_app.handlers.snooze.timezone") as mock_tz:
            mock_tz.now.return_value = NOW
            handle_snooze_submission(
                ack, {"user": {"id": "U_SNOOZER"}}, _view(), client
            )

        ack.assert_called_once_with()
        incident.refresh_from_db()
        assert incident.nudges_snoozed_until == NOW + timedelta(days=7)
        client.chat_postMessage.assert_called_once_with(
            channel=CHANNEL_ID,
            text="<@U_SNOOZER> snoozed incident status nudges for 7 days. "
            "Reason: “Waiting on customer”",
        )

    def test_resubmitting_replaces_snooze(self, incident: Incident):
        client = MagicMock()

        with patch("firetower.slack_app.handlers.snooze.timezone") as mock_tz:
            mock_tz.now.return_value = NOW
            handle_snooze_submission(
                MagicMock(), {"user": {"id": "U_SNOOZER"}}, _view(days="14"), client
            )
            mock_tz.now.return_value = NOW + timedelta(days=1)
            handle_snooze_submission(
                MagicMock(), {"user": {"id": "U_OTHER"}}, _view(days="1"), client
            )

        incident.refresh_from_db()
        assert incident.nudges_snoozed_until == NOW + timedelta(days=2)
        assert client.chat_postMessage.call_count == 2
        assert client.chat_postMessage.call_args.kwargs["text"].startswith(
            "<@U_OTHER> snoozed incident status nudges for 1 day."
        )

    def test_escapes_reason(self, incident: Incident):
        client = MagicMock()

        handle_snooze_submission(
            MagicMock(),
            {"user": {"id": "U_SNOOZER"}},
            _view(reason="<!channel> & <http://evil.example|click>"),
            client,
        )

        assert client.chat_postMessage.call_args.kwargs["text"].endswith(
            "Reason: “&lt;!channel&gt; &amp; &lt;http://evil.example|click&gt;”"
        )

    @pytest.mark.parametrize(
        ("view", "block"),
        [
            (_view(reason="   "), "reason_block"),
            (_view(reason=None), "reason_block"),
            (_view(days=None), "days_block"),
            (_view(days="0"), "days_block"),
            (_view(days="99999999"), "days_block"),
            (_view(days="2.5"), "days_block"),
        ],
    )
    def test_rejects_invalid_form(
        self, incident: Incident, view: dict[str, Any], block: str
    ):
        ack = MagicMock()
        client = MagicMock()

        handle_snooze_submission(ack, {"user": {"id": "U_SNOOZER"}}, view, client)

        assert block in ack.call_args.kwargs["errors"]
        incident.refresh_from_db()
        assert incident.nudges_snoozed_until is None
        client.chat_postMessage.assert_not_called()

    def test_missing_incident_notifies_submitter(self, db: None):
        client = MagicMock()
        view = _view()
        view["private_metadata"] = "C_UNKNOWN"

        handle_snooze_submission(
            MagicMock(), {"user": {"id": "U_SNOOZER"}}, view, client
        )

        client.chat_postEphemeral.assert_called_once()
        client.chat_postMessage.assert_not_called()
