import ast
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.conf import settings
from django.contrib.auth.models import User
from django.db import OperationalError, connections
from django.utils import timezone
from django_q.tasks import Schedule

from firetower.auth.models import ExternalProfile, ExternalProfileType
from firetower.incidents.allocation import AllocatedIdentity, LinearUnavailable
from firetower.incidents.models import (
    ExternalLink,
    ExternalLinkType,
    Incident,
    IncidentCounter,
    IncidentSeverity,
)
from firetower.slack_app.bolt import handle_command
from firetower.slack_app.handlers import backfill_incident
from firetower.slack_app.handlers.backfill_incident import (
    _parse_channel_id_from_args,
    handle_backfill_command,
    handle_backfill_submission,
    retry_backfill,
    schedule_backfill,
)


@pytest.mark.django_db
def test_schedule_retries_every_thirty_seconds():
    now = timezone.now()
    form = {"title": "Incident", "is_private": True, "captain_slack_id": None}
    assert schedule_backfill("C_TEST", "U_TEST", form)
    assert schedule_backfill("C_TEST", "U_TEST", form)
    schedule = Schedule.objects.get(name="automatic_backfill_C_TEST")
    assert schedule.schedule_type == Schedule.CRON
    assert schedule.repeats == -1
    assert schedule.next_run.second in (0, 30)
    assert now <= schedule.next_run <= now + timedelta(seconds=30)
    assert ast.literal_eval(schedule.kwargs) == {
        "channel_id": "C_TEST",
        "slack_user_id": "U_TEST",
        "form": form,
    }
    with patch("django_q.models.localtime", return_value=schedule.next_run):
        assert schedule.calculate_next_run() == schedule.next_run + timedelta(
            seconds=30
        )


def test_schedule_returns_false_when_db_unavailable():
    with patch.object(Schedule.objects, "get_or_create", side_effect=OperationalError):
        assert not schedule_backfill("C_TEST", "U_TEST", {})


@pytest.mark.django_db
def test_channel_lock_prevents_concurrent_backfill():
    def try_lock():
        try:
            with backfill_incident._lock_channel("C_TEST"):
                return True
        except backfill_incident.BackfillError:
            return False
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as executor:
        with backfill_incident._lock_channel("C_TEST"):
            assert not executor.submit(try_lock).result(timeout=5)
        assert executor.submit(try_lock).result(timeout=5)


class TestParseChannelIdFromArgs:
    def test_slack_channel_mention(self):
        assert _parse_channel_id_from_args("<#C12345ABC|general>") == "C12345ABC"

    def test_raw_channel_id(self):
        assert _parse_channel_id_from_args("C12345ABC") == "C12345ABC"

    def test_no_channel(self):
        assert _parse_channel_id_from_args("some random text") is None

    def test_empty_string(self):
        assert _parse_channel_id_from_args("") is None


@pytest.mark.django_db
class TestBackfillSubcommandRouting:
    def _make_body(self, text="", command="/ft"):
        return {"text": text, "command": command}

    def _make_command(self, command="/ft", text=""):
        return {"command": command, "text": text}

    @patch("firetower.slack_app.handlers.backfill_incident._slack_service")
    @patch("firetower.slack_app.bolt.get_bolt_app")
    @patch("firetower.slack_app.bolt.statsd")
    @patch("firetower.slack_app.bolt.close_old_connections")
    def test_backfill_routes_correctly(
        self, _mock_close, mock_statsd, mock_get_bolt_app, mock_slack_svc
    ):
        mock_slack_svc.get_channel_info.return_value = {
            "id": "C_TEST",
            "name": f"{settings.PROJECT_KEY.lower()}-2050",
            "is_private": False,
        }
        ack = MagicMock()
        respond = MagicMock()
        body = self._make_body(text="backfill")
        body["trigger_id"] = "T12345"
        body["channel_id"] = "C_TEST"
        body["user_id"] = "U_TEST"
        command = self._make_command()

        handle_command(ack=ack, body=body, command=command, respond=respond)

        ack.assert_called_once()
        mock_get_bolt_app.return_value.client.views_open.assert_called_once()


