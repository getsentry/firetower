import json
from datetime import UTC, datetime
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
import requests

from firetower.incidents.models import (
    ExternalLink,
    ExternalLinkType,
    Incident,
    TimelineEventSource,
    TimelineEventType,
)
from firetower.slack_app.handlers.statuspage import (
    _build_statuspage_modal,
    _extract_submission_data,
    handle_statuspage_command,
    handle_statuspage_reset_and_resolve,
    handle_statuspage_resolve_anyway,
    handle_statuspage_submission,
)

from .conftest import CHANNEL_ID, STATUS_CHANNEL_ID


class TestBuildStatuspageModal:
    def test_new_post_has_title_input(self):
        with patch(
            "firetower.slack_app.handlers.statuspage.StatuspageService"
        ) as MockService:
            MockService.return_value.configured = False
            modal = _build_statuspage_modal(
                channel_id=CHANNEL_ID,
                incident_title="Test Outage",
                incident_severity="P1",
            )

        assert modal["callback_id"] == "statuspage_modal"
        assert modal["title"]["text"] == "New Statuspage Post"
        block_ids = [b.get("block_id") for b in modal["blocks"]]
        assert "title_block" in block_ids
        assert "message_block" in block_ids
        assert "status_block" in block_ids
        assert "impact_block" in block_ids

    def test_new_post_shows_title_as_placeholder(self):
        with patch(
            "firetower.slack_app.handlers.statuspage.StatuspageService"
        ) as MockService:
            MockService.return_value.configured = False
            modal = _build_statuspage_modal(
                channel_id=CHANNEL_ID,
                incident_title="Database Issues",
                incident_severity="P2",
            )

        title_block = next(
            b for b in modal["blocks"] if b.get("block_id") == "title_block"
        )
        assert "initial_value" not in title_block["element"]
        assert title_block["element"]["placeholder"]["text"] == "Database Issues"

    def test_new_post_derives_impact_from_severity(self):
        with patch(
            "firetower.slack_app.handlers.statuspage.StatuspageService"
        ) as MockService:
            MockService.return_value.configured = False
            modal = _build_statuspage_modal(
                channel_id=CHANNEL_ID,
                incident_title="Outage",
                incident_severity="P0",
            )

        impact_block = next(
            b for b in modal["blocks"] if b.get("block_id") == "impact_block"
        )
        assert impact_block["element"]["initial_option"]["value"] == "critical"

    def test_update_shows_title_as_text(self):
        sp_incident = {
            "name": "Existing Issue",
            "impact": "major",
            "incident_updates": [
                {
                    "status": "identified",
                    "created_at": "2024-01-01T00:00:00Z",
                    "affected_components": [],
                }
            ],
        }
        with patch(
            "firetower.slack_app.handlers.statuspage.StatuspageService"
        ) as MockService:
            MockService.return_value.configured = False
            modal = _build_statuspage_modal(
                channel_id=CHANNEL_ID,
                incident_title="Test",
                incident_severity="P1",
                statuspage_incident=sp_incident,
            )

        assert modal["title"]["text"] == "Update Statuspage"
        block_ids = [b.get("block_id") for b in modal["blocks"]]
        assert "title_block" not in block_ids
        assert "impact_block" not in block_ids

        section_blocks = [b for b in modal["blocks"] if b.get("type") == "section"]
        assert any("Existing Issue" in b["text"]["text"] for b in section_blocks)

    def test_update_prefills_current_status(self):
        sp_incident = {
            "name": "Issue",
            "impact": "minor",
            "incident_updates": [
                {
                    "status": "monitoring",
                    "created_at": "2024-01-02T00:00:00Z",
                    "affected_components": [],
                },
                {
                    "status": "investigating",
                    "created_at": "2024-01-01T00:00:00Z",
                    "affected_components": [],
                },
            ],
        }
        with patch(
            "firetower.slack_app.handlers.statuspage.StatuspageService"
        ) as MockService:
            MockService.return_value.configured = False
            modal = _build_statuspage_modal(
                channel_id=CHANNEL_ID,
                incident_title="Test",
                incident_severity="P1",
                statuspage_incident=sp_incident,
            )

        status_block = next(
            b for b in modal["blocks"] if b.get("block_id") == "status_block"
        )
        assert status_block["element"]["initial_option"]["value"] == "monitoring"

    def test_update_prefills_message_from_previous(self):
        sp_incident = {
            "name": "Issue",
            "impact": "major",
            "incident_updates": [
                {
                    "status": "identified",
                    "body": "We found the root cause in the DB layer.",
                    "created_at": "2024-01-02T00:00:00Z",
                    "affected_components": [],
                },
                {
                    "status": "investigating",
                    "body": "Looking into reports of elevated errors.",
                    "created_at": "2024-01-01T00:00:00Z",
                    "affected_components": [],
                },
            ],
        }
        with patch(
            "firetower.slack_app.handlers.statuspage.StatuspageService"
        ) as MockService:
            MockService.return_value.configured = False
            modal = _build_statuspage_modal(
                channel_id=CHANNEL_ID,
                incident_title="Test",
                incident_severity="P1",
                statuspage_incident=sp_incident,
            )

        message_block = next(
            b for b in modal["blocks"] if b.get("block_id") == "message_block"
        )
        assert (
            message_block["element"]["initial_value"]
            == "We found the root cause in the DB layer."
        )

        block_ids = [b.get("block_id") for b in modal["blocks"]]
        assert "reuse_message_block" not in block_ids

    def test_update_without_body_uses_placeholder(self):
        sp_incident = {
            "name": "Issue",
            "impact": "major",
            "incident_updates": [
                {
                    "status": "investigating",
                    "created_at": "2024-01-01T00:00:00Z",
                    "affected_components": [],
                },
            ],
        }
        with patch(
            "firetower.slack_app.handlers.statuspage.StatuspageService"
        ) as MockService:
            MockService.return_value.configured = False
            modal = _build_statuspage_modal(
                channel_id=CHANNEL_ID,
                incident_title="Test",
                incident_severity="P1",
                statuspage_incident=sp_incident,
            )

        message_block = next(
            b for b in modal["blocks"] if b.get("block_id") == "message_block"
        )
        assert "initial_value" not in message_block["element"]
        assert "placeholder" in message_block["element"]

    def test_new_post_uses_placeholder(self):
        with patch(
            "firetower.slack_app.handlers.statuspage.StatuspageService"
        ) as MockService:
            MockService.return_value.configured = False
            modal = _build_statuspage_modal(
                channel_id=CHANNEL_ID,
                incident_title="Test",
                incident_severity="P1",
            )

        message_block = next(
            b for b in modal["blocks"] if b.get("block_id") == "message_block"
        )
        assert "initial_value" not in message_block["element"]
        assert "placeholder" in message_block["element"]

    def test_component_fetch_failure_shows_warning(self):
        with patch(
            "firetower.slack_app.handlers.statuspage.StatuspageService"
        ) as MockService:
            instance = MockService.return_value
            instance.configured = True
            instance.get_components.side_effect = requests.RequestException("boom")
            modal = _build_statuspage_modal(
                channel_id=CHANNEL_ID,
                incident_title="Test",
                incident_severity="P1",
            )

        section_blocks = [b for b in modal["blocks"] if b.get("type") == "section"]
        assert any(
            "Could not load Statuspage components" in b["text"]["text"]
            for b in section_blocks
        )

    def test_components_rendered_when_service_configured(self):
        mock_components = [
            {"id": "c1", "name": "API", "group_id": None, "position": 1},
            {"id": "c2", "name": "Dashboard", "group_id": None, "position": 2},
        ]
        with patch(
            "firetower.slack_app.handlers.statuspage.StatuspageService"
        ) as MockService:
            instance = MockService.return_value
            instance.configured = True
            instance.get_components.return_value = (mock_components, {})
            modal = _build_statuspage_modal(
                channel_id=CHANNEL_ID,
                incident_title="Test",
                incident_severity="P1",
            )

        component_blocks = [
            b
            for b in modal["blocks"]
            if b.get("block_id") in ("component_c1", "component_c2")
        ]
        assert len(component_blocks) == 2


