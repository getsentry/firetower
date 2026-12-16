from unittest.mock import MagicMock, patch

import pytest
from django.contrib.auth.models import User

from firetower.incidents.models import Incident
from firetower.slack_app.bolt import handle_command
from firetower.slack_app.handlers.captain import (
    handle_captain_command,
    handle_captain_submission,
)

from .conftest import CHANNEL_ID


@pytest.mark.django_db
class TestCaptainCommand:
    def test_opens_modal(self, incident: Incident):
        ack = MagicMock()
        body = {
            "channel_id": CHANNEL_ID,
            "trigger_id": "T123",
        }
        command = {"command": "/ft"}
        respond = MagicMock()

        with patch("firetower.slack_app.bolt.get_bolt_app") as mock_app:
            handle_captain_command(ack, body, command, respond)

            ack.assert_called_once()
            mock_app.return_value.client.views_open.assert_called_once()
            view = mock_app.return_value.client.views_open.call_args[1]["view"]
            assert view["callback_id"] == "captain_incident_modal"

    def test_prefills_current_captain(self, user: User, incident: Incident):
        ack = MagicMock()
        body = {
            "channel_id": CHANNEL_ID,
            "trigger_id": "T123",
        }
        command = {"command": "/ft"}
        respond = MagicMock()

        with patch("firetower.slack_app.bolt.get_bolt_app") as mock_app:
            handle_captain_command(ack, body, command, respond)

            view = mock_app.return_value.client.views_open.call_args[1]["view"]
            captain_element = view["blocks"][0]["element"]
            assert captain_element["initial_user"] == "U_CAPTAIN"

    def test_no_incident_responds_error(self, db: None):
        ack = MagicMock()
        body = {"channel_id": "C_UNKNOWN", "trigger_id": "T123"}
        command = {"command": "/ft"}
        respond = MagicMock()

        handle_captain_command(ack, body, command, respond)

        ack.assert_called_once()
        assert "Could not find" in respond.call_args[0][0]

    def test_no_trigger_id(self, incident: Incident):
        ack = MagicMock()
        body = {"channel_id": CHANNEL_ID}
        command = {"command": "/ft"}
        respond = MagicMock()

        handle_captain_command(ack, body, command, respond)

        ack.assert_called_once()
        assert "trigger_id" in respond.call_args[0][0]


