import ast
from datetime import timedelta
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from django.contrib.auth.models import User
from django.utils import timezone
from django_q.models import Schedule
from pytest_django import Settings

from firetower.auth.models import ExternalProfile, ExternalProfileType
from firetower.incidents.hooks import (
    DEFAULT_STATUSPAGE_WARNING_BUFFER_MINUTES,
    _create_status_channel,
    _create_troubleshooting_doc,
    _invite_oncall_to_channel,
    _invite_oncall_users,
    _linear_issue_title,
    _page_if_needed,
    _resolve_linear_user_id,
    _schedule_statuspage_reminder,
    _sync_notion_metadata,
    build_channel_name,
    build_channel_topic,
    cancel_statuspage_followup_reminder,
    create_linear_parent_issue,
    on_captain_changed,
    on_incident_created,
    on_incident_updated,
    on_severity_changed,
    on_status_changed,
    on_status_channel_linked,
    on_status_channel_requested,
    on_title_changed,
    on_visibility_changed,
    page_for_channel,
    resolve_pages_for_incident,
    schedule_statuspage_followup_reminder,
)
from firetower.incidents.models import (
    ExternalLink,
    ExternalLinkType,
    Incident,
    IncidentSeverity,
    IncidentStatus,
    Tag,
    TagType,
)


@pytest.mark.django_db
class TestBuildChannelName:
    def test_format(self):
        incident = Incident.objects.create(
            title="Test",
            severity=IncidentSeverity.P1,
        )
        assert build_channel_name(incident) == incident.incident_number.lower()


@pytest.mark.django_db
class TestBuildChannelTopic:
    def test_format_with_captain_slack_profile(self):
        captain = User.objects.create_user(
            username="captain@example.com",
            email="captain@example.com",
            first_name="Jane",
            last_name="Doe",
        )
        ExternalProfile.objects.create(
            user=captain,
            type=ExternalProfileType.SLACK,
            external_id="U_CAPTAIN",
        )
        incident = Incident.objects.create(
            title="Database connection pool exhausted",
            severity=IncidentSeverity.P1,
            captain=captain,
        )
        topic = build_channel_topic(incident)
        assert topic.startswith("[P1] ")
        assert (
            f"|{incident.incident_number} Database connection pool exhausted>" in topic
        )
        assert "| IC: <@U_CAPTAIN>" in topic

    def test_format_with_captain_no_slack_profile(self):
        captain = User.objects.create_user(
            username="captain@example.com",
            email="captain@example.com",
            first_name="Jane",
            last_name="Doe",
        )
        incident = Incident.objects.create(
            title="Test Incident",
            severity=IncidentSeverity.P1,
            captain=captain,
        )
        topic = build_channel_topic(incident)
        assert "| IC: Jane Doe" in topic

    def test_format_without_captain(self):
        incident = Incident.objects.create(
            title="Test Incident",
            severity=IncidentSeverity.P2,
        )
        topic = build_channel_topic(incident)
        assert topic.startswith("[P2] ")
        assert f"|{incident.incident_number} Test Incident>" in topic
        assert "IC:" not in topic

    def test_long_title_is_truncated(self):
        long_title = "A" * 300
        incident = Incident.objects.create(
            title=long_title,
            severity=IncidentSeverity.P1,
        )
        topic = build_channel_topic(incident)
        assert len(topic) <= 250
        assert "\u2026" in topic

    def test_special_chars_in_title_do_not_exceed_max_length(self):
        # A title full of '&' chars: each expands to '&amp;' (5 chars).
        # Escaping must happen before truncation so the result stays within budget.
        long_title = "&" * 300
        incident = Incident.objects.create(
            title=long_title,
            severity=IncidentSeverity.P1,
        )
        topic = build_channel_topic(incident)
        assert len(topic) <= 250
        # The topic must be a well-formed Slack link — closing '>' must be present.
        assert ">" in topic


@pytest.mark.django_db
class TestOnIncidentCreated:
    def setup_method(self):
        self.captain = User.objects.create_user(
            username="captain@example.com",
            email="captain@example.com",
            first_name="Jane",
            last_name="Captain",
        )
        self.reporter = User.objects.create_user(
            username="reporter@example.com",
            email="reporter@example.com",
        )

    @patch("firetower.incidents.hooks._create_status_channel_for_context")
    @patch("firetower.incidents.hooks._invite_oncall_to_channel")
    @patch("firetower.incidents.hooks._page_if_needed")
    @patch("firetower.incidents.hooks._slack_service")
    def test_creates_channel_and_link(
        self,
        mock_slack: MagicMock,
        mock_page: MagicMock,
        mock_invite_oncall: MagicMock,
        mock_status_channel: MagicMock,
    ):
        mock_slack.create_channel.return_value = "C99999"
        mock_slack.build_channel_url.return_value = "https://slack.com/archives/C99999"

        incident = Incident.objects.create(
            title="Test Incident",
            severity=IncidentSeverity.P1,
            captain=self.captain,
            reporter=self.reporter,
        )

        on_incident_created(incident)

        mock_slack.create_channel.assert_called_once_with(
            incident.incident_number.lower(), is_private=False
        )
        link = ExternalLink.objects.get(incident=incident, type=ExternalLinkType.SLACK)
        assert link.url == "https://slack.com/archives/C99999"
        mock_slack.set_channel_topic.assert_called_once()
        mock_slack.add_bookmark.assert_called_once()
        mock_slack.post_message.assert_called()

    @patch("firetower.incidents.hooks._slack_service")
    def test_skips_if_slack_link_exists(self, mock_slack: MagicMock):
        incident = Incident.objects.create(
            title="Test Incident",
            severity=IncidentSeverity.P1,
            captain=self.captain,
        )
        ExternalLink.objects.create(
            incident=incident,
            type=ExternalLinkType.SLACK,
            url="https://slack.com/archives/C00000",
        )

        on_incident_created(incident)

        mock_slack.create_channel.assert_not_called()

    @patch("firetower.incidents.hooks._slack_service")
    def test_handles_create_channel_failure(self, mock_slack: MagicMock):
        mock_slack.create_channel.return_value = None

        incident = Incident.objects.create(
            title="Test Incident",
            severity=IncidentSeverity.P1,
        )

        on_incident_created(incident)

        assert not ExternalLink.objects.filter(
            incident=incident, type=ExternalLinkType.SLACK
        ).exists()

    @patch("firetower.incidents.hooks._create_status_channel_for_context")
    @patch("firetower.incidents.hooks._invite_oncall_to_channel")
    @patch("firetower.incidents.hooks._page_if_needed")
    @patch("firetower.incidents.hooks._slack_service")
    def test_invites_captain_with_slack_profile(
        self,
        mock_slack: MagicMock,
        mock_page: MagicMock,
        mock_invite_oncall: MagicMock,
        mock_status_channel: MagicMock,
        settings: Settings,
    ):
        settings.SLACK["AUTO_INVITE"] = {}
        mock_slack.create_channel.return_value = "C99999"
        mock_slack.build_channel_url.return_value = "https://slack.com/archives/C99999"

        ExternalProfile.objects.create(
            user=self.captain,
            type=ExternalProfileType.SLACK,
            external_id="U_CAPTAIN",
        )

        incident = Incident.objects.create(
            title="Test Incident",
            severity=IncidentSeverity.P1,
            captain=self.captain,
        )

        on_incident_created(incident)

        mock_slack.invite_to_channel.assert_called_once_with("C99999", ["U_CAPTAIN"])

    @patch("firetower.incidents.hooks._slack_service")
    def test_posts_to_feed_channel(self, mock_slack: MagicMock, settings: Settings):
        settings.SLACK["INCIDENT_FEED_CHANNEL_ID"] = "C_FEED"
        mock_slack.create_channel.return_value = "C99999"
        mock_slack.build_channel_url.return_value = "https://slack.com/archives/C99999"

        incident = Incident.objects.create(
            title="Test Incident",
            severity=IncidentSeverity.P1,
            captain=self.captain,
        )

        on_incident_created(incident)

        feed_calls = [
            c for c in mock_slack.post_message.call_args_list if c[0][0] == "C_FEED"
        ]
        assert len(feed_calls) == 1
        assert "P1" in feed_calls[0][0][1]

    @patch("firetower.incidents.hooks._slack_service")
    def test_private_incident_skips_feed_channel(
        self, mock_slack: MagicMock, settings: Settings
    ):
        settings.SLACK["INCIDENT_FEED_CHANNEL_ID"] = "C_FEED"
        mock_slack.create_channel.return_value = "C99999"
        mock_slack.build_channel_url.return_value = "https://slack.com/archives/C99999"

        incident = Incident.objects.create(
            title="Secret Incident",
            severity=IncidentSeverity.P1,
            is_private=True,
        )

        on_incident_created(incident)

        feed_calls = [
            c for c in mock_slack.post_message.call_args_list if c[0][0] == "C_FEED"
        ]
        assert len(feed_calls) == 0

    @patch("firetower.incidents.hooks._create_status_channel_for_context")
    @patch("firetower.incidents.hooks._invite_oncall_to_channel")
    @patch("firetower.incidents.hooks._page_if_needed")
    @patch("firetower.incidents.hooks._slack_service")
    def test_invites_wildcard_auto_invite_ids(
        self,
        mock_slack: MagicMock,
        mock_page: MagicMock,
        mock_invite_oncall: MagicMock,
        mock_status_channel: MagicMock,
        settings: Settings,
    ):
        settings.SLACK["AUTO_INVITE"] = {"*": ["U_SRE1", "U_SRE2"]}
        mock_slack.create_channel.return_value = "C99999"
        mock_slack.build_channel_url.return_value = "https://slack.com/archives/C99999"

        incident = Incident.objects.create(
            title="Test Incident",
            severity=IncidentSeverity.P1,
        )

        on_incident_created(incident)

        mock_slack.invite_to_channel.assert_called_once_with(
            "C99999", ["U_SRE1", "U_SRE2"]
        )

    @patch("firetower.incidents.hooks._create_status_channel_for_context")
    @patch("firetower.incidents.hooks._invite_oncall_to_channel")
    @patch("firetower.incidents.hooks._page_if_needed")
    @patch("firetower.incidents.hooks._slack_service")
    def test_private_incident_skips_auto_invite_ids(
        self,
        mock_slack: MagicMock,
        mock_page: MagicMock,
        mock_invite_oncall: MagicMock,
        mock_status_channel: MagicMock,
        settings: Settings,
    ):
        settings.SLACK["AUTO_INVITE"] = {"*": ["U_SRE1"], "snuba": ["U_SNUBA"]}
        mock_slack.create_channel.return_value = "C99999"
        mock_slack.build_channel_url.return_value = "https://slack.com/archives/C99999"

        ExternalProfile.objects.create(
            user=self.captain,
            type=ExternalProfileType.SLACK,
            external_id="U_CAPTAIN",
        )

        incident = Incident.objects.create(
            title="Private Incident",
            severity=IncidentSeverity.P1,
            captain=self.captain,
            is_private=True,
        )
        incident.affected_service_tags.add(
            Tag.objects.create(name="snuba", type=TagType.AFFECTED_SERVICE)
        )

        on_incident_created(incident)

        mock_slack.invite_to_channel.assert_called_once_with("C99999", ["U_CAPTAIN"])

    @patch("firetower.incidents.hooks._create_status_channel_for_context")
    @patch("firetower.incidents.hooks._invite_oncall_to_channel")
    @patch("firetower.incidents.hooks._page_if_needed")
    @patch("firetower.incidents.hooks._slack_service")
    def test_invites_auto_invite_ids_for_affected_services(
        self,
        mock_slack: MagicMock,
        mock_page: MagicMock,
        mock_invite_oncall: MagicMock,
        mock_status_channel: MagicMock,
        settings: Settings,
    ):
        settings.SLACK["AUTO_INVITE"] = {
            "*": ["U_SRE1"],
            "Snuba": ["U_SNUBA1", "U_SRE1"],
            "relay": ["U_RELAY"],
            "kafka": ["U_KAFKA"],
        }
        mock_slack.create_channel.return_value = "C99999"
        mock_slack.build_channel_url.return_value = "https://slack.com/archives/C99999"

        incident = Incident.objects.create(
            title="Test Incident",
            severity=IncidentSeverity.P1,
        )
        incident.affected_service_tags.add(
            Tag.objects.create(name="snuba", type=TagType.AFFECTED_SERVICE),
            Tag.objects.create(name="Relay", type=TagType.AFFECTED_SERVICE),
        )

        on_incident_created(incident)

        mock_slack.invite_to_channel.assert_called_once_with(
            "C99999", ["U_SRE1", "U_SNUBA1", "U_RELAY"]
        )
        ctx = mock_status_channel.call_args[0][0]
        assert ctx.affected_services == ["Relay", "snuba"]

    @patch("firetower.incidents.hooks._slack_service")
    def test_posts_guide_message(self, mock_slack: MagicMock, settings: Settings):
        settings.SLACK["INCIDENT_GUIDE_MESSAGE"] = "Here is the guide."
        mock_slack.create_channel.return_value = "C99999"
        mock_slack.build_channel_url.return_value = "https://slack.com/archives/C99999"

        incident = Incident.objects.create(
            title="Test Incident",
            severity=IncidentSeverity.P1,
        )

        on_incident_created(incident)

        first_message = mock_slack.post_message.call_args_list[0]
        assert first_message[0][0] == "C99999"
        assert first_message[0][1] == "Here is the guide."

    @patch("firetower.incidents.hooks._slack_service")
    def test_posts_description_when_present(self, mock_slack: MagicMock):
        mock_slack.create_channel.return_value = "C99999"
        mock_slack.build_channel_url.return_value = "https://slack.com/archives/C99999"

        incident = Incident.objects.create(
            title="Test Incident",
            severity=IncidentSeverity.P1,
            description="Something is broken",
        )

        on_incident_created(incident)

        desc_calls = [
            c
            for c in mock_slack.post_message.call_args_list
            if "Incident Description" in c[0][1]
        ]
        assert len(desc_calls) == 1
        assert "Something is broken" in desc_calls[0][0][1]

    @patch("firetower.incidents.hooks._slack_service")
    def test_posts_triage_bot_message_when_alert_url_provided(
        self, mock_slack: MagicMock, settings: Settings
    ):
        settings.SLACK["TRIAGE_BOT_USER_ID"] = "U_TRIAGE_BOT"
        settings.SLACK["TRIAGE_BOT_PROMPT"] = (
            "We've been alerted by {alert_url}, "
            "using Sentry, Datadog, and GoCD help triage this incident."
        )
        mock_slack.create_channel.return_value = "C99999"
        mock_slack.build_channel_url.return_value = "https://slack.com/archives/C99999"

        incident = Incident.objects.create(
            title="Test Incident",
            severity=IncidentSeverity.P1,
        )

        on_incident_created(incident, alert_url="https://sentry.io/issues/12345")

        triage_calls = [
            c
            for c in mock_slack.post_message.call_args_list
            if "<@U_TRIAGE_BOT>" in c[0][1]
        ]
        assert len(triage_calls) == 1
        assert "https://sentry.io/issues/12345" in triage_calls[0][0][1]
        assert "help triage this incident" in triage_calls[0][0][1]

    @patch("firetower.incidents.hooks._slack_service")
    def test_triage_bot_message_is_last_channel_message(
        self, mock_slack: MagicMock, settings: Settings
    ):
        settings.SLACK["TRIAGE_BOT_USER_ID"] = "U_TRIAGE_BOT"
        settings.SLACK["TRIAGE_BOT_PROMPT"] = "Alert: {alert_url}"
        settings.SLACK["INCIDENT_GUIDE_MESSAGE"] = "Guide"
        mock_slack.create_channel.return_value = "C99999"
        mock_slack.build_channel_url.return_value = "https://slack.com/archives/C99999"

        incident = Incident.objects.create(
            title="Test Incident",
            severity=IncidentSeverity.P1,
            description="Something is broken",
        )

        on_incident_created(incident, alert_url="https://sentry.io/issues/1")

        channel_messages = [
            c[0][1]
            for c in mock_slack.post_message.call_args_list
            if c[0][0] == "C99999"
        ]
        assert len(channel_messages) > 1
        assert channel_messages[-1].startswith("<@U_TRIAGE_BOT>")

    @patch("firetower.incidents.hooks._slack_service")
    def test_triage_bot_message_uses_custom_prompt(
        self, mock_slack: MagicMock, settings: Settings
    ):
        settings.SLACK["TRIAGE_BOT_USER_ID"] = "U_TRIAGE_BOT"
        settings.SLACK["TRIAGE_BOT_PROMPT"] = (
            "Alert fired: {alert_url} — please investigate."
        )
        mock_slack.create_channel.return_value = "C99999"
        mock_slack.build_channel_url.return_value = "https://slack.com/archives/C99999"

        incident = Incident.objects.create(
            title="Test Incident",
            severity=IncidentSeverity.P1,
        )

        on_incident_created(incident, alert_url="https://sentry.io/issues/99")

        triage_calls = [
            c
            for c in mock_slack.post_message.call_args_list
            if "<@U_TRIAGE_BOT>" in c[0][1]
        ]
        assert len(triage_calls) == 1
        assert (
            triage_calls[0][0][1]
            == "<@U_TRIAGE_BOT> Alert fired: https://sentry.io/issues/99 — please investigate."
        )

    @patch("firetower.incidents.hooks._slack_service")
    def test_no_triage_bot_message_without_alert_url(
        self, mock_slack: MagicMock, settings: Settings
    ):
        settings.SLACK["TRIAGE_BOT_USER_ID"] = "U_TRIAGE_BOT"
        settings.SLACK["TRIAGE_BOT_PROMPT"] = "Alert: {alert_url}"
        mock_slack.create_channel.return_value = "C99999"
        mock_slack.build_channel_url.return_value = "https://slack.com/archives/C99999"

        incident = Incident.objects.create(
            title="Test Incident",
            severity=IncidentSeverity.P1,
        )

        on_incident_created(incident)

        triage_calls = [
            c
            for c in mock_slack.post_message.call_args_list
            if "<@U_TRIAGE_BOT>" in c[0][1]
        ]
        assert len(triage_calls) == 0

    @patch("firetower.incidents.hooks._slack_service")
    def test_no_triage_bot_message_without_bot_user_id(
        self, mock_slack: MagicMock, settings: Settings
    ):
        settings.SLACK["TRIAGE_BOT_USER_ID"] = ""
        settings.SLACK["TRIAGE_BOT_PROMPT"] = "Alert: {alert_url}"
        mock_slack.create_channel.return_value = "C99999"
        mock_slack.build_channel_url.return_value = "https://slack.com/archives/C99999"

        incident = Incident.objects.create(
            title="Test Incident",
            severity=IncidentSeverity.P1,
        )

        on_incident_created(incident, alert_url="https://sentry.io/issues/12345")

        triage_calls = [
            c
            for c in mock_slack.post_message.call_args_list
            if "triage" in c[0][1].lower() or "Alert:" in c[0][1]
        ]
        assert len(triage_calls) == 0

    @patch("firetower.incidents.hooks._slack_service")
    def test_no_triage_bot_message_without_prompt(
        self, mock_slack: MagicMock, settings: Settings
    ):
        settings.SLACK["TRIAGE_BOT_USER_ID"] = "U_TRIAGE_BOT"
        settings.SLACK["TRIAGE_BOT_PROMPT"] = ""
        mock_slack.create_channel.return_value = "C99999"
        mock_slack.build_channel_url.return_value = "https://slack.com/archives/C99999"

        incident = Incident.objects.create(
            title="Test Incident",
            severity=IncidentSeverity.P1,
        )

        on_incident_created(incident, alert_url="https://sentry.io/issues/12345")

        triage_calls = [
            c
            for c in mock_slack.post_message.call_args_list
            if "<@U_TRIAGE_BOT>" in c[0][1]
        ]
        assert len(triage_calls) == 0

    @patch("firetower.incidents.hooks._slack_service")
    def test_triage_bot_invited_before_mention(
        self, mock_slack: MagicMock, settings: Settings
    ):
        settings.SLACK["TRIAGE_BOT_USER_ID"] = "U_TRIAGE_BOT"
        settings.SLACK["TRIAGE_BOT_PROMPT"] = "Alert: {alert_url}"
        mock_slack.create_channel.return_value = "C99999"
        mock_slack.build_channel_url.return_value = "https://slack.com/archives/C99999"

        incident = Incident.objects.create(
            title="Test Incident",
            severity=IncidentSeverity.P1,
        )

        on_incident_created(incident, alert_url="https://sentry.io/issues/1")

        invite_calls = mock_slack.invite_to_channel.call_args_list
        all_invited = [uid for call in invite_calls for uid in call[0][1]]
        assert "U_TRIAGE_BOT" in all_invited
        bot_call = [c for c in invite_calls if "U_TRIAGE_BOT" in c[0][1]]
        assert len(bot_call) == 1
        assert bot_call[0][0][1] == ["U_TRIAGE_BOT"]

    @patch("firetower.incidents.hooks._slack_service")
    def test_triage_bot_prompt_with_unknown_placeholder(
        self, mock_slack: MagicMock, settings: Settings
    ):
        settings.SLACK["TRIAGE_BOT_USER_ID"] = "U_TRIAGE_BOT"
        settings.SLACK["TRIAGE_BOT_PROMPT"] = "Alert: {alert_url} extra: {unknown}"
        mock_slack.create_channel.return_value = "C99999"
        mock_slack.build_channel_url.return_value = "https://slack.com/archives/C99999"

        incident = Incident.objects.create(
            title="Test Incident",
            severity=IncidentSeverity.P1,
        )

        on_incident_created(incident, alert_url="https://sentry.io/issues/1")

        triage_calls = [
            c
            for c in mock_slack.post_message.call_args_list
            if "<@U_TRIAGE_BOT>" in c[0][1]
        ]
        assert len(triage_calls) == 1
        msg = triage_calls[0][0][1]
        assert "https://sentry.io/issues/1" in msg
        assert "{unknown}" not in msg

    @patch("firetower.incidents.hooks._slack_service")
    def test_no_triage_bot_message_for_private_incident(
        self, mock_slack: MagicMock, settings: Settings
    ):
        settings.SLACK["TRIAGE_BOT_USER_ID"] = "U_TRIAGE_BOT"
        settings.SLACK["TRIAGE_BOT_PROMPT"] = "Alert: {alert_url}"
        mock_slack.create_channel.return_value = "C99999"
        mock_slack.build_channel_url.return_value = "https://slack.com/archives/C99999"

        incident = Incident.objects.create(
            title="Private Incident",
            severity=IncidentSeverity.P1,
            is_private=True,
        )

        on_incident_created(incident, alert_url="https://sentry.io/issues/1")

        triage_calls = [
            c
            for c in mock_slack.post_message.call_args_list
            if "<@U_TRIAGE_BOT>" in c[0][1]
        ]
        assert len(triage_calls) == 0

        invite_calls = mock_slack.invite_to_channel.call_args_list
        for call in invite_calls:
            assert "U_TRIAGE_BOT" not in call[0][1]

    @patch("firetower.incidents.hooks._slack_service")
    def test_posts_ic_in_channel_message(self, mock_slack: MagicMock):
        mock_slack.create_channel.return_value = "C99999"
        mock_slack.build_channel_url.return_value = "https://slack.com/archives/C99999"

        ExternalProfile.objects.create(
            user=self.captain,
            type=ExternalProfileType.SLACK,
            external_id="U_CAPTAIN",
        )

        incident = Incident.objects.create(
            title="Test Incident",
            severity=IncidentSeverity.P1,
            captain=self.captain,
        )

        on_incident_created(incident)

        info_calls = [
            c
            for c in mock_slack.post_message.call_args_list
            if c[0][0] == "C99999" and "Incident Captain:" in c[0][1]
        ]
        assert len(info_calls) == 1
        assert "Incident Captain: <@U_CAPTAIN>" in info_calls[0][0][1]


