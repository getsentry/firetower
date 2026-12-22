from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from django.contrib.auth.models import User
from django.db import OperationalError
from pytest_django import Settings

from firetower.incidents.models import (
    Incident,
    IncidentSeverity,
    IncidentStatus,
    Tag,
    TagType,
    TimelineEventType,
)
from firetower.slack_app.handlers.resolved import (
    POSTMORTEM_DONE_CALLBACK_ID,
    RESOLVED_CALLBACK_ID,
    _build_resolved_modal,
    handle_resolved_command,
    handle_resolved_submission,
)

from .conftest import CHANNEL_ID


def _make_resolved_view(
    severity: str = "P1",
    captain: str | None = "U_CAPTAIN",
    title: str = "Test Incident",
    description: str = "Updated desc",
    impact_summary: str = "Updated impact",
    impact_type_tags: tuple[str, ...] = ("Degraded Service",),
    service_tier: str | None = "T1",
    affected_service_tags: tuple[str, ...] = ("api-server",),
    affected_region_tags: tuple[str, ...] = ("us-east-1",),
    callback_id: str = RESOLVED_CALLBACK_ID,
):
    def _options(values: tuple[str, ...]):
        return [{"value": v} for v in values]

    state_values: dict[str, Any] = {
        "captain_block": {"captain_select": {"selected_user": captain}},
        "title_block": {"title": {"value": title}},
        "description_block": {"description": {"value": description}},
        "impact_summary_block": {"impact_summary": {"value": impact_summary}},
        "impact_type_block": {
            "impact_type_tags": {"selected_options": _options(impact_type_tags)}
        },
        "affected_service_block": {
            "affected_service_tags": {
                "selected_options": _options(affected_service_tags)
            }
        },
        "affected_region_block": {
            "affected_region_tags": {"selected_options": _options(affected_region_tags)}
        },
    }
    if severity is not None:
        state_values["severity_block"] = {
            "severity_select": {"selected_option": {"value": severity}}
        }
    else:
        state_values["severity_block"] = {"severity_select": {}}
    if service_tier is not None:
        state_values["service_tier_block"] = {
            "service_tier_select": {"selected_option": {"value": service_tier}}
        }
    else:
        state_values["service_tier_block"] = {"service_tier_select": {}}
    return {
        "callback_id": callback_id,
        "private_metadata": CHANNEL_ID,
        "state": {"values": state_values},
    }


@pytest.mark.django_db
class TestResolvedCommand:
    @pytest.mark.parametrize(
        ("status", "callback_id", "submit_text"),
        [
            (IncidentStatus.ACTIVE, RESOLVED_CALLBACK_ID, "Submit"),
            (IncidentStatus.MITIGATED, RESOLVED_CALLBACK_ID, "Submit"),
            (IncidentStatus.POSTMORTEM, POSTMORTEM_DONE_CALLBACK_ID, "Mark Done"),
        ],
    )
    @patch("firetower.slack_app.bolt.get_bolt_app")
    def test_opens_editable_modal_for_status(
        self,
        mock_get_bolt_app: MagicMock,
        incident: Incident,
        status: IncidentStatus,
        callback_id: str,
        submit_text: str,
    ):
        incident.status = status
        incident.save(update_fields=["status"])
        ack = MagicMock()
        body = {"channel_id": CHANNEL_ID, "trigger_id": "T12345"}
        command = {"command": "/ft"}
        respond = MagicMock()

        handle_resolved_command(ack, body, command, respond)

        ack.assert_called_once()
        mock_get_bolt_app.return_value.client.views_open.assert_called_once()
        view = mock_get_bolt_app.return_value.client.views_open.call_args[1]["view"]
        assert view["callback_id"] == callback_id
        assert view["submit"]["text"] == submit_text
        title = next(b for b in view["blocks"] if b.get("block_id") == "title_block")
        assert title["element"]["initial_value"] == incident.title
        incident.refresh_from_db()
        assert incident.status == status

    @pytest.mark.parametrize("status", [IncidentStatus.DONE, IncidentStatus.CANCELED])
    @patch("firetower.slack_app.bolt.get_bolt_app")
    def test_closed_incident_does_not_open_modal(
        self, mock_get_bolt_app: MagicMock, incident: Incident, status: IncidentStatus
    ):
        incident.status = status
        incident.save(update_fields=["status"])
        respond = MagicMock()

        handle_resolved_command(
            MagicMock(),
            {"channel_id": CHANNEL_ID, "trigger_id": "T12345"},
            {"command": "/inc"},
            respond,
        )

        mock_get_bolt_app.return_value.client.views_open.assert_not_called()
        respond.assert_called_once_with(
            f"{incident.incident_number} is already {status}."
        )

    def test_no_incident_responds_error(self, db: None):
        ack = MagicMock()
        body = {"channel_id": "C_UNKNOWN", "trigger_id": "T12345"}
        command = {"command": "/ft"}
        respond = MagicMock()

        handle_resolved_command(ack, body, command, respond)

        ack.assert_called_once()
        assert "Could not find" in respond.call_args[0][0]