@pytest.mark.django_db
class TestBackfillCommand:
    @patch("firetower.slack_app.bolt.get_bolt_app")
    @patch("firetower.slack_app.handlers.backfill_incident._slack_service")
    def test_opens_modal(self, mock_slack_svc, mock_get_bolt_app):
        mock_slack_svc.get_channel_info.return_value = {
            "id": "C_TEST",
            "name": f"{settings.PROJECT_KEY.lower()}-2050",
            "is_private": False,
        }
        ack = MagicMock()
        body = {"trigger_id": "T12345", "channel_id": "C_TEST", "user_id": "U_TEST"}
        command = {"command": "/ft", "text": "backfill"}
        respond = MagicMock()

        handle_backfill_command(ack, body, command, respond)

        ack.assert_called_once()
        mock_get_bolt_app.return_value.client.views_open.assert_called_once()
        view = mock_get_bolt_app.return_value.client.views_open.call_args[1]["view"]
        assert view["callback_id"] == "backfill_incident_modal"

    @patch("firetower.slack_app.handlers.backfill_incident._slack_service")
    def test_rejects_non_incident_channel(self, mock_slack_svc):
        mock_slack_svc.get_channel_info.return_value = {
            "id": "C_RANDOM",
            "name": "random-channel",
            "is_private": False,
        }
        ack = MagicMock()
        body = {"channel_id": "C_RANDOM"}
        command = {"command": "/ft", "text": "backfill"}
        respond = MagicMock()

        handle_backfill_command(ack, body, command, respond)

        respond.assert_called_once()
        msg = respond.call_args[0][0]
        assert "only allowed on incident channels" in msg

    @patch(
        "firetower.slack_app.handlers.backfill_incident.sync_incident_participants_from_slack"
    )
    @patch("firetower.slack_app.handlers.backfill_incident._slack_service")
    @patch("firetower.slack_app.bolt.get_bolt_app")
    def test_retries_setup_on_already_linked_channel(
        self, mock_get_bolt_app, mock_slack_svc, mock_sync
    ):
        mock_slack_svc.get_channel_info.return_value = {
            "id": "C_EXISTING",
            "name": f"{settings.PROJECT_KEY.lower()}-1234",
            "is_private": False,
        }
        mock_slack_svc.join_channel.return_value = True
        user = User.objects.create_user(
            username="test@example.com", email="test@example.com"
        )
        inc = Incident(
            title="Existing", severity=IncidentSeverity.P2, captain=user, reporter=user
        )
        inc.save()
        ExternalLink.objects.create(
            incident=inc,
            type=ExternalLinkType.SLACK,
            url="https://T0000.slack.com/archives/C_EXISTING",
        )

        ack = MagicMock()
        body = {"channel_id": "C_EXISTING", "user_id": "U_TEST"}
        command = {"command": "/ft", "text": "backfill"}
        respond = MagicMock()

        handle_backfill_command(ack, body, command, respond)

        respond.assert_called_once()
        msg = respond.call_args[0][0]
        assert "already linked" in msg
        assert "Retrying channel setup" in msg
        mock_slack_svc.join_channel.assert_called_once_with("C_EXISTING")
        mock_slack_svc.set_channel_topic.assert_called_once()
        mock_slack_svc.add_bookmark.assert_called_once()

    @patch("firetower.slack_app.handlers.backfill_incident._slack_service")
    def test_channel_from_args(self, mock_slack_svc):
        mock_slack_svc.get_channel_info.return_value = {
            "id": "CARG12345",
            "name": f"{settings.PROJECT_KEY.lower()}-2050",
            "is_private": False,
        }
        ack = MagicMock()
        body = {
            "trigger_id": "T12345",
            "text": f"backfill <#CARG12345|{settings.PROJECT_KEY.lower()}-2050>",
            "channel_id": "C_OTHER",
            "user_id": "U_TEST",
        }
        command = {
            "command": "/ft",
            "text": f"backfill <#CARG12345|{settings.PROJECT_KEY.lower()}-2050>",
        }
        respond = MagicMock()

        with patch("firetower.slack_app.bolt.get_bolt_app") as mock_app:
            handle_backfill_command(ack, body, command, respond)
            mock_app.return_value.client.views_open.assert_called_once()
            view = mock_app.return_value.client.views_open.call_args[1]["view"]
            assert view["private_metadata"] == "CARG12345"

    def test_no_channel_responds_with_usage(self):
        ack = MagicMock()
        body = {"channel_id": ""}
        command = {"command": "/ft", "text": "backfill"}
        respond = MagicMock()

        handle_backfill_command(ack, body, command, respond)

        respond.assert_called_once()
        msg = respond.call_args[0][0]
        assert "Could not determine channel" in msg