@pytest.mark.django_db
class TestOnStatusChanged:
    @patch("firetower.slack_app.handlers.dumpslack.trigger_slack_dump_async")
    @patch("firetower.incidents.hooks._slack_service")
    def test_posts_status_update_message(
        self, mock_slack: MagicMock, mock_dump_async: MagicMock
    ):
        mock_slack.parse_channel_id_from_url.return_value = "C12345"

        incident = Incident.objects.create(
            title="Test",
            severity=IncidentSeverity.P1,
            status=IncidentStatus.MITIGATED,
        )
        ExternalLink.objects.create(
            incident=incident,
            type=ExternalLinkType.SLACK,
            url="https://slack.com/archives/C12345",
        )

        on_status_changed(incident, IncidentStatus.ACTIVE)

        mock_slack.post_message.assert_called_once()
        assert "Active" in mock_slack.post_message.call_args[0][1]
        assert "Mitigated" in mock_slack.post_message.call_args[0][1]
        mock_slack.set_all_channel_topics.assert_not_called()

    @patch("firetower.incidents.hooks._slack_service")
    def test_noop_without_slack_link(self, mock_slack: MagicMock):
        incident = Incident.objects.create(
            title="Test",
            severity=IncidentSeverity.P1,
        )

        on_status_changed(incident, IncidentStatus.ACTIVE)

        mock_slack.post_message.assert_not_called()

    @pytest.mark.parametrize(
        "status",
        [IncidentStatus.MITIGATED, IncidentStatus.DONE, IncidentStatus.POSTMORTEM],
    )
    @patch("firetower.slack_app.handlers.dumpslack.trigger_slack_dump_async")
    @patch("firetower.slack_app.bolt.get_bolt_app")
    @patch("firetower.incidents.hooks._slack_service")
    def test_triggers_dump_on_resolved_statuses(
        self,
        mock_slack: MagicMock,
        mock_bolt: MagicMock,
        mock_dump_async: MagicMock,
        status: IncidentStatus,
    ):
        mock_slack.parse_channel_id_from_url.return_value = "C12345"
        mock_client = MagicMock()
        mock_bolt.return_value.client = mock_client

        incident = Incident.objects.create(
            title="Test",
            severity=IncidentSeverity.P1,
            status=status,
        )
        ExternalLink.objects.create(
            incident=incident,
            type=ExternalLinkType.SLACK,
            url="https://slack.com/archives/C12345",
        )

        on_status_changed(incident, IncidentStatus.ACTIVE)

        mock_dump_async.assert_called_once_with(mock_client, "C12345", incident)

    @patch("firetower.slack_app.handlers.dumpslack.trigger_slack_dump_async")
    @patch("firetower.incidents.hooks._slack_service")
    def test_does_not_trigger_dump_on_other_statuses(
        self, mock_slack: MagicMock, mock_dump_async: MagicMock
    ):
        mock_slack.parse_channel_id_from_url.return_value = "C12345"

        for status in (IncidentStatus.ACTIVE, IncidentStatus.CANCELED):
            incident = Incident.objects.create(
                title="Test",
                severity=IncidentSeverity.P1,
                status=status,
            )
            ExternalLink.objects.create(
                incident=incident,
                type=ExternalLinkType.SLACK,
                url="https://slack.com/archives/C12345",
            )
            on_status_changed(incident, IncidentStatus.ACTIVE)

        mock_dump_async.assert_not_called()

    @patch("firetower.slack_app.handlers.dumpslack.trigger_slack_dump_async")
    @patch("firetower.incidents.hooks._slack_service")
    def test_does_not_trigger_dump_without_slack_link(
        self, mock_slack: MagicMock, mock_dump_async: MagicMock
    ):
        mock_slack.parse_channel_id_from_url.return_value = None

        incident = Incident.objects.create(
            title="Test",
            severity=IncidentSeverity.P1,
            status=IncidentStatus.POSTMORTEM,
        )

        on_status_changed(incident, IncidentStatus.ACTIVE)

        mock_dump_async.assert_not_called()


@pytest.mark.django_db
class TestOnSeverityChanged:
    @patch("firetower.incidents.hooks._create_status_channel")
    @patch("firetower.incidents.hooks._invite_oncall_users")
    @patch("firetower.incidents.hooks._page_if_needed")
    @patch("firetower.incidents.hooks._slack_service")
    def test_posts_severity_update_message(
        self,
        mock_slack: MagicMock,
        mock_page: MagicMock,
        mock_invite_oncall: MagicMock,
        mock_status_channel: MagicMock,
    ):
        mock_slack.parse_channel_id_from_url.return_value = "C12345"

        incident = Incident.objects.create(
            title="Test",
            severity=IncidentSeverity.P0,
        )
        ExternalLink.objects.create(
            incident=incident,
            type=ExternalLinkType.SLACK,
            url="https://slack.com/archives/C12345",
        )

        on_severity_changed(incident, IncidentSeverity.P2)

        mock_slack.post_message.assert_called_once()
        assert "P2" in mock_slack.post_message.call_args[0][1]
        assert "P0" in mock_slack.post_message.call_args[0][1]
        mock_slack.set_all_channel_topics.assert_called_once()

    @patch("firetower.incidents.hooks._slack_service")
    def test_noop_without_slack_link(self, mock_slack: MagicMock):
        incident = Incident.objects.create(
            title="Test",
            severity=IncidentSeverity.P1,
        )

        on_severity_changed(incident, IncidentSeverity.P2)

        mock_slack.post_message.assert_not_called()


@pytest.mark.django_db
class TestOnTitleChanged:
    @patch("firetower.incidents.hooks._slack_service")
    def test_updates_topic(self, mock_slack: MagicMock):
        mock_slack.parse_channel_id_from_url.return_value = "C12345"

        incident = Incident.objects.create(
            title="Updated Title",
            severity=IncidentSeverity.P1,
        )
        ExternalLink.objects.create(
            incident=incident,
            type=ExternalLinkType.SLACK,
            url="https://slack.com/archives/C12345",
        )

        on_title_changed(incident)

        mock_slack.set_all_channel_topics.assert_called_once()

    @patch("firetower.incidents.hooks._slack_service")
    def test_noop_without_slack_link(self, mock_slack: MagicMock):
        incident = Incident.objects.create(
            title="Test",
            severity=IncidentSeverity.P1,
        )

        on_title_changed(incident)

        mock_slack.set_all_channel_topics.assert_not_called()


@pytest.mark.django_db
class TestOnStatusChannelLinked:
    def _make_incident(self) -> Incident:
        incident = Incident.objects.create(title="Test", severity=IncidentSeverity.P2)
        ExternalLink.objects.create(
            incident=incident,
            type=ExternalLinkType.SLACK,
            url="https://slack.com/archives/CMAIN",
        )
        ExternalLink.objects.create(
            incident=incident,
            type=ExternalLinkType.SLACK_STATUS,
            url="https://slack.com/archives/CSTATUS",
        )
        return incident

    @patch("firetower.incidents.hooks._slack_service")
    def test_sets_topic_on_status_channel(self, mock_slack: MagicMock):
        mock_slack.parse_channel_id_from_url.side_effect = lambda url: url.rsplit(
            "/", 1
        )[-1]
        mock_slack.set_channel_topic.return_value = True
        incident = self._make_incident()

        on_status_channel_linked(incident)

        mock_slack.set_channel_topic.assert_called_once_with(
            "CSTATUS", build_channel_topic(incident)
        )
        mock_slack.post_message.assert_not_called()

    @patch("firetower.incidents.hooks._slack_service")
    def test_asks_for_invite_when_status_channel_unreachable(
        self, mock_slack: MagicMock
    ):
        mock_slack.parse_channel_id_from_url.side_effect = lambda url: url.rsplit(
            "/", 1
        )[-1]
        mock_slack.set_channel_topic.return_value = False
        incident = self._make_incident()

        on_status_channel_linked(incident)

        mock_slack.post_message.assert_called_once()
        channel_id, message = mock_slack.post_message.call_args[0]
        assert channel_id == "CMAIN"
        assert "<#CSTATUS>" in message
        assert "/invite @Firetower" in message

    @patch("firetower.incidents.hooks._slack_service")
    def test_ignores_malformed_status_channel_id(self, mock_slack: MagicMock):
        mock_slack.parse_channel_id_from_url.return_value = "C123><!channel"
        incident = self._make_incident()

        on_status_channel_linked(incident)

        mock_slack.set_channel_topic.assert_not_called()
        mock_slack.post_message.assert_not_called()


@pytest.mark.django_db
class TestOnVisibilityChanged:
    @patch("firetower.incidents.hooks._slack_service")
    def test_posts_private_message_when_conversion_fails(self, mock_slack: MagicMock):
        mock_slack.parse_channel_id_from_url.return_value = "C12345"
        mock_slack.convert_channel_privacy.return_value = False

        incident = Incident.objects.create(
            title="Test",
            severity=IncidentSeverity.P1,
            is_private=True,
        )
        ExternalLink.objects.create(
            incident=incident,
            type=ExternalLinkType.SLACK,
            url="https://slack.com/archives/C12345",
        )
        mock_slack.get_channel_info.return_value = {
            "name": build_channel_name(incident)
        }

        on_visibility_changed(incident)

        mock_slack.convert_channel_privacy.assert_called_once_with("C12345", True)
        mock_slack.post_message.assert_called_once()
        msg = mock_slack.post_message.call_args[0][1]
        assert "private" in msg
        assert "Slack admin" in msg

    @patch("firetower.incidents.hooks._slack_service")
    def test_posts_public_message_when_conversion_fails(self, mock_slack: MagicMock):
        mock_slack.parse_channel_id_from_url.return_value = "C12345"
        mock_slack.convert_channel_privacy.return_value = False

        incident = Incident.objects.create(
            title="Test",
            severity=IncidentSeverity.P1,
            is_private=False,
        )
        ExternalLink.objects.create(
            incident=incident,
            type=ExternalLinkType.SLACK,
            url="https://slack.com/archives/C12345",
        )
        mock_slack.get_channel_info.return_value = {
            "name": build_channel_name(incident)
        }

        on_visibility_changed(incident)

        mock_slack.convert_channel_privacy.assert_called_once_with("C12345", False)
        mock_slack.post_message.assert_called_once()
        msg = mock_slack.post_message.call_args[0][1]
        assert "public" in msg
        assert "Slack admin" in msg

    @patch("firetower.incidents.hooks._slack_service")
    def test_posts_confirmation_message_when_conversion_succeeds(
        self, mock_slack: MagicMock
    ):
        mock_slack.parse_channel_id_from_url.return_value = "C12345"
        mock_slack.convert_channel_privacy.return_value = True

        incident = Incident.objects.create(
            title="Test",
            severity=IncidentSeverity.P1,
            is_private=False,
        )
        ExternalLink.objects.create(
            incident=incident,
            type=ExternalLinkType.SLACK,
            url="https://slack.com/archives/C12345",
        )
        mock_slack.get_channel_info.return_value = {
            "name": build_channel_name(incident)
        }

        on_visibility_changed(incident)

        mock_slack.convert_channel_privacy.assert_called_once_with("C12345", False)
        mock_slack.post_message.assert_called_once()
        msg = mock_slack.post_message.call_args[0][1]
        assert "public" in msg
        assert "Slack admin" not in msg

    @patch("firetower.incidents.hooks._slack_service")
    def test_skips_conversion_when_channel_name_does_not_match_incident(
        self, mock_slack: MagicMock
    ):
        """A spoofed/edited external link must not let a caller trigger the
        admin conversion API against an arbitrary channel."""
        mock_slack.parse_channel_id_from_url.return_value = "C12345"

        incident = Incident.objects.create(
            title="Test",
            severity=IncidentSeverity.P1,
            is_private=False,
        )
        ExternalLink.objects.create(
            incident=incident,
            type=ExternalLinkType.SLACK,
            url="https://slack.com/archives/C12345",
        )
        mock_slack.get_channel_info.return_value = {"name": "some-other-channel"}

        on_visibility_changed(incident)

        mock_slack.convert_channel_privacy.assert_not_called()
        mock_slack.post_message.assert_called_once()
        msg = mock_slack.post_message.call_args[0][1]
        assert "Slack admin" in msg

    @patch("firetower.incidents.hooks._slack_service")
    def test_noop_without_slack_link(self, mock_slack: MagicMock):
        incident = Incident.objects.create(
            title="Test",
            severity=IncidentSeverity.P1,
        )

        on_visibility_changed(incident)

        mock_slack.convert_channel_privacy.assert_not_called()
        mock_slack.post_message.assert_not_called()


@pytest.mark.django_db
class TestOnCaptainChanged:
    @patch("firetower.incidents.hooks._slack_service")
    def test_updates_topic_and_invites(self, mock_slack: MagicMock):
        mock_slack.parse_channel_id_from_url.return_value = "C12345"

        captain = User.objects.create_user(
            username="newcaptain@example.com",
            email="newcaptain@example.com",
            first_name="New",
            last_name="Captain",
        )
        ExternalProfile.objects.create(
            user=captain,
            type=ExternalProfileType.SLACK,
            external_id="U_NEW",
        )

        incident = Incident.objects.create(
            title="Test",
            severity=IncidentSeverity.P1,
            captain=captain,
        )
        ExternalLink.objects.create(
            incident=incident,
            type=ExternalLinkType.SLACK,
            url="https://slack.com/archives/C12345",
        )

        on_captain_changed(incident)

        mock_slack.set_all_channel_topics.assert_called_once()
        mock_slack.post_message.assert_called_once()
        assert "<@U_NEW>" in mock_slack.post_message.call_args[0][1]
        mock_slack.invite_to_channel.assert_called_once_with("C12345", ["U_NEW"])

    @patch("firetower.incidents.hooks._slack_service")
    def test_updates_topic_and_posts_name_when_no_slack_profile(
        self, mock_slack: MagicMock
    ):
        mock_slack.parse_channel_id_from_url.return_value = "C12345"

        captain = User.objects.create_user(
            username="newcaptain@example.com",
            email="newcaptain@example.com",
            first_name="New",
            last_name="Captain",
        )

        incident = Incident.objects.create(
            title="Test",
            severity=IncidentSeverity.P1,
            captain=captain,
        )
        ExternalLink.objects.create(
            incident=incident,
            type=ExternalLinkType.SLACK,
            url="https://slack.com/archives/C12345",
        )

        on_captain_changed(incident)

        mock_slack.set_all_channel_topics.assert_called_once()
        mock_slack.post_message.assert_called_once()
        assert "New Captain" in mock_slack.post_message.call_args[0][1]

    @patch("firetower.incidents.hooks._slack_service")
    def test_updates_topic_only_when_captain_cleared(self, mock_slack: MagicMock):
        mock_slack.parse_channel_id_from_url.return_value = "C12345"

        incident = Incident.objects.create(
            title="Test",
            severity=IncidentSeverity.P1,
            captain=None,
        )
        ExternalLink.objects.create(
            incident=incident,
            type=ExternalLinkType.SLACK,
            url="https://slack.com/archives/C12345",
        )

        on_captain_changed(incident)

        mock_slack.set_all_channel_topics.assert_called_once()
        mock_slack.post_message.assert_not_called()

    @patch("firetower.incidents.hooks._slack_service")
    def test_invites_captain_to_status_channel_for_high_severity(
        self, mock_slack: MagicMock
    ):
        mock_slack.parse_channel_id_from_url.side_effect = lambda url: (
            "C12345" if "C12345" in url else "CSTATUS"
        )

        captain = User.objects.create_user(
            username="newcaptain@example.com",
            email="newcaptain@example.com",
            first_name="New",
            last_name="Captain",
        )
        ExternalProfile.objects.create(
            user=captain,
            type=ExternalProfileType.SLACK,
            external_id="U_NEW",
        )

        incident = Incident.objects.create(
            title="Test",
            severity=IncidentSeverity.P1,
            captain=captain,
        )
        ExternalLink.objects.create(
            incident=incident,
            type=ExternalLinkType.SLACK,
            url="https://slack.com/archives/C12345",
        )
        ExternalLink.objects.create(
            incident=incident,
            type=ExternalLinkType.SLACK_STATUS,
            url="https://slack.com/archives/CSTATUS",
        )

        on_captain_changed(incident)

        assert mock_slack.invite_to_channel.call_count == 2
        mock_slack.invite_to_channel.assert_any_call("C12345", ["U_NEW"])
        mock_slack.invite_to_channel.assert_any_call("CSTATUS", ["U_NEW"])

    @patch("firetower.incidents.hooks._slack_service")
    def test_invites_captain_to_status_channel_for_low_severity(
        self, mock_slack: MagicMock
    ):
        mock_slack.parse_channel_id_from_url.side_effect = lambda url: (
            "C12345" if "C12345" in url else "CSTATUS"
        )

        captain = User.objects.create_user(
            username="newcaptain@example.com",
            email="newcaptain@example.com",
            first_name="New",
            last_name="Captain",
        )
        ExternalProfile.objects.create(
            user=captain,
            type=ExternalProfileType.SLACK,
            external_id="U_NEW",
        )

        incident = Incident.objects.create(
            title="Test",
            severity=IncidentSeverity.P3,
            captain=captain,
        )
        ExternalLink.objects.create(
            incident=incident,
            type=ExternalLinkType.SLACK,
            url="https://slack.com/archives/C12345",
        )
        ExternalLink.objects.create(
            incident=incident,
            type=ExternalLinkType.SLACK_STATUS,
            url="https://slack.com/archives/CSTATUS",
        )

        on_captain_changed(incident)

        assert mock_slack.invite_to_channel.call_count == 2
        mock_slack.invite_to_channel.assert_any_call("C12345", ["U_NEW"])
        mock_slack.invite_to_channel.assert_any_call("CSTATUS", ["U_NEW"])

    @patch("firetower.incidents.hooks._slack_service")
    def test_noop_without_slack_link(self, mock_slack: MagicMock):
        incident = Incident.objects.create(
            title="Test",
            severity=IncidentSeverity.P1,
        )

        on_captain_changed(incident)

        mock_slack.set_all_channel_topics.assert_not_called()