@pytest.mark.django_db
class TestResolvedModal:
    def test_contains_metadata_fields(self, incident: Incident):
        modal = _build_resolved_modal(incident, CHANNEL_ID)
        block_ids = [b["block_id"] for b in modal["blocks"] if "block_id" in b]
        assert "severity_block" in block_ids
        assert "captain_block" in block_ids
        assert "title_block" in block_ids
        assert "description_block" in block_ids
        assert "impact_summary_block" in block_ids
        assert "impact_type_block" in block_ids
        assert "service_tier_block" in block_ids
        assert "affected_service_block" in block_ids
        assert "affected_region_block" in block_ids

    def test_all_blocks_required(self, incident: Incident):
        modal = _build_resolved_modal(incident, CHANNEL_ID)
        by_id = {b["block_id"]: b for b in modal["blocks"] if "block_id" in b}
        for required in (
            "captain_block",
            "severity_block",
            "title_block",
            "impact_summary_block",
            "impact_type_block",
            "affected_service_block",
            "affected_region_block",
        ):
            assert by_id[required].get("optional", False) is False

    def test_service_tier_block_is_optional(self, incident: Incident):
        modal = _build_resolved_modal(incident, CHANNEL_ID)
        by_id = {b["block_id"]: b for b in modal["blocks"] if "block_id" in b}
        assert by_id["service_tier_block"].get("optional") is True

    def test_description_block_is_optional(self, incident: Incident):
        modal = _build_resolved_modal(incident, CHANNEL_ID)
        by_id = {b["block_id"]: b for b in modal["blocks"] if "block_id" in b}
        assert by_id["description_block"].get("optional") is True

    def test_contains_context_message(self, incident: Incident):
        modal = _build_resolved_modal(incident, CHANNEL_ID)
        section = modal["blocks"][0]
        assert "contained" in section["text"]["text"]

    def test_prefills_title(self, incident: Incident):
        modal = _build_resolved_modal(incident, CHANNEL_ID)
        block = next(b for b in modal["blocks"] if b.get("block_id") == "title_block")
        assert block["element"]["initial_value"] == "Test Incident"

    def test_prefills_severity(self, incident: Incident):
        modal = _build_resolved_modal(incident, CHANNEL_ID)
        block = next(
            b for b in modal["blocks"] if b.get("block_id") == "severity_block"
        )
        assert block["element"]["initial_option"]["value"] == "P2"

    def test_prefills_description(self, incident: Incident):
        incident.description = "Some description"
        incident.save()
        modal = _build_resolved_modal(incident, CHANNEL_ID)
        block = next(
            b for b in modal["blocks"] if b.get("block_id") == "description_block"
        )
        assert block["element"]["initial_value"] == "Some description"

    def test_prefills_impact_summary(self, incident: Incident):
        incident.impact_summary = "Some impact"
        incident.save()
        modal = _build_resolved_modal(incident, CHANNEL_ID)
        block = next(
            b for b in modal["blocks"] if b.get("block_id") == "impact_summary_block"
        )
        assert block["element"]["initial_value"] == "Some impact"

    def test_prefills_tags(self, incident: Incident):
        tag = Tag.objects.create(name="api-server", type=TagType.AFFECTED_SERVICE)
        incident.affected_service_tags.add(tag)
        modal = _build_resolved_modal(incident, CHANNEL_ID)
        block = next(
            b for b in modal["blocks"] if b.get("block_id") == "affected_service_block"
        )
        assert "initial_options" in block["element"]
        assert block["element"]["initial_options"][0]["value"] == "api-server"