@pytest.mark.django_db
class TestStatuspageCommand:
    def test_opens_modal_for_new_post(self, incident: Incident):
        ack = MagicMock()
        body = {"channel_id": CHANNEL_ID, "trigger_id": "T123"}
        command = {"command": "/ft"}
        respond = MagicMock()

        with (
            patch(
                "firetower.slack_app.handlers.statuspage.StatuspageService"
            ) as MockService,
            patch("firetower.slack_app.bolt.get_bolt_app") as mock_app,
        ):
            mock_app.return_value.client.views_open.return_value = {
                "view": {"id": "v123"}
            }
            instance = MockService.return_value
            instance.configured = True
            instance.get_components.return_value = ([], {})
            handle_statuspage_command(ack, body, command, respond)

            ack.assert_called_once()
            mock_app.return_value.client.views_open.assert_called_once()
            mock_app.return_value.client.views_update.assert_called_once()
            view = mock_app.return_value.client.views_update.call_args[1]["view"]
            assert view["callback_id"] == "statuspage_modal"
            assert view["title"]["text"] == "New Statuspage Post"

    def test_unconfigured_service_responds_error(self, incident: Incident):
        ack = MagicMock()
        body = {"channel_id": CHANNEL_ID, "trigger_id": "T123"}
        command = {"command": "/ft"}
        respond = MagicMock()

        with patch(
            "firetower.slack_app.handlers.statuspage.StatuspageService"
        ) as MockService:
            MockService.return_value.configured = False
            handle_statuspage_command(ack, body, command, respond)

        ack.assert_called_once()
        assert "not configured" in respond.call_args[0][0]

    def test_opens_modal_for_existing_post(self, incident: Incident):
        ExternalLink.objects.create(
            incident=incident,
            type=ExternalLinkType.STATUSPAGE,
            url="https://test.statuspage.io/incidents/sp123",
        )

        ack = MagicMock()
        body = {"channel_id": CHANNEL_ID, "trigger_id": "T123"}
        command = {"command": "/ft"}
        respond = MagicMock()

        sp_data = {
            "id": "sp123",
            "name": "Existing",
            "impact": "major",
            "incident_updates": [
                {
                    "status": "investigating",
                    "created_at": "2024-01-01T00:00:00Z",
                    "affected_components": [],
                }
            ],
        }

        with (
            patch(
                "firetower.slack_app.handlers.statuspage.StatuspageService"
            ) as MockService,
            patch("firetower.slack_app.bolt.get_bolt_app") as mock_app,
        ):
            mock_app.return_value.client.views_open.return_value = {
                "view": {"id": "v123"}
            }
            instance = MockService.return_value
            instance.configured = True
            instance.extract_incident_id_from_url.return_value = "sp123"
            instance.get_incident.return_value = sp_data
            instance.get_components.return_value = ([], {})

            handle_statuspage_command(ack, body, command, respond)

            view = mock_app.return_value.client.views_update.call_args[1]["view"]
            assert view["title"]["text"] == "Update Statuspage"

    def test_no_incident_responds_error(self, db: None):
        ack = MagicMock()
        body = {"channel_id": "C_UNKNOWN", "trigger_id": "T123"}
        command = {"command": "/ft"}
        respond = MagicMock()

        handle_statuspage_command(ack, body, command, respond)

        ack.assert_called_once()
        assert "Could not find" in respond.call_args[0][0]

    def test_no_trigger_id(self, incident: Incident):
        ack = MagicMock()
        body = {"channel_id": CHANNEL_ID}
        command = {"command": "/ft"}
        respond = MagicMock()

        handle_statuspage_command(ack, body, command, respond)

        ack.assert_called_once()
        assert "trigger_id" in respond.call_args[0][0]