MOCK_PD_CONFIG = {
    "API_TOKEN": "test-token",
    "ESCALATION_POLICIES": {
        "IMOC": {
            "id": "PIMOC01",
            "integration_key": "imoc-integration-key",
        },
        "PROD_ENG": {
            "id": "PPE001",
            "integration_key": "prod-eng-integration-key",
        },
    },
}


@pytest.mark.django_db
class TestResolvePagesForIncident:
    @patch("firetower.incidents.hooks.PagerDutyService")
    def test_resolves_both_policies(self, mock_pd_cls: MagicMock, settings: Settings):
        settings.PAGERDUTY = MOCK_PD_CONFIG
        mock_pd = mock_pd_cls.return_value

        incident = Incident.objects.create(
            title="Major outage",
            severity=IncidentSeverity.P0,
        )

        resolve_pages_for_incident(incident)

        assert mock_pd.resolve_incident.call_count == 2
        imoc_call, pe_call = mock_pd.resolve_incident.call_args_list
        assert imoc_call == (
            (f"firetower-{incident.incident_number}-IMOC", "imoc-integration-key"),
        )
        assert pe_call == (
            (
                f"firetower-{incident.incident_number}-PROD_ENG",
                "prod-eng-integration-key",
            ),
        )

    @patch("firetower.incidents.hooks.PagerDutyService")
    def test_resolves_regardless_of_severity(
        self, mock_pd_cls: MagicMock, settings: Settings
    ):
        # We do not know which policies actually paged, so resolve is
        # unconditional and relies on PD treating unknown keys as a no-op.
        settings.PAGERDUTY = MOCK_PD_CONFIG
        mock_pd = mock_pd_cls.return_value

        incident = Incident.objects.create(
            title="Minor blip",
            severity=IncidentSeverity.P3,
        )

        resolve_pages_for_incident(incident)

        assert mock_pd.resolve_incident.call_count == 2

    @patch("firetower.incidents.hooks.PagerDutyService")
    def test_noop_when_pagerduty_unconfigured(
        self, mock_pd_cls: MagicMock, settings: Settings
    ):
        settings.PAGERDUTY = None

        incident = Incident.objects.create(
            title="Outage",
            severity=IncidentSeverity.P0,
        )

        resolve_pages_for_incident(incident)

        mock_pd_cls.assert_not_called()

    @patch("firetower.incidents.hooks.PagerDutyService")
    def test_skips_policies_without_integration_key(
        self, mock_pd_cls: MagicMock, settings: Settings
    ):
        settings.PAGERDUTY = {
            "API_TOKEN": "test-token",
            "ESCALATION_POLICIES": {
                "IMOC": {"id": "PIMOC01", "integration_key": "imoc-integration-key"},
                "PROD_ENG": {"id": "PPE001"},
            },
        }
        mock_pd = mock_pd_cls.return_value

        incident = Incident.objects.create(
            title="Outage",
            severity=IncidentSeverity.P0,
        )

        resolve_pages_for_incident(incident)

        assert mock_pd.resolve_incident.call_count == 1
        (call,) = mock_pd.resolve_incident.call_args_list
        assert call == (
            (f"firetower-{incident.incident_number}-IMOC", "imoc-integration-key"),
        )

    @patch("firetower.incidents.hooks.PagerDutyService")
    def test_pd_failure_does_not_raise(
        self, mock_pd_cls: MagicMock, settings: Settings
    ):
        settings.PAGERDUTY = MOCK_PD_CONFIG
        mock_pd = mock_pd_cls.return_value
        mock_pd.resolve_incident.side_effect = Exception("boom")

        incident = Incident.objects.create(
            title="Outage",
            severity=IncidentSeverity.P0,
        )

        # Should swallow per-policy errors and keep going.
        resolve_pages_for_incident(incident)

        assert mock_pd.resolve_incident.call_count == 2


@pytest.mark.django_db
class TestPageIfNeeded:
    @patch("firetower.incidents.hooks.PagerDutyService")
    def test_pages_both_policies_for_p0(
        self, mock_pd_cls: MagicMock, settings: Settings
    ):
        settings.PAGERDUTY = MOCK_PD_CONFIG
        settings.FIRETOWER_BASE_URL = "https://firetower.example.com"
        mock_pd = mock_pd_cls.return_value
        mock_pd.trigger_incident.return_value = True

        incident = Incident.objects.create(
            title="Major outage",
            severity=IncidentSeverity.P0,
        )

        _page_if_needed(incident)

        assert mock_pd.trigger_incident.call_count == 2

        imoc_call, pe_call = mock_pd.trigger_incident.call_args_list

        expected_imoc_summary = f"[IMOC] [P0] {incident.incident_number}: Major outage"
        expected_pe_summary = (
            f"[PE On-Call] [P0] {incident.incident_number}: Major outage"
        )
        expected_links = [
            {
                "href": f"https://firetower.example.com/{incident.incident_number}",
                "text": "View in Firetower",
            }
        ]

        assert imoc_call == (
            (
                expected_imoc_summary,
                f"firetower-{incident.incident_number}-IMOC",
                "imoc-integration-key",
            ),
            {"links": expected_links},
        )
        assert pe_call == (
            (
                expected_pe_summary,
                f"firetower-{incident.incident_number}-PROD_ENG",
                "prod-eng-integration-key",
            ),
            {"links": expected_links},
        )

    @patch("firetower.incidents.hooks.PagerDutyService")
    def test_pages_for_p1(self, mock_pd_cls: MagicMock, settings: Settings):
        settings.PAGERDUTY = MOCK_PD_CONFIG
        mock_pd = mock_pd_cls.return_value
        mock_pd.trigger_incident.return_value = True

        incident = Incident.objects.create(
            title="Service degradation",
            severity=IncidentSeverity.P1,
        )

        _page_if_needed(incident)

        assert mock_pd.trigger_incident.call_count == 2

    @patch("firetower.incidents.hooks.PagerDutyService")
    def test_dedup_keys_are_distinct_per_policy(
        self, mock_pd_cls: MagicMock, settings: Settings
    ):
        settings.PAGERDUTY = MOCK_PD_CONFIG
        mock_pd = mock_pd_cls.return_value

        incident = Incident.objects.create(
            title="Test",
            severity=IncidentSeverity.P0,
        )

        _page_if_needed(incident)

        dedup_keys = [call[0][1] for call in mock_pd.trigger_incident.call_args_list]
        assert dedup_keys == [
            f"firetower-{incident.incident_number}-IMOC",
            f"firetower-{incident.incident_number}-PROD_ENG",
        ]

    @patch("firetower.incidents.hooks.PagerDutyService")
    def test_skips_for_p2(self, mock_pd_cls: MagicMock, settings: Settings):
        settings.PAGERDUTY = MOCK_PD_CONFIG

        incident = Incident.objects.create(
            title="Minor issue",
            severity=IncidentSeverity.P2,
        )

        _page_if_needed(incident)

        mock_pd_cls.assert_not_called()

    @patch("firetower.incidents.hooks.PagerDutyService")
    def test_skips_when_pagerduty_not_configured(
        self, mock_pd_cls: MagicMock, settings: Settings
    ):
        settings.PAGERDUTY = None

        incident = Incident.objects.create(
            title="Test",
            severity=IncidentSeverity.P0,
        )

        _page_if_needed(incident)

        mock_pd_cls.assert_not_called()

    def test_skips_when_no_policies_configured(self, settings: Settings):
        settings.PAGERDUTY = {
            "API_TOKEN": "test-token",
            "ESCALATION_POLICIES": {},
        }

        incident = Incident.objects.create(
            title="Test",
            severity=IncidentSeverity.P0,
        )

        _page_if_needed(incident)

    @patch("firetower.incidents.hooks.PagerDutyService")
    def test_skips_policy_without_integration_key(
        self, mock_pd_cls: MagicMock, settings: Settings
    ):
        settings.PAGERDUTY = {
            "API_TOKEN": "test-token",
            "ESCALATION_POLICIES": {
                "IMOC": {"id": "PIMOC01", "integration_key": None},
                "PROD_ENG": {"id": "PPE001", "integration_key": "prod-eng-key"},
            },
        }
        mock_pd = mock_pd_cls.return_value

        incident = Incident.objects.create(
            title="Test",
            severity=IncidentSeverity.P0,
        )

        _page_if_needed(incident)

        mock_pd.trigger_incident.assert_called_once()
        assert "PROD_ENG" in mock_pd.trigger_incident.call_args[0][1]

    @patch("firetower.incidents.hooks.PagerDutyService")
    def test_private_incident_does_not_page(
        self, mock_pd_cls: MagicMock, settings: Settings
    ):
        settings.PAGERDUTY = MOCK_PD_CONFIG
        settings.FIRETOWER_BASE_URL = "https://firetower.example.com"

        incident = Incident.objects.create(
            title="Sensitive issue",
            severity=IncidentSeverity.P0,
            is_private=True,
        )

        result = _page_if_needed(incident)

        mock_pd_cls.assert_not_called()
        assert result == set()

    @patch("firetower.incidents.hooks.PagerDutyService")
    def test_skip_paging_does_not_page(
        self, mock_pd_cls: MagicMock, settings: Settings
    ):
        settings.PAGERDUTY = MOCK_PD_CONFIG
        settings.FIRETOWER_BASE_URL = "https://firetower.example.com"

        incident = Incident.objects.create(
            title="Self-handled outage",
            severity=IncidentSeverity.P0,
        )

        result = _page_if_needed(incident, skip_paging=True)

        mock_pd_cls.assert_not_called()
        assert result == set()

    @patch("firetower.incidents.hooks.PagerDutyService")
    def test_pages_only_configured_policies(
        self, mock_pd_cls: MagicMock, settings: Settings
    ):
        settings.PAGERDUTY = {
            "API_TOKEN": "test-token",
            "ESCALATION_POLICIES": {
                "IMOC": {"id": "PIMOC01", "integration_key": "imoc-key"},
            },
        }
        mock_pd = mock_pd_cls.return_value

        incident = Incident.objects.create(
            title="Test",
            severity=IncidentSeverity.P0,
        )

        _page_if_needed(incident)

        mock_pd.trigger_incident.assert_called_once()
        assert "IMOC" in mock_pd.trigger_incident.call_args[0][1]


class TestPageForChannelReturnValue:
    @patch("firetower.incidents.hooks.PagerDutyService")
    def test_returns_paged_policy_names(
        self, mock_pd_cls: MagicMock, settings: Settings
    ):
        settings.PAGERDUTY = MOCK_PD_CONFIG
        mock_pd = mock_pd_cls.return_value
        mock_pd.trigger_incident.return_value = True
        mock_slack = MagicMock()

        result = page_for_channel(
            IncidentSeverity.P0,
            "INC-100",
            "Major outage",
            mock_slack,
            channel_id="C12345",
        )

        assert result == {"IMOC", "PROD_ENG"}

    @patch("firetower.incidents.hooks.PagerDutyService")
    def test_returns_empty_set_on_failure(
        self, mock_pd_cls: MagicMock, settings: Settings
    ):
        settings.PAGERDUTY = MOCK_PD_CONFIG
        mock_pd = mock_pd_cls.return_value
        mock_pd.trigger_incident.return_value = False
        mock_slack = MagicMock()

        result = page_for_channel(
            IncidentSeverity.P0,
            "INC-100",
            "Major outage",
            mock_slack,
            channel_id="C12345",
        )

        assert result == set()

    @patch("firetower.incidents.hooks.PagerDutyService")
    def test_returns_partial_set_on_mixed_results(
        self, mock_pd_cls: MagicMock, settings: Settings
    ):
        settings.PAGERDUTY = MOCK_PD_CONFIG
        mock_pd = mock_pd_cls.return_value
        mock_pd.trigger_incident.side_effect = [True, False]
        mock_slack = MagicMock()

        result = page_for_channel(
            IncidentSeverity.P0,
            "INC-100",
            "Major outage",
            mock_slack,
            channel_id="C12345",
        )

        assert result == {"IMOC"}

    @patch("firetower.incidents.hooks.PagerDutyService")
    def test_returns_empty_set_when_skip_paging(
        self, mock_pd_cls: MagicMock, settings: Settings
    ):
        settings.PAGERDUTY = MOCK_PD_CONFIG
        mock_slack = MagicMock()

        result = page_for_channel(
            IncidentSeverity.P0,
            "INC-100",
            "Self-handled outage",
            mock_slack,
            channel_id="C12345",
            skip_paging=True,
        )

        assert result == set()
        mock_pd_cls.assert_not_called()

    @patch("firetower.incidents.hooks.PagerDutyService")
    def test_returns_empty_set_for_non_pageable_severity(
        self, mock_pd_cls: MagicMock, settings: Settings
    ):
        settings.PAGERDUTY = MOCK_PD_CONFIG
        mock_slack = MagicMock()

        result = page_for_channel(
            IncidentSeverity.P3,
            "INC-100",
            "Minor issue",
            mock_slack,
        )

        assert result == set()
        mock_pd_cls.assert_not_called()


@pytest.mark.django_db
class TestOnIncidentCreatedPagerDuty:
    @patch("firetower.incidents.hooks._page_if_needed")
    @patch("firetower.incidents.hooks._slack_service")
    def test_pages_high_sev_on_p0_creation(
        self, mock_slack: MagicMock, mock_page: MagicMock
    ):
        mock_slack.create_channel.return_value = "C99999"
        mock_slack.build_channel_url.return_value = "https://slack.com/archives/C99999"

        incident = Incident.objects.create(
            title="Major outage",
            severity=IncidentSeverity.P0,
        )

        on_incident_created(incident)

        mock_page.assert_called_once_with(
            incident, channel_id="C99999", skip_paging=False
        )

    @patch("firetower.incidents.hooks._page_if_needed")
    @patch("firetower.incidents.hooks._slack_service")
    def test_passes_skip_paging_to_page_if_needed(
        self, mock_slack: MagicMock, mock_page: MagicMock
    ):
        mock_slack.create_channel.return_value = "C99999"
        mock_slack.build_channel_url.return_value = "https://slack.com/archives/C99999"

        incident = Incident.objects.create(
            title="Self-handled outage",
            severity=IncidentSeverity.P0,
        )

        on_incident_created(incident, skip_paging=True)

        mock_page.assert_called_once_with(
            incident, channel_id="C99999", skip_paging=True
        )

    @patch("firetower.incidents.hooks._page_if_needed")
    @patch("firetower.incidents.hooks._slack_service")
    def test_calls_page_regardless_of_severity(
        self, mock_slack: MagicMock, mock_page: MagicMock
    ):
        mock_slack.create_channel.return_value = "C99999"
        mock_slack.build_channel_url.return_value = "https://slack.com/archives/C99999"

        incident = Incident.objects.create(
            title="Minor issue",
            severity=IncidentSeverity.P3,
        )

        on_incident_created(incident)

        mock_page.assert_called_once_with(
            incident, channel_id="C99999", skip_paging=False
        )

    @patch("firetower.incidents.hooks._create_status_channel_for_context")
    @patch("firetower.incidents.hooks._invite_oncall_to_channel")
    @patch("firetower.incidents.hooks._page_if_needed")
    @patch("firetower.incidents.hooks._slack_service")
    def test_pages_before_inviting_oncall_and_creating_status_channel(
        self,
        mock_slack: MagicMock,
        mock_page: MagicMock,
        mock_invite: MagicMock,
        mock_create_status: MagicMock,
    ):
        mock_slack.create_channel.return_value = "C99999"
        mock_slack.build_channel_url.return_value = "https://slack.com/archives/C99999"

        parent = MagicMock()
        parent.attach_mock(mock_page, "page")
        parent.attach_mock(mock_invite, "invite")
        parent.attach_mock(mock_create_status, "create_status")

        incident = Incident.objects.create(
            title="Major outage",
            severity=IncidentSeverity.P0,
        )

        on_incident_created(incident)

        called_names = [c[0] for c in parent.mock_calls]
        assert "page" in called_names
        assert "invite" in called_names
        assert "create_status" in called_names
        assert called_names.index("page") < called_names.index("invite")
        assert called_names.index("page") < called_names.index("create_status")


@pytest.mark.django_db
class TestOnSeverityChangedPagerDuty:
    @patch("firetower.incidents.hooks._page_if_needed")
    @patch("firetower.incidents.hooks._slack_service")
    def test_pages_high_sev_on_upgrade_to_p0(
        self, mock_slack: MagicMock, mock_page: MagicMock
    ):
        mock_slack.parse_channel_id_from_url.return_value = "C12345"

        incident = Incident.objects.create(
            title="Escalating issue",
            severity=IncidentSeverity.P0,
        )
        ExternalLink.objects.create(
            incident=incident,
            type=ExternalLinkType.SLACK,
            url="https://slack.com/archives/C12345",
        )

        on_severity_changed(incident, IncidentSeverity.P2)

        mock_page.assert_called_once_with(incident, channel_id="C12345")

    @patch("firetower.incidents.hooks._page_if_needed")
    @patch("firetower.incidents.hooks._slack_service")
    def test_pages_high_sev_on_upgrade_to_p1(
        self, mock_slack: MagicMock, mock_page: MagicMock
    ):
        mock_slack.parse_channel_id_from_url.return_value = "C12345"

        incident = Incident.objects.create(
            title="Escalating issue",
            severity=IncidentSeverity.P1,
        )
        ExternalLink.objects.create(
            incident=incident,
            type=ExternalLinkType.SLACK,
            url="https://slack.com/archives/C12345",
        )

        on_severity_changed(incident, IncidentSeverity.P3)

        mock_page.assert_called_once_with(incident, channel_id="C12345")

    @patch("firetower.incidents.hooks._page_if_needed")
    @patch("firetower.incidents.hooks._slack_service")
    def test_does_not_page_on_p1_to_p0(
        self, mock_slack: MagicMock, mock_page: MagicMock
    ):
        mock_slack.parse_channel_id_from_url.return_value = "C12345"

        incident = Incident.objects.create(
            title="Already paged",
            severity=IncidentSeverity.P0,
        )
        ExternalLink.objects.create(
            incident=incident,
            type=ExternalLinkType.SLACK,
            url="https://slack.com/archives/C12345",
        )

        on_severity_changed(incident, IncidentSeverity.P1)

        mock_page.assert_not_called()

    @patch("firetower.incidents.hooks._page_if_needed")
    @patch("firetower.incidents.hooks._slack_service")
    def test_does_not_page_on_downgrade(
        self, mock_slack: MagicMock, mock_page: MagicMock
    ):
        mock_slack.parse_channel_id_from_url.return_value = "C12345"

        incident = Incident.objects.create(
            title="Downgraded",
            severity=IncidentSeverity.P3,
        )
        ExternalLink.objects.create(
            incident=incident,
            type=ExternalLinkType.SLACK,
            url="https://slack.com/archives/C12345",
        )

        on_severity_changed(incident, IncidentSeverity.P1)

        mock_page.assert_not_called()

    @patch("firetower.incidents.hooks._invite_oncall_users")
    @patch("firetower.incidents.hooks._page_if_needed")
    @patch("firetower.incidents.hooks._slack_service")
    def test_invites_oncall_users_on_severity_upgrade_to_p0(
        self, mock_slack: MagicMock, mock_page: MagicMock, mock_invite_oncall: MagicMock
    ):
        mock_slack.parse_channel_id_from_url.return_value = "C12345"

        incident = Incident.objects.create(
            title="Escalating issue",
            severity=IncidentSeverity.P0,
        )
        ExternalLink.objects.create(
            incident=incident,
            type=ExternalLinkType.SLACK,
            url="https://slack.com/archives/C12345",
        )

        on_severity_changed(incident, IncidentSeverity.P2)

        mock_invite_oncall.assert_called_once_with(
            incident, "C12345", paged_policies=mock_page.return_value
        )

    @patch("firetower.incidents.hooks._invite_oncall_users")
    @patch("firetower.incidents.hooks._page_if_needed")
    @patch("firetower.incidents.hooks._slack_service")
    def test_does_not_invite_oncall_on_downgrade(
        self, mock_slack: MagicMock, mock_page: MagicMock, mock_invite_oncall: MagicMock
    ):
        mock_slack.parse_channel_id_from_url.return_value = "C12345"

        incident = Incident.objects.create(
            title="Downgraded",
            severity=IncidentSeverity.P3,
        )
        ExternalLink.objects.create(
            incident=incident,
            type=ExternalLinkType.SLACK,
            url="https://slack.com/archives/C12345",
        )

        on_severity_changed(incident, IncidentSeverity.P1)

        mock_invite_oncall.assert_not_called()

    @patch("firetower.incidents.hooks._invite_oncall_users")
    @patch("firetower.incidents.hooks._page_if_needed")
    @patch("firetower.incidents.hooks._slack_service")
    def test_does_not_invite_oncall_on_p1_to_p0(
        self, mock_slack: MagicMock, mock_page: MagicMock, mock_invite_oncall: MagicMock
    ):
        mock_slack.parse_channel_id_from_url.return_value = "C12345"

        incident = Incident.objects.create(
            title="Already paged",
            severity=IncidentSeverity.P0,
        )
        ExternalLink.objects.create(
            incident=incident,
            type=ExternalLinkType.SLACK,
            url="https://slack.com/archives/C12345",
        )

        on_severity_changed(incident, IncidentSeverity.P1)

        mock_invite_oncall.assert_not_called()