@pytest.fixture
def impact_type_tag(db: None) -> Tag:
    return Tag.objects.create(name="Degraded Service", type=TagType.IMPACT_TYPE)


@pytest.fixture
def affected_service_tag(db: None) -> Tag:
    return Tag.objects.create(name="api-server", type=TagType.AFFECTED_SERVICE)


@pytest.fixture
def affected_region_tag(db: None) -> Tag:
    return Tag.objects.create(name="us-east-1", type=TagType.AFFECTED_REGION)


@pytest.mark.django_db
class TestResolvedSubmission:
    @pytest.mark.parametrize(
        "status", [IncidentStatus.ACTIVE, IncidentStatus.MITIGATED]
    )
    @patch("firetower.incidents.serializers.on_incident_updated")
    @patch("firetower.slack_app.handlers.resolved.get_or_create_user_from_slack_id")
    def test_p1_goes_to_postmortem(
        self,
        mock_get_user: MagicMock,
        mock_hook: MagicMock,
        user: User,
        incident: Incident,
        impact_type_tag: Tag,
        affected_service_tag: Tag,
        affected_region_tag: Tag,
        status: IncidentStatus,
    ):
        incident.status = status
        incident.save(update_fields=["status"])
        mock_get_user.return_value = user
        ack = MagicMock()
        client = MagicMock()
        body = {"user": {"id": "U_CAPTAIN"}}
        view = _make_resolved_view(severity="P1")

        handle_resolved_submission(ack, body, view, client)

        ack.assert_called_once_with()
        incident.refresh_from_db()
        assert incident.status == IncidentStatus.POSTMORTEM
        assert incident.severity == IncidentSeverity.P1
        client.chat_postMessage.assert_called_once()
        assert "Postmortem" in client.chat_postMessage.call_args[1]["text"]

    @patch("firetower.incidents.serializers.on_incident_updated")
    @patch("firetower.slack_app.handlers.resolved.get_or_create_user_from_slack_id")
    def test_p4_goes_to_done(
        self,
        mock_get_user: MagicMock,
        mock_hook: MagicMock,
        user: User,
        incident: Incident,
        impact_type_tag: Tag,
        affected_service_tag: Tag,
        affected_region_tag: Tag,
    ):
        mock_get_user.return_value = user
        ack = MagicMock()
        client = MagicMock()
        body = {"user": {"id": "U_CAPTAIN"}}
        view = _make_resolved_view(severity="P4")

        handle_resolved_submission(ack, body, view, client)

        ack.assert_called_once_with()
        incident.refresh_from_db()
        assert incident.status == IncidentStatus.DONE

    @patch("firetower.incidents.serializers.on_incident_updated")
    @patch("firetower.slack_app.handlers.resolved.get_or_create_user_from_slack_id")
    def test_saves_metadata_fields(
        self,
        mock_get_user: MagicMock,
        mock_hook: MagicMock,
        user: User,
        incident: Incident,
        impact_type_tag: Tag,
        affected_service_tag: Tag,
        affected_region_tag: Tag,
    ):
        mock_get_user.return_value = user
        ack = MagicMock()
        client = MagicMock()
        body = {"user": {"id": "U_CAPTAIN"}}
        view = _make_resolved_view(severity="P3", title="Updated Title")

        handle_resolved_submission(ack, body, view, client)

        ack.assert_called_once_with()
        incident.refresh_from_db()
        assert incident.title == "Updated Title"
        assert incident.description == "Updated desc"
        assert incident.impact_summary == "Updated impact"
        assert incident.service_tier == "T1"

    @pytest.mark.usefixtures(
        "impact_type_tag", "affected_service_tag", "affected_region_tag"
    )
    @patch("firetower.incidents.serializers.on_incident_updated")
    def test_postmortem_goes_to_done_and_saves_edits(
        self, mock_hook: MagicMock, incident: Incident, user: User, settings: Settings
    ):
        settings.HOOKS_ENABLED = True
        incident.status = IncidentStatus.POSTMORTEM
        incident.severity = IncidentSeverity.P1
        incident.save(update_fields=["status", "severity"])
        ack = MagicMock()
        client = MagicMock()
        view = _make_resolved_view(
            callback_id=POSTMORTEM_DONE_CALLBACK_ID,
            severity="P0",
            title="Postmortem title",
        )

        handle_resolved_submission(ack, {"user": {"id": "U_CAPTAIN"}}, view, client)

        ack.assert_called_once_with()
        incident.refresh_from_db()
        assert incident.status == IncidentStatus.DONE
        assert incident.severity == IncidentSeverity.P0
        assert incident.title == "Postmortem title"
        assert incident.description == "Updated desc"
        assert incident.impact_type_tag_names == ["Degraded Service"]
        event = incident.timeline_events.get(
            event_type=TimelineEventType.STATUS_CHANGED
        )
        assert event.actor == user
        assert event.payload == {"old": "Postmortem", "new": "Done"}
        mock_hook.assert_called_once()
        assert mock_hook.call_args.args[0] == incident
        assert mock_hook.call_args.kwargs["old_status"] == IncidentStatus.POSTMORTEM
        assert mock_hook.call_args.kwargs["actor"] == user
        client.chat_postMessage.assert_called_once()
        assert "marked as Done" in client.chat_postMessage.call_args.kwargs["text"]

    @pytest.mark.parametrize(
        ("callback_id", "status"),
        [
            (RESOLVED_CALLBACK_ID, IncidentStatus.POSTMORTEM),
            (POSTMORTEM_DONE_CALLBACK_ID, IncidentStatus.ACTIVE),
            (POSTMORTEM_DONE_CALLBACK_ID, IncidentStatus.DONE),
        ],
    )
    def test_rejects_stale_modal_for_other_status(
        self, incident: Incident, callback_id: str, status: IncidentStatus
    ):
        incident.status = status
        incident.save(update_fields=["status"])
        client = MagicMock()
        view = _make_resolved_view(callback_id=callback_id)

        handle_resolved_submission(
            MagicMock(), {"user": {"id": "U_CAPTAIN"}}, view, client
        )

        incident.refresh_from_db()
        assert incident.status == status
        assert not incident.timeline_events.exists()
        client.chat_postMessage.assert_not_called()
        assert (
            f"The incident is now {status}"
            in client.chat_postEphemeral.call_args.kwargs["text"]
        )

    @pytest.mark.usefixtures(
        "impact_type_tag", "affected_service_tag", "affected_region_tag"
    )
    def test_done_does_not_close_an_incident_reopened_during_submission(
        self, incident: Incident, user: User
    ):
        incident.status = IncidentStatus.POSTMORTEM
        incident.save(update_fields=["status"])
        client = MagicMock()
        view = _make_resolved_view(callback_id=POSTMORTEM_DONE_CALLBACK_ID)

        def reopen_and_get_user(_slack_id):
            Incident.objects.filter(pk=incident.pk).update(status=IncidentStatus.ACTIVE)
            return user

        with patch(
            "firetower.slack_app.handlers.resolved.get_or_create_user_from_slack_id",
            side_effect=reopen_and_get_user,
        ):
            handle_resolved_submission(
                MagicMock(), {"user": {"id": "U_CAPTAIN"}}, view, client
            )

        incident.refresh_from_db()
        assert incident.status == IncidentStatus.ACTIVE
        assert not incident.timeline_events.exists()
        client.chat_postMessage.assert_not_called()
        client.chat_postEphemeral.assert_called_once()

    def test_missing_captain_returns_error(self, incident: Incident):
        ack = MagicMock()
        client = MagicMock()
        body = {"user": {"id": "U_CAPTAIN"}}
        view = _make_resolved_view(captain=None)

        handle_resolved_submission(ack, body, view, client)

        ack.assert_called_once()
        call_kwargs = ack.call_args[1]
        assert call_kwargs["response_action"] == "errors"
        assert "captain_block" in call_kwargs["errors"]

    def test_rejected_submission_creates_no_inline_tags(self, incident: Incident):
        ack = MagicMock()
        client = MagicMock()
        body = {"user": {"id": "U_CAPTAIN"}}
        view = _make_resolved_view(
            captain=None,
            affected_service_tags=("__create__:payments",),
        )

        handle_resolved_submission(ack, body, view, client)

        assert ack.call_args[1]["response_action"] == "errors"
        assert not Tag.objects.filter(name__iexact="payments").exists()

    @patch("firetower.incidents.serializers.on_incident_updated")
    @patch("firetower.slack_app.handlers.resolved.get_or_create_user_from_slack_id")
    def test_missing_description_succeeds(
        self,
        mock_get_user: MagicMock,
        mock_updated_hook: MagicMock,
        user: User,
        incident: Incident,
        impact_type_tag: Tag,
        affected_service_tag: Tag,
        affected_region_tag: Tag,
    ):
        mock_get_user.return_value = user
        ack = MagicMock()
        client = MagicMock()
        body = {"user": {"id": "U_CAPTAIN"}}
        view = _make_resolved_view(severity="P3", description="")

        handle_resolved_submission(ack, body, view, client)

        ack.assert_called_once_with()
        incident.refresh_from_db()
        assert incident.status == IncidentStatus.DONE
        assert incident.description == ""

    def test_missing_impact_summary_returns_error(self, incident: Incident):
        ack = MagicMock()
        client = MagicMock()
        body = {"user": {"id": "U_CAPTAIN"}}
        view = _make_resolved_view(impact_summary="")

        handle_resolved_submission(ack, body, view, client)

        ack.assert_called_once()
        call_kwargs = ack.call_args[1]
        assert call_kwargs["response_action"] == "errors"
        assert "impact_summary_block" in call_kwargs["errors"]

    def test_missing_impact_type_returns_error(self, incident: Incident):
        ack = MagicMock()
        client = MagicMock()
        body = {"user": {"id": "U_CAPTAIN"}}
        view = _make_resolved_view(impact_type_tags=())

        handle_resolved_submission(ack, body, view, client)

        ack.assert_called_once()
        call_kwargs = ack.call_args[1]
        assert call_kwargs["response_action"] == "errors"
        assert "impact_type_block" in call_kwargs["errors"]

    @patch("firetower.incidents.serializers.on_incident_updated")
    @patch("firetower.slack_app.handlers.resolved.get_or_create_user_from_slack_id")
    def test_missing_service_tier_succeeds(
        self,
        mock_get_user: MagicMock,
        mock_hook: MagicMock,
        user: User,
        incident: Incident,
        impact_type_tag: Tag,
        affected_service_tag: Tag,
        affected_region_tag: Tag,
    ):
        mock_get_user.return_value = user
        ack = MagicMock()
        client = MagicMock()
        body = {"user": {"id": "U_CAPTAIN"}}
        view = _make_resolved_view(severity="P3", service_tier=None)

        handle_resolved_submission(ack, body, view, client)

        ack.assert_called_once_with()
        incident.refresh_from_db()
        assert incident.status == IncidentStatus.DONE
        assert incident.service_tier is None

    def test_missing_affected_service_returns_error(self, incident: Incident):
        ack = MagicMock()
        client = MagicMock()
        body = {"user": {"id": "U_CAPTAIN"}}
        view = _make_resolved_view(affected_service_tags=())

        handle_resolved_submission(ack, body, view, client)

        ack.assert_called_once()
        call_kwargs = ack.call_args[1]
        assert call_kwargs["response_action"] == "errors"
        assert "affected_service_block" in call_kwargs["errors"]

    def test_missing_affected_region_returns_error(self, incident: Incident):
        ack = MagicMock()
        client = MagicMock()
        body = {"user": {"id": "U_CAPTAIN"}}
        view = _make_resolved_view(affected_region_tags=())

        handle_resolved_submission(ack, body, view, client)

        ack.assert_called_once()
        call_kwargs = ack.call_args[1]
        assert call_kwargs["response_action"] == "errors"
        assert "affected_region_block" in call_kwargs["errors"]

    @patch("firetower.incidents.serializers.on_incident_updated")
    @patch("firetower.slack_app.handlers.resolved.get_or_create_user_from_slack_id")
    def test_creates_tag_inline_from_resolved_submission(
        self,
        mock_get_user: MagicMock,
        mock_hook: MagicMock,
        user: User,
        incident: Incident,
        impact_type_tag: Tag,
    ):
        mock_get_user.return_value = user
        ack = MagicMock()
        client = MagicMock()
        body = {"user": {"id": "U_CAPTAIN"}}
        view = _make_resolved_view(
            severity="P1",
            affected_service_tags=("__create__:payments",),
            affected_region_tags=("__create__:ap-south-1",),
        )

        handle_resolved_submission(ack, body, view, client)

        ack.assert_called_once_with()
        service_tag = Tag.objects.get(name="payments", type=TagType.AFFECTED_SERVICE)
        assert service_tag.type == TagType.AFFECTED_SERVICE
        region_tag = Tag.objects.get(name="ap-south-1", type=TagType.AFFECTED_REGION)
        assert region_tag.type == TagType.AFFECTED_REGION

        incident.refresh_from_db()
        assert "payments" in incident.affected_service_tag_names
        assert "ap-south-1" in incident.affected_region_tag_names

    @patch("firetower.slack_app.handlers.resolved.get_or_create_user_from_slack_id")
    def test_captain_resolution_failure(
        self, mock_get_user: MagicMock, incident: Incident
    ):
        mock_get_user.return_value = None
        ack = MagicMock()
        client = MagicMock()
        body = {"user": {"id": "U_CAPTAIN"}}
        view = _make_resolved_view()

        handle_resolved_submission(ack, body, view, client)

        ack.assert_called_once_with()
        client.chat_postMessage.assert_not_called()
        client.chat_postEphemeral.assert_called_once()
        assert client.chat_postEphemeral.call_args[1]["user"] == "U_CAPTAIN"

    @patch("firetower.slack_app.handlers.resolved.get_incident_from_channel")
    def test_db_error_posts_ephemeral_failure(self, mock_get_incident: MagicMock):
        # A DB failure must surface to the submitter (ephemerally), not vanish
        # behind a closed modal.
        mock_get_incident.side_effect = OperationalError("db down")
        ack = MagicMock()
        client = MagicMock()
        body = {"user": {"id": "U_CAPTAIN"}}
        view = _make_resolved_view()

        handle_resolved_submission(ack, body, view, client)

        ack.assert_called_once_with()
        client.chat_postMessage.assert_not_called()
        client.chat_postEphemeral.assert_called_once()
        assert client.chat_postEphemeral.call_args[1]["user"] == "U_CAPTAIN"