@pytest.mark.django_db
class TestStatuspageSubmission:
    def _make_view(
        self,
        *,
        status: str = "investigating",
        message: str = "Looking into it",
        title: str = "Outage",
        impact: str = "major",
        channel_id: str = CHANNEL_ID,
        components: dict[str, str] | None = None,
    ):
        values: dict[str, Any] = {
            "status_block": {
                "status_select": {
                    "selected_option": {"value": status},
                }
            },
            "message_block": {
                "message_input": {"value": message},
            },
            "title_block": {
                "title_input": {"value": title},
            },
            "impact_block": {
                "impact_select": {
                    "selected_option": {"value": impact},
                }
            },
        }
        if components:
            for comp_id, comp_status in components.items():
                values[f"component_{comp_id}"] = {
                    "component_impact_select": {
                        "selected_option": {"value": comp_status},
                    }
                }
        metadata = {"channel_id": channel_id}
        return {
            "state": {"values": values},
            "private_metadata": json.dumps(metadata),
        }

    def test_creates_new_statuspage_incident(self, incident: Incident):
        ack = MagicMock()
        body = {"user": {"id": "U_SUBMITTER"}}
        view = self._make_view()
        client = MagicMock()

        with patch(
            "firetower.slack_app.handlers.statuspage.StatuspageService"
        ) as MockService:
            instance = MockService.return_value
            instance.configured = True
            instance.create_incident.return_value = {
                "id": "new_sp_123",
                "created_at": "2026-08-20T15:00:00Z",
            }
            instance.get_incident_url.return_value = (
                "https://test.statuspage.io/incidents/new_sp_123"
            )

            handle_statuspage_submission(ack, body, view, client)

        ack.assert_called_once()
        instance.create_incident.assert_called_once_with(
            title="Outage",
            status="investigating",
            message="Looking into it",
            impact="major",
            components=None,
        )

        link = ExternalLink.objects.get(
            incident=incident, type=ExternalLinkType.STATUSPAGE
        )
        assert link.url == "https://test.statuspage.io/incidents/new_sp_123"

        event = incident.timeline_events.get()
        assert event.source == TimelineEventSource.STATUSPAGE
        assert event.event_type == TimelineEventType.STATUSPAGE_INCIDENT_CREATED
        assert event.payload == {
            "message": "Looking into it",
            "affected_components": {},
        }
        assert event.external_id == "new_sp_123"
        assert event.link_url == link.url
        assert event.occurred_at == datetime(2026, 8, 20, 15, tzinfo=UTC)

        msg = client.chat_postMessage.call_args[1]["text"]
        assert "created" in msg
        assert "<@U_SUBMITTER>" in msg

    @pytest.mark.parametrize(
        "timeline_metadata",
        [{}, {"created_at": "not-a-timestamp"}],
        ids=["missing", "invalid"],
    )
    def test_invalid_create_timeline_metadata_still_reports_success(
        self, incident: Incident, timeline_metadata: dict[str, str]
    ):
        ack = MagicMock()
        body = {"user": {"id": "U_SUBMITTER"}}
        view = self._make_view()
        client = MagicMock()

        with patch(
            "firetower.slack_app.handlers.statuspage.StatuspageService"
        ) as MockService:
            instance = MockService.return_value
            instance.configured = True
            instance.create_incident.return_value = {
                "id": "new_sp_without_metadata",
                **timeline_metadata,
            }
            instance.get_incident_url.return_value = (
                "https://test.statuspage.io/incidents/new_sp_without_metadata"
            )

            handle_statuspage_submission(ack, body, view, client)

        link = ExternalLink.objects.get(
            incident=incident, type=ExternalLinkType.STATUSPAGE
        )
        assert link.url == (
            "https://test.statuspage.io/incidents/new_sp_without_metadata"
        )
        assert incident.timeline_events.count() == 0
        assert client.chat_postEphemeral.call_count == 0
        assert client.chat_postMessage.call_count == 2
        assert all(
            "created a statuspage post" in call.kwargs["text"]
            for call in client.chat_postMessage.call_args_list
        )

    def test_posts_to_both_incident_and_status_channels(self, incident: Incident):
        ack = MagicMock()
        body = {"user": {"id": "U_SUBMITTER"}}
        view = self._make_view()
        client = MagicMock()

        with patch(
            "firetower.slack_app.handlers.statuspage.StatuspageService"
        ) as MockService:
            instance = MockService.return_value
            instance.configured = True
            instance.create_incident.return_value = {
                "id": "sp_dual",
                "created_at": "2026-08-20T15:00:00Z",
            }
            instance.get_incident_url.return_value = (
                "https://test.statuspage.io/incidents/sp_dual"
            )

            handle_statuspage_submission(ack, body, view, client)

        posted_channels = {
            call[1]["channel"] for call in client.chat_postMessage.call_args_list
        }
        assert posted_channels == {CHANNEL_ID, STATUS_CHANNEL_ID}

    def test_posts_to_both_channels_when_invoked_from_status_channel(
        self, incident: Incident
    ):
        ack = MagicMock()
        body = {"user": {"id": "U_SUBMITTER"}}
        view = self._make_view(channel_id=STATUS_CHANNEL_ID)
        client = MagicMock()

        with patch(
            "firetower.slack_app.handlers.statuspage.StatuspageService"
        ) as MockService:
            instance = MockService.return_value
            instance.configured = True
            instance.create_incident.return_value = {
                "id": "sp_from_status",
                "created_at": "2026-08-20T15:00:00Z",
            }
            instance.get_incident_url.return_value = (
                "https://test.statuspage.io/incidents/sp_from_status"
            )

            handle_statuspage_submission(ack, body, view, client)

        posted_channels = {
            call[1]["channel"] for call in client.chat_postMessage.call_args_list
        }
        assert posted_channels == {CHANNEL_ID, STATUS_CHANNEL_ID}

    def test_creates_with_components(self, incident: Incident):
        ack = MagicMock()
        body = {"user": {"id": "U_SUBMITTER"}}
        view = self._make_view(
            components={"comp1": "major_outage", "comp2": "operational"}
        )
        client = MagicMock()

        with patch(
            "firetower.slack_app.handlers.statuspage.StatuspageService"
        ) as MockService:
            instance = MockService.return_value
            instance.configured = True
            instance.create_incident.return_value = {
                "id": "new_sp_456",
                "created_at": "2026-08-20T15:00:00Z",
            }
            instance.get_incident_url.return_value = (
                "https://test.statuspage.io/incidents/new_sp_456"
            )

            handle_statuspage_submission(ack, body, view, client)

        instance.create_incident.assert_called_once_with(
            title="Outage",
            status="investigating",
            message="Looking into it",
            impact="major",
            components={"comp1": "major_outage", "comp2": "operational"},
        )
        assert incident.timeline_events.get().payload == {
            "message": "Looking into it",
            "affected_components": {
                "comp1": "major_outage",
                "comp2": "operational",
            },
        }

    def test_updates_existing_statuspage_incident(self, incident: Incident):
        ExternalLink.objects.create(
            incident=incident,
            type=ExternalLinkType.STATUSPAGE,
            url="https://test.statuspage.io/incidents/existing_sp",
        )

        ack = MagicMock()
        body = {"user": {"id": "U_SUBMITTER"}}
        view = self._make_view(
            status="identified",
            message="Found the cause",
            components={"comp1": "degraded_performance", "comp2": "operational"},
        )
        client = MagicMock()

        with patch(
            "firetower.slack_app.handlers.statuspage.StatuspageService"
        ) as MockService:
            instance = MockService.return_value
            instance.configured = True
            instance.extract_incident_id_from_url.return_value = "existing_sp"
            instance.update_incident.return_value = {
                "id": "existing_sp",
                "incident_updates": [
                    {
                        "id": "sp_update_old",
                        "status": "investigating",
                        "created_at": "2026-08-20T15:00:00Z",
                    },
                    {
                        "id": "sp_update_123",
                        "status": "identified",
                        "created_at": "2026-08-20T16:00:00Z",
                    },
                ],
            }
            instance.get_incident_url.return_value = (
                "https://test.statuspage.io/incidents/existing_sp"
            )

            handle_statuspage_submission(ack, body, view, client)

        instance.update_incident.assert_called_once_with(
            incident_id="existing_sp",
            status="identified",
            message="Found the cause",
            components={"comp1": "degraded_performance", "comp2": "operational"},
        )
        event = incident.timeline_events.get()
        assert event.source == TimelineEventSource.STATUSPAGE
        assert event.event_type == TimelineEventType.STATUSPAGE_UPDATE_POSTED
        assert event.payload == {
            "message": "Found the cause",
            "status": "identified",
            "affected_components": {
                "comp1": "degraded_performance",
                "comp2": "operational",
            },
        }
        assert event.external_id == "sp_update_123"
        assert event.link_url == "https://test.statuspage.io/incidents/existing_sp"
        assert event.occurred_at == datetime(2026, 8, 20, 16, tzinfo=UTC)

        msg = client.chat_postMessage.call_args[1]["text"]
        assert "updated" in msg
        assert "<@U_SUBMITTER>" in msg

    @pytest.mark.parametrize(
        "incident_updates",
        [
            [],
            [
                {
                    "id": "sp_update_without_timestamp",
                    "status": "monitoring",
                    "created_at": "not-a-timestamp",
                }
            ],
        ],
        ids=["missing", "invalid"],
    )
    def test_incomplete_update_response_still_reports_success(
        self, incident: Incident, incident_updates: list[dict[str, str]]
    ):
        ExternalLink.objects.create(
            incident=incident,
            type=ExternalLinkType.STATUSPAGE,
            url="https://test.statuspage.io/incidents/existing_sp",
        )
        ack = MagicMock()
        body = {"user": {"id": "U_SUBMITTER"}}
        view = self._make_view(status="monitoring", message="Monitoring")
        client = MagicMock()

        with patch(
            "firetower.slack_app.handlers.statuspage.StatuspageService"
        ) as MockService:
            instance = MockService.return_value
            instance.configured = True
            instance.extract_incident_id_from_url.return_value = "existing_sp"
            instance.update_incident.return_value = {
                "incident_updates": incident_updates
            }
            instance.get_incident_url.return_value = (
                "https://test.statuspage.io/incidents/existing_sp"
            )

            handle_statuspage_submission(ack, body, view, client)

        instance.get_incident_url.assert_called_once_with("existing_sp")
        assert incident.timeline_events.count() == 0
        assert client.chat_postEphemeral.call_count == 0
        assert client.chat_postMessage.call_count == 2
        assert all(
            "updated the statuspage" in call.kwargs["text"]
            for call in client.chat_postMessage.call_args_list
        )

    def test_resolving_existing_statuspage_cancels_followup_reminder(
        self, incident: Incident
    ):
        ExternalLink.objects.create(
            incident=incident,
            type=ExternalLinkType.STATUSPAGE,
            url="https://test.statuspage.io/incidents/existing_sp",
        )
        ack = MagicMock()
        body = {"user": {"id": "U_SUBMITTER"}}
        view = self._make_view(
            status="resolved",
            message="Resolved",
            components={"comp1": "operational", "comp2": "operational"},
        )
        client = MagicMock()

        with (
            patch(
                "firetower.slack_app.handlers.statuspage.StatuspageService"
            ) as MockService,
            patch(
                "firetower.incidents.hooks.cancel_statuspage_followup_reminder"
            ) as mock_cancel,
            patch(
                "firetower.incidents.hooks.schedule_statuspage_followup_reminder"
            ) as mock_schedule,
        ):
            instance = MockService.return_value
            instance.configured = True
            instance.extract_incident_id_from_url.return_value = "existing_sp"
            instance.update_incident.return_value = {
                "id": "existing_sp",
                "incident_updates": [
                    {
                        "id": "sp_update_resolved",
                        "status": "resolved",
                        "created_at": "2026-08-20T17:00:00Z",
                    }
                ],
            }
            instance.get_incident_url.return_value = (
                "https://test.statuspage.io/incidents/existing_sp"
            )

            handle_statuspage_submission(ack, body, view, client)

        mock_cancel.assert_called_once_with(incident)
        mock_schedule.assert_not_called()
        assert incident.timeline_events.get().payload == {
            "message": "Resolved",
            "status": "resolved",
            "affected_components": {
                "comp1": "operational",
                "comp2": "operational",
            },
        }

    def test_empty_message_returns_error(self, incident: Incident):
        ack = MagicMock()
        body = {"user": {"id": "U_SUBMITTER"}}
        view = self._make_view(message="")
        client = MagicMock()

        handle_statuspage_submission(ack, body, view, client)

        ack.assert_called_once_with(
            response_action="errors",
            errors={"message_block": "Message is required."},
        )
        client.chat_postMessage.assert_not_called()

    def test_unconfigured_service_responds_error(self, incident: Incident):
        ack = MagicMock()
        body = {"user": {"id": "U_SUBMITTER"}}
        view = self._make_view()
        client = MagicMock()

        with patch(
            "firetower.slack_app.handlers.statuspage.StatuspageService"
        ) as MockService:
            instance = MockService.return_value
            instance.configured = False

            handle_statuspage_submission(ack, body, view, client)

        ack.assert_called_once_with()
        client.chat_postMessage.assert_called_once()
        assert "not configured" in client.chat_postMessage.call_args[1]["text"]

    def test_api_error_sends_failure_message(self, incident: Incident):
        ack = MagicMock()
        body = {"user": {"id": "U_SUBMITTER"}}
        view = self._make_view()
        client = MagicMock()

        with patch(
            "firetower.slack_app.handlers.statuspage.StatuspageService"
        ) as MockService:
            instance = MockService.return_value
            instance.configured = True
            instance.create_incident.side_effect = requests.RequestException(
                "API error"
            )

            handle_statuspage_submission(ack, body, view, client)

        ack.assert_called_once()
        assert "went wrong" in client.chat_postEphemeral.call_args[1]["text"]
        assert client.chat_postEphemeral.call_args[1]["user"] == "U_SUBMITTER"
        assert not ExternalLink.objects.filter(
            incident=incident, type=ExternalLinkType.STATUSPAGE
        ).exists()
        assert incident.timeline_events.count() == 0

    def test_no_incident_for_channel(self, db: None):
        ack = MagicMock()
        body = {"user": {"id": "U_SUBMITTER"}}
        view = self._make_view(channel_id="C_NONEXISTENT")
        client = MagicMock()

        with patch(
            "firetower.slack_app.handlers.statuspage.StatuspageService"
        ) as MockService:
            MockService.return_value.configured = True
            handle_statuspage_submission(ack, body, view, client)

        ack.assert_called_once()
        client.chat_postMessage.assert_called_once()
        assert (
            "Could not find an incident" in client.chat_postMessage.call_args[1]["text"]
        )

    def test_resolved_with_non_operational_components_pushes_warning_modal(
        self, incident: Incident
    ):
        ack = MagicMock()
        body = {"user": {"id": "U_SUBMITTER"}}
        view = self._make_view(
            status="resolved",
            components={"c1": "major_outage"},
        )
        client = MagicMock()

        with patch(
            "firetower.slack_app.handlers.statuspage.StatuspageService"
        ) as MockService:
            instance = MockService.return_value
            instance.configured = True
            instance.get_components.return_value = (
                [{"id": "c1", "name": "API", "position": 1}],
                {},
            )

            handle_statuspage_submission(ack, body, view, client)

        ack.assert_called_once()
        ack_kwargs = ack.call_args[1]
        assert ack_kwargs["response_action"] == "push"
        pushed_view = ack_kwargs["view"]

        expected_data = {
            "channel_id": CHANNEL_ID,
            "status": "resolved",
            "title": "Outage",
            "message": "Looking into it",
            "impact": "major",
            "components": {"c1": "major_outage"},
        }
        assert pushed_view["private_metadata"] == json.dumps(expected_data)

        actions_blocks = [
            b for b in pushed_view["blocks"] if b.get("type") == "actions"
        ]
        assert len(actions_blocks) == 2

        second_button = actions_blocks[1]["elements"][0]
        assert second_button["text"]["text"] == "Resolve & Keep Current Statuses"
        assert second_button["style"] == "danger"

        client.chat_postMessage.assert_not_called()

    def test_rejects_empty_title(self, incident: Incident):
        ack = MagicMock()
        body = {"user": {"id": "U_SUBMITTER"}}
        view = self._make_view(title="")
        client = MagicMock()

        handle_statuspage_submission(ack, body, view, client)

        ack.assert_called_once_with(
            response_action="errors",
            errors={"title_block": "Title is required."},
        )

    def test_api_error_with_empty_user_id_skips_ephemeral(self, incident: Incident):
        ack = MagicMock()
        body = {}
        view = self._make_view()
        client = MagicMock()

        with patch(
            "firetower.slack_app.handlers.statuspage.StatuspageService"
        ) as MockService:
            instance = MockService.return_value
            instance.configured = True
            instance.create_incident.side_effect = requests.RequestException(
                "API error"
            )

            handle_statuspage_submission(ack, body, view, client)

        ack.assert_called_once()
        client.chat_postEphemeral.assert_not_called()