@pytest.mark.django_db
class TestInviteOncallUsers:
    @patch("firetower.incidents.hooks._slack_service")
    @patch("firetower.incidents.hooks.PagerDutyService")
    def test_invites_from_both_policies(
        self, mock_pd_cls: MagicMock, mock_slack: MagicMock, settings: Settings
    ):
        settings.PAGERDUTY = MOCK_PD_CONFIG
        mock_pd = mock_pd_cls.return_value
        mock_pd.get_oncall_users.side_effect = [
            [{"email": "imoc@example.com", "escalation_level": 1}],
            [
                {"email": "primary@example.com", "escalation_level": 1},
                {"email": "secondary@example.com", "escalation_level": 2},
            ],
        ]
        mock_slack.get_user_profile_by_email.side_effect = [
            {"slack_user_id": "U_IMOC"},
            {"slack_user_id": "U_PRIMARY"},
            {"slack_user_id": "U_SECONDARY"},
        ]

        incident = Incident.objects.create(
            title="Major outage",
            severity=IncidentSeverity.P0,
        )

        _invite_oncall_users(incident, "C99999")

        assert mock_pd.get_oncall_users.call_count == 2
        mock_pd.get_oncall_users.assert_any_call("PIMOC01")
        mock_pd.get_oncall_users.assert_any_call("PPE001")
        mock_slack.invite_to_channel.assert_called_once_with(
            "C99999", ["U_IMOC", "U_PRIMARY", "U_SECONDARY"]
        )

        mock_slack.post_message.assert_called_once()
        message = mock_slack.post_message.call_args[0][1]
        assert "On-Call Incident Manager: <@U_IMOC>" in message
        assert "On-Call Prod Eng (Primary): <@U_PRIMARY>" in message
        assert "On-Call Prod Eng (Secondary): <@U_SECONDARY>" in message

    @patch("firetower.incidents.hooks._slack_service")
    @patch("firetower.incidents.hooks.PagerDutyService")
    def test_private_incident_skips_oncall_invite(
        self, mock_pd_cls: MagicMock, mock_slack: MagicMock, settings: Settings
    ):
        settings.PAGERDUTY = MOCK_PD_CONFIG

        incident = Incident.objects.create(
            title="Sensitive issue",
            severity=IncidentSeverity.P0,
            is_private=True,
        )

        _invite_oncall_users(incident, "C99999")

        mock_pd_cls.assert_not_called()
        mock_slack.invite_to_channel.assert_not_called()
        mock_slack.post_message.assert_not_called()

    @patch("firetower.incidents.hooks._slack_service")
    @patch("firetower.incidents.hooks.PagerDutyService")
    def test_skip_paging_skips_oncall_invite(
        self, mock_pd_cls: MagicMock, mock_slack: MagicMock, settings: Settings
    ):
        settings.PAGERDUTY = MOCK_PD_CONFIG

        _invite_oncall_to_channel(
            IncidentSeverity.P0,
            "C99999",
            mock_slack,
            skip_paging=True,
        )

        mock_pd_cls.assert_not_called()
        mock_slack.invite_to_channel.assert_not_called()
        mock_slack.post_message.assert_not_called()

    @patch("firetower.incidents.hooks._slack_service")
    @patch("firetower.incidents.hooks.PagerDutyService")
    def test_imoc_excludes_oncalls_above_max_level(
        self, mock_pd_cls: MagicMock, mock_slack: MagicMock, settings: Settings
    ):
        settings.PAGERDUTY = {
            "API_TOKEN": "test-token",
            "ESCALATION_POLICIES": {
                "IMOC": {"id": "PIMOC01"},
            },
        }
        mock_pd = mock_pd_cls.return_value
        mock_pd.get_oncall_users.return_value = [
            {"email": "imoc_l1@example.com", "escalation_level": 1},
            {"email": "imoc_l2@example.com", "escalation_level": 2},
            {"email": "imoc_l3@example.com", "escalation_level": 3},
            {"email": "imoc_l4@example.com", "escalation_level": 4},
        ]
        mock_slack.get_user_profile_by_email.return_value = {"slack_user_id": "U_L1"}

        incident = Incident.objects.create(
            title="Test",
            severity=IncidentSeverity.P0,
        )

        _invite_oncall_users(incident, "C99999")

        mock_slack.get_user_profile_by_email.assert_called_once_with(
            "imoc_l1@example.com"
        )
        mock_slack.invite_to_channel.assert_called_once_with("C99999", ["U_L1"])
        message = mock_slack.post_message.call_args[0][1]
        assert message == "On-Call Incident Manager: <@U_L1>"

    @patch("firetower.incidents.hooks._slack_service")
    @patch("firetower.incidents.hooks.PagerDutyService")
    def test_prod_eng_excludes_oncalls_above_max_level(
        self, mock_pd_cls: MagicMock, mock_slack: MagicMock, settings: Settings
    ):
        settings.PAGERDUTY = {
            "API_TOKEN": "test-token",
            "ESCALATION_POLICIES": {
                "PROD_ENG": {"id": "PPE001"},
            },
        }
        mock_pd = mock_pd_cls.return_value
        mock_pd.get_oncall_users.return_value = [
            {"email": "pe_l1@example.com", "escalation_level": 1},
            {"email": "pe_l2@example.com", "escalation_level": 2},
            {"email": "pe_l3@example.com", "escalation_level": 3},
            {"email": "pe_l4@example.com", "escalation_level": 4},
        ]
        mock_slack.get_user_profile_by_email.side_effect = [
            {"slack_user_id": "U_PE_L1"},
            {"slack_user_id": "U_PE_L2"},
        ]

        incident = Incident.objects.create(
            title="Test",
            severity=IncidentSeverity.P0,
        )

        _invite_oncall_users(incident, "C99999")

        assert mock_slack.get_user_profile_by_email.call_count == 2
        mock_slack.get_user_profile_by_email.assert_any_call("pe_l1@example.com")
        mock_slack.get_user_profile_by_email.assert_any_call("pe_l2@example.com")
        mock_slack.invite_to_channel.assert_called_once_with(
            "C99999", ["U_PE_L1", "U_PE_L2"]
        )
        message = mock_slack.post_message.call_args[0][1]
        assert "U_PE_L1" in message
        assert "U_PE_L2" in message
        assert "L3" not in message
        assert "L4" not in message

    @patch("firetower.incidents.hooks._slack_service")
    @patch("firetower.incidents.hooks.PagerDutyService")
    def test_imoc_label_ignores_escalation_level(
        self, mock_pd_cls: MagicMock, mock_slack: MagicMock, settings: Settings
    ):
        settings.PAGERDUTY = {
            "API_TOKEN": "test-token",
            "ESCALATION_POLICIES": {
                "IMOC": {"id": "PIMOC01"},
            },
        }
        mock_pd = mock_pd_cls.return_value
        mock_pd.get_oncall_users.return_value = [
            {"email": "imoc1@example.com", "escalation_level": 1},
            {"email": "imoc2@example.com", "escalation_level": 1},
        ]
        mock_slack.get_user_profile_by_email.side_effect = [
            {"slack_user_id": "U_IMOC1"},
            {"slack_user_id": "U_IMOC2"},
        ]

        incident = Incident.objects.create(
            title="Test",
            severity=IncidentSeverity.P0,
        )

        _invite_oncall_users(incident, "C99999")

        message = mock_slack.post_message.call_args[0][1]
        assert message == (
            "On-Call Incident Manager: <@U_IMOC1>\nOn-Call Incident Manager: <@U_IMOC2>"
        )

    @patch("firetower.incidents.hooks._slack_service")
    @patch("firetower.incidents.hooks.PagerDutyService")
    def test_invites_oncall_users_p1(
        self, mock_pd_cls: MagicMock, mock_slack: MagicMock, settings: Settings
    ):
        settings.PAGERDUTY = MOCK_PD_CONFIG
        mock_pd = mock_pd_cls.return_value
        mock_pd.get_oncall_users.side_effect = [
            [{"email": "imoc@example.com", "escalation_level": 1}],
            [],
        ]
        mock_slack.get_user_profile_by_email.return_value = {"slack_user_id": "U_IMOC"}

        incident = Incident.objects.create(
            title="Service degradation",
            severity=IncidentSeverity.P1,
        )

        _invite_oncall_users(incident, "C99999")

        assert mock_pd.get_oncall_users.call_count == 2
        mock_slack.invite_to_channel.assert_called_once_with("C99999", ["U_IMOC"])

    @patch("firetower.incidents.hooks._slack_service")
    @patch("firetower.incidents.hooks.PagerDutyService")
    def test_skips_for_p2(
        self, mock_pd_cls: MagicMock, mock_slack: MagicMock, settings: Settings
    ):
        settings.PAGERDUTY = MOCK_PD_CONFIG

        incident = Incident.objects.create(
            title="Minor issue",
            severity=IncidentSeverity.P2,
        )

        _invite_oncall_users(incident, "C99999")

        mock_pd_cls.assert_not_called()
        mock_slack.get_user_profile_by_email.assert_not_called()

    @patch("firetower.incidents.hooks._slack_service")
    @patch("firetower.incidents.hooks.PagerDutyService")
    def test_skips_when_pd_not_configured(
        self, mock_pd_cls: MagicMock, mock_slack: MagicMock, settings: Settings
    ):
        settings.PAGERDUTY = None

        incident = Incident.objects.create(
            title="Test",
            severity=IncidentSeverity.P0,
        )

        _invite_oncall_users(incident, "C99999")

        mock_pd_cls.assert_not_called()

    @patch("firetower.incidents.hooks._slack_service")
    @patch("firetower.incidents.hooks.PagerDutyService")
    def test_skips_when_no_api_token(
        self, mock_pd_cls: MagicMock, mock_slack: MagicMock, settings: Settings
    ):
        settings.PAGERDUTY = {
            "API_TOKEN": "",
            "ESCALATION_POLICIES": {
                "IMOC": {"id": "PIMOC01"},
            },
        }

        incident = Incident.objects.create(
            title="Test",
            severity=IncidentSeverity.P0,
        )

        _invite_oncall_users(incident, "C99999")

        mock_pd_cls.assert_not_called()

    @patch("firetower.incidents.hooks._slack_service")
    @patch("firetower.incidents.hooks.PagerDutyService")
    def test_skips_user_not_found_in_slack(
        self, mock_pd_cls: MagicMock, mock_slack: MagicMock, settings: Settings
    ):
        settings.PAGERDUTY = {
            "API_TOKEN": "test-token",
            "ESCALATION_POLICIES": {
                "IMOC": {"id": "PIMOC01"},
            },
        }
        mock_pd = mock_pd_cls.return_value
        mock_pd.get_oncall_users.return_value = [
            {"email": "ghost@example.com", "escalation_level": 1},
            {"email": "exists@example.com", "escalation_level": 1},
        ]
        mock_slack.get_user_profile_by_email.side_effect = [
            None,
            {"slack_user_id": "U_EXISTS"},
        ]

        incident = Incident.objects.create(
            title="Test",
            severity=IncidentSeverity.P0,
        )

        _invite_oncall_users(incident, "C99999")

        mock_slack.invite_to_channel.assert_called_once_with("C99999", ["U_EXISTS"])
        message = mock_slack.post_message.call_args[0][1]
        assert "U_EXISTS" in message
        assert "ghost" not in message

    @patch("firetower.incidents.hooks._slack_service")
    @patch("firetower.incidents.hooks.PagerDutyService")
    def test_invite_failure_does_not_block_others(
        self, mock_pd_cls: MagicMock, mock_slack: MagicMock, settings: Settings
    ):
        settings.PAGERDUTY = {
            "API_TOKEN": "test-token",
            "ESCALATION_POLICIES": {
                "IMOC": {"id": "PIMOC01"},
            },
        }
        mock_pd = mock_pd_cls.return_value
        mock_pd.get_oncall_users.return_value = [
            {"email": "user1@example.com", "escalation_level": 1},
            {"email": "user2@example.com", "escalation_level": 1},
        ]
        mock_slack.get_user_profile_by_email.side_effect = [
            {"slack_user_id": "U_USER1"},
            {"slack_user_id": "U_USER2"},
        ]
        mock_slack.invite_to_channel.side_effect = Exception("Slack error")

        incident = Incident.objects.create(
            title="Test",
            severity=IncidentSeverity.P0,
        )

        _invite_oncall_users(incident, "C99999")

        mock_slack.invite_to_channel.assert_called_once_with(
            "C99999", ["U_USER1", "U_USER2"]
        )
        mock_slack.post_message.assert_called_once()
        message = mock_slack.post_message.call_args[0][1]
        assert "U_USER1" in message
        assert "U_USER2" in message

    @patch("firetower.incidents.hooks._create_status_channel_for_context")
    @patch("firetower.incidents.hooks._invite_oncall_to_channel")
    @patch("firetower.incidents.hooks._slack_service")
    def test_on_incident_created_calls_invite_oncall(
        self,
        mock_slack: MagicMock,
        mock_invite_oncall: MagicMock,
        mock_status_channel: MagicMock,
    ):
        mock_slack.create_channel.return_value = "C99999"
        mock_slack.build_channel_url.return_value = "https://slack.com/archives/C99999"

        incident = Incident.objects.create(
            title="Major outage",
            severity=IncidentSeverity.P0,
        )

        on_incident_created(incident)

        mock_invite_oncall.assert_called_once_with(
            incident.severity,
            "C99999",
            mock_slack,
            is_private=False,
            skip_paging=False,
            paged_policies=set(),
        )

    @patch("firetower.incidents.hooks._slack_service")
    @patch("firetower.incidents.hooks.PagerDutyService")
    def test_no_post_when_oncall_list_empty(
        self, mock_pd_cls: MagicMock, mock_slack: MagicMock, settings: Settings
    ):
        settings.PAGERDUTY = MOCK_PD_CONFIG
        mock_pd = mock_pd_cls.return_value
        mock_pd.get_oncall_users.return_value = []

        incident = Incident.objects.create(
            title="Test",
            severity=IncidentSeverity.P0,
        )

        _invite_oncall_users(incident, "C99999")

        mock_slack.get_user_profile_by_email.assert_not_called()
        mock_slack.invite_to_channel.assert_not_called()
        mock_slack.post_message.assert_not_called()

    @patch("firetower.incidents.hooks._slack_service")
    @patch("firetower.incidents.hooks.PagerDutyService")
    def test_skips_oncall_with_missing_email(
        self, mock_pd_cls: MagicMock, mock_slack: MagicMock, settings: Settings
    ):
        settings.PAGERDUTY = {
            "API_TOKEN": "test-token",
            "ESCALATION_POLICIES": {
                "IMOC": {"id": "PIMOC01"},
            },
        }
        mock_pd = mock_pd_cls.return_value
        mock_pd.get_oncall_users.return_value = [
            {"escalation_level": 1},
            {"email": "valid@example.com", "escalation_level": 1},
        ]
        mock_slack.get_user_profile_by_email.return_value = {"slack_user_id": "U_VALID"}

        incident = Incident.objects.create(
            title="Test",
            severity=IncidentSeverity.P0,
        )

        _invite_oncall_users(incident, "C99999")

        mock_slack.get_user_profile_by_email.assert_called_once_with(
            "valid@example.com"
        )
        mock_slack.invite_to_channel.assert_called_once_with("C99999", ["U_VALID"])

    @patch("firetower.incidents.hooks._slack_service")
    @patch("firetower.incidents.hooks.PagerDutyService")
    def test_skips_when_no_policies_configured(
        self, mock_pd_cls: MagicMock, mock_slack: MagicMock, settings: Settings
    ):
        settings.PAGERDUTY = {
            "API_TOKEN": "test-token",
            "ESCALATION_POLICIES": {},
        }

        incident = Incident.objects.create(
            title="Test",
            severity=IncidentSeverity.P0,
        )

        _invite_oncall_users(incident, "C99999")

        mock_pd_cls.assert_not_called()

    @patch("firetower.incidents.hooks._slack_service")
    @patch("firetower.incidents.hooks.PagerDutyService")
    def test_skips_policy_without_id(
        self, mock_pd_cls: MagicMock, mock_slack: MagicMock, settings: Settings
    ):
        settings.PAGERDUTY = {
            "API_TOKEN": "test-token",
            "ESCALATION_POLICIES": {
                "IMOC": {"integration_key": "k"},
                "PROD_ENG": {"id": "PPE001"},
            },
        }
        mock_pd = mock_pd_cls.return_value
        mock_pd.get_oncall_users.return_value = [
            {"email": "pe@example.com", "escalation_level": 1},
        ]
        mock_slack.get_user_profile_by_email.return_value = {
            "slack_user_id": "U_PE",
        }

        incident = Incident.objects.create(
            title="Test",
            severity=IncidentSeverity.P0,
        )

        _invite_oncall_users(incident, "C99999")

        mock_pd.get_oncall_users.assert_called_once_with("PPE001")
        message = mock_slack.post_message.call_args[0][1]
        assert "On-Call Prod Eng (Primary): <@U_PE>" in message

    @patch("firetower.incidents.hooks._slack_service")
    @patch("firetower.incidents.hooks.PagerDutyService")
    def test_profile_lookup_exception_skips_user(
        self, mock_pd_cls: MagicMock, mock_slack: MagicMock, settings: Settings
    ):
        settings.PAGERDUTY = {
            "API_TOKEN": "test-token",
            "ESCALATION_POLICIES": {
                "IMOC": {"id": "PIMOC01"},
            },
        }
        mock_pd = mock_pd_cls.return_value
        mock_pd.get_oncall_users.return_value = [
            {"email": "boom@example.com", "escalation_level": 1},
            {"email": "ok@example.com", "escalation_level": 1},
        ]
        mock_slack.get_user_profile_by_email.side_effect = [
            Exception("Slack down"),
            {"slack_user_id": "U_OK"},
        ]

        incident = Incident.objects.create(
            title="Test",
            severity=IncidentSeverity.P0,
        )

        _invite_oncall_users(incident, "C99999")

        mock_slack.invite_to_channel.assert_called_once_with("C99999", ["U_OK"])
        message = mock_slack.post_message.call_args[0][1]
        assert "U_OK" in message
        assert "boom" not in message

    @patch("firetower.incidents.hooks._slack_service")
    @patch("firetower.incidents.hooks.PagerDutyService")
    def test_post_message_exception_is_swallowed(
        self, mock_pd_cls: MagicMock, mock_slack: MagicMock, settings: Settings
    ):
        settings.PAGERDUTY = {
            "API_TOKEN": "test-token",
            "ESCALATION_POLICIES": {
                "IMOC": {"id": "PIMOC01"},
            },
        }
        mock_pd = mock_pd_cls.return_value
        mock_pd.get_oncall_users.return_value = [
            {"email": "imoc@example.com", "escalation_level": 1},
        ]
        mock_slack.get_user_profile_by_email.return_value = {"slack_user_id": "U_IMOC"}
        mock_slack.post_message.side_effect = Exception("Slack down")

        incident = Incident.objects.create(
            title="Test",
            severity=IncidentSeverity.P0,
        )

        _invite_oncall_users(incident, "C99999")

        mock_slack.post_message.assert_called_once()

    @patch("firetower.incidents.hooks._slack_service")
    @patch("firetower.incidents.hooks.PagerDutyService")
    def test_prod_eng_secondary_label(
        self, mock_pd_cls: MagicMock, mock_slack: MagicMock, settings: Settings
    ):
        settings.PAGERDUTY = {
            "API_TOKEN": "test-token",
            "ESCALATION_POLICIES": {
                "PROD_ENG": {"id": "PPE001"},
            },
        }
        mock_pd = mock_pd_cls.return_value
        mock_pd.get_oncall_users.return_value = [
            {"email": "user@example.com", "escalation_level": 2},
        ]
        mock_slack.get_user_profile_by_email.return_value = {"slack_user_id": "U_X"}

        incident = Incident.objects.create(
            title="Test",
            severity=IncidentSeverity.P0,
        )

        _invite_oncall_users(incident, "C99999")

        message = mock_slack.post_message.call_args[0][1]
        assert message == "On-Call Prod Eng (Secondary): <@U_X>"

    @patch("firetower.incidents.hooks._slack_service")
    @patch("firetower.incidents.hooks.PagerDutyService")
    def test_roster_sorted_imoc_first_then_prod_eng(
        self, mock_pd_cls: MagicMock, mock_slack: MagicMock, settings: Settings
    ):
        settings.PAGERDUTY = MOCK_PD_CONFIG
        mock_pd = mock_pd_cls.return_value
        mock_pd.get_oncall_users.side_effect = [
            [{"email": "imoc@example.com", "escalation_level": 1}],
            [
                {"email": "sec@example.com", "escalation_level": 2},
                {"email": "pri@example.com", "escalation_level": 1},
            ],
        ]
        mock_slack.get_user_profile_by_email.side_effect = [
            {"slack_user_id": "U_IMOC"},
            {"slack_user_id": "U_PRI"},
            {"slack_user_id": "U_SEC"},
        ]

        incident = Incident.objects.create(
            title="Test",
            severity=IncidentSeverity.P0,
        )

        _invite_oncall_users(incident, "C99999")

        message = mock_slack.post_message.call_args[0][1]
        assert message == (
            "On-Call Incident Manager: <@U_IMOC>\n"
            "On-Call Prod Eng (Primary): <@U_PRI>\n"
            "On-Call Prod Eng (Secondary): <@U_SEC>"
        )

    @patch("firetower.incidents.hooks._slack_service")
    @patch("firetower.incidents.hooks.PagerDutyService")
    def test_duplicate_user_across_escalation_levels_deduped(
        self, mock_pd_cls: MagicMock, mock_slack: MagicMock, settings: Settings
    ):
        settings.PAGERDUTY = MOCK_PD_CONFIG
        mock_pd = mock_pd_cls.return_value
        mock_pd.get_oncall_users.side_effect = [
            [{"email": "imoc@example.com", "escalation_level": 1}],
            [
                {"email": "same@example.com", "escalation_level": 1},
                {"email": "other@example.com", "escalation_level": 2},
                {"email": "same@example.com", "escalation_level": 2},
            ],
        ]
        mock_slack.get_user_profile_by_email.side_effect = [
            {"slack_user_id": "U_IMOC"},
            {"slack_user_id": "U_SAME"},
            {"slack_user_id": "U_OTHER"},
        ]

        incident = Incident.objects.create(
            title="Test",
            severity=IncidentSeverity.P0,
        )

        _invite_oncall_users(incident, "C99999")

        message = mock_slack.post_message.call_args[0][1]
        assert message == (
            "On-Call Incident Manager: <@U_IMOC>\n"
            "On-Call Prod Eng (Primary): <@U_SAME>\n"
            "On-Call Prod Eng (Secondary): <@U_OTHER>"
        )
        invite_ids = mock_slack.invite_to_channel.call_args[0][1]
        assert invite_ids == ["U_IMOC", "U_SAME", "U_OTHER"]

    @patch("firetower.incidents.hooks._slack_service")
    @patch("firetower.incidents.hooks.PagerDutyService")
    def test_only_configured_policies_queried(
        self, mock_pd_cls: MagicMock, mock_slack: MagicMock, settings: Settings
    ):
        settings.PAGERDUTY = {
            "API_TOKEN": "test-token",
            "ESCALATION_POLICIES": {
                "PROD_ENG": {"id": "PPE001"},
            },
        }
        mock_pd = mock_pd_cls.return_value
        mock_pd.get_oncall_users.return_value = [
            {"email": "pe@example.com", "escalation_level": 1},
        ]
        mock_slack.get_user_profile_by_email.return_value = {"slack_user_id": "U_PE"}

        incident = Incident.objects.create(
            title="Test",
            severity=IncidentSeverity.P0,
        )

        _invite_oncall_users(incident, "C99999")

        mock_pd.get_oncall_users.assert_called_once_with("PPE001")
        message = mock_slack.post_message.call_args[0][1]
        assert message == "On-Call Prod Eng (Primary): <@U_PE>"

    @patch("firetower.incidents.hooks._slack_service")
    @patch("firetower.incidents.hooks.PagerDutyService")
    def test_paged_policies_annotated_in_roster(
        self, mock_pd_cls: MagicMock, mock_slack: MagicMock, settings: Settings
    ):
        settings.PAGERDUTY = MOCK_PD_CONFIG
        mock_pd = mock_pd_cls.return_value
        mock_pd.get_oncall_users.side_effect = [
            [{"email": "imoc@example.com", "escalation_level": 1}],
            [
                {"email": "primary@example.com", "escalation_level": 1},
                {"email": "secondary@example.com", "escalation_level": 2},
            ],
        ]
        mock_slack.get_user_profile_by_email.side_effect = [
            {"slack_user_id": "U_IMOC"},
            {"slack_user_id": "U_PRIMARY"},
            {"slack_user_id": "U_SECONDARY"},
        ]

        incident = Incident.objects.create(
            title="Major outage",
            severity=IncidentSeverity.P0,
        )

        _invite_oncall_users(incident, "C99999", paged_policies={"IMOC", "PROD_ENG"})

        message = mock_slack.post_message.call_args[0][1]
        assert "On-Call Incident Manager: <@U_IMOC> (paged)" in message
        assert "On-Call Prod Eng (Primary): <@U_PRIMARY> (paged)" in message
        assert "On-Call Prod Eng (Secondary): <@U_SECONDARY>" in message
        assert "(paged)" not in message.split("\n")[2]

    @patch("firetower.incidents.hooks._slack_service")
    @patch("firetower.incidents.hooks.PagerDutyService")
    def test_only_paged_policies_annotated(
        self, mock_pd_cls: MagicMock, mock_slack: MagicMock, settings: Settings
    ):
        settings.PAGERDUTY = MOCK_PD_CONFIG
        mock_pd = mock_pd_cls.return_value
        mock_pd.get_oncall_users.side_effect = [
            [{"email": "imoc@example.com", "escalation_level": 1}],
            [
                {"email": "primary@example.com", "escalation_level": 1},
            ],
        ]
        mock_slack.get_user_profile_by_email.side_effect = [
            {"slack_user_id": "U_IMOC"},
            {"slack_user_id": "U_PRIMARY"},
        ]

        incident = Incident.objects.create(
            title="Major outage",
            severity=IncidentSeverity.P0,
        )

        _invite_oncall_users(incident, "C99999", paged_policies={"IMOC"})

        message = mock_slack.post_message.call_args[0][1]
        assert "On-Call Incident Manager: <@U_IMOC> (paged)" in message
        assert "On-Call Prod Eng (Primary): <@U_PRIMARY>" in message
        assert "(paged)" not in message.split("\n")[1]

    @patch("firetower.incidents.hooks._slack_service")
    @patch("firetower.incidents.hooks.PagerDutyService")
    def test_no_annotation_when_paged_policies_none(
        self, mock_pd_cls: MagicMock, mock_slack: MagicMock, settings: Settings
    ):
        settings.PAGERDUTY = MOCK_PD_CONFIG
        mock_pd = mock_pd_cls.return_value
        mock_pd.get_oncall_users.side_effect = [
            [{"email": "imoc@example.com", "escalation_level": 1}],
            [
                {"email": "primary@example.com", "escalation_level": 1},
            ],
        ]
        mock_slack.get_user_profile_by_email.side_effect = [
            {"slack_user_id": "U_IMOC"},
            {"slack_user_id": "U_PRIMARY"},
        ]

        incident = Incident.objects.create(
            title="Major outage",
            severity=IncidentSeverity.P0,
        )

        _invite_oncall_users(incident, "C99999")

        message = mock_slack.post_message.call_args[0][1]
        assert "(paged)" not in message