@pytest.mark.django_db
class TestCaptainSubmission:
    @patch("firetower.slack_app.handlers.captain.SlackService")
    @patch("firetower.incidents.serializers.on_incident_updated")
    @patch("firetower.slack_app.handlers.captain.get_or_create_user_from_slack_id")
    def test_sets_captain(
        self,
        mock_get_user: MagicMock,
        mock_hook: MagicMock,
        mock_slack_service: MagicMock,
        user: User,
        incident: Incident,
    ):
        mock_slack_service.return_value.get_user_info.return_value = {"is_bot": False}
        mock_get_user.return_value = user
        ack = MagicMock()
        body = {"user": {"id": "U_SUBMITTER"}}
        view = {
            "state": {
                "values": {
                    "captain_block": {"captain_select": {"selected_user": "U_CAPTAIN"}}
                }
            },
            "private_metadata": CHANNEL_ID,
        }
        client = MagicMock()

        handle_captain_submission(ack, body, view, client)

        ack.assert_called_once()
        incident.refresh_from_db()
        assert incident.captain == user
        client.chat_postMessage.assert_not_called()

    @patch("firetower.slack_app.handlers.captain.SlackService")
    @patch("firetower.slack_app.handlers.captain.get_or_create_user_from_slack_id")
    def test_user_not_found(
        self,
        mock_get_user: MagicMock,
        mock_slack_service: MagicMock,
        incident: Incident,
    ):
        mock_slack_service.return_value.get_user_info.return_value = {"is_bot": False}
        mock_get_user.return_value = None
        ack = MagicMock()
        body = {"user": {"id": "U_SUBMITTER"}}
        view = {
            "state": {
                "values": {
                    "captain_block": {"captain_select": {"selected_user": "U_UNKNOWN"}}
                }
            },
            "private_metadata": CHANNEL_ID,
        }
        client = MagicMock()

        handle_captain_submission(ack, body, view, client)

        ack.assert_called_once()
        assert "Failed to resolve" in client.chat_postMessage.call_args[1]["text"]

    @patch("firetower.slack_app.handlers.captain.SlackService")
    @patch("firetower.slack_app.handlers.captain.get_or_create_user_from_slack_id")
    def test_rejects_bot_user(
        self,
        mock_get_user: MagicMock,
        mock_slack_service: MagicMock,
        incident: Incident,
    ):
        mock_slack_service.return_value.get_user_info.return_value = {"is_bot": True}
        ack = MagicMock()
        body = {"user": {"id": "U_SUBMITTER"}}
        view = {
            "state": {
                "values": {
                    "captain_block": {"captain_select": {"selected_user": "U_BOT"}}
                }
            },
            "private_metadata": CHANNEL_ID,
        }
        client = MagicMock()

        handle_captain_submission(ack, body, view, client)

        ack.assert_called_once()
        assert "bot user" in client.chat_postEphemeral.call_args[1]["text"]
        assert client.chat_postEphemeral.call_args[1]["user"] == "U_SUBMITTER"
        mock_get_user.assert_not_called()

    @patch("firetower.slack_app.handlers.captain.SlackService")
    @patch("firetower.slack_app.handlers.captain.get_or_create_user_from_slack_id")
    def test_slack_lookup_failure(
        self,
        mock_get_user: MagicMock,
        mock_slack_service: MagicMock,
        incident: Incident,
    ):
        mock_slack_service.return_value.get_user_info.return_value = None
        ack = MagicMock()
        body = {"user": {"id": "U_SUBMITTER"}}
        view = {
            "state": {
                "values": {
                    "captain_block": {"captain_select": {"selected_user": "U_X"}}
                }
            },
            "private_metadata": CHANNEL_ID,
        }
        client = MagicMock()

        handle_captain_submission(ack, body, view, client)

        ack.assert_called_once()
        assert "Could not verify" in client.chat_postEphemeral.call_args[1]["text"]
        mock_get_user.assert_not_called()

    def test_no_captain_selected(self, incident: Incident):
        ack = MagicMock()
        body = {"user": {"id": "U_SUBMITTER"}}
        view = {
            "state": {
                "values": {"captain_block": {"captain_select": {"selected_user": None}}}
            },
            "private_metadata": CHANNEL_ID,
        }
        client = MagicMock()

        handle_captain_submission(ack, body, view, client)

        ack.assert_called_once()
        assert "not changed" in client.chat_postMessage.call_args[1]["text"]


@pytest.mark.django_db
class TestCaptainRouting:
    @patch("firetower.slack_app.bolt.statsd")
    def test_captain_routes(self, mock_statsd: MagicMock, incident: Incident):
        ack = MagicMock()
        respond = MagicMock()
        body = {"text": "captain", "channel_id": CHANNEL_ID, "trigger_id": "T123"}
        command = {"command": "/ft"}

        with patch("firetower.slack_app.bolt.handle_captain_command") as mock_handler:
            handle_command(ack=ack, body=body, command=command, respond=respond)
            mock_handler.assert_called_once()

    @patch("firetower.slack_app.bolt.statsd")
    def test_ic_alias_routes(self, mock_statsd: MagicMock, incident: Incident):
        ack = MagicMock()
        respond = MagicMock()
        body = {"text": "ic", "channel_id": CHANNEL_ID, "trigger_id": "T123"}
        command = {"command": "/ft"}

        with patch("firetower.slack_app.bolt.handle_captain_command") as mock_handler:
            handle_command(ack=ack, body=body, command=command, respond=respond)
            mock_handler.assert_called_once()

    @patch("firetower.slack_app.bolt.statsd")
    def test_captain_with_args_still_routes(
        self, mock_statsd: MagicMock, incident: Incident
    ):
        ack = MagicMock()
        respond = MagicMock()
        body = {
            "text": "captain <@U_CAPTAIN>",
            "channel_id": CHANNEL_ID,
            "trigger_id": "T123",
        }
        command = {"command": "/ft"}

        with patch("firetower.slack_app.bolt.handle_captain_command") as mock_handler:
            handle_command(ack=ack, body=body, command=command, respond=respond)
            mock_handler.assert_called_once()