class TestExtractSubmissionData:
    def test_null_message_value_returns_empty_string(self):
        view = {
            "state": {
                "values": {
                    "status_block": {
                        "status_select": {
                            "selected_option": {"value": "investigating"},
                        }
                    },
                    "message_block": {
                        "message_input": {"value": None},
                    },
                    "impact_block": {
                        "impact_select": {
                            "selected_option": {"value": "major"},
                        }
                    },
                }
            },
            "private_metadata": json.dumps({"channel_id": "C123"}),
        }
        data = _extract_submission_data(view)
        assert data["message"] == ""


class TestStatuspageResetAndResolve:
    def _make_body(
        self, data: dict[str, Any], user_id: str = "U_SUBMITTER"
    ) -> dict[str, Any]:
        return {
            "user": {"id": user_id},
            "view": {
                "id": "V_WARNING",
                "private_metadata": json.dumps(data),
            },
        }

    def test_sets_all_components_operational_and_processes(self):
        data = {
            "channel_id": CHANNEL_ID,
            "status": "resolved",
            "title": "Outage",
            "message": "Resolved",
            "impact": "major",
            "components": {"c1": "major_outage", "c2": "degraded_performance"},
        }
        ack = MagicMock()
        body = self._make_body(data)
        client = MagicMock()

        with (
            patch(
                "firetower.slack_app.handlers.statuspage._process_statuspage_submission",
                return_value=True,
            ) as mock_process,
            patch("firetower.slack_app.bolt.get_bolt_app") as mock_app,
        ):
            handle_statuspage_reset_and_resolve(ack, body, client)

        ack.assert_called_once_with()
        mock_process.assert_called_once()
        passed_data = mock_process.call_args[0][0]
        assert passed_data["components"] == {"c1": "operational", "c2": "operational"}
        assert mock_process.call_args[1]["user_id"] == "U_SUBMITTER"
        mock_app.return_value.client.views_update.assert_called_once()
        update_kwargs = mock_app.return_value.client.views_update.call_args[1]
        assert update_kwargs["view_id"] == "V_WARNING"
        assert update_kwargs["view"]["clear_on_close"] is True
        section_text = update_kwargs["view"]["blocks"][0]["text"]["text"]
        assert "operational" in section_text
        assert "resolved" in section_text

    def test_failure_shows_failure_message(self):
        data = {
            "channel_id": CHANNEL_ID,
            "status": "resolved",
            "title": "Outage",
            "message": "Resolved",
            "impact": "major",
            "components": {"c1": "major_outage"},
        }
        ack = MagicMock()
        body = self._make_body(data)
        client = MagicMock()

        with (
            patch(
                "firetower.slack_app.handlers.statuspage._process_statuspage_submission",
                return_value=False,
            ),
            patch("firetower.slack_app.bolt.get_bolt_app") as mock_app,
        ):
            handle_statuspage_reset_and_resolve(ack, body, client)

        update_kwargs = mock_app.return_value.client.views_update.call_args[1]
        assert update_kwargs["view"]["clear_on_close"] is True
        section_text = update_kwargs["view"]["blocks"][0]["text"]["text"]
        assert "went wrong" in section_text