@pytest.mark.django_db
class TestCreateStatusChannel:
    @patch("firetower.incidents.hooks._slack_service")
    def test_skips_for_private_incident(self, mock_slack: MagicMock):
        incident = Incident.objects.create(
            title="Sensitive",
            severity=IncidentSeverity.P0,
            is_private=True,
        )

        _create_status_channel(incident, "C_MAIN")

        mock_slack.create_channel.assert_not_called()
        mock_slack.post_message.assert_not_called()
        mock_slack.invite_to_channel.assert_not_called()

    @patch("firetower.incidents.hooks._slack_service")
    def test_skips_for_non_pageable_severity(self, mock_slack: MagicMock):
        incident = Incident.objects.create(
            title="Minor",
            severity=IncidentSeverity.P2,
        )

        _create_status_channel(incident, "C_MAIN")

        mock_slack.create_channel.assert_not_called()

    @patch("firetower.incidents.hooks._slack_service")
    def test_force_creates_for_non_pageable_severity(
        self, mock_slack: MagicMock, settings: Settings
    ):
        settings.SLACK = {"AUTO_INVITE": {}}
        mock_slack.create_channel.return_value = "C_STATUS"
        mock_slack.build_channel_url.return_value = (
            "https://slack.com/archives/C_STATUS"
        )
        incident = Incident.objects.create(
            title="Minor",
            severity=IncidentSeverity.P2,
        )

        _create_status_channel(incident, "C_MAIN", force=True)

        mock_slack.create_channel.assert_called_once_with(
            f"{incident.incident_number.lower()}-status", is_private=False
        )
        assert incident.external_links.filter(
            type=ExternalLinkType.SLACK_STATUS
        ).exists()

    @pytest.mark.parametrize("severity", [IncidentSeverity.P0, IncidentSeverity.P3])
    @patch("firetower.incidents.hooks._slack_service")
    def test_force_creates_private_channel_for_private_incident(
        self, mock_slack: MagicMock, settings: Settings, severity: IncidentSeverity
    ):
        settings.SLACK = {"AUTO_INVITE": {"*": ["U_SRE1"]}}
        mock_slack.create_channel.return_value = "C_STATUS"
        mock_slack.build_channel_url.return_value = (
            "https://slack.com/archives/C_STATUS"
        )
        captain = User.objects.create_user(
            username="captain@example.com", email="captain@example.com"
        )
        ExternalProfile.objects.create(
            user=captain, type=ExternalProfileType.SLACK, external_id="U_CAPTAIN"
        )
        incident = Incident.objects.create(
            title="Sensitive",
            severity=severity,
            is_private=True,
            captain=captain,
        )

        _create_status_channel(incident, "C_MAIN", force=True)

        mock_slack.create_channel.assert_called_once_with(
            f"{incident.incident_number.lower()}-status", is_private=True
        )
        mock_slack.invite_to_channel.assert_called_once_with("C_STATUS", ["U_CAPTAIN"])
        assert incident.external_links.filter(
            type=ExternalLinkType.SLACK_STATUS
        ).exists()

    @patch("firetower.incidents.hooks._slack_service")
    def test_creates_public_channel_for_public_incident(
        self, mock_slack: MagicMock, settings: Settings
    ):
        settings.SLACK = {"AUTO_INVITE": {}}
        mock_slack.create_channel.return_value = "C_STATUS"
        mock_slack.build_channel_url.return_value = (
            "https://slack.com/archives/C_STATUS"
        )
        incident = Incident.objects.create(
            title="Public outage",
            severity=IncidentSeverity.P0,
        )

        _create_status_channel(incident, "C_MAIN")

        mock_slack.create_channel.assert_called_once()
        _, kwargs = mock_slack.create_channel.call_args
        assert kwargs["is_private"] is False

    @patch("firetower.incidents.hooks._slack_service")
    def test_invites_auto_invite_ids_for_affected_services(
        self, mock_slack: MagicMock, settings: Settings
    ):
        settings.SLACK = {"AUTO_INVITE": {"*": ["U_SRE1"], "snuba": ["U_SNUBA"]}}
        mock_slack.create_channel.return_value = "C_STATUS"
        mock_slack.build_channel_url.return_value = (
            "https://slack.com/archives/C_STATUS"
        )
        incident = Incident.objects.create(
            title="Public outage",
            severity=IncidentSeverity.P0,
        )
        incident.affected_service_tags.add(
            Tag.objects.create(name="snuba", type=TagType.AFFECTED_SERVICE)
        )

        _create_status_channel(incident, "C_MAIN")

        mock_slack.invite_to_channel.assert_called_once_with(
            "C_STATUS", ["U_SRE1", "U_SNUBA"]
        )