@pytest.mark.django_db
class TestBackfillSubmission:
    def setup_method(self):
        self.user = User.objects.create_user(
            username="test@example.com",
            email="test@example.com",
            first_name="Test",
            last_name="User",
        )
        ExternalProfile.objects.create(
            user=self.user,
            type=ExternalProfileType.SLACK,
            external_id="U_TEST",
        )
        IncidentCounter.objects.update_or_create(pk=1, defaults={"next_id": 2050})

    @patch.object(backfill_incident, "sync_incident_participants_from_slack")
    @patch.object(backfill_incident, "_slack_service")
    @patch.object(backfill_incident, "get_or_create_user_from_slack_id")
    @patch.object(backfill_incident, "adopt_on_create_enabled", return_value=True)
    @patch.object(backfill_incident, "populate_linear_parent")
    @patch("firetower.incidents.serializers.adopt_on_create_enabled", return_value=True)
    @patch("firetower.incidents.serializers.allocate_incident_identity")
    @patch("firetower.incidents.serializers.on_incident_created")
    def test_automatic_backfill_retries_and_recovers(
        self,
        mock_hook,
        mock_allocate,
        mock_adopt_serializer,
        mock_populate,
        mock_adopt,
        mock_get_user,
        mock_slack,
        mock_sync,
    ):
        mock_get_user.side_effect = [
            OperationalError,
            self.user,
            self.user,
            self.user,
            self.user,
        ]
        mock_allocate.side_effect = [
            LinearUnavailable,
            AllocatedIdentity(2050, "uuid-x", "https://linear.app/issue/x"),
        ]
        mock_slack.build_channel_url.side_effect = lambda channel: (
            f"https://slack.com/archives/{channel}"
        )
        mock_slack.get_channel_info.return_value = {
            "name": "inc-fallback",
            "is_private": False,
        }
        mock_slack.join_channel.return_value = True
        assert schedule_backfill(
            "C_TEST",
            "U_TEST",
            {
                "title": "Recovered incident",
                "severity": "P1",
                "description": "Original description",
                "impact_summary": "Original impact",
                "captain_slack_id": "U_TEST",
                "is_private": True,
                "affected_service_tag_values": ["__create__:New service"],
                "status_channel_id": "C_STATUS",
            },
        )
        schedule = Schedule.objects.filter(name="automatic_backfill_C_TEST")
        kwargs = ast.literal_eval(schedule.get().kwargs)
        for _ in range(2):
            retry_backfill(**kwargs)
            assert not Incident.objects.exists()
            assert schedule.exists()
            mock_slack.client.chat_postMessage.assert_not_called()
        retry_backfill(**kwargs)
        retry_backfill(**kwargs)
        incident = Incident.objects.get()
        assert incident.title == "Recovered incident"
        assert incident.severity == IncidentSeverity.P1
        assert incident.description == "Original description"
        assert incident.impact_summary == "Original impact"
        assert incident.is_private
        assert incident.captain == self.user
        assert incident.reporter == self.user
        assert incident.affected_service_tags.get().name == "New service"
        assert incident.linear_parent_issue_id == "uuid-x"
        mock_populate.assert_called_once_with(
            incident, "https://linear.app/issue/x", channel_id="C_TEST"
        )
        assert (
            incident.external_links_dict["slack"] == "https://slack.com/archives/C_TEST"
        )
        assert (
            incident.external_links_dict["slack_status"]
            == "https://slack.com/archives/C_STATUS"
        )
        assert not schedule.exists()
        mock_hook.assert_not_called()
        mock_sync.assert_called_once()
        mock_slack.post_message.assert_called_once()
        assert "recorded this incident" in mock_slack.post_message.call_args.args[1]

    @patch.object(backfill_incident, "_setup_channel_for_incident")
    @patch.object(backfill_incident, "_slack_service")
    def test_manual_backfill_wins_before_retry(self, mock_slack, mock_setup):
        mock_slack.build_channel_url.return_value = "https://slack.com/archives/C_TEST"
        mock_slack.get_channel_info.return_value = {
            "name": "inc-fallback",
            "is_private": False,
        }
        client = MagicMock()
        assert schedule_backfill("C_TEST", "U_TEST", {})
        handle_backfill_submission(
            MagicMock(), {"user": {"id": "U_TEST"}}, self._build_view(), client
        )
        retry_backfill("C_TEST", "U_TEST", {})
        assert Incident.objects.count() == 1
        assert not Schedule.objects.filter(name="automatic_backfill_C_TEST").exists()
        mock_setup.assert_called_once()

    def _build_view(self, channel_id="C_TEST", title="Test Backfill"):
        return {
            "private_metadata": channel_id,
            "state": {
                "values": {
                    "title_block": {"title": {"value": title}},
                    "severity_block": {
                        "severity": {"selected_option": {"value": "P2"}}
                    },
                    "description_block": {"description": {"value": "Backfill desc"}},
                    "impact_summary_block": {"impact_summary": {"value": ""}},
                }
            },
        }

    @patch(
        "firetower.slack_app.handlers.backfill_incident.sync_incident_participants_from_slack"
    )
    @patch("firetower.slack_app.handlers.backfill_incident._slack_service")
    @patch(
        "firetower.slack_app.handlers.backfill_incident.get_or_create_user_from_slack_id"
    )
    @patch("firetower.incidents.serializers.on_incident_created")
    def test_creates_incident_and_links_channel(
        self, mock_hook, mock_get_user, mock_slack_svc, mock_sync
    ):
        mock_get_user.return_value = self.user
        mock_slack_svc.build_channel_url.return_value = (
            "https://T0000.slack.com/archives/C_TEST"
        )
        mock_slack_svc.get_channel_info.return_value = {
            "id": "C_TEST",
            "name": f"{settings.PROJECT_KEY.lower()}-2050",
            "is_private": False,
        }
        mock_slack_svc.join_channel.return_value = True

        ack = MagicMock()
        client = MagicMock()
        body = {"user": {"id": "U_TEST"}}

        handle_backfill_submission(ack, body, self._build_view(), client)

        ack.assert_called_once_with()
        incident = Incident.objects.get(title="Test Backfill")
        assert incident.severity == IncidentSeverity.P2
        assert incident.captain == self.user
        assert incident.reporter == self.user
        assert incident.timeline_events.get().actor == self.user

        slack_link = ExternalLink.objects.get(
            incident=incident, type=ExternalLinkType.SLACK
        )
        assert "C_TEST" in slack_link.url

        mock_hook.assert_not_called()
        mock_slack_svc.join_channel.assert_called_once_with("C_TEST")
        mock_slack_svc.set_channel_topic.assert_called_once()
        mock_slack_svc.add_bookmark.assert_called_once()
        mock_sync.assert_called_once_with(incident, force=True)

    @patch("firetower.slack_app.handlers.backfill_incident._slack_service")
    @patch(
        "firetower.slack_app.handlers.backfill_incident.get_or_create_user_from_slack_id"
    )
    @patch("firetower.incidents.serializers.on_incident_created")
    def test_bot_cant_join_still_creates_incident(
        self, mock_hook, mock_get_user, mock_slack_svc
    ):
        mock_get_user.return_value = self.user
        mock_slack_svc.build_channel_url.return_value = (
            "https://T0000.slack.com/archives/C_TEST"
        )
        mock_slack_svc.get_channel_info.return_value = {
            "id": "C_TEST",
            "name": f"{settings.PROJECT_KEY.lower()}-2050",
            "is_private": False,
        }
        mock_slack_svc.join_channel.return_value = False

        ack = MagicMock()
        client = MagicMock()
        body = {"user": {"id": "U_TEST"}}

        handle_backfill_submission(ack, body, self._build_view(), client)

        incident = Incident.objects.get(title="Test Backfill")
        assert incident is not None

        slack_link = ExternalLink.objects.get(
            incident=incident, type=ExternalLinkType.SLACK
        )
        assert slack_link is not None

        mock_slack_svc.set_channel_topic.assert_not_called()
        mock_slack_svc.add_bookmark.assert_not_called()

        client.chat_postMessage.assert_called_once()
        msg = client.chat_postMessage.call_args[1]["text"]
        assert "could not join" in msg
        assert "/ft backfill" in msg

    @patch("firetower.slack_app.handlers.backfill_incident._slack_service")
    @patch(
        "firetower.slack_app.handlers.backfill_incident.get_or_create_user_from_slack_id"
    )
    @patch("firetower.incidents.serializers.on_incident_created")
    def test_skips_setup_for_archived_channel(
        self, mock_hook, mock_get_user, mock_slack_svc
    ):
        mock_get_user.return_value = self.user
        mock_slack_svc.build_channel_url.return_value = (
            "https://T0000.slack.com/archives/C_TEST"
        )
        mock_slack_svc.get_channel_info.return_value = {
            "id": "C_TEST",
            "name": f"{settings.PROJECT_KEY.lower()}-2050",
            "is_private": False,
            "is_archived": True,
        }

        ack = MagicMock()
        client = MagicMock()
        body = {"user": {"id": "U_TEST"}}

        handle_backfill_submission(ack, body, self._build_view(), client)

        incident = Incident.objects.get(title="Test Backfill")
        assert incident is not None

        mock_slack_svc.join_channel.assert_not_called()
        mock_slack_svc.set_channel_topic.assert_not_called()
        mock_slack_svc.add_bookmark.assert_not_called()
        client.chat_postMessage.assert_not_called()

    @patch(
        "firetower.slack_app.handlers.backfill_incident.sync_incident_participants_from_slack"
    )
    @patch("firetower.slack_app.handlers.backfill_incident._slack_service")
    @patch(
        "firetower.slack_app.handlers.backfill_incident.get_or_create_user_from_slack_id"
    )
    @patch("firetower.incidents.serializers.on_incident_created")
    def test_renames_channel_when_name_does_not_match(
        self, mock_hook, mock_get_user, mock_slack_svc, mock_sync
    ):
        mock_get_user.return_value = self.user
        mock_slack_svc.build_channel_url.return_value = (
            "https://T0000.slack.com/archives/C_TEST"
        )
        mock_slack_svc.get_channel_info.return_value = {
            "id": "C_TEST",
            "name": "wrong-name",
            "is_private": False,
        }
        mock_slack_svc.join_channel.return_value = True
        mock_slack_svc.rename_channel.return_value = True

        ack = MagicMock()
        client = MagicMock()
        body = {"user": {"id": "U_TEST"}}

        handle_backfill_submission(ack, body, self._build_view(), client)

        incident = Incident.objects.get(title="Test Backfill")
        expected_name = incident.incident_number.lower()
        mock_slack_svc.rename_channel.assert_called_once_with("C_TEST", expected_name)
        mock_slack_svc.set_channel_topic.assert_called_once()

    @patch(
        "firetower.slack_app.handlers.backfill_incident.sync_incident_participants_from_slack"
    )
    @patch("firetower.slack_app.handlers.backfill_incident._slack_service")
    @patch(
        "firetower.slack_app.handlers.backfill_incident.get_or_create_user_from_slack_id"
    )
    @patch("firetower.incidents.serializers.on_incident_created")
    def test_rename_failure_posts_in_channel(
        self, mock_hook, mock_get_user, mock_slack_svc, mock_sync
    ):
        mock_get_user.return_value = self.user
        mock_slack_svc.build_channel_url.return_value = (
            "https://T0000.slack.com/archives/C_TEST"
        )
        mock_slack_svc.get_channel_info.return_value = {
            "id": "C_TEST",
            "name": "wrong-name",
            "is_private": False,
        }
        mock_slack_svc.join_channel.return_value = True
        mock_slack_svc.rename_channel.return_value = False

        ack = MagicMock()
        client = MagicMock()
        body = {"user": {"id": "U_TEST"}}

        handle_backfill_submission(ack, body, self._build_view(), client)

        incident = Incident.objects.get(title="Test Backfill")
        expected_name = incident.incident_number.lower()
        mock_slack_svc.rename_channel.assert_called_once_with("C_TEST", expected_name)
        rename_msg_call = [
            c
            for c in client.chat_postMessage.call_args_list
            if c[1].get("channel") == "C_TEST"
            and "could not rename" in c[1].get("text", "")
        ]
        assert len(rename_msg_call) == 1
        assert expected_name in rename_msg_call[0][1]["text"]

    @patch(
        "firetower.slack_app.handlers.backfill_incident.sync_incident_participants_from_slack"
    )
    @patch("firetower.slack_app.handlers.backfill_incident._slack_service")
    @patch(
        "firetower.slack_app.handlers.backfill_incident.get_or_create_user_from_slack_id"
    )
    @patch("firetower.incidents.serializers.on_incident_created")
    def test_skips_rename_when_name_already_matches(
        self, mock_hook, mock_get_user, mock_slack_svc, mock_sync
    ):
        mock_get_user.return_value = self.user
        mock_slack_svc.build_channel_url.return_value = (
            "https://T0000.slack.com/archives/C_TEST"
        )
        mock_slack_svc.join_channel.return_value = True

        def channel_info_matching_incident(channel_id):
            try:
                incident = Incident.objects.get(title="Test Backfill")
                name = incident.incident_number.lower()
            except Incident.DoesNotExist:
                name = f"{settings.PROJECT_KEY.lower()}-unknown"
            return {
                "id": channel_id,
                "name": name,
                "is_private": False,
            }

        mock_slack_svc.get_channel_info.side_effect = channel_info_matching_incident

        ack = MagicMock()
        client = MagicMock()
        body = {"user": {"id": "U_TEST"}}

        handle_backfill_submission(ack, body, self._build_view(), client)

        mock_slack_svc.rename_channel.assert_not_called()

    @patch(
        "firetower.slack_app.handlers.backfill_incident.sync_incident_participants_from_slack"
    )
    @patch("firetower.slack_app.handlers.backfill_incident._slack_service")
    @patch(
        "firetower.slack_app.handlers.backfill_incident.get_or_create_user_from_slack_id"
    )
    @patch("firetower.incidents.serializers.on_incident_created")
    def test_defaults_to_private_when_channel_info_unavailable(
        self, mock_hook, mock_get_user, mock_slack_svc, mock_sync
    ):
        mock_get_user.return_value = self.user
        mock_slack_svc.build_channel_url.return_value = (
            "https://T0000.slack.com/archives/C_TEST"
        )
        mock_slack_svc.get_channel_info.return_value = None
        mock_slack_svc.join_channel.return_value = True

        ack = MagicMock()
        client = MagicMock()
        body = {"user": {"id": "U_TEST"}}

        handle_backfill_submission(ack, body, self._build_view(), client)

        incident = Incident.objects.get(title="Test Backfill")
        assert incident.is_private is True

    @patch(
        "firetower.slack_app.handlers.backfill_incident.sync_incident_participants_from_slack"
    )
    @patch("firetower.slack_app.handlers.backfill_incident._slack_service")
    @patch(
        "firetower.slack_app.handlers.backfill_incident.get_or_create_user_from_slack_id"
    )
    @patch("firetower.incidents.serializers.on_incident_created")
    def test_retries_channel_info_after_join_when_initial_fetch_failed(
        self, mock_hook, mock_get_user, mock_slack_svc, mock_sync
    ):
        mock_get_user.return_value = self.user
        mock_slack_svc.build_channel_url.return_value = (
            "https://T0000.slack.com/archives/C_TEST"
        )
        mock_slack_svc.get_channel_info.side_effect = [
            None,
            None,
            {
                "id": "C_TEST",
                "name": "wrong-name",
                "is_private": False,
            },
        ]
        mock_slack_svc.join_channel.return_value = True
        mock_slack_svc.rename_channel.return_value = True

        ack = MagicMock()
        client = MagicMock()
        body = {"user": {"id": "U_TEST"}}

        handle_backfill_submission(ack, body, self._build_view(), client)

        incident = Incident.objects.get(title="Test Backfill")
        expected_name = incident.incident_number.lower()
        mock_slack_svc.rename_channel.assert_called_once_with("C_TEST", expected_name)
        assert mock_slack_svc.get_channel_info.call_count == 3

    def test_empty_title_returns_modal_error(self):
        ack = MagicMock()
        client = MagicMock()
        body = {"user": {"id": "U_TEST"}}

        handle_backfill_submission(ack, body, self._build_view(title=""), client)

        ack.assert_called_once()
        call_kwargs = ack.call_args[1]
        assert call_kwargs["response_action"] == "errors"
        client.chat_postMessage.assert_not_called()

    @patch(
        "firetower.slack_app.handlers.backfill_incident.get_or_create_user_from_slack_id"
    )
    def test_unknown_user_sends_dm(self, mock_get_user):
        mock_get_user.return_value = None

        ack = MagicMock()
        client = MagicMock()
        body = {"user": {"id": "U_UNKNOWN"}}

        handle_backfill_submission(ack, body, self._build_view(), client)

        ack.assert_called_once_with()
        client.chat_postMessage.assert_called_once()
        msg = client.chat_postMessage.call_args[1]["text"]
        assert "Could not identify" in msg

    @patch(
        "firetower.incidents.serializers.adopt_on_create_enabled",
        return_value=True,
    )
    @patch(
        "firetower.slack_app.handlers.backfill_incident.adopt_on_create_enabled",
        return_value=True,
    )
    @patch("firetower.slack_app.handlers.backfill_incident.populate_linear_parent")
    @patch("firetower.incidents.serializers.allocate_incident_identity")
    @patch(
        "firetower.slack_app.handlers.backfill_incident.sync_incident_participants_from_slack"
    )
    @patch("firetower.slack_app.handlers.backfill_incident._slack_service")
    @patch(
        "firetower.slack_app.handlers.backfill_incident.get_or_create_user_from_slack_id"
    )
    def test_adopt_path_populates_linear_parent(
        self,
        mock_get_user,
        mock_slack_svc,
        mock_sync,
        mock_allocate,
        mock_populate,
        mock_enabled,
        mock_enabled_serializer,
    ):
        mock_get_user.return_value = self.user
        mock_allocate.return_value = AllocatedIdentity(
            2050, "uuid-x", "https://linear.app/issue/x"
        )
        mock_slack_svc.build_channel_url.return_value = (
            "https://T0000.slack.com/archives/C_TEST"
        )
        mock_slack_svc.get_channel_info.return_value = {
            "id": "C_TEST",
            "name": f"{settings.PROJECT_KEY.lower()}-2050",
            "is_private": False,
        }
        mock_slack_svc.join_channel.return_value = True

        ack = MagicMock()
        client = MagicMock()
        body = {"user": {"id": "U_TEST"}}

        handle_backfill_submission(ack, body, self._build_view(), client)

        incident = Incident.objects.get(title="Test Backfill")
        assert incident.linear_parent_issue_id == "uuid-x"
        mock_populate.assert_called_once()
        assert mock_populate.call_args[0][0] == incident
        assert mock_populate.call_args[0][1] == "https://linear.app/issue/x"

    @patch(
        "firetower.incidents.serializers.adopt_on_create_enabled",
        return_value=True,
    )
    @patch(
        "firetower.slack_app.handlers.backfill_incident.adopt_on_create_enabled",
        return_value=True,
    )
    @patch(
        "firetower.incidents.serializers.allocate_incident_identity",
        side_effect=LinearUnavailable,
    )
    @patch("firetower.slack_app.handlers.backfill_incident._slack_service")
    @patch(
        "firetower.slack_app.handlers.backfill_incident.get_or_create_user_from_slack_id"
    )
    def test_linear_unavailable_dms_retry_and_creates_no_incident(
        self,
        mock_get_user,
        mock_slack_svc,
        mock_allocate,
        mock_enabled,
        mock_enabled_serializer,
    ):
        mock_get_user.return_value = self.user
        mock_slack_svc.build_channel_url.return_value = (
            "https://T0000.slack.com/archives/C_TEST"
        )
        mock_slack_svc.get_channel_info.return_value = {
            "id": "C_TEST",
            "name": f"{settings.PROJECT_KEY.lower()}-2050",
            "is_private": False,
        }

        ack = MagicMock()
        client = MagicMock()
        body = {"user": {"id": "U_TEST"}}

        handle_backfill_submission(ack, body, self._build_view(), client)

        assert not Incident.objects.filter(title="Test Backfill").exists()
        client.chat_postMessage.assert_called_once()
        msg = client.chat_postMessage.call_args[1]["text"]
        assert "/ft backfill" in msg
        assert "Linear" in msg