class TestStatuspageResolveAnyway:
    def _make_body(
        self, data: dict[str, Any], user_id: str = "U_SUBMITTER"
    ) -> dict[str, Any]:
        return {
            "user": {"id": user_id},
            "view": {
                "id": "V_WARNING",
                "private_metadata": json.dumps(data),
            },
        }

    def test_processes_submission_and_shows_success(self):
        data = {
            "channel_id": CHANNEL_ID,
            "status": "resolved",
            "title": "Outage",
            "message": "Resolved",
            "impact": "major",
            "components": {"c1": "major_outage", "c2": "degraded_performance"},
        }
        ack = MagicMock()
        body = self._make_body(data)
        client = MagicMock()

        with (
            patch(
                "firetower.slack_app.handlers.statuspage._process_statuspage_submission",
                return_value=True,
            ) as mock_process,
            patch("firetower.slack_app.bolt.get_bolt_app") as mock_app,
        ):
            handle_statuspage_resolve_anyway(ack, body, client)

        ack.assert_called_once_with()
        mock_process.assert_called_once_with(data, client, user_id="U_SUBMITTER")
        passed_data = mock_process.call_args[0][0]
        assert passed_data["components"] == {
            "c1": "major_outage",
            "c2": "degraded_performance",
        }
        mock_app.return_value.client.views_update.assert_called_once()
        update_kwargs = mock_app.return_value.client.views_update.call_args[1]
        assert update_kwargs["view_id"] == "V_WARNING"
        assert update_kwargs["view"]["clear_on_close"] is True
        section_text = update_kwargs["view"]["blocks"][0]["text"]["text"]
        assert ":white_check_mark:" in section_text
        assert "left as-is" in section_text

    def test_failure_shows_failure_message(self):
        data = {
            "channel_id": CHANNEL_ID,
            "status": "resolved",
            "title": "Outage",
            "message": "Resolved",
            "impact": "major",
            "components": {"c1": "major_outage"},
        }
        ack = MagicMock()
        body = self._make_body(data)
        client = MagicMock()

        with (
            patch(
                "firetower.slack_app.handlers.statuspage._process_statuspage_submission",
                return_value=False,
            ),
            patch("firetower.slack_app.bolt.get_bolt_app") as mock_app,
        ):
            handle_statuspage_resolve_anyway(ack, body, client)

        update_kwargs = mock_app.return_value.client.views_update.call_args[1]
        assert update_kwargs["view"]["clear_on_close"] is True
        section_text = update_kwargs["view"]["blocks"][0]["text"]["text"]
        assert "went wrong" in section_text