@pytest.mark.django_db
class TestOnIncidentCreatedDatadog:
    @patch("firetower.incidents.hooks._create_status_channel_for_context")
    @patch("firetower.incidents.hooks._invite_oncall_to_channel")
    @patch("firetower.incidents.hooks._page_if_needed")
    @patch("firetower.incidents.hooks.DatadogService")
    @patch("firetower.incidents.hooks._slack_service")
    def test_public_incident_creates_notebook(
        self,
        mock_slack: MagicMock,
        mock_datadog_cls: MagicMock,
        mock_page: MagicMock,
        mock_invite_oncall: MagicMock,
        mock_status_channel: MagicMock,
    ):
        mock_slack.create_channel.return_value = "C99999"
        mock_slack.build_channel_url.return_value = "https://slack.com/archives/C99999"

        mock_service = MagicMock()
        mock_service.configured = True
        mock_service.create_notebook.return_value = (
            "https://app.datadoghq.com/notebook/abc123"
        )
        mock_datadog_cls.return_value = mock_service

        incident = Incident.objects.create(
            title="Production is down",
            severity=IncidentSeverity.P1,
        )

        on_incident_created(incident)

        mock_service.create_notebook.assert_called_once_with(
            incident.incident_number, "Production is down"
        )
        link = ExternalLink.objects.get(
            incident=incident, type=ExternalLinkType.DATADOG
        )
        assert link.url == "https://app.datadoghq.com/notebook/abc123"

        bookmark_calls = [
            c
            for c in mock_slack.add_bookmark.call_args_list
            if c[0][1] == "Datadog Notebook"
        ]
        assert len(bookmark_calls) == 1
        assert bookmark_calls[0][0][2] == "https://app.datadoghq.com/notebook/abc123"

        message_calls = [
            c
            for c in mock_slack.post_message.call_args_list
            if "Datadog notebook created" in c[0][1]
        ]
        assert len(message_calls) == 1

    @patch("firetower.incidents.hooks._create_status_channel_for_context")
    @patch("firetower.incidents.hooks._invite_oncall_to_channel")
    @patch("firetower.incidents.hooks._page_if_needed")
    @patch("firetower.incidents.hooks.DatadogService")
    @patch("firetower.incidents.hooks._slack_service")
    def test_private_incident_skips_api_call(
        self,
        mock_slack: MagicMock,
        mock_datadog_cls: MagicMock,
        mock_page: MagicMock,
        mock_invite_oncall: MagicMock,
        mock_status_channel: MagicMock,
    ):
        mock_slack.create_channel.return_value = "C_PRIV"
        mock_slack.build_channel_url.return_value = "https://slack.com/archives/C_PRIV"

        incident = Incident.objects.create(
            title="Sensitive incident",
            severity=IncidentSeverity.P1,
            is_private=True,
        )

        on_incident_created(incident)

        mock_datadog_cls.assert_not_called()
        assert not ExternalLink.objects.filter(
            incident=incident, type=ExternalLinkType.DATADOG
        ).exists()

        skip_calls = [
            c
            for c in mock_slack.post_message.call_args_list
            if c[0][0] == "C_PRIV"
            and c[0][1] == "Datadog notebook creation skipped due to private incident."
        ]
        assert len(skip_calls) == 1

        bookmark_calls = [
            c
            for c in mock_slack.add_bookmark.call_args_list
            if c[0][1] == "Datadog Notebook"
        ]
        assert len(bookmark_calls) == 0

    @patch("firetower.incidents.hooks._create_status_channel_for_context")
    @patch("firetower.incidents.hooks._invite_oncall_to_channel")
    @patch("firetower.incidents.hooks._page_if_needed")
    @patch("firetower.incidents.hooks.DatadogService")
    @patch("firetower.incidents.hooks._slack_service")
    def test_unconfigured_service_no_link(
        self,
        mock_slack: MagicMock,
        mock_datadog_cls: MagicMock,
        mock_page: MagicMock,
        mock_invite_oncall: MagicMock,
        mock_status_channel: MagicMock,
    ):
        mock_slack.create_channel.return_value = "C99999"
        mock_slack.build_channel_url.return_value = "https://slack.com/archives/C99999"

        mock_service = MagicMock()
        mock_service.configured = False
        mock_datadog_cls.return_value = mock_service

        incident = Incident.objects.create(
            title="Production is down",
            severity=IncidentSeverity.P1,
        )

        on_incident_created(incident)

        mock_service.create_notebook.assert_not_called()
        assert not ExternalLink.objects.filter(
            incident=incident, type=ExternalLinkType.DATADOG
        ).exists()

        bookmark_calls = [
            c
            for c in mock_slack.add_bookmark.call_args_list
            if c[0][1] == "Datadog Notebook"
        ]
        assert len(bookmark_calls) == 0

    @patch("firetower.incidents.hooks._create_status_channel_for_context")
    @patch("firetower.incidents.hooks._invite_oncall_to_channel")
    @patch("firetower.incidents.hooks._page_if_needed")
    @patch("firetower.incidents.hooks.DatadogService")
    @patch("firetower.incidents.hooks._slack_service")
    def test_create_notebook_returns_none_deletes_placeholder(
        self,
        mock_slack: MagicMock,
        mock_datadog_cls: MagicMock,
        mock_page: MagicMock,
        mock_invite_oncall: MagicMock,
        mock_status_channel: MagicMock,
    ):
        mock_slack.create_channel.return_value = "C99999"
        mock_slack.build_channel_url.return_value = "https://slack.com/archives/C99999"

        mock_service = MagicMock()
        mock_service.configured = True
        mock_service.create_notebook.return_value = None
        mock_datadog_cls.return_value = mock_service

        incident = Incident.objects.create(
            title="Production is down",
            severity=IncidentSeverity.P1,
        )

        on_incident_created(incident)

        assert not ExternalLink.objects.filter(
            incident=incident, type=ExternalLinkType.DATADOG
        ).exists()

        bookmark_calls = [
            c
            for c in mock_slack.add_bookmark.call_args_list
            if c[0][1] == "Datadog Notebook"
        ]
        assert len(bookmark_calls) == 0

        notebook_msg_calls = [
            c
            for c in mock_slack.post_message.call_args_list
            if "Datadog notebook created" in c[0][1]
        ]
        assert len(notebook_msg_calls) == 0

    @patch("firetower.incidents.hooks._create_status_channel_for_context")
    @patch("firetower.incidents.hooks._invite_oncall_to_channel")
    @patch("firetower.incidents.hooks._page_if_needed")
    @patch("firetower.incidents.hooks.DatadogService")
    @patch("firetower.incidents.hooks._slack_service")
    def test_create_notebook_raises_does_not_break_hook(
        self,
        mock_slack: MagicMock,
        mock_datadog_cls: MagicMock,
        mock_page: MagicMock,
        mock_invite_oncall: MagicMock,
        mock_status_channel: MagicMock,
    ):
        mock_slack.create_channel.return_value = "C99999"
        mock_slack.build_channel_url.return_value = "https://slack.com/archives/C99999"

        mock_datadog_cls.side_effect = RuntimeError("boom")

        incident = Incident.objects.create(
            title="Production is down",
            severity=IncidentSeverity.P1,
        )

        # Must not raise
        on_incident_created(incident)

        # Slack channel was still created (the rest of the hook ran)
        mock_slack.create_channel.assert_called_once()

    @patch("firetower.incidents.hooks._create_status_channel_for_context")
    @patch("firetower.incidents.hooks._invite_oncall_to_channel")
    @patch("firetower.incidents.hooks._page_if_needed")
    @patch("firetower.incidents.hooks.DatadogService")
    @patch("firetower.incidents.hooks._slack_service")
    def test_idempotent_when_link_exists(
        self,
        mock_slack: MagicMock,
        mock_datadog_cls: MagicMock,
        mock_page: MagicMock,
        mock_invite_oncall: MagicMock,
        mock_status_channel: MagicMock,
    ):
        mock_slack.create_channel.return_value = "C99999"
        mock_slack.build_channel_url.return_value = "https://slack.com/archives/C99999"

        mock_service = MagicMock()
        mock_service.configured = True
        mock_datadog_cls.return_value = mock_service

        incident = Incident.objects.create(
            title="Production is down",
            severity=IncidentSeverity.P1,
        )
        ExternalLink.objects.create(
            incident=incident,
            type=ExternalLinkType.DATADOG,
            url="https://app.datadoghq.com/notebook/existing",
        )

        on_incident_created(incident)

        mock_service.create_notebook.assert_not_called()
        link = ExternalLink.objects.get(
            incident=incident, type=ExternalLinkType.DATADOG
        )
        assert link.url == "https://app.datadoghq.com/notebook/existing"

    @patch("firetower.incidents.hooks._create_status_channel_for_context")
    @patch("firetower.incidents.hooks._invite_oncall_to_channel")
    @patch("firetower.incidents.hooks._page_if_needed")
    @patch("firetower.incidents.hooks.DatadogService")
    @patch("firetower.incidents.hooks._slack_service")
    def test_retries_when_link_exists_with_empty_url(
        self,
        mock_slack: MagicMock,
        mock_datadog_cls: MagicMock,
        mock_page: MagicMock,
        mock_invite_oncall: MagicMock,
        mock_status_channel: MagicMock,
    ):
        mock_slack.create_channel.return_value = "C99999"
        mock_slack.build_channel_url.return_value = "https://slack.com/archives/C99999"

        mock_service = MagicMock()
        mock_service.configured = True
        mock_service.create_notebook.return_value = (
            "https://app.datadoghq.com/notebook/recovered"
        )
        mock_datadog_cls.return_value = mock_service

        incident = Incident.objects.create(
            title="Production is down",
            severity=IncidentSeverity.P1,
        )
        ExternalLink.objects.create(
            incident=incident,
            type=ExternalLinkType.DATADOG,
            url="",
        )

        on_incident_created(incident)

        mock_service.create_notebook.assert_called_once_with(
            incident.incident_number, "Production is down"
        )
        link = ExternalLink.objects.get(
            incident=incident, type=ExternalLinkType.DATADOG
        )
        assert link.url == "https://app.datadoghq.com/notebook/recovered"

    @patch("firetower.incidents.hooks._create_status_channel_for_context")
    @patch("firetower.incidents.hooks._invite_oncall_to_channel")
    @patch("firetower.incidents.hooks._page_if_needed")
    @patch("firetower.incidents.hooks.DatadogService")
    @patch("firetower.incidents.hooks._slack_service")
    def test_service_create_notebook_raises_does_not_break_hook(
        self,
        mock_slack: MagicMock,
        mock_datadog_cls: MagicMock,
        mock_page: MagicMock,
        mock_invite_oncall: MagicMock,
        mock_status_channel: MagicMock,
    ):
        mock_slack.create_channel.return_value = "C99999"
        mock_slack.build_channel_url.return_value = "https://slack.com/archives/C99999"

        mock_service = MagicMock()
        mock_service.configured = True
        mock_service.create_notebook.side_effect = RuntimeError("boom")
        mock_datadog_cls.return_value = mock_service

        incident = Incident.objects.create(
            title="Production is down",
            severity=IncidentSeverity.P1,
        )

        # Must not raise
        on_incident_created(incident)

        # Slack channel was still created (the rest of the hook ran)
        mock_slack.create_channel.assert_called_once()

        # No leftover ExternalLink row (transaction rolled back)
        assert not ExternalLink.objects.filter(
            incident=incident, type=ExternalLinkType.DATADOG
        ).exists()

        # No Datadog bookmark posted
        bookmark_calls = [
            c
            for c in mock_slack.add_bookmark.call_args_list
            if c[0][1] == "Datadog Notebook"
        ]
        assert len(bookmark_calls) == 0

    @patch("firetower.incidents.hooks._create_status_channel_for_context")
    @patch("firetower.incidents.hooks._invite_oncall_to_channel")
    @patch("firetower.incidents.hooks._page_if_needed")
    @patch("firetower.incidents.hooks.DatadogService")
    @patch("firetower.incidents.hooks._slack_service")
    def test_bookmark_failure_does_not_block_post_message(
        self,
        mock_slack: MagicMock,
        mock_datadog_cls: MagicMock,
        mock_page: MagicMock,
        mock_invite_oncall: MagicMock,
        mock_status_channel: MagicMock,
    ):
        mock_slack.create_channel.return_value = "C99999"
        mock_slack.build_channel_url.return_value = "https://slack.com/archives/C99999"

        def add_bookmark_side_effect(channel_id: str, name: str, url: str):
            if name == "Datadog Notebook":
                raise RuntimeError("bookmark boom")
            return None

        mock_slack.add_bookmark.side_effect = add_bookmark_side_effect

        mock_service = MagicMock()
        mock_service.configured = True
        mock_service.create_notebook.return_value = (
            "https://app.datadoghq.com/notebook/abc123"
        )
        mock_datadog_cls.return_value = mock_service

        incident = Incident.objects.create(
            title="Production is down",
            severity=IncidentSeverity.P1,
        )

        on_incident_created(incident)

        notebook_msg_calls = [
            c
            for c in mock_slack.post_message.call_args_list
            if "Datadog notebook created" in c[0][1]
        ]
        assert len(notebook_msg_calls) == 1

    @patch("firetower.incidents.hooks._create_status_channel_for_context")
    @patch("firetower.incidents.hooks._invite_oncall_to_channel")
    @patch("firetower.incidents.hooks._page_if_needed")
    @patch("firetower.incidents.hooks.DatadogService")
    @patch("firetower.incidents.hooks._slack_service")
    def test_post_message_failure_does_not_block_bookmark(
        self,
        mock_slack: MagicMock,
        mock_datadog_cls: MagicMock,
        mock_page: MagicMock,
        mock_invite_oncall: MagicMock,
        mock_status_channel: MagicMock,
    ):
        mock_slack.create_channel.return_value = "C99999"
        mock_slack.build_channel_url.return_value = "https://slack.com/archives/C99999"

        def post_message_side_effect(channel_id: str, message: str):
            if "Datadog notebook created" in message:
                raise RuntimeError("post boom")
            return None

        mock_slack.post_message.side_effect = post_message_side_effect

        mock_service = MagicMock()
        mock_service.configured = True
        mock_service.create_notebook.return_value = (
            "https://app.datadoghq.com/notebook/abc123"
        )
        mock_datadog_cls.return_value = mock_service

        incident = Incident.objects.create(
            title="Production is down",
            severity=IncidentSeverity.P1,
        )

        on_incident_created(incident)

        bookmark_calls = [
            c
            for c in mock_slack.add_bookmark.call_args_list
            if c[0][1] == "Datadog Notebook"
        ]
        assert len(bookmark_calls) == 1


@pytest.mark.django_db
class TestCreateTroubleshootingDoc:
    @patch("firetower.incidents.hooks.NotionService")
    @patch("firetower.incidents.hooks._slack_service")
    def test_skips_for_private_incident(
        self, mock_slack: MagicMock, mock_notion_cls: MagicMock
    ):
        incident = Incident.objects.create(
            title="Sensitive",
            severity=IncidentSeverity.P1,
            is_private=True,
        )

        _create_troubleshooting_doc(incident, "C99999")

        mock_notion_cls.is_troubleshooting_configured.assert_not_called()
        assert not ExternalLink.objects.filter(
            incident=incident, type=ExternalLinkType.NOTION_TROUBLESHOOTING
        ).exists()

        skip_calls = [
            c
            for c in mock_slack.post_message.call_args_list
            if c[0][0] == "C99999"
            and c[0][1]
            == "Troubleshooting doc creation skipped due to private incident."
        ]
        assert len(skip_calls) == 1

    @patch("firetower.incidents.hooks.NotionService")
    @patch("firetower.incidents.hooks._slack_service")
    def test_creates_doc_and_posts_to_slack(
        self, mock_slack: MagicMock, mock_notion_cls: MagicMock, settings: Settings
    ):
        settings.FIRETOWER_BASE_URL = "https://firetower.example.com"
        mock_notion_cls.is_troubleshooting_configured.return_value = True
        mock_service = MagicMock()
        mock_service.create_troubleshooting_page.return_value = {
            "id": "page-123",
            "url": "https://notion.so/page-123",
        }
        mock_notion_cls.for_troubleshooting.return_value = mock_service

        incident = Incident.objects.create(
            title="Production is down",
            severity=IncidentSeverity.P1,
        )

        _create_troubleshooting_doc(incident, "C99999")

        mock_service.create_troubleshooting_page.assert_called_once_with(
            incident.incident_number,
            f"https://firetower.example.com/{incident.incident_number}",
        )
        link = ExternalLink.objects.get(
            incident=incident, type=ExternalLinkType.NOTION_TROUBLESHOOTING
        )
        assert link.url == "https://notion.so/page-123"

        bookmark_calls = [
            c
            for c in mock_slack.add_bookmark.call_args_list
            if c[0][1] == "Troubleshooting Doc"
        ]
        assert len(bookmark_calls) == 1
        assert bookmark_calls[0][0][2] == "https://notion.so/page-123"

        message_calls = [
            c
            for c in mock_slack.post_message.call_args_list
            if "Clinical Troubleshooting document" in c[0][1]
        ]
        assert len(message_calls) == 1

    @patch("firetower.incidents.hooks.NotionService")
    @patch("firetower.incidents.hooks._slack_service")
    def test_skips_when_not_configured(
        self, mock_slack: MagicMock, mock_notion_cls: MagicMock
    ):
        mock_notion_cls.is_troubleshooting_configured.return_value = False

        incident = Incident.objects.create(
            title="Test",
            severity=IncidentSeverity.P1,
        )

        _create_troubleshooting_doc(incident, "C99999")

        mock_notion_cls.for_troubleshooting.assert_not_called()
        assert not ExternalLink.objects.filter(
            incident=incident, type=ExternalLinkType.NOTION_TROUBLESHOOTING
        ).exists()

    @patch("firetower.incidents.hooks.NotionService")
    @patch("firetower.incidents.hooks._slack_service")
    def test_idempotent_when_link_exists(
        self, mock_slack: MagicMock, mock_notion_cls: MagicMock, settings: Settings
    ):
        settings.FIRETOWER_BASE_URL = "https://firetower.example.com"
        mock_notion_cls.is_troubleshooting_configured.return_value = True
        mock_service = MagicMock()
        mock_notion_cls.for_troubleshooting.return_value = mock_service

        incident = Incident.objects.create(
            title="Test",
            severity=IncidentSeverity.P1,
        )
        ExternalLink.objects.create(
            incident=incident,
            type=ExternalLinkType.NOTION_TROUBLESHOOTING,
            url="https://notion.so/existing",
        )

        _create_troubleshooting_doc(incident, "C99999")

        mock_service.create_troubleshooting_page.assert_not_called()
        link = ExternalLink.objects.get(
            incident=incident, type=ExternalLinkType.NOTION_TROUBLESHOOTING
        )
        assert link.url == "https://notion.so/existing"

    @patch("firetower.incidents.hooks.NotionService")
    @patch("firetower.incidents.hooks._slack_service")
    def test_skips_when_placeholder_exists(
        self, mock_slack: MagicMock, mock_notion_cls: MagicMock, settings: Settings
    ):
        settings.FIRETOWER_BASE_URL = "https://firetower.example.com"
        mock_notion_cls.is_troubleshooting_configured.return_value = True
        mock_service = MagicMock()
        mock_notion_cls.for_troubleshooting.return_value = mock_service

        incident = Incident.objects.create(
            title="Test",
            severity=IncidentSeverity.P1,
        )
        ExternalLink.objects.create(
            incident=incident,
            type=ExternalLinkType.NOTION_TROUBLESHOOTING,
            url="",
        )

        _create_troubleshooting_doc(incident, "C99999")

        mock_service.create_troubleshooting_page.assert_not_called()

    @patch("firetower.incidents.hooks.NotionService")
    @patch("firetower.incidents.hooks._slack_service")
    def test_deletes_placeholder_when_api_returns_no_url(
        self, mock_slack: MagicMock, mock_notion_cls: MagicMock, settings: Settings
    ):
        settings.FIRETOWER_BASE_URL = "https://firetower.example.com"
        mock_notion_cls.is_troubleshooting_configured.return_value = True
        mock_service = MagicMock()
        mock_service.create_troubleshooting_page.return_value = {"id": "page-123"}
        mock_notion_cls.for_troubleshooting.return_value = mock_service

        incident = Incident.objects.create(
            title="Test",
            severity=IncidentSeverity.P1,
        )

        _create_troubleshooting_doc(incident, "C99999")

        assert not ExternalLink.objects.filter(
            incident=incident, type=ExternalLinkType.NOTION_TROUBLESHOOTING
        ).exists()

    @patch("firetower.incidents.hooks.NotionService")
    @patch("firetower.incidents.hooks._slack_service")
    def test_api_error_cleans_up_placeholder(
        self, mock_slack: MagicMock, mock_notion_cls: MagicMock, settings: Settings
    ):
        settings.FIRETOWER_BASE_URL = "https://firetower.example.com"
        mock_notion_cls.is_troubleshooting_configured.return_value = True
        mock_service = MagicMock()
        mock_service.create_troubleshooting_page.side_effect = RuntimeError("boom")
        mock_notion_cls.for_troubleshooting.return_value = mock_service

        incident = Incident.objects.create(
            title="Test",
            severity=IncidentSeverity.P1,
        )

        _create_troubleshooting_doc(incident, "C99999")

        assert not ExternalLink.objects.filter(
            incident=incident, type=ExternalLinkType.NOTION_TROUBLESHOOTING
        ).exists()

    @patch("firetower.incidents.hooks.NotionService")
    @patch("firetower.incidents.hooks._slack_service")
    def test_bookmark_failure_does_not_block_message(
        self, mock_slack: MagicMock, mock_notion_cls: MagicMock, settings: Settings
    ):
        settings.FIRETOWER_BASE_URL = "https://firetower.example.com"
        mock_notion_cls.is_troubleshooting_configured.return_value = True
        mock_service = MagicMock()
        mock_service.create_troubleshooting_page.return_value = {
            "id": "page-123",
            "url": "https://notion.so/page-123",
        }
        mock_notion_cls.for_troubleshooting.return_value = mock_service

        def add_bookmark_side_effect(channel_id: str, name: str, url: str):
            if name == "Troubleshooting Doc":
                raise RuntimeError("bookmark boom")
            return None

        mock_slack.add_bookmark.side_effect = add_bookmark_side_effect

        incident = Incident.objects.create(
            title="Test",
            severity=IncidentSeverity.P1,
        )

        _create_troubleshooting_doc(incident, "C99999")

        message_calls = [
            c
            for c in mock_slack.post_message.call_args_list
            if "Clinical Troubleshooting document" in c[0][1]
        ]
        assert len(message_calls) == 1


@pytest.mark.django_db
class TestOnIncidentCreatedTroubleshootingDoc:
    @patch("firetower.incidents.hooks._create_troubleshooting_doc")
    @patch("firetower.incidents.hooks._create_status_channel_for_context")
    @patch("firetower.incidents.hooks._invite_oncall_to_channel")
    @patch("firetower.incidents.hooks._page_if_needed")
    @patch("firetower.incidents.hooks._slack_service")
    def test_creates_troubleshooting_doc(
        self,
        mock_slack: MagicMock,
        mock_page: MagicMock,
        mock_invite_oncall: MagicMock,
        mock_status_channel: MagicMock,
        mock_create_ts: MagicMock,
    ):
        mock_slack.create_channel.return_value = "C99999"
        mock_slack.build_channel_url.return_value = "https://slack.com/archives/C99999"

        incident = Incident.objects.create(
            title="Production is down",
            severity=IncidentSeverity.P1,
        )

        on_incident_created(incident)

        mock_create_ts.assert_called_once_with(incident, "C99999")


@pytest.mark.django_db
class TestLinearIssueTitle:
    def test_public_incident_without_sync_identifiers(self):
        incident = Incident.objects.create(
            title="Database outage",
            severity=IncidentSeverity.P1,
        )

        result = _linear_issue_title(incident, sync_identifiers=False)

        assert result == f"[{incident.incident_number}] Database outage"

    def test_public_incident_with_sync_identifiers(self):
        incident = Incident.objects.create(
            title="Database outage",
            severity=IncidentSeverity.P1,
        )

        result = _linear_issue_title(incident, sync_identifiers=True)

        assert result == "Database outage"

    def test_private_incident_without_sync_identifiers(self):
        incident = Incident.objects.create(
            title="Secret outage",
            severity=IncidentSeverity.P1,
            is_private=True,
        )

        result = _linear_issue_title(incident, sync_identifiers=False)

        assert result == f"[{incident.incident_number}] Private Incident"

    def test_private_incident_with_sync_identifiers(self):
        incident = Incident.objects.create(
            title="Secret outage",
            severity=IncidentSeverity.P1,
            is_private=True,
        )

        result = _linear_issue_title(incident, sync_identifiers=True)

        assert result == "Private Incident"


@pytest.mark.django_db
class TestResolveLinearUserId:
    def test_returns_none_for_no_user(self):
        mock_service = MagicMock()

        result = _resolve_linear_user_id(None, mock_service)

        assert result is None
        mock_service.get_user_by_email.assert_not_called()

    def test_returns_existing_external_profile(self):
        user = User.objects.create_user(
            username="dev@example.com",
            email="dev@example.com",
        )
        ExternalProfile.objects.create(
            user=user,
            type=ExternalProfileType.LINEAR,
            external_id="existing-linear-id",
        )
        mock_service = MagicMock()

        result = _resolve_linear_user_id(user, mock_service)

        assert result == "existing-linear-id"
        mock_service.get_user_by_email.assert_not_called()

    def test_falls_back_to_linear_api_and_creates_profile(self):
        user = User.objects.create_user(
            username="dev@example.com",
            email="dev@example.com",
        )
        mock_service = MagicMock()
        mock_service.get_user_by_email.return_value = {
            "id": "api-linear-id",
            "email": "dev@example.com",
        }

        result = _resolve_linear_user_id(user, mock_service)

        assert result == "api-linear-id"
        mock_service.get_user_by_email.assert_called_once_with("dev@example.com")
        assert ExternalProfile.objects.filter(
            user=user,
            type=ExternalProfileType.LINEAR,
            external_id="api-linear-id",
        ).exists()

    def test_returns_none_when_linear_api_returns_nothing(self):
        user = User.objects.create_user(
            username="dev@example.com",
            email="dev@example.com",
        )
        mock_service = MagicMock()
        mock_service.get_user_by_email.return_value = None

        result = _resolve_linear_user_id(user, mock_service)

        assert result is None
        assert not ExternalProfile.objects.filter(
            user=user,
            type=ExternalProfileType.LINEAR,
        ).exists()


