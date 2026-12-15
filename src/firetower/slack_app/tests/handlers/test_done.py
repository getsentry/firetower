from unittest.mock import MagicMock, patch

import pytest

from firetower.incidents.models import (
    Incident,
    IncidentSeverity,
    IncidentStatus,
    TimelineEventType,
)
from firetower.slack_app.bolt import handle_command
from firetower.slack_app.handlers.done import handle_done_command

from .conftest import CHANNEL_ID


@pytest.mark.django_db
class TestDoneCommand:
    @patch("firetower.incidents.serializers.on_incident_updated")
    @patch("firetower.slack_app.bolt.statsd")
    @patch("firetower.slack_app.bolt.close_old_connections")
    def test_done_closes_postmortem_and_records_actor(
        self, _mock_close, mock_statsd, mock_hook, incident, user, settings
    ):
        settings.HOOKS_ENABLED = True
        incident.status = IncidentStatus.POSTMORTEM
        incident.severity = IncidentSeverity.P1
        incident.save(update_fields=["status", "severity"])
        ack = MagicMock()
        respond = MagicMock()

        handle_command(
            ack,
            {"text": "done", "channel_id": CHANNEL_ID, "user_id": "U_CAPTAIN"},
            {"command": "/inc"},
            respond,
        )

        ack.assert_called_once()
        respond.assert_called_once_with(
            f"{incident.incident_number} has been marked Done."
        )
        mock_statsd.increment.assert_any_call(
            "slack_app.commands.completed", tags=["subcommand:done"]
        )
        incident.refresh_from_db()
        assert incident.status == IncidentStatus.DONE
        assert incident.severity == IncidentSeverity.P1
        event = incident.timeline_events.get(
            event_type=TimelineEventType.STATUS_CHANGED
        )
        assert event.actor == user
        assert event.payload == {"old": "Postmortem", "new": "Done"}
        mock_hook.assert_called_once()
        assert mock_hook.call_args.args[0] == incident
        assert mock_hook.call_args.kwargs["old_status"] == IncidentStatus.POSTMORTEM
        assert mock_hook.call_args.kwargs["actor"] == user

    @pytest.mark.parametrize(
        "status",
        [
            IncidentStatus.ACTIVE,
            IncidentStatus.MITIGATED,
            IncidentStatus.DONE,
            IncidentStatus.CANCELED,
        ],
    )
    def test_done_does_not_change_other_statuses(self, incident, status):
        incident.status = status
        incident.save(update_fields=["status"])
        respond = MagicMock()

        handle_done_command(
            MagicMock(), {"channel_id": CHANNEL_ID}, {"command": "/inc"}, respond
        )

        assert "Only incidents in Postmortem" in respond.call_args.args[0]
        incident.refresh_from_db()
        assert incident.status == status
        assert not incident.timeline_events.exists()

    def test_done_does_not_close_an_incident_reopened_concurrently(
        self, incident, user
    ):
        incident.status = IncidentStatus.POSTMORTEM
        incident.save(update_fields=["status"])
        respond = MagicMock()

        def reopen_and_get_user(slack_id):
            Incident.objects.filter(pk=incident.pk).update(status=IncidentStatus.ACTIVE)
            return user

        with patch(
            "firetower.slack_app.handlers.done.get_or_create_user_from_slack_id",
            side_effect=reopen_and_get_user,
        ):
            handle_done_command(
                MagicMock(), {"channel_id": CHANNEL_ID}, {"command": "/inc"}, respond
            )

        assert "Could not mark" in respond.call_args.args[0]
        incident.refresh_from_db()
        assert incident.status == IncidentStatus.ACTIVE
        assert not incident.timeline_events.exists()

    def test_no_incident_responds_error(self):
        respond = MagicMock()

        handle_done_command(
            MagicMock(), {"channel_id": "C_UNKNOWN"}, {"command": "/inc"}, respond
        )

        assert "Could not find" in respond.call_args.args[0]