@pytest.mark.django_db
class TestBackfillStatusChannel:
    def setup_method(self):
        self.user = User.objects.create_user(
            username="test@example.com", email="test@example.com"
        )
        ExternalProfile.objects.create(
            user=self.user,
            type=ExternalProfileType.SLACK,
            external_id="U_TEST",
        )
        IncidentCounter.objects.update_or_create(pk=1, defaults={"next_id": 2050})
        self.prefix = settings.PROJECT_KEY.lower()

    def _build_view(self):
        return {
            "private_metadata": "C_TEST",
            "state": {
                "values": {
                    "title_block": {"title": {"value": "Test Backfill"}},
                    "severity_block": {
                        "severity": {"selected_option": {"value": "P1"}}
                    },
                    "description_block": {"description": {"value": ""}},
                    "impact_summary_block": {"impact_summary": {"value": ""}},
                }
            },
        }

    def _configure_slack(self, mock_slack_svc, status_name, history):
        channel_names = {
            "C_TEST": f"{self.prefix}-d826bdfb",
            "C0STATUS": status_name,
        }
        mock_slack_svc.get_channel_info.side_effect = lambda channel_id: {
            "id": channel_id,
            "name": channel_names[channel_id],
            "is_private": False,
        }
        mock_slack_svc.build_channel_url.side_effect = lambda channel_id: (
            f"https://T0000.slack.com/archives/{channel_id}"
        )
        mock_slack_svc.join_channel.return_value = True
        mock_slack_svc.rename_channel.return_value = True
        mock_slack_svc.get_channel_history.return_value = history

    def _submit(self, client):
        handle_backfill_submission(
            MagicMock(), {"user": {"id": "U_TEST"}}, self._build_view(), client
        )
        return Incident.objects.get(title="Test Backfill")

    @patch(
        "firetower.slack_app.handlers.backfill_incident.sync_incident_participants_from_slack"
    )
    @patch("firetower.slack_app.handlers.backfill_incident._slack_service")
    @patch(
        "firetower.slack_app.handlers.backfill_incident.get_or_create_user_from_slack_id"
    )
    @patch("firetower.incidents.serializers.on_incident_created")
    def test_renames_and_links_degraded_status_channel(
        self, mock_hook, mock_get_user, mock_slack_svc, mock_sync
    ):
        mock_get_user.return_value = self.user
        self._configure_slack(
            mock_slack_svc,
            f"{self.prefix}-d826bdfb-status",
            [
                {"text": "hello", "user": "U_TEST"},
                {
                    "text": "<#C0STATUS> has been created for status updates.",
                    "bot_id": "B_FIRETOWER",
                },
            ],
        )

        incident = self._submit(MagicMock())

        expected_name = incident.incident_number.lower()
        mock_slack_svc.rename_channel.assert_any_call("C_TEST", expected_name)
        mock_slack_svc.rename_channel.assert_any_call(
            "C0STATUS", f"{expected_name}-status"
        )
        status_link = ExternalLink.objects.get(
            incident=incident, type=ExternalLinkType.SLACK_STATUS
        )
        assert status_link.url.endswith("/archives/C0STATUS")
        topic_channels = [
            c.args[0] for c in mock_slack_svc.set_channel_topic.call_args_list
        ]
        assert topic_channels == ["C_TEST", "C0STATUS"]

    @patch(
        "firetower.slack_app.handlers.backfill_incident.sync_incident_participants_from_slack"
    )
    @patch("firetower.slack_app.handlers.backfill_incident._slack_service")
    @patch(
        "firetower.slack_app.handlers.backfill_incident.get_or_create_user_from_slack_id"
    )
    @patch("firetower.incidents.serializers.on_incident_created")
    def test_ignores_status_announcement_not_from_a_bot(
        self, mock_hook, mock_get_user, mock_slack_svc, mock_sync
    ):
        mock_get_user.return_value = self.user
        self._configure_slack(
            mock_slack_svc,
            f"{self.prefix}-d826bdfb-status",
            [
                {
                    "text": "<#C0STATUS> has been created for status updates.",
                    "user": "U_TEST",
                }
            ],
        )

        incident = self._submit(MagicMock())

        assert mock_slack_svc.rename_channel.call_count == 1
        assert not ExternalLink.objects.filter(
            incident=incident, type=ExternalLinkType.SLACK_STATUS
        ).exists()

    @patch(
        "firetower.slack_app.handlers.backfill_incident.sync_incident_participants_from_slack"
    )
    @patch("firetower.slack_app.handlers.backfill_incident._slack_service")
    @patch(
        "firetower.slack_app.handlers.backfill_incident.get_or_create_user_from_slack_id"
    )
    @patch("firetower.incidents.serializers.on_incident_created")
    def test_ignores_announced_channel_with_unexpected_name(
        self, mock_hook, mock_get_user, mock_slack_svc, mock_sync
    ):
        mock_get_user.return_value = self.user
        self._configure_slack(
            mock_slack_svc,
            "general",
            [
                {
                    "text": "<#C0STATUS> has been created for status updates.",
                    "bot_id": "B_OTHER",
                }
            ],
        )

        incident = self._submit(MagicMock())

        assert mock_slack_svc.rename_channel.call_count == 1
        assert not ExternalLink.objects.filter(
            incident=incident, type=ExternalLinkType.SLACK_STATUS
        ).exists()

    @patch(
        "firetower.slack_app.handlers.backfill_incident.sync_incident_participants_from_slack"
    )
    @patch("firetower.slack_app.handlers.backfill_incident._slack_service")
    @patch(
        "firetower.slack_app.handlers.backfill_incident.get_or_create_user_from_slack_id"
    )
    @patch("firetower.incidents.serializers.on_incident_created")
    def test_status_rename_failure_posts_in_status_channel(
        self, mock_hook, mock_get_user, mock_slack_svc, mock_sync
    ):
        mock_get_user.return_value = self.user
        self._configure_slack(
            mock_slack_svc,
            f"{self.prefix}-d826bdfb-status",
            [
                {
                    "text": "<#C0STATUS> has been created for status updates.",
                    "bot_id": "B_FIRETOWER",
                }
            ],
        )
        mock_slack_svc.rename_channel.side_effect = lambda channel_id, name: (
            channel_id != "C0STATUS"
        )
        client = MagicMock()

        incident = self._submit(client)

        status_messages = [
            c.kwargs["text"]
            for c in client.chat_postMessage.call_args_list
            if c.kwargs.get("channel") == "C0STATUS"
        ]
        assert len(status_messages) == 1
        assert f"{incident.incident_number.lower()}-status" in status_messages[0]
        assert ExternalLink.objects.filter(
            incident=incident, type=ExternalLinkType.SLACK_STATUS
        ).exists()

    @patch(
        "firetower.slack_app.handlers.backfill_incident.sync_incident_participants_from_slack"
    )
    @patch("firetower.slack_app.handlers.backfill_incident._slack_service")
    @patch("firetower.slack_app.bolt.get_bolt_app")
    def test_retry_renames_linked_status_channel(
        self, mock_get_bolt_app, mock_slack_svc, mock_sync
    ):
        incident = Incident(
            title="Existing",
            severity=IncidentSeverity.P1,
            captain=self.user,
            reporter=self.user,
        )
        incident.save()
        expected_name = incident.incident_number.lower()
        ExternalLink.objects.create(
            incident=incident,
            type=ExternalLinkType.SLACK,
            url="https://T0000.slack.com/archives/C_TEST",
        )
        ExternalLink.objects.create(
            incident=incident,
            type=ExternalLinkType.SLACK_STATUS,
            url="https://T0000.slack.com/archives/C0STATUS",
        )
        self._configure_slack(mock_slack_svc, f"{self.prefix}-d826bdfb-status", [])
        mock_slack_svc.get_channel_info.side_effect = lambda channel_id: {
            "id": channel_id,
            "name": (
                expected_name
                if channel_id == "C_TEST"
                else f"{self.prefix}-d826bdfb-status"
            ),
            "is_private": False,
        }
        mock_slack_svc.parse_channel_id_from_url.return_value = "C0STATUS"

        handle_backfill_command(
            MagicMock(),
            {"channel_id": "C_TEST", "user_id": "U_TEST"},
            {"command": "/ft", "text": "backfill"},
            MagicMock(),
        )

        mock_slack_svc.rename_channel.assert_called_once_with(
            "C0STATUS", f"{expected_name}-status"
        )
        mock_slack_svc.get_channel_history.assert_not_called()