@pytest.mark.django_db
class TestScheduleStatuspageReminder:
    CONFIGURED_DELAY_MINUTES = 15

    @pytest.fixture(autouse=True)
    def _configure_reminder_delay(self):
        with patch(
            "firetower.incidents.hooks.get_statuspage_initial_reminder_delay_minutes",
            return_value=self.CONFIGURED_DELAY_MINUTES,
        ):
            yield

    def _make_incident(self, **kwargs: IncidentSeverity | bool):
        defaults = {
            "title": "Test Incident",
            "status": IncidentStatus.ACTIVE,
            "severity": IncidentSeverity.P0,
        }
        defaults.update(kwargs)
        return Incident.objects.create(**defaults)

    def test_creates_schedule_for_p0(self):
        incident = self._make_incident(severity=IncidentSeverity.P0)
        _schedule_statuspage_reminder(incident)

        schedule = Schedule.objects.get(name=f"statuspage_reminder_{incident.id}")
        assert schedule.func == "firetower.incidents.tasks.send_statuspage_reminder"
        assert schedule.kwargs is not None
        stored_kwargs = ast.literal_eval(schedule.kwargs)
        assert stored_kwargs["incident_id"] == incident.id
        assert stored_kwargs["scheduled_at"] == incident.created_at.isoformat()
        assert schedule.schedule_type == Schedule.ONCE
        assert schedule.repeats == -1

    def test_creates_schedule_for_p1(self):
        incident = self._make_incident(severity=IncidentSeverity.P1)
        _schedule_statuspage_reminder(incident)

        assert Schedule.objects.filter(
            name=f"statuspage_reminder_{incident.id}"
        ).exists()

    def test_skips_for_private_incident(self):
        incident = self._make_incident(severity=IncidentSeverity.P0, is_private=True)
        _schedule_statuspage_reminder(incident)

        assert not Schedule.objects.filter(
            name=f"statuspage_reminder_{incident.id}"
        ).exists()

    def test_skips_for_p2(self):
        incident = self._make_incident(severity=IncidentSeverity.P2)
        _schedule_statuspage_reminder(incident)

        assert not Schedule.objects.filter(
            name=f"statuspage_reminder_{incident.id}"
        ).exists()

    def test_skips_for_p3(self):
        incident = self._make_incident(severity=IncidentSeverity.P3)
        _schedule_statuspage_reminder(incident)

        assert not Schedule.objects.filter(
            name=f"statuspage_reminder_{incident.id}"
        ).exists()

    def test_does_not_duplicate_schedule(self):
        incident = self._make_incident(severity=IncidentSeverity.P0)
        _schedule_statuspage_reminder(incident)
        _schedule_statuspage_reminder(incident)

        assert (
            Schedule.objects.filter(name=f"statuspage_reminder_{incident.id}").count()
            == 1
        )

    def test_concurrent_creation_preserves_original_next_run(self):
        incident = self._make_incident(severity=IncidentSeverity.P0)
        _schedule_statuspage_reminder(incident)
        original = Schedule.objects.get(name=f"statuspage_reminder_{incident.id}")
        original_next_run = original.next_run

        _schedule_statuspage_reminder(incident)
        original.refresh_from_db()
        assert original.next_run == original_next_run

    def test_schedule_next_run_uses_configured_delay_from_created_at(self):
        incident = self._make_incident(severity=IncidentSeverity.P0)
        _schedule_statuspage_reminder(incident)

        schedule = Schedule.objects.get(name=f"statuspage_reminder_{incident.id}")
        offset = max(
            0,
            self.CONFIGURED_DELAY_MINUTES - DEFAULT_STATUSPAGE_WARNING_BUFFER_MINUTES,
        )
        expected = incident.created_at + timedelta(minutes=offset)
        assert schedule.next_run == expected

    def test_re_escalation_updates_existing_schedule(self):
        incident = self._make_incident(severity=IncidentSeverity.P0)
        _schedule_statuspage_reminder(incident)
        original = Schedule.objects.get(name=f"statuspage_reminder_{incident.id}")
        original_next_run = original.next_run

        ref = timezone.now() + timedelta(hours=1)
        _schedule_statuspage_reminder(incident, reference_time=ref, allow_update=True)

        original.refresh_from_db()
        assert original.next_run != original_next_run
        offset = max(
            0,
            self.CONFIGURED_DELAY_MINUTES - DEFAULT_STATUSPAGE_WARNING_BUFFER_MINUTES,
        )
        assert original.next_run == ref + timedelta(minutes=offset)

    def test_schedule_clamps_negative_buffer_offset(self):
        incident = self._make_incident(severity=IncidentSeverity.P0)
        with patch(
            "firetower.incidents.hooks.get_statuspage_warning_buffer_minutes",
            return_value=self.CONFIGURED_DELAY_MINUTES + 10,
        ):
            _schedule_statuspage_reminder(incident)

        schedule = Schedule.objects.get(name=f"statuspage_reminder_{incident.id}")
        assert schedule.next_run == incident.created_at

    def test_skips_when_delay_not_configured(self):
        with patch(
            "firetower.incidents.hooks.get_statuspage_initial_reminder_delay_minutes",
            return_value=None,
        ):
            incident = self._make_incident(severity=IncidentSeverity.P0)
            _schedule_statuspage_reminder(incident)

        assert not Schedule.objects.filter(
            name=f"statuspage_reminder_{incident.id}"
        ).exists()

    @patch("firetower.incidents.hooks._create_status_channel_for_context")
    @patch("firetower.incidents.hooks._invite_oncall_to_channel")
    @patch("firetower.incidents.hooks._page_if_needed")
    @patch("firetower.incidents.hooks._slack_service")
    def test_on_incident_created_schedules_reminder(
        self,
        mock_slack: MagicMock,
        mock_page: MagicMock,
        mock_invite_oncall: MagicMock,
        mock_status_channel: MagicMock,
    ):
        mock_slack.create_channel.return_value = "C99999"
        mock_slack.build_channel_url.return_value = "https://slack.com/archives/C99999"

        incident = Incident.objects.create(
            title="P0 outage",
            severity=IncidentSeverity.P0,
        )

        on_incident_created(incident)

        assert Schedule.objects.filter(
            name=f"statuspage_reminder_{incident.id}"
        ).exists()

    @patch("firetower.incidents.hooks._create_status_channel")
    @patch("firetower.incidents.hooks._invite_oncall_users")
    @patch("firetower.incidents.hooks._page_if_needed")
    @patch("firetower.incidents.hooks._slack_service")
    def test_on_severity_changed_schedules_reminder(
        self,
        mock_slack: MagicMock,
        mock_page: MagicMock,
        mock_invite_oncall: MagicMock,
        mock_status_channel: MagicMock,
    ):
        incident = Incident.objects.create(
            title="Minor issue",
            severity=IncidentSeverity.P3,
            status=IncidentStatus.ACTIVE,
        )
        ExternalLink.objects.create(
            incident=incident,
            type=ExternalLinkType.SLACK,
            url="https://slack.com/archives/C99999",
        )
        mock_slack.parse_channel_id_from_url.return_value = "C99999"

        incident.severity = IncidentSeverity.P0
        incident.save()
        on_severity_changed(incident, IncidentSeverity.P3)

        assert Schedule.objects.filter(
            name=f"statuspage_reminder_{incident.id}"
        ).exists()

    @patch("firetower.incidents.hooks._slack_service")
    def test_on_severity_changed_no_reminder_for_downgrade(self, mock_slack: MagicMock):
        incident = Incident.objects.create(
            title="Big issue downgraded",
            severity=IncidentSeverity.P2,
            status=IncidentStatus.ACTIVE,
        )
        ExternalLink.objects.create(
            incident=incident,
            type=ExternalLinkType.SLACK,
            url="https://slack.com/archives/C99999",
        )
        mock_slack.parse_channel_id_from_url.return_value = "C99999"

        on_severity_changed(incident, IncidentSeverity.P0)

        assert not Schedule.objects.filter(
            name=f"statuspage_reminder_{incident.id}"
        ).exists()


@pytest.mark.django_db
class TestScheduleStatuspageFollowupReminder:
    CONFIGURED_FOLLOWUP_DELAY_MINUTES = 30

    @pytest.fixture(autouse=True)
    def _configure_followup_delay(self):
        with patch(
            "firetower.incidents.hooks.get_statuspage_followup_reminder_delay_minutes",
            return_value=self.CONFIGURED_FOLLOWUP_DELAY_MINUTES,
        ):
            yield

    def _make_incident(self, **kwargs: IncidentSeverity | bool | IncidentStatus):
        defaults = {
            "title": "Test Incident",
            "status": IncidentStatus.ACTIVE,
            "severity": IncidentSeverity.P0,
        }
        defaults.update(kwargs)
        return Incident.objects.create(**defaults)

    def test_creates_schedule_for_p0(self):
        incident = self._make_incident(severity=IncidentSeverity.P0)
        schedule_statuspage_followup_reminder(incident)

        schedule = Schedule.objects.get(
            name=f"statuspage_followup_reminder_{incident.id}"
        )
        assert (
            schedule.func
            == "firetower.incidents.tasks.send_statuspage_followup_reminder"
        )
        assert schedule.kwargs is not None
        parsed_kwargs = ast.literal_eval(schedule.kwargs)
        assert parsed_kwargs["incident_id"] == incident.id
        assert "scheduled_at" in parsed_kwargs
        assert parsed_kwargs["reschedule_count"] == 0
        assert schedule.schedule_type == Schedule.ONCE
        assert schedule.repeats == -1

    def test_creates_schedule_for_p1(self):
        incident = self._make_incident(severity=IncidentSeverity.P1)
        schedule_statuspage_followup_reminder(incident)

        assert Schedule.objects.filter(
            name=f"statuspage_followup_reminder_{incident.id}"
        ).exists()

    def test_skips_for_private_incident(self):
        incident = self._make_incident(severity=IncidentSeverity.P0, is_private=True)
        schedule_statuspage_followup_reminder(incident)

        assert not Schedule.objects.filter(
            name=f"statuspage_followup_reminder_{incident.id}"
        ).exists()

    def test_skips_for_p2(self):
        incident = self._make_incident(severity=IncidentSeverity.P2)
        schedule_statuspage_followup_reminder(incident)

        assert not Schedule.objects.filter(
            name=f"statuspage_followup_reminder_{incident.id}"
        ).exists()

    def test_skips_for_done_status(self):
        incident = self._make_incident(
            severity=IncidentSeverity.P0, status=IncidentStatus.DONE
        )
        schedule_statuspage_followup_reminder(incident)

        assert not Schedule.objects.filter(
            name=f"statuspage_followup_reminder_{incident.id}"
        ).exists()

    def test_skips_for_mitigated_status(self):
        incident = self._make_incident(
            severity=IncidentSeverity.P0, status=IncidentStatus.MITIGATED
        )
        schedule_statuspage_followup_reminder(incident)

        assert not Schedule.objects.filter(
            name=f"statuspage_followup_reminder_{incident.id}"
        ).exists()

    def test_skips_for_cancelled_status(self):
        incident = self._make_incident(
            severity=IncidentSeverity.P0, status=IncidentStatus.CANCELED
        )
        schedule_statuspage_followup_reminder(incident)

        assert not Schedule.objects.filter(
            name=f"statuspage_followup_reminder_{incident.id}"
        ).exists()

    def test_schedule_next_run_uses_configured_delay(self):
        before = timezone.now()
        incident = self._make_incident(severity=IncidentSeverity.P0)
        schedule_statuspage_followup_reminder(incident)
        after = timezone.now()

        schedule = Schedule.objects.get(
            name=f"statuspage_followup_reminder_{incident.id}"
        )
        delay = (
            self.CONFIGURED_FOLLOWUP_DELAY_MINUTES
            - DEFAULT_STATUSPAGE_WARNING_BUFFER_MINUTES
        )
        expected_min = before + timedelta(minutes=delay)
        expected_max = after + timedelta(minutes=delay)
        assert schedule.next_run is not None
        assert expected_min <= schedule.next_run <= expected_max

    def test_skips_when_followup_delay_not_configured(self):
        with patch(
            "firetower.incidents.hooks.get_statuspage_followup_reminder_delay_minutes",
            return_value=None,
        ):
            incident = self._make_incident(severity=IncidentSeverity.P0)
            schedule_statuspage_followup_reminder(incident)

        assert not Schedule.objects.filter(
            name=f"statuspage_followup_reminder_{incident.id}"
        ).exists()

    def test_cancel_deletes_existing_schedule(self):
        incident = self._make_incident(severity=IncidentSeverity.P0)
        schedule_statuspage_followup_reminder(incident)

        cancel_statuspage_followup_reminder(incident)

        assert not Schedule.objects.filter(
            name=f"statuspage_followup_reminder_{incident.id}"
        ).exists()

    def test_resets_schedule_on_repeated_call(self):
        incident = self._make_incident(severity=IncidentSeverity.P0)
        schedule_statuspage_followup_reminder(incident)

        first_schedule = Schedule.objects.get(
            name=f"statuspage_followup_reminder_{incident.id}"
        )
        first_next_run = first_schedule.next_run

        schedule_statuspage_followup_reminder(incident)

        assert (
            Schedule.objects.filter(
                name=f"statuspage_followup_reminder_{incident.id}"
            ).count()
            == 1
        )
        updated_schedule = Schedule.objects.get(
            name=f"statuspage_followup_reminder_{incident.id}"
        )
        assert updated_schedule.next_run is not None
        assert first_next_run is not None
        assert updated_schedule.next_run >= first_next_run


@pytest.mark.django_db
class TestCreateLinearParentIssueBookmark:
    @patch("firetower.incidents.hooks._slack_service")
    @patch("firetower.incidents.hooks._get_linear_service")
    def test_adds_bookmark_when_channel_id_provided(
        self, mock_get_linear: MagicMock, mock_slack: MagicMock, settings: Settings
    ):
        settings.LINEAR = {"TEAM_ID": "team-1"}
        mock_linear = mock_get_linear.return_value
        mock_linear.create_issue.return_value = {
            "id": "issue-1",
            "url": "https://linear.app/team/issue/ENG-123",
        }

        incident = Incident.objects.create(
            title="Test Incident",
            severity=IncidentSeverity.P1,
        )

        create_linear_parent_issue(incident, channel_id="C99999")

        mock_slack.add_bookmark.assert_called_once_with(
            "C99999", "Linear Issue", "https://linear.app/team/issue/ENG-123"
        )

    @patch("firetower.incidents.hooks._slack_service")
    @patch("firetower.incidents.hooks._get_linear_service")
    def test_no_bookmark_when_no_channel_id(
        self, mock_get_linear: MagicMock, mock_slack: MagicMock, settings: Settings
    ):
        settings.LINEAR = {"TEAM_ID": "team-1"}
        mock_linear = mock_get_linear.return_value
        mock_linear.create_issue.return_value = {
            "id": "issue-1",
            "url": "https://linear.app/team/issue/ENG-123",
        }

        incident = Incident.objects.create(
            title="Test Incident",
            severity=IncidentSeverity.P1,
        )

        create_linear_parent_issue(incident)

        mock_slack.add_bookmark.assert_not_called()

    @patch("firetower.incidents.hooks._slack_service")
    @patch("firetower.incidents.hooks._get_linear_service")
    def test_bookmark_failure_does_not_raise(
        self, mock_get_linear: MagicMock, mock_slack: MagicMock, settings: Settings
    ):
        settings.LINEAR = {"TEAM_ID": "team-1"}
        mock_linear = mock_get_linear.return_value
        mock_linear.create_issue.return_value = {
            "id": "issue-1",
            "url": "https://linear.app/team/issue/ENG-123",
        }
        mock_slack.add_bookmark.side_effect = RuntimeError("bookmark boom")

        incident = Incident.objects.create(
            title="Test Incident",
            severity=IncidentSeverity.P1,
        )

        create_linear_parent_issue(incident, channel_id="C99999")

        link = ExternalLink.objects.get(incident=incident, type=ExternalLinkType.LINEAR)
        assert link.url == "https://linear.app/team/issue/ENG-123"

    @patch("firetower.incidents.hooks._slack_service")
    @patch("firetower.incidents.hooks._get_linear_service")
    def test_no_bookmark_when_linear_creation_fails(
        self, mock_get_linear: MagicMock, mock_slack: MagicMock, settings: Settings
    ):
        settings.LINEAR = {"TEAM_ID": "team-1"}
        mock_linear = mock_get_linear.return_value
        mock_linear.create_issue.return_value = None

        incident = Incident.objects.create(
            title="Test Incident",
            severity=IncidentSeverity.P1,
        )

        create_linear_parent_issue(incident, channel_id="C99999")

        mock_slack.add_bookmark.assert_not_called()


@pytest.mark.django_db
class TestNotionMetadataSync:
    @pytest.fixture
    def notion(self, settings: Settings):
        settings.NOTION = {"INTEGRATION_TOKEN": "test-token", "DATABASE_ID": "db-id"}
        settings.FIRETOWER_BASE_URL = "https://firetower.example.com"
        with patch("firetower.incidents.hooks.NotionService.from_settings") as factory:
            yield factory.return_value

    @pytest.fixture
    def incident(self) -> Incident:
        incident = Incident.objects.create(
            title="Updated title", severity=IncidentSeverity.P2
        )
        ExternalLink.objects.create(
            incident=incident,
            type=ExternalLinkType.NOTION,
            url="https://notion.so/Title-abc123def456abc123def456abc123de",
        )
        return incident

    @pytest.mark.parametrize("has_captain", [False, True])
    def test_refreshes_existing_metadata(
        self, notion: MagicMock, incident: Incident, has_captain: bool
    ):
        if has_captain:
            incident.captain = User.objects.create_user(
                username="captain@sentry.io",
                email="captain@sentry.io",
            )
        _sync_notion_metadata(incident)

        notion.update_postmortem_page.assert_called_once_with(
            page_id="abc123de-f456-abc1-23de-f456abc123de",
            incident_number=incident.incident_number,
            incident_title="Updated title",
            incident_url=f"https://firetower.example.com/{incident.incident_number}",
            incident_date=incident.created_at,
            severity="P2",
            captain_email="captain@sentry.io" if has_captain else None,
        )
        notion.create_postmortem_page.assert_not_called()

    def test_skips_private_incidents(self, notion: MagicMock, incident: Incident):
        incident.is_private = True
        _sync_notion_metadata(incident)
        notion.update_postmortem_page.assert_not_called()

    def test_skips_when_not_configured(
        self, notion: MagicMock, incident: Incident, settings: Settings
    ):
        settings.NOTION = None
        _sync_notion_metadata(incident)
        notion.update_postmortem_page.assert_not_called()

    @pytest.mark.parametrize("url", [None, "", "https://notion.so/invalid"])
    def test_skips_missing_or_invalid_postmortem(
        self, notion: MagicMock, incident: Incident, url: str | None
    ):
        if url is None:
            incident.external_links.all().delete()
        else:
            incident.external_links.update(url=url)
        _sync_notion_metadata(incident)
        notion.update_postmortem_page.assert_not_called()
        notion.create_postmortem_page.assert_not_called()

    def test_notion_failure_does_not_break_update(
        self, notion: MagicMock, incident: Incident, caplog: pytest.LogCaptureFixture
    ):
        notion.update_postmortem_page.side_effect = RuntimeError("Notion unavailable")
        with patch("firetower.incidents.hooks._slack_service"):
            on_incident_updated(incident, old_title="Old title")
        assert "Failed to sync Notion metadata" in caplog.text

    @pytest.mark.parametrize(
        "changes,should_sync",
        [
            ({"old_title": "Old title"}, True),
            ({"old_severity": IncidentSeverity.P1}, True),
            ({"captain_changed": True}, True),
            (
                {
                    "old_title": "Old",
                    "old_severity": IncidentSeverity.P1,
                    "captain_changed": True,
                },
                True,
            ),
            ({}, False),
            ({"old_status": IncidentStatus.ACTIVE}, False),
            ({"visibility_changed": True}, False),
        ],
    )
    def test_syncs_once_for_relevant_changes(
        self, incident: Incident, changes: dict[str, Any], should_sync: bool
    ):
        with (
            patch("firetower.incidents.hooks._slack_service"),
            patch("firetower.incidents.hooks._sync_notion_metadata") as sync,
        ):
            on_incident_updated(incident, **changes)
        if should_sync:
            sync.assert_called_once_with(incident)
        else:
            sync.assert_not_called()


