from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from django.conf import settings
from django.contrib.auth.models import User

from firetower.incidents.models import Incident, IncidentStatus, Tag, TagType
from firetower.slack_app.handlers.mitigated import (
    _build_mitigated_modal,
    handle_mitigated_command,
    handle_mitigated_submission,
)

from .conftest import CHANNEL_ID


def _make_mitigated_view(
    severity: str = "P2",
    captain: str | None = "U_CAPTAIN",
    title: str = "Test Incident",
    description: str = "Things broke",
    impact_summary: str = "Users affected",
    impact_type_tags: tuple[str, ...] = ("Degraded Service",),
    service_tier: str | None = "T1",
    affected_service_tags: tuple[str, ...] = ("api-server",),
    affected_region_tags: tuple[str, ...] = ("us-east-1",),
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
    return {"private_metadata": CHANNEL_ID, "state": {"values": state_values}}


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
class TestMitigatedCommand:
    @patch("firetower.slack_app.bolt.get_bolt_app")
    def test_opens_modal(self, mock_get_bolt_app: MagicMock, incident: Incident):
        ack = MagicMock()
        body = {"channel_id": CHANNEL_ID, "trigger_id": "T12345"}
        command = {"command": "/ft"}
        respond = MagicMock()

        handle_mitigated_command(ack, body, command, respond)

        ack.assert_called_once()
        mock_get_bolt_app.return_value.client.views_open.assert_called_once()
        view = mock_get_bolt_app.return_value.client.views_open.call_args[1]["view"]
        assert view["callback_id"] == "mitigated_incident_modal"
        assert view["private_metadata"] == CHANNEL_ID
        assert incident.incident_number in view["title"]["text"]

    def test_no_incident_responds_error(self, db: None):
        ack = MagicMock()
        body = {"channel_id": "C_UNKNOWN", "trigger_id": "T12345"}
        command = {"command": "/ft"}
        respond = MagicMock()

        handle_mitigated_command(ack, body, command, respond)

        ack.assert_called_once()
        respond.assert_called_once()
        assert "Could not find" in respond.call_args[0][0]


@pytest.mark.django_db
class TestMitigatedModal:
    def test_contains_all_lifecycle_fields(self, incident: Incident):
        modal = _build_mitigated_modal(incident, CHANNEL_ID)
        block_ids = [b["block_id"] for b in modal["blocks"] if "block_id" in b]
        for required in (
            "captain_block",
            "severity_block",
            "title_block",
            "description_block",
            "impact_summary_block",
            "impact_type_block",
            "service_tier_block",
            "affected_service_block",
            "affected_region_block",
        ):
            assert required in block_ids

    def test_all_blocks_required(self, incident: Incident):
        modal = _build_mitigated_modal(incident, CHANNEL_ID)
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
        modal = _build_mitigated_modal(incident, CHANNEL_ID)
        by_id = {b["block_id"]: b for b in modal["blocks"] if "block_id" in b}
        assert by_id["service_tier_block"].get("optional") is True

    def test_description_block_is_optional(self, incident: Incident):
        modal = _build_mitigated_modal(incident, CHANNEL_ID)
        by_id = {b["block_id"]: b for b in modal["blocks"] if "block_id" in b}
        assert by_id["description_block"].get("optional") is True

    def test_prefills_title_and_severity(self, incident: Incident):
        modal = _build_mitigated_modal(incident, CHANNEL_ID)
        by_id = {b["block_id"]: b for b in modal["blocks"] if "block_id" in b}
        assert by_id["title_block"]["element"]["initial_value"] == "Test Incident"
        assert by_id["severity_block"]["element"]["initial_option"]["value"] == "P2"


@pytest.mark.django_db
class TestMitigatedSubmission:
    @patch("firetower.incidents.serializers.on_incident_updated")
    @patch("firetower.slack_app.handlers.mitigated.get_or_create_user_from_slack_id")
    def test_transitions_to_mitigated(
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
        view = _make_mitigated_view()

        handle_mitigated_submission(ack, body, view, client)

        ack.assert_called_once_with()
        incident.refresh_from_db()
        assert incident.status == IncidentStatus.MITIGATED
        assert incident.service_tier == "T1"
        assert incident.description == "Things broke"
        assert incident.impact_summary == "Users affected"
        client.chat_postMessage.assert_called_once()
        msg = client.chat_postMessage.call_args[1]["text"]
        assert "Mitigated" in msg

    def test_missing_affected_service_returns_error(self, incident: Incident):
        ack = MagicMock()
        client = MagicMock()
        body = {"user": {"id": "U_CAPTAIN"}}
        view = _make_mitigated_view(affected_service_tags=())

        handle_mitigated_submission(ack, body, view, client)

        ack.assert_called_once()
        call_kwargs = ack.call_args[1]
        assert call_kwargs["response_action"] == "errors"
        assert "affected_service_block" in call_kwargs["errors"]

    def test_missing_affected_region_returns_error(self, incident: Incident):
        ack = MagicMock()
        client = MagicMock()
        body = {"user": {"id": "U_CAPTAIN"}}
        view = _make_mitigated_view(affected_region_tags=())

        handle_mitigated_submission(ack, body, view, client)

        ack.assert_called_once()
        call_kwargs = ack.call_args[1]
        assert call_kwargs["response_action"] == "errors"
        assert "affected_region_block" in call_kwargs["errors"]

    def test_missing_captain_returns_error(self, incident: Incident):
        ack = MagicMock()
        client = MagicMock()
        body = {"user": {"id": "U_CAPTAIN"}}
        view = _make_mitigated_view(captain=None)

        handle_mitigated_submission(ack, body, view, client)

        ack.assert_called_once()
        call_kwargs = ack.call_args[1]
        assert call_kwargs["response_action"] == "errors"
        assert "captain_block" in call_kwargs["errors"]

    def test_missing_impact_type_returns_error(self, incident: Incident):
        ack = MagicMock()
        client = MagicMock()
        body = {"user": {"id": "U_CAPTAIN"}}
        view = _make_mitigated_view(impact_type_tags=())

        handle_mitigated_submission(ack, body, view, client)

        ack.assert_called_once()
        call_kwargs = ack.call_args[1]
        assert call_kwargs["response_action"] == "errors"
        assert "impact_type_block" in call_kwargs["errors"]

    @patch("firetower.incidents.serializers.on_incident_updated")
    @patch("firetower.slack_app.handlers.mitigated.get_or_create_user_from_slack_id")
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
        view = _make_mitigated_view(service_tier=None)

        handle_mitigated_submission(ack, body, view, client)

        ack.assert_called_once_with()
        incident.refresh_from_db()
        assert incident.status == IncidentStatus.MITIGATED
        assert incident.service_tier is None

    @patch("firetower.incidents.serializers.on_incident_updated")
    @patch("firetower.slack_app.handlers.mitigated.get_or_create_user_from_slack_id")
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
        view = _make_mitigated_view(description="")

        handle_mitigated_submission(ack, body, view, client)

        ack.assert_called_once_with()
        incident.refresh_from_db()
        assert incident.status == IncidentStatus.MITIGATED
        assert incident.description == ""

    def test_missing_impact_summary_returns_error(self, incident: Incident):
        ack = MagicMock()
        client = MagicMock()
        body = {"user": {"id": "U_CAPTAIN"}}
        view = _make_mitigated_view(impact_summary="")

        handle_mitigated_submission(ack, body, view, client)

        ack.assert_called_once()
        call_kwargs = ack.call_args[1]
        assert call_kwargs["response_action"] == "errors"
        assert "impact_summary_block" in call_kwargs["errors"]

    @patch("firetower.incidents.serializers.on_incident_updated")
    @patch("firetower.slack_app.handlers.mitigated.get_or_create_user_from_slack_id")
    def test_whitespace_only_description_succeeds(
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
        view = _make_mitigated_view(description="   \n\t  ")

        handle_mitigated_submission(ack, body, view, client)

        ack.assert_called_once_with()
        incident.refresh_from_db()
        assert incident.status == IncidentStatus.MITIGATED
        assert incident.description == ""

    def test_whitespace_only_impact_summary_returns_error(self, incident: Incident):
        ack = MagicMock()
        client = MagicMock()
        body = {"user": {"id": "U_CAPTAIN"}}
        view = _make_mitigated_view(impact_summary="   ")

        handle_mitigated_submission(ack, body, view, client)

        ack.assert_called_once()
        call_kwargs = ack.call_args[1]
        assert call_kwargs["response_action"] == "errors"
        assert "impact_summary_block" in call_kwargs["errors"]

    @patch("firetower.slack_app.handlers.mitigated.get_or_create_user_from_slack_id")
    def test_captain_resolution_failure(
        self, mock_get_user: MagicMock, incident: Incident
    ):
        mock_get_user.return_value = None
        ack = MagicMock()
        client = MagicMock()
        body = {"user": {"id": "U_CAPTAIN"}}
        view = _make_mitigated_view()

        handle_mitigated_submission(ack, body, view, client)

        ack.assert_called_once_with()
        client.chat_postMessage.assert_not_called()
        client.chat_postEphemeral.assert_called_once()
        assert client.chat_postEphemeral.call_args[1]["user"] == "U_CAPTAIN"


@pytest.mark.django_db
class TestServiceRegistryBlock:
    @patch.object(settings, "SERVICE_REGISTRY_URL", "https://example.com/registry")
    def test_service_registry_block_present_when_url_set(self, incident: Incident):
        modal = _build_mitigated_modal(incident, CHANNEL_ID)
        blocks = modal["blocks"]
        service_tier_idx = next(
            i for i, b in enumerate(blocks) if b.get("block_id") == "service_tier_block"
        )
        affected_service_idx = next(
            i
            for i, b in enumerate(blocks)
            if b.get("block_id") == "affected_service_block"
        )
        context_block = blocks[service_tier_idx + 1]
        assert context_block["type"] == "context"
        assert "https://example.com/registry" in context_block["elements"][0]["text"]
        assert affected_service_idx == service_tier_idx + 2

    @patch.object(settings, "SERVICE_REGISTRY_URL", None)
    def test_no_service_registry_block_when_url_not_set(self, incident: Incident):
        modal = _build_mitigated_modal(incident, CHANNEL_ID)
        registry_blocks = [
            b
            for b in modal["blocks"]
            if b.get("type") == "context"
            and "Service Registry" in b["elements"][0]["text"]
        ]
        assert len(registry_blocks) == 0

    def test_incident_page_hint_block_always_present(self, incident: Incident):
        modal = _build_mitigated_modal(incident, CHANNEL_ID)
        hint_blocks = [
            b
            for b in modal["blocks"]
            if b.get("type") == "context"
            and "incident page" in b["elements"][0]["text"]
            and incident.incident_number in b["elements"][0]["text"]
        ]
        assert len(hint_blocks) == 1