@pytest.mark.django_db
class TestOnIncidentUpdated:
    def _make_incident(
        self, **kwargs: IncidentSeverity | IncidentStatus | User | bool | str | None
    ):
        defaults = {
            "title": "Test Incident",
            "severity": IncidentSeverity.P2,
            "status": IncidentStatus.ACTIVE,
        }
        defaults.update(kwargs)
        return Incident.objects.create(**defaults)

    def _link_slack(self, incident: Incident, channel_id: str = "C12345"):
        ExternalLink.objects.create(
            incident=incident,
            type=ExternalLinkType.SLACK,
            url=f"https://slack.com/archives/{channel_id}",
        )

    @patch("firetower.incidents.hooks._create_status_channel")
    @patch("firetower.incidents.hooks._invite_oncall_users")
    @patch("firetower.incidents.hooks._page_if_needed")
    @patch("firetower.incidents.hooks._slack_service")
    def test_posts_single_message_for_multiple_changes(
        self,
        mock_slack: MagicMock,
        mock_page: MagicMock,
        mock_invite_oncall: MagicMock,
        mock_status_channel: MagicMock,
    ):
        mock_slack.parse_channel_id_from_url.return_value = "C12345"
        mock_page.return_value = set()

        captain = User.objects.create_user(
            username="cap@example.com",
            email="cap@example.com",
            first_name="Jane",
            last_name="Doe",
        )
        ExternalProfile.objects.create(
            user=captain,
            type=ExternalProfileType.SLACK,
            external_id="U_CAP",
        )
        incident = self._make_incident(
            severity=IncidentSeverity.P1,
            status=IncidentStatus.MITIGATED,
            captain=captain,
        )
        self._link_slack(incident)

        on_incident_updated(
            incident,
            old_status=IncidentStatus.ACTIVE,
            old_severity=IncidentSeverity.P2,
            captain_changed=True,
        )

        mock_slack.post_message.assert_called_once()
        msg = mock_slack.post_message.call_args[0][1]
        assert "- Status:" in msg
        assert "- Severity:" in msg
        assert "- Captain: <@U_CAP>" in msg

    @patch("firetower.incidents.hooks._slack_service")
    def test_posts_bullet_for_single_change(self, mock_slack: MagicMock):
        mock_slack.parse_channel_id_from_url.return_value = "C12345"

        incident = self._make_incident(status=IncidentStatus.MITIGATED)
        self._link_slack(incident)

        on_incident_updated(incident, old_status=IncidentStatus.ACTIVE)

        mock_slack.post_message.assert_called_once()
        msg = mock_slack.post_message.call_args[0][1]
        assert "- Status: Active -> Mitigated" in msg

    @patch("firetower.incidents.hooks.sync_linear_parent_issue_status")
    def test_syncs_linear_parent_status_when_incident_status_changes(
        self, mock_sync_status: MagicMock
    ):
        incident = self._make_incident(status=IncidentStatus.ACTIVE)

        on_incident_updated(incident, old_status=IncidentStatus.MITIGATED)

        mock_sync_status.assert_called_once_with(incident)

    @patch("firetower.incidents.hooks._slack_service")
    def test_includes_actor_attribution(self, mock_slack: MagicMock):
        mock_slack.parse_channel_id_from_url.return_value = "C12345"

        actor = User.objects.create_user(
            username="actor@example.com", email="actor@example.com"
        )
        ExternalProfile.objects.create(
            user=actor,
            type=ExternalProfileType.SLACK,
            external_id="U_ACTOR",
        )
        incident = self._make_incident(status=IncidentStatus.MITIGATED)
        self._link_slack(incident)

        on_incident_updated(incident, old_status=IncidentStatus.ACTIVE, actor=actor)

        msg = mock_slack.post_message.call_args[0][1]
        assert "<@U_ACTOR>" in msg
        assert "updated incident:" in msg

    @patch("firetower.incidents.hooks._slack_service")
    def test_actor_name_fallback_when_no_slack_profile(self, mock_slack: MagicMock):
        mock_slack.parse_channel_id_from_url.return_value = "C12345"

        actor = User.objects.create_user(
            username="actor@example.com",
            email="actor@example.com",
            first_name="Alice",
            last_name="Smith",
        )
        incident = self._make_incident(status=IncidentStatus.MITIGATED)
        self._link_slack(incident)

        on_incident_updated(incident, old_status=IncidentStatus.ACTIVE, actor=actor)

        msg = mock_slack.post_message.call_args[0][1]
        assert "Alice Smith updated incident:" in msg

    @patch("firetower.incidents.hooks._slack_service")
    def test_no_actor_falls_back_to_generic_header(self, mock_slack: MagicMock):
        mock_slack.parse_channel_id_from_url.return_value = "C12345"

        incident = self._make_incident(status=IncidentStatus.MITIGATED)
        self._link_slack(incident)

        on_incident_updated(incident, old_status=IncidentStatus.ACTIVE)

        msg = mock_slack.post_message.call_args[0][1]
        assert msg.startswith("Incident updated:")

    @patch("firetower.incidents.hooks._slack_service")
    def test_sets_topic_once_when_severity_and_captain_change(
        self, mock_slack: MagicMock
    ):
        mock_slack.parse_channel_id_from_url.return_value = "C12345"

        captain = User.objects.create_user(
            username="cap2@example.com",
            email="cap2@example.com",
            first_name="Bob",
            last_name="Lead",
        )
        ExternalProfile.objects.create(
            user=captain,
            type=ExternalProfileType.SLACK,
            external_id="U_CAP2",
        )
        incident = self._make_incident(severity=IncidentSeverity.P3, captain=captain)
        self._link_slack(incident)

        on_incident_updated(
            incident, old_severity=IncidentSeverity.P4, captain_changed=True
        )

        mock_slack.set_all_channel_topics.assert_called_once()

    @patch("firetower.incidents.hooks._slack_service")
    def test_no_message_when_nothing_changed(self, mock_slack: MagicMock):
        mock_slack.parse_channel_id_from_url.return_value = "C12345"

        incident = self._make_incident()
        self._link_slack(incident)

        on_incident_updated(incident)

        mock_slack.post_message.assert_not_called()

    @patch("firetower.incidents.hooks._slack_service")
    def test_no_message_without_slack_link(self, mock_slack: MagicMock):
        mock_slack.parse_channel_id_from_url.return_value = None

        incident = self._make_incident()

        on_incident_updated(incident, old_status=IncidentStatus.ACTIVE)

        mock_slack.post_message.assert_not_called()

    @patch("firetower.incidents.hooks._slack_service")
    def test_captain_name_fallback_when_no_slack_profile(self, mock_slack: MagicMock):
        mock_slack.parse_channel_id_from_url.return_value = "C12345"

        captain = User.objects.create_user(
            username="cap3@example.com",
            email="cap3@example.com",
            first_name="Carol",
            last_name="Jones",
        )
        incident = self._make_incident(captain=captain)
        self._link_slack(incident)

        on_incident_updated(incident, captain_changed=True)

        msg = mock_slack.post_message.call_args[0][1]
        assert "Carol Jones" in msg

    @patch("firetower.incidents.hooks._slack_service")
    def test_no_captain_line_when_captain_cleared(self, mock_slack: MagicMock):
        mock_slack.parse_channel_id_from_url.return_value = "C12345"

        incident = self._make_incident(captain=None)
        self._link_slack(incident)

        on_incident_updated(incident, captain_changed=True)

        mock_slack.set_all_channel_topics.assert_called_once()
        mock_slack.post_message.assert_not_called()

    @patch("firetower.slack_app.handlers.dumpslack.trigger_slack_dump_async")
    @patch("firetower.slack_app.bolt.get_bolt_app")
    @patch("firetower.incidents.hooks._slack_service")
    def test_triggers_slack_dump_on_resolved_status(
        self, mock_slack: MagicMock, mock_bolt: MagicMock, mock_dump_async: MagicMock
    ):
        mock_slack.parse_channel_id_from_url.return_value = "C12345"
        mock_client = MagicMock()
        mock_bolt.return_value.client = mock_client

        incident = self._make_incident(status=IncidentStatus.POSTMORTEM)
        self._link_slack(incident)

        on_incident_updated(incident, old_status=IncidentStatus.MITIGATED)

        mock_dump_async.assert_called_once_with(mock_client, "C12345", incident)

    @patch("firetower.incidents.hooks.cancel_statuspage_followup_reminder")
    @patch("firetower.incidents.hooks._slack_service")
    def test_cancels_statuspage_followup_on_active_to_mitigated(
        self, mock_slack: MagicMock, mock_cancel: MagicMock
    ):
        mock_slack.parse_channel_id_from_url.return_value = "C12345"

        incident = self._make_incident(status=IncidentStatus.MITIGATED)
        self._link_slack(incident)

        on_incident_updated(incident, old_status=IncidentStatus.ACTIVE)

        mock_cancel.assert_called_once_with(incident)

    @patch("firetower.incidents.hooks.schedule_statuspage_followup_reminder")
    @patch("firetower.incidents.hooks._slack_service")
    def test_schedules_statuspage_followup_on_mitigated_to_active(
        self, mock_slack: MagicMock, mock_schedule: MagicMock
    ):
        mock_slack.parse_channel_id_from_url.return_value = "C12345"

        incident = self._make_incident(status=IncidentStatus.ACTIVE)
        self._link_slack(incident)

        on_incident_updated(incident, old_status=IncidentStatus.MITIGATED)

        mock_schedule.assert_called_once_with(incident)

    @patch("firetower.incidents.hooks.resolve_pages_for_incident")
    @patch("firetower.incidents.hooks._slack_service")
    def test_resolves_pages_on_active_to_mitigated(
        self, mock_slack: MagicMock, mock_resolve: MagicMock
    ):
        mock_slack.parse_channel_id_from_url.return_value = "C12345"

        incident = self._make_incident(status=IncidentStatus.MITIGATED)
        self._link_slack(incident)

        on_incident_updated(incident, old_status=IncidentStatus.ACTIVE)

        mock_resolve.assert_called_once_with(incident)

    @patch("firetower.incidents.hooks.resolve_pages_for_incident")
    @patch("firetower.incidents.hooks._slack_service")
    def test_resolves_pages_on_active_to_canceled(
        self, mock_slack: MagicMock, mock_resolve: MagicMock
    ):
        mock_slack.parse_channel_id_from_url.return_value = "C12345"

        incident = self._make_incident(status=IncidentStatus.CANCELED)
        self._link_slack(incident)

        on_incident_updated(incident, old_status=IncidentStatus.ACTIVE)

        mock_resolve.assert_called_once_with(incident)

    @patch("firetower.incidents.hooks.resolve_pages_for_incident")
    @patch("firetower.incidents.hooks._slack_service")
    def test_does_not_resolve_pages_on_no_status_change(
        self, mock_slack: MagicMock, mock_resolve: MagicMock
    ):
        mock_slack.parse_channel_id_from_url.return_value = "C12345"

        incident = self._make_incident(status=IncidentStatus.ACTIVE)
        self._link_slack(incident)

        on_incident_updated(incident, old_title="Old title")

        mock_resolve.assert_not_called()

    @patch("firetower.incidents.hooks.resolve_pages_for_incident")
    @patch("firetower.incidents.hooks._slack_service")
    def test_does_not_resolve_pages_on_reopen(
        self, mock_slack: MagicMock, mock_resolve: MagicMock
    ):
        mock_slack.parse_channel_id_from_url.return_value = "C12345"

        incident = self._make_incident(status=IncidentStatus.ACTIVE)
        self._link_slack(incident)

        on_incident_updated(incident, old_status=IncidentStatus.MITIGATED)

        mock_resolve.assert_not_called()

    @patch("firetower.incidents.hooks.resolve_pages_for_incident")
    @patch("firetower.incidents.hooks._slack_service")
    def test_does_not_resolve_pages_from_terminal_status(
        self, mock_slack: MagicMock, mock_resolve: MagicMock
    ):
        # Postmortem is not an active status, so a later transition to Done
        # should not re-resolve (pages were already resolved at mitigation).
        mock_slack.parse_channel_id_from_url.return_value = "C12345"

        incident = self._make_incident(status=IncidentStatus.DONE)
        self._link_slack(incident)

        on_incident_updated(incident, old_status=IncidentStatus.POSTMORTEM)

        mock_resolve.assert_not_called()

    @patch("firetower.incidents.hooks.resolve_pages_for_incident")
    @patch("firetower.incidents.hooks._slack_service")
    def test_re_resolves_pages_on_mitigated_to_postmortem(
        self, mock_slack: MagicMock, mock_resolve: MagicMock
    ):
        # Mitigated is still an active status, so a transition to a terminal
        # state re-resolves. This is a harmless idempotent 202 no-op.
        mock_slack.parse_channel_id_from_url.return_value = "C12345"

        incident = self._make_incident(status=IncidentStatus.POSTMORTEM)
        self._link_slack(incident)

        on_incident_updated(incident, old_status=IncidentStatus.MITIGATED)

        mock_resolve.assert_called_once_with(incident)

    @patch("firetower.incidents.hooks.PagerDutyService")
    @patch("firetower.incidents.hooks._slack_service")
    def test_resolve_failure_does_not_break_update(
        self, mock_slack: MagicMock, mock_pd_cls: MagicMock
    ):
        mock_slack.parse_channel_id_from_url.return_value = "C12345"
        mock_pd_cls.side_effect = Exception("pd down")

        incident = self._make_incident(status=IncidentStatus.MITIGATED)
        self._link_slack(incident)

        # Must not raise even if PagerDuty resolve blows up.
        on_incident_updated(incident, old_status=IncidentStatus.ACTIVE)

    @patch("firetower.incidents.hooks.schedule_statuspage_followup_reminder")
    @patch("firetower.incidents.hooks._schedule_statuspage_reminder")
    @patch("firetower.incidents.hooks._create_status_channel")
    @patch("firetower.incidents.hooks._invite_oncall_users")
    @patch("firetower.incidents.hooks._page_if_needed")
    @patch("firetower.incidents.hooks._slack_service")
    def test_severity_escalation_side_effects(
        self,
        mock_slack: MagicMock,
        mock_page: MagicMock,
        mock_invite_oncall: MagicMock,
        mock_status_channel: MagicMock,
        mock_statuspage: MagicMock,
        mock_followup: MagicMock,
    ):
        mock_slack.parse_channel_id_from_url.return_value = "C12345"

        incident = self._make_incident(
            severity=IncidentSeverity.P0,
            status=IncidentStatus.ACTIVE,
        )
        self._link_slack(incident)

        on_incident_updated(incident, old_severity=IncidentSeverity.P2)

        mock_page.assert_called_once()
        mock_invite_oncall.assert_called_once()
        mock_status_channel.assert_called_once()
        mock_statuspage.assert_called_once()
        mock_followup.assert_called_once()

    @patch("firetower.incidents.hooks._slack_service")
    def test_captain_invited_to_channel(self, mock_slack: MagicMock):
        mock_slack.parse_channel_id_from_url.return_value = "C12345"

        captain = User.objects.create_user(
            username="cap4@example.com",
            email="cap4@example.com",
            first_name="Dave",
            last_name="Lead",
        )
        ExternalProfile.objects.create(
            user=captain,
            type=ExternalProfileType.SLACK,
            external_id="U_CAP4",
        )
        incident = self._make_incident(captain=captain)
        self._link_slack(incident)

        on_incident_updated(incident, captain_changed=True)

        mock_slack.invite_to_channel.assert_called_once_with("C12345", ["U_CAP4"])

    @patch("firetower.slack_app.handlers.dumpslack.trigger_slack_dump_async")
    @patch("firetower.slack_app.bolt.get_bolt_app")
    @patch("firetower.incidents.hooks._slack_service")
    def test_visibility_posted_separately(
        self, mock_slack: MagicMock, mock_bolt: MagicMock, mock_dump_async: MagicMock
    ):
        mock_slack.parse_channel_id_from_url.return_value = "C12345"

        incident = self._make_incident(status=IncidentStatus.MITIGATED, is_private=True)
        self._link_slack(incident)

        on_incident_updated(
            incident,
            old_status=IncidentStatus.ACTIVE,
            visibility_changed=True,
        )

        assert mock_slack.post_message.call_count == 2
        messages = [c[0][1] for c in mock_slack.post_message.call_args_list]
        assert any("- Status:" in m for m in messages)
        assert any("private" in m for m in messages)

    @pytest.mark.parametrize(
        ("severity", "priority"),
        [
            (IncidentSeverity.P0, 1),
            (IncidentSeverity.P1, 2),
            (IncidentSeverity.P2, 3),
            (IncidentSeverity.P3, 4),
            (IncidentSeverity.P4, 0),
        ],
    )
    @patch("firetower.incidents.hooks._get_linear_service")
    @patch("firetower.incidents.hooks._slack_service")
    def test_syncs_linear_priority_on_severity_change(
        self,
        mock_slack: MagicMock,
        mock_get_linear: MagicMock,
        settings: Settings,
        severity: IncidentSeverity,
        priority: int,
    ):
        settings.LINEAR = {"TEAM_ID": "team-1"}
        mock_slack.parse_channel_id_from_url.return_value = None
        incident = self._make_incident(
            severity=severity, linear_parent_issue_id="linear-issue-id"
        )

        on_incident_updated(incident, old_severity=IncidentSeverity.P2)

        mock_get_linear.return_value.update_issue.assert_any_call(
            "linear-issue-id", priority=priority
        )

    @patch("firetower.incidents.hooks._get_linear_service")
    @patch("firetower.incidents.hooks._slack_service")
    def test_syncs_linear_assignee_on_captain_change(
        self, mock_slack: MagicMock, mock_get_linear: MagicMock, settings: Settings
    ):
        settings.LINEAR = {"TEAM_ID": "team-1"}
        mock_slack.parse_channel_id_from_url.return_value = None
        mock_service = mock_get_linear.return_value
        mock_service.update_issue.return_value = True

        captain = User.objects.create_user(
            username="cap@example.com", email="cap@example.com"
        )
        ExternalProfile.objects.create(
            user=captain,
            type=ExternalProfileType.LINEAR,
            external_id="linear-captain-id",
        )
        incident = self._make_incident(
            captain=captain, linear_parent_issue_id="linear-issue-id"
        )

        on_incident_updated(incident, captain_changed=True)

        mock_service.update_issue.assert_any_call(
            "linear-issue-id", assignee_id="linear-captain-id"
        )

    @patch("firetower.incidents.hooks._get_linear_service")
    @patch("firetower.incidents.hooks._slack_service")
    def test_unassigns_linear_parent_when_no_captain(
        self, mock_slack: MagicMock, mock_get_linear: MagicMock, settings: Settings
    ):
        settings.LINEAR = {"TEAM_ID": "team-1"}
        mock_slack.parse_channel_id_from_url.return_value = None
        mock_service = mock_get_linear.return_value
        mock_service.update_issue.return_value = True

        incident = self._make_incident(
            captain=None, linear_parent_issue_id="linear-issue-id"
        )

        on_incident_updated(incident, captain_changed=True)

        mock_service.update_issue.assert_any_call("linear-issue-id", assignee_id=None)

    @patch("firetower.incidents.hooks._get_linear_service")
    @patch("firetower.incidents.hooks._slack_service")
    def test_does_not_sync_linear_assignee_without_captain_change(
        self, mock_slack: MagicMock, mock_get_linear: MagicMock, settings: Settings
    ):
        settings.LINEAR = {"TEAM_ID": "team-1"}
        mock_slack.parse_channel_id_from_url.return_value = None

        incident = self._make_incident(
            status=IncidentStatus.MITIGATED,
            linear_parent_issue_id="linear-issue-id",
        )

        on_incident_updated(incident, old_status=IncidentStatus.ACTIVE)

        mock_get_linear.return_value.update_issue.assert_not_called()


@pytest.mark.django_db
class TestOnStatusChannelRequested:
    @patch("firetower.incidents.hooks._slack_service")
    def test_creates_status_channel_for_low_severity(
        self, mock_slack: MagicMock, settings: Settings
    ):
        settings.SLACK = {"AUTO_INVITE": {}}
        mock_slack.parse_channel_id_from_url.return_value = "C_MAIN"
        mock_slack.create_channel.return_value = "C_STATUS"
        mock_slack.build_channel_url.return_value = (
            "https://slack.com/archives/C_STATUS"
        )
        incident = Incident.objects.create(title="Minor", severity=IncidentSeverity.P3)
        ExternalLink.objects.create(
            incident=incident,
            type=ExternalLinkType.SLACK,
            url="https://slack.com/archives/C_MAIN",
        )

        on_status_channel_requested(incident)

        mock_slack.create_channel.assert_called_once()
        assert incident.external_links.filter(
            type=ExternalLinkType.SLACK_STATUS
        ).exists()

    @patch("firetower.incidents.hooks._slack_service")
    def test_noop_when_status_channel_exists(self, mock_slack: MagicMock):
        mock_slack.parse_channel_id_from_url.return_value = "C_MAIN"
        incident = Incident.objects.create(title="Minor", severity=IncidentSeverity.P3)
        ExternalLink.objects.create(
            incident=incident,
            type=ExternalLinkType.SLACK,
            url="https://slack.com/archives/C_MAIN",
        )
        ExternalLink.objects.create(
            incident=incident,
            type=ExternalLinkType.SLACK_STATUS,
            url="https://slack.com/archives/C_STATUS",
        )

        on_status_channel_requested(incident)

        mock_slack.create_channel.assert_not_called()

    @patch("firetower.incidents.hooks._slack_service")
    def test_noop_without_incident_channel(self, mock_slack: MagicMock):
        incident = Incident.objects.create(title="Minor", severity=IncidentSeverity.P3)

        on_status_channel_requested(incident)

        mock_slack.create_channel.assert_not_called()
