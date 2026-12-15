import time
from datetime import datetime
from unittest.mock import patch

import pytest
from django.conf import settings
from django.contrib.auth.models import Permission, User
from rest_framework.test import APIClient

from firetower.incidents.models import (
    ActionItem,
    ActionItemRelationType,
    ActionItemStatus,
    ExternalLink,
    ExternalLinkType,
    Incident,
    IncidentSeverity,
    IncidentStatus,
    Tag,
    TagType,
)
from firetower.incidents.services import ParticipantsSyncStats


@pytest.mark.django_db
class TestIncidentViews:
    def setup_method(self):
        """Set up test client and common test data"""
        self.client = APIClient()
        self.user = User.objects.create_user(
            username="test@example.com",
            email="test@example.com",
            password="testpass123",
        )

    def test_list_incidents(self):
        """Test GET /api/ui/incidents/ returns list of incidents"""
        # Create test incidents
        Incident.objects.create(
            title="Test Incident 1",
            status=IncidentStatus.ACTIVE,
            severity=IncidentSeverity.P1,
        )
        Incident.objects.create(
            title="Test Incident 2",
            status=IncidentStatus.MITIGATED,
            severity=IncidentSeverity.P2,
        )

        self.client.force_authenticate(user=self.user)
        response = self.client.get("/api/ui/incidents/")

        assert response.status_code == 200
        assert response.data["count"] == 2
        assert len(response.data["results"]) == 2

        # Check list serializer format
        incident = response.data["results"][0]
        assert "id" in incident  # INC-XXXX format
        assert "title" in incident
        assert "status" in incident
        assert "severity" in incident

    def test_list_incidents_respects_privacy(self):
        """Test private incidents are filtered correctly"""
        # Create public and private incidents
        Incident.objects.create(
            title="Public Incident",
            status=IncidentStatus.ACTIVE,
            severity=IncidentSeverity.P1,
            is_private=False,
        )
        Incident.objects.create(
            title="Private Incident",
            status=IncidentStatus.ACTIVE,
            severity=IncidentSeverity.P1,
            is_private=True,
            captain=self.user,
        )
        Incident.objects.create(
            title="Someone Else's Private",
            status=IncidentStatus.ACTIVE,
            severity=IncidentSeverity.P1,
            is_private=True,
        )

        self.client.force_authenticate(user=self.user)
        response = self.client.get("/api/ui/incidents/")

        assert response.status_code == 200
        assert response.data["count"] == 2  # Public + user's private
        assert len(response.data["results"]) == 2

        titles = [inc["title"] for inc in response.data["results"]]
        assert "Public Incident" in titles
        assert "Private Incident" in titles
        assert "Someone Else's Private" not in titles

    def test_list_incidents_defaults_to_active_and_mitigated(self):
        """Test that no status filter defaults to Active and Mitigated"""
        Incident.objects.create(
            title="Active Incident",
            status=IncidentStatus.ACTIVE,
            severity=IncidentSeverity.P1,
        )
        Incident.objects.create(
            title="Mitigated Incident",
            status=IncidentStatus.MITIGATED,
            severity=IncidentSeverity.P2,
        )
        Incident.objects.create(
            title="Done Incident",
            status=IncidentStatus.DONE,
            severity=IncidentSeverity.P3,
        )

        self.client.force_authenticate(user=self.user)
        response = self.client.get("/api/ui/incidents/")

        assert response.status_code == 200
        assert response.data["count"] == 2
        assert len(response.data["results"]) == 2
        titles = [inc["title"] for inc in response.data["results"]]
        assert "Active Incident" in titles
        assert "Mitigated Incident" in titles
        assert "Done Incident" not in titles

    def test_retrieve_incident(self):
        """Test GET /api/ui/incidents/INC-2000/ returns full incident details"""
        captain = User.objects.create_user(
            username="captain@example.com",
            email="captain@example.com",
            first_name="Jane",
            last_name="Captain",
        )
        incident = Incident.objects.create(
            title="Test Incident",
            description="Test description",
            impact_summary="Test impact",
            status=IncidentStatus.ACTIVE,
            severity=IncidentSeverity.P1,
            captain=captain,
        )

        # Add tags
        area_tag = Tag.objects.create(name="API", type=TagType.AFFECTED_SERVICE)
        incident.affected_service_tags.add(area_tag)

        # Add external link
        ExternalLink.objects.create(
            incident=incident,
            type=ExternalLinkType.SLACK,
            url="https://slack.com/test",
        )

        self.client.force_authenticate(user=self.user)
        response = self.client.get(f"/api/ui/incidents/{incident.incident_number}/")

        assert response.status_code == 200

        # Check that response contains incident (not redirect)
        assert "incident" in response.data
        data = response.data["incident"]

        # Check detail serializer format
        assert data["id"] == incident.incident_number
        assert data["title"] == "Test Incident"

        # Captain should be in participants list
        assert len(data["participants"]) == 1
        assert data["participants"][0]["name"] == "Jane Captain"
        assert data["participants"][0]["role"] == "Captain"

        # Detail view includes full data
        assert "affected_service_tags" in data
        assert "API" in data["affected_service_tags"]
        assert "external_links" in data
        assert data["external_links"]["slack"] == "https://slack.com/test"

    def test_retrieve_incident_respects_privacy(self):
        """Test private incident detail respects permissions"""
        other_user = User.objects.create_user(
            username="other@example.com",
            password="testpass123",
        )
        incident = Incident.objects.create(
            title="Private Incident",
            status=IncidentStatus.ACTIVE,
            severity=IncidentSeverity.P1,
            is_private=True,
            captain=other_user,
        )

        # User without permission tries to access
        self.client.force_authenticate(user=self.user)
        response = self.client.get(f"/api/incidents/{incident.incident_number}/")

        assert response.status_code == 404

    def test_retrieve_incident_invalid_format(self):
        """Test invalid incident ID format returns 400"""
        self.client.force_authenticate(user=self.user)
        response = self.client.get("/api/ui/incidents/INVALID-123/")

        assert response.status_code == 400

    def test_retrieve_incident_not_found(self):
        """Test non-existent incident returns 404"""
        self.client.force_authenticate(user=self.user)
        response = self.client.get(f"/api/ui/incidents/{settings.PROJECT_KEY}-99999/")

        assert response.status_code == 404

    def test_superuser_cannot_see_private_incidents(self):
        """Test superuser cannot see private incidents they are not involved in"""
        superuser = User.objects.create_superuser(
            username="admin@example.com",
            email="admin@example.com",
            password="testpass123",
        )

        Incident.objects.create(
            title="Public",
            status=IncidentStatus.ACTIVE,
            severity=IncidentSeverity.P1,
            is_private=False,
        )
        Incident.objects.create(
            title="Private",
            status=IncidentStatus.ACTIVE,
            severity=IncidentSeverity.P1,
            is_private=True,
        )

        self.client.force_authenticate(user=superuser)
        response = self.client.get("/api/ui/incidents/")

        assert response.status_code == 200
        assert response.data["count"] == 1
        assert len(response.data["results"]) == 1

    def test_retrieve_incident_syncs_participants(self):
        """Test that retrieving incident details syncs participants from Slack"""
        incident = Incident.objects.create(
            title="Test Incident",
            status=IncidentStatus.ACTIVE,
            severity=IncidentSeverity.P1,
        )

        with patch(
            "firetower.incidents.views.sync_incident_participants_from_slack"
        ) as mock_sync:
            self.client.force_authenticate(user=self.user)
            response = self.client.get(f"/api/ui/incidents/{incident.incident_number}/")

            assert response.status_code == 200
            mock_sync.assert_called_once_with(incident)

    def test_retrieve_incident_does_not_fail_on_sync_error(self):
        """Test that incident retrieval succeeds even if participant sync fails"""
        incident = Incident.objects.create(
            title="Test Incident",
            status=IncidentStatus.ACTIVE,
            severity=IncidentSeverity.P1,
        )

        with patch(
            "firetower.incidents.views.sync_incident_participants_from_slack"
        ) as mock_sync:
            mock_sync.side_effect = Exception("Slack API error")

            self.client.force_authenticate(user=self.user)
            response = self.client.get(f"/api/ui/incidents/{incident.incident_number}/")

            assert response.status_code == 200
            assert "incident" in response.data
            assert response.data["incident"]["id"] == incident.incident_number

    def test_sync_participants_endpoint(self):
        """Test POST /api/incidents/{id}/sync-participants/ forces sync"""
        incident = Incident.objects.create(
            title="Test Incident",
            status=IncidentStatus.ACTIVE,
            severity=IncidentSeverity.P1,
        )

        with patch(
            "firetower.incidents.views.sync_incident_participants_from_slack"
        ) as mock_sync:
            mock_sync.return_value = ParticipantsSyncStats(
                added=3,
                already_existed=5,
            )

            self.client.force_authenticate(user=self.user)
            response = self.client.post(
                f"/api/incidents/{incident.incident_number}/sync-participants/"
            )

            assert response.status_code == 200
            assert response.data["success"] is True
            assert response.data["stats"]["added"] == 3
            assert response.data["stats"]["already_existed"] == 5
            mock_sync.assert_called_once_with(incident, force=True)

    def test_sync_participants_endpoint_handles_errors(self):
        """Test sync endpoint returns 500 on error"""
        incident = Incident.objects.create(
            title="Test Incident",
            status=IncidentStatus.ACTIVE,
            severity=IncidentSeverity.P1,
        )

        with patch(
            "firetower.incidents.views.sync_incident_participants_from_slack"
        ) as mock_sync:
            mock_sync.side_effect = Exception("Slack API error")

            self.client.force_authenticate(user=self.user)
            response = self.client.post(
                f"/api/incidents/{incident.incident_number}/sync-participants/"
            )

            assert response.status_code == 500
            assert response.data["success"] is False
            assert response.data["error"] == "Failed to sync participants from Slack"
            assert len(response.data["stats"]["errors"]) > 0
            assert (
                response.data["stats"]["errors"][0]
                == "Failed to sync participants from Slack"
            )

    def test_sync_participants_endpoint_respects_privacy(self):
        """Test sync endpoint returns 404 for private incidents user can't access"""
        other_user = User.objects.create_user(
            username="other@example.com",
            password="testpass123",
        )
        incident = Incident.objects.create(
            title="Private Incident",
            status=IncidentStatus.ACTIVE,
            severity=IncidentSeverity.P1,
            is_private=True,
            captain=other_user,
        )

        with patch("firetower.incidents.views.sync_incident_participants_from_slack"):
            self.client.force_authenticate(user=self.user)
            response = self.client.post(
                f"/api/incidents/{incident.incident_number}/sync-participants/"
            )

        assert response.status_code == 404

    def test_sync_participants_endpoint_invalid_format(self):
        """Test sync endpoint returns 400 for invalid incident ID"""
        self.client.force_authenticate(user=self.user)
        response = self.client.post("/api/incidents/INVALID-123/sync-participants/")

        assert response.status_code == 400


@pytest.mark.django_db
class TestPrivateIncidentVisibilitySync:
    """Tests that Slack channel members can access private incidents in the UI
    even before their participant record has been synced to the DB."""

    def setup_method(self):
        self.client = APIClient()
        self.user = User.objects.create_user(
            username="channel_member@example.com",
            email="channel_member@example.com",
            password="testpass123",
        )
        self.captain = User.objects.create_user(
            username="captain@example.com",
            email="captain@example.com",
            password="testpass123",
        )

    def _make_private_incident(self) -> Incident:
        return Incident.objects.create(
            title="Private Incident",
            status=IncidentStatus.ACTIVE,
            severity=IncidentSeverity.P1,
            is_private=True,
            captain=self.captain,
        )

    def test_detail_view_syncs_before_visibility_check(self):
        """User in Slack channel but not yet synced gets access after force-sync."""
        incident = self._make_private_incident()

        def sync_adds_user(inc, force=False):
            inc.participants.add(self.user)
            return ParticipantsSyncStats(added=1)

        with patch(
            "firetower.incidents.views.sync_incident_participants_from_slack",
            side_effect=sync_adds_user,
        ):
            self.client.force_authenticate(user=self.user)
            response = self.client.get(f"/api/ui/incidents/{incident.incident_number}/")

        assert response.status_code == 200
        assert response.data["incident"]["id"] == incident.incident_number

    def test_detail_view_404_when_sync_does_not_add_user(self):
        """User NOT in Slack channel still gets 404 after sync attempt."""
        incident = self._make_private_incident()

        with patch(
            "firetower.incidents.views.sync_incident_participants_from_slack",
            return_value=ParticipantsSyncStats(),
        ):
            self.client.force_authenticate(user=self.user)
            response = self.client.get(f"/api/ui/incidents/{incident.incident_number}/")

        assert response.status_code == 404

    def test_detail_view_404_when_sync_raises(self):
        """Sync failure on the fallback path results in 404, not 500."""
        incident = self._make_private_incident()

        with patch(
            "firetower.incidents.views.sync_incident_participants_from_slack",
            side_effect=Exception("Slack API error"),
        ):
            self.client.force_authenticate(user=self.user)
            response = self.client.get(f"/api/ui/incidents/{incident.incident_number}/")

        assert response.status_code == 404

    def test_detail_view_fast_path_for_existing_participant(self):
        """User already in participants skips the fallback sync entirely."""
        incident = self._make_private_incident()
        incident.participants.add(self.user)

        with patch(
            "firetower.incidents.views.sync_incident_participants_from_slack"
        ) as mock_sync:
            self.client.force_authenticate(user=self.user)
            response = self.client.get(f"/api/ui/incidents/{incident.incident_number}/")

        assert response.status_code == 200
        # Called once from the view's post-fetch sync, NOT from the helper.
        mock_sync.assert_called_once_with(incident)

    def test_public_incident_does_not_trigger_fallback_sync(self):
        """Public incidents never hit the fallback sync path."""
        incident = Incident.objects.create(
            title="Public Incident",
            status=IncidentStatus.ACTIVE,
            severity=IncidentSeverity.P1,
            is_private=False,
        )

        with patch(
            "firetower.incidents.views.sync_incident_participants_from_slack"
        ) as mock_sync:
            self.client.force_authenticate(user=self.user)
            response = self.client.get(f"/api/ui/incidents/{incident.incident_number}/")

        assert response.status_code == 200
        # Only the view's normal post-fetch sync, not a force sync.
        mock_sync.assert_called_once_with(incident)

    def test_action_items_view_syncs_before_visibility_check(self):
        """Action items endpoint also syncs participants for private incidents."""
        incident = self._make_private_incident()
        ActionItem.objects.create(
            incident=incident,
            linear_issue_id="id-1",
            linear_identifier="ENG-1",
            title="Fix the bug",
            status=ActionItemStatus.TODO,
            url="https://linear.app/team/issue/ENG-1",
        )

        def sync_adds_user(inc, force=False):
            inc.participants.add(self.user)
            return ParticipantsSyncStats(added=1)

        with (
            patch(
                "firetower.incidents.views.sync_incident_participants_from_slack",
                side_effect=sync_adds_user,
            ),
            patch(
                "firetower.incidents.views.sync_action_items_from_linear",
            ),
        ):
            self.client.force_authenticate(user=self.user)
            response = self.client.get(
                f"/api/ui/incidents/{incident.incident_number}/action-items/"
            )

        assert response.status_code == 200
        assert len(response.data) == 1
        assert response.data[0]["title"] == "Fix the bug"

    def test_action_items_view_404_when_not_in_channel(self):
        """Action items endpoint returns 404 when user is not a channel member."""
        incident = self._make_private_incident()

        with patch(
            "firetower.incidents.views.sync_incident_participants_from_slack",
            return_value=ParticipantsSyncStats(),
        ):
            self.client.force_authenticate(user=self.user)
            response = self.client.get(
                f"/api/ui/incidents/{incident.incident_number}/action-items/"
            )

        assert response.status_code == 404

    def test_nonexistent_incident_returns_404(self):
        """Fallback path does not reveal whether an incident exists."""
        with patch(
            "firetower.incidents.views.sync_incident_participants_from_slack"
        ) as mock_sync:
            self.client.force_authenticate(user=self.user)
            response = self.client.get(
                f"/api/ui/incidents/{settings.PROJECT_KEY}-99999/"
            )

        assert response.status_code == 404
        mock_sync.assert_not_called()

    def test_sync_participants_endpoint_no_double_sync(self):
        """Sync-participants endpoint does not re-sync when the visibility
        check already performed a force sync."""
        incident = self._make_private_incident()

        def sync_adds_user(inc, force=False):
            inc.participants.add(self.user)
            return ParticipantsSyncStats(added=1)

        with patch(
            "firetower.incidents.views.sync_incident_participants_from_slack",
            side_effect=sync_adds_user,
        ) as mock_sync:
            self.client.force_authenticate(user=self.user)
            response = self.client.post(
                f"/api/incidents/{incident.incident_number}/sync-participants/"
            )

        assert response.status_code == 200
        assert response.data["success"] is True
        assert response.data["stats"]["added"] == 1
        mock_sync.assert_called_once_with(incident, force=True)

    def test_sync_participants_endpoint_syncs_when_already_visible(self):
        """Sync-participants endpoint performs sync when user is already
        visible (no fallback path triggered)."""
        incident = self._make_private_incident()
        incident.participants.add(self.user)

        with patch(
            "firetower.incidents.views.sync_incident_participants_from_slack",
            return_value=ParticipantsSyncStats(added=0, already_existed=5),
        ) as mock_sync:
            self.client.force_authenticate(user=self.user)
            response = self.client.post(
                f"/api/incidents/{incident.incident_number}/sync-participants/"
            )

        assert response.status_code == 200
        assert response.data["stats"]["already_existed"] == 5
        mock_sync.assert_called_once_with(incident, force=True)


@pytest.mark.django_db
class TestIncidentAPIViews:
    """Tests for service API endpoints (not UI)"""

    def setup_method(self):
        """Set up test client and common test data"""
        self.client = APIClient()
        self.user = User.objects.create_user(
            username="test@example.com",
            email="test@example.com",
            password="testpass123",
        )
        self.captain = User.objects.create_user(
            username="captain@example.com",
            email="captain@example.com",
            password="testpass123",
        )
        self.reporter = User.objects.create_user(
            username="reporter@example.com",
            email="reporter@example.com",
            password="testpass123",
        )

    def test_create_incident_with_required_fields(self):
        """Test POST /api/incidents/ creates incident with required fields"""
        self.client.force_authenticate(user=self.user)
        data = {
            "title": "New Incident",
            "severity": IncidentSeverity.P1,
            "is_private": False,
            "captain": self.captain.email,
            "reporter": self.reporter.email,
        }
        response = self.client.post("/api/incidents/", data, format="json")

        assert response.status_code == 201
        assert Incident.objects.count() == 1

        incident = Incident.objects.first()
        assert incident.title == "New Incident"
        assert incident.severity == IncidentSeverity.P1
        assert incident.is_private is False
        assert incident.captain == self.captain
        assert incident.reporter == self.reporter
        assert incident.status == IncidentStatus.ACTIVE  # Default

    def test_google_service_account_cannot_create_incident(self):
        service_account = User.objects.create_user(
            username="firetower-api-mcp-test@example.iam.gserviceaccount.com",
            email="firetower-api-mcp-test@example.iam.gserviceaccount.com",
        )
        self.client.force_authenticate(user=service_account)

        response = self.client.post(
            "/api/incidents/",
            {
                "title": "Forbidden Incident",
                "severity": IncidentSeverity.P1,
                "is_private": False,
                "captain": self.captain.email,
                "reporter": self.reporter.email,
            },
            format="json",
        )

        assert response.status_code == 403
        assert Incident.objects.count() == 0

    def test_create_incident_with_optional_fields(self):
        """Test creating incident with optional fields"""
        self.client.force_authenticate(user=self.user)
        data = {
            "title": "Detailed Incident",
            "description": "This is a description",
            "impact_summary": "High impact",
            "status": IncidentStatus.MITIGATED,
            "severity": IncidentSeverity.P2,
            "is_private": True,
            "captain": self.captain.email,
            "reporter": self.reporter.email,
        }
        response = self.client.post("/api/incidents/", data, format="json")

        assert response.status_code == 201
        incident = Incident.objects.first()
        assert incident.description == "This is a description"
        assert incident.impact_summary == "High impact"
        assert incident.status == IncidentStatus.MITIGATED

    def test_create_incident_missing_required_fields(self):
        """Test creating incident without required fields fails"""
        self.client.force_authenticate(user=self.user)

        # Missing captain
        data = {
            "title": "Incomplete",
            "severity": IncidentSeverity.P1,
            "is_private": False,
            "reporter": self.reporter.email,
        }
        response = self.client.post("/api/incidents/", data, format="json")
        assert response.status_code == 400
        assert "captain" in response.data

        # Missing reporter
        data = {
            "title": "Incomplete",
            "severity": IncidentSeverity.P1,
            "is_private": False,
            "captain": self.captain.email,
        }
        response = self.client.post("/api/incidents/", data, format="json")
        assert response.status_code == 400
        assert "reporter" in response.data

    def test_create_incident_provisions_user_from_slack(self):
        """Test creating incident with non-existent user auto-provisions from Slack"""
        self.client.force_authenticate(user=self.user)

        mock_slack_profile = {
            "slack_user_id": "U12345",
            "first_name": "New",
            "last_name": "Person",
            "avatar_url": "https://example.com/avatar.jpg",
        }

        with patch(
            "firetower.auth.services._slack_service.get_user_profile_by_email"
        ) as mock_get_profile:
            mock_get_profile.return_value = mock_slack_profile

            data = {
                "title": "New Incident",
                "severity": IncidentSeverity.P1,
                "is_private": False,
                "captain": "newperson@example.com",
                "reporter": self.reporter.email,
            }
            response = self.client.post("/api/incidents/", data, format="json")

            assert response.status_code == 201
            mock_get_profile.assert_called_once_with("newperson@example.com")

        incident = Incident.objects.first()
        assert incident.captain.email == "newperson@example.com"
        assert incident.captain.first_name == "New"
        assert incident.captain.last_name == "Person"

    def test_create_incident_creates_stub_user_if_slack_fails(self):
        """Test creating incident with non-existent user creates stub if Slack lookup fails"""
        self.client.force_authenticate(user=self.user)

        with patch(
            "firetower.auth.services._slack_service.get_user_profile_by_email"
        ) as mock_get_profile:
            mock_get_profile.return_value = None

            data = {
                "title": "New Incident",
                "severity": IncidentSeverity.P1,
                "is_private": False,
                "captain": "unknown@example.com",
                "reporter": self.reporter.email,
            }
            response = self.client.post("/api/incidents/", data, format="json")

            assert response.status_code == 201

        incident = Incident.objects.first()
        assert incident.captain.email == "unknown@example.com"
        assert incident.captain.first_name == ""
        assert incident.captain.last_name == ""

    def test_list_api_incidents(self):
        """Test GET /api/incidents/ returns all visible incidents"""
        Incident.objects.create(
            title="Public Incident",
            status=IncidentStatus.ACTIVE,
            severity=IncidentSeverity.P1,
            is_private=False,
        )
        Incident.objects.create(
            title="Done Incident",
            status=IncidentStatus.DONE,
            severity=IncidentSeverity.P2,
            is_private=False,
        )

        self.client.force_authenticate(user=self.user)
        response = self.client.get("/api/incidents/")

        assert response.status_code == 200
        assert response.data["count"] == 2
        assert len(response.data["results"]) == 2

    def test_retrieve_api_incident(self):
        """Test GET /api/incidents/INC-{id}/ returns incident with proper format"""
        incident = Incident.objects.create(
            title="Test Incident",
            description="Description",
            status=IncidentStatus.ACTIVE,
            severity=IncidentSeverity.P1,
            captain=self.captain,
            reporter=self.reporter,
        )

        self.client.force_authenticate(user=self.user)
        response = self.client.get(f"/api/incidents/{incident.incident_number}/")

        assert response.status_code == 200
        data = response.data
        assert data["id"] == incident.incident_number
        assert data["title"] == "Test Incident"
        assert data["captain"] == self.captain.email
        assert data["reporter"] == self.reporter.email
        assert "created_at" in data
        assert "updated_at" in data

    def test_retrieve_incident_with_null_captain_reporter(self):
        """Test that incidents with null captain/reporter don't crash"""
        incident = Incident.objects.create(
            title="Legacy Incident",
            status=IncidentStatus.ACTIVE,
            severity=IncidentSeverity.P1,
            captain=None,
            reporter=None,
        )

        self.client.force_authenticate(user=self.user)
        response = self.client.get(f"/api/incidents/{incident.incident_number}/")

        assert response.status_code == 200
        data = response.data
        assert data["captain"] is None
        assert data["reporter"] is None

    def test_update_incident_as_captain(self):
        """Test PATCH /api/incidents/INC-{id}/ allows captain to update"""
        incident = Incident.objects.create(
            title="Original Title",
            status=IncidentStatus.ACTIVE,
            severity=IncidentSeverity.P1,
            captain=self.captain,
            reporter=self.reporter,
        )

        self.client.force_authenticate(user=self.captain)
        data = {"title": "Updated Title"}
        response = self.client.patch(
            f"/api/incidents/{incident.incident_number}/", data, format="json"
        )

        assert response.status_code == 200
        incident.refresh_from_db()
        assert incident.title == "Updated Title"

    def test_google_service_account_cannot_update_incident(self):
        service_account = User.objects.create_user(
            username="123456789-compute@developer.gserviceaccount.com",
            email="123456789-compute@developer.gserviceaccount.com",
        )
        incident = Incident.objects.create(
            title="Original Title",
            status=IncidentStatus.ACTIVE,
            severity=IncidentSeverity.P1,
            is_private=False,
        )
        self.client.force_authenticate(user=service_account)

        response = self.client.patch(
            f"/api/incidents/{incident.incident_number}/",
            {"title": "Forbidden Update"},
            format="json",
        )

        assert response.status_code == 403
        incident.refresh_from_db()
        assert incident.title == "Original Title"

    def test_update_incident_as_reporter(self):
        """Test reporter can update incident"""
        incident = Incident.objects.create(
            title="Original",
            status=IncidentStatus.ACTIVE,
            severity=IncidentSeverity.P1,
            captain=self.captain,
            reporter=self.reporter,
        )

        self.client.force_authenticate(user=self.reporter)
        data = {"status": IncidentStatus.MITIGATED}
        response = self.client.patch(
            f"/api/incidents/{incident.incident_number}/", data, format="json"
        )

        assert response.status_code == 200
        incident.refresh_from_db()
        assert incident.status == IncidentStatus.MITIGATED

    def test_update_incident_status_case_insensitive(self):
        """Test status update accepts case-insensitive values"""
        incident = Incident.objects.create(
            title="Original",
            status=IncidentStatus.ACTIVE,
            severity=IncidentSeverity.P1,
            captain=self.captain,
            reporter=self.reporter,
        )

        self.client.force_authenticate(user=self.captain)

        # Test lowercase
        response = self.client.patch(
            f"/api/incidents/{incident.incident_number}/",
            {"status": "mitigated"},
            format="json",
        )
        assert response.status_code == 200
        incident.refresh_from_db()
        assert incident.status == IncidentStatus.MITIGATED

        # Test uppercase
        response = self.client.patch(
            f"/api/incidents/{incident.incident_number}/",
            {"status": "POSTMORTEM"},
            format="json",
        )
        assert response.status_code == 200
        incident.refresh_from_db()
        assert incident.status == IncidentStatus.POSTMORTEM

        # Test mixed case
        response = self.client.patch(
            f"/api/incidents/{incident.incident_number}/",
            {"status": "DoNe"},
            format="json",
        )
        assert response.status_code == 200
        incident.refresh_from_db()
        assert incident.status == IncidentStatus.DONE

    def test_update_incident_as_participant(self):
        """Test participant can update incident"""
        participant = User.objects.create_user(
            username="participant@example.com",
            email="participant@example.com",
        )
        incident = Incident.objects.create(
            title="Original",
            status=IncidentStatus.ACTIVE,
            severity=IncidentSeverity.P1,
            captain=self.captain,
            reporter=self.reporter,
        )
        incident.participants.add(participant)

        self.client.force_authenticate(user=participant)
        data = {"description": "Updated by participant"}
        response = self.client.patch(
            f"/api/incidents/{incident.incident_number}/", data, format="json"
        )

        assert response.status_code == 200
        incident.refresh_from_db()
        assert incident.description == "Updated by participant"

    def test_update_incident_as_unauthorized_user(self):
        """Test unauthorized user cannot update private incident"""
        incident = Incident.objects.create(
            title="Original",
            status=IncidentStatus.ACTIVE,
            severity=IncidentSeverity.P1,
            captain=self.captain,
            reporter=self.reporter,
            is_private=True,
        )

        self.client.force_authenticate(user=self.user)
        data = {"title": "Hacked"}
        response = self.client.patch(
            f"/api/incidents/{incident.incident_number}/", data
        )

        assert (
            response.status_code == 404
        )  # 404 because user can't see private incident
        incident.refresh_from_db()
        assert incident.title == "Original"

    def test_update_incident_as_superuser(self):
        """Test superuser can update any incident"""
        superuser = User.objects.create_superuser(
            username="admin@example.com",
            email="admin@example.com",
            password="testpass123",
        )
        incident = Incident.objects.create(
            title="Original",
            status=IncidentStatus.ACTIVE,
            severity=IncidentSeverity.P1,
            captain=self.captain,
            reporter=self.reporter,
        )

        self.client.force_authenticate(user=superuser)
        data = {"title": "Updated by admin"}
        response = self.client.patch(
            f"/api/incidents/{incident.incident_number}/", data, format="json"
        )

        assert response.status_code == 200
        incident.refresh_from_db()
        assert incident.title == "Updated by admin"

    def test_api_respects_privacy_on_read(self):
        """Test API list respects incident privacy"""
        Incident.objects.create(
            title="Public",
            status=IncidentStatus.ACTIVE,
            severity=IncidentSeverity.P1,
            is_private=False,
        )
        Incident.objects.create(
            title="Private - captain",
            status=IncidentStatus.ACTIVE,
            severity=IncidentSeverity.P1,
            is_private=True,
            captain=self.user,
        )
        Incident.objects.create(
            title="Private - other",
            status=IncidentStatus.ACTIVE,
            severity=IncidentSeverity.P1,
            is_private=True,
            captain=self.captain,
        )

        self.client.force_authenticate(user=self.user)
        response = self.client.get("/api/incidents/")

        assert response.status_code == 200
        assert response.data["count"] == 2
        titles = [inc["title"] for inc in response.data["results"]]
        assert "Public" in titles
        assert "Private - captain" in titles
        assert "Private - other" not in titles

    def test_timestamps_on_create_and_update(self):
        """Test created_at and updated_at timestamps work correctly"""

        self.client.force_authenticate(user=self.captain)

        # Create incident
        payload = {
            "title": "Timestamp Test",
            "severity": "P2",
            "is_private": False,
            "captain": self.captain.email,
            "reporter": self.reporter.email,
        }
        response = self.client.post("/api/incidents/", payload, format="json")
        assert response.status_code == 201

        incident_id = response.json()["id"]

        # Get the incident to check timestamps
        response = self.client.get(f"/api/incidents/{incident_id}/")
        assert response.status_code == 200

        data = response.json()
        created_at = data["created_at"]
        updated_at = data["updated_at"]

        # Verify timestamps exist and are valid ISO 8601 format
        assert created_at is not None
        assert updated_at is not None
        created_dt = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
        updated_dt = datetime.fromisoformat(updated_at.replace("Z", "+00:00"))

        # Initially, created_at and updated_at should be very close (within 1 second)
        assert abs((created_dt - updated_dt).total_seconds()) < 1

        # Wait a bit to ensure timestamps will differ
        time.sleep(0.1)

        # Update the incident
        update_payload = {"status": "Mitigated"}
        response = self.client.patch(
            f"/api/incidents/{incident_id}/", update_payload, format="json"
        )
        assert response.status_code == 200

        # Get the incident again
        response = self.client.get(f"/api/incidents/{incident_id}/")
        data = response.json()

        new_created_at = data["created_at"]
        new_updated_at = data["updated_at"]

        # created_at should remain the same
        assert new_created_at == created_at

        # updated_at should have changed
        assert new_updated_at != updated_at
        assert new_updated_at > updated_at

    def test_create_incident_with_external_links(self):
        """Test creating incident with external links"""
        self.client.force_authenticate(user=self.captain)

        payload = {
            "title": "Incident with Links",
            "severity": "P1",
            "is_private": False,
            "captain": self.captain.email,
            "reporter": self.reporter.email,
            "external_links": {
                "slack": "https://slack.com/channel/123",
                "linear": "https://linear.app/team/issue/ENG-1",
            },
        }

        response = self.client.post("/api/incidents/", payload, format="json")
        assert response.status_code == 201

        incident_id = response.json()["id"]

        # Verify links were created
        response = self.client.get(f"/api/incidents/{incident_id}/")
        data = response.json()

        assert data["external_links"]["slack"] == "https://slack.com/channel/123"
        assert data["external_links"]["linear"] == "https://linear.app/team/issue/ENG-1"
        assert "datadog" not in data["external_links"]

    def test_create_incident_with_tags(self):
        """Test creating incident with tags"""
        Tag.objects.create(name="API", type=TagType.AFFECTED_SERVICE)
        Tag.objects.create(name="US-East", type=TagType.AFFECTED_REGION)
        Tag.objects.create(name="Human Error", type=TagType.ROOT_CAUSE)

        self.client.force_authenticate(user=self.captain)

        payload = {
            "title": "Incident with Tags",
            "severity": "P1",
            "is_private": False,
            "captain": self.captain.email,
            "reporter": self.reporter.email,
            "affected_service_tags": ["API"],
            "affected_region_tags": ["US-East"],
            "root_cause_tags": ["Human Error"],
        }

        response = self.client.post("/api/incidents/", payload, format="json")
        assert response.status_code == 201

        incident_id = response.json()["id"]

        # Verify tags were set
        response = self.client.get(f"/api/incidents/{incident_id}/")
        data = response.json()

        assert data["affected_service_tags"] == ["API"]
        assert data["affected_region_tags"] == ["US-East"]
        assert data["root_cause_tags"] == ["Human Error"]

    def test_add_external_link_via_patch(self):
        """Test adding a single external link via PATCH (merge behavior)"""
        # Create incident with one link
        incident = Incident.objects.create(
            title="Test",
            severity=IncidentSeverity.P1,
            status=IncidentStatus.ACTIVE,
            captain=self.captain,
            reporter=self.reporter,
        )
        ExternalLink.objects.create(
            incident=incident,
            type=ExternalLinkType.SLACK,
            url="https://slack.com/original",
        )

        self.client.force_authenticate(user=self.captain)

        # Add linear link, should keep slack
        payload = {"external_links": {"linear": "https://linear.app/new"}}
        response = self.client.patch(
            f"/api/incidents/{incident.incident_number}/", payload, format="json"
        )

        assert response.status_code == 200

        # Verify both links exist
        response = self.client.get(f"/api/incidents/{incident.incident_number}/")
        data = response.json()

        assert data["external_links"]["slack"] == "https://slack.com/original"
        assert data["external_links"]["linear"] == "https://linear.app/new"

    def test_update_existing_external_link(self):
        """Test updating an existing external link via PATCH"""
        incident = Incident.objects.create(
            title="Test",
            severity=IncidentSeverity.P1,
            status=IncidentStatus.ACTIVE,
            captain=self.captain,
            reporter=self.reporter,
        )
        ExternalLink.objects.create(
            incident=incident,
            type=ExternalLinkType.SLACK,
            url="https://slack.com/old",
        )

        self.client.force_authenticate(user=self.captain)

        # Update slack link
        payload = {"external_links": {"slack": "https://slack.com/new"}}
        response = self.client.patch(
            f"/api/incidents/{incident.incident_number}/", payload, format="json"
        )

        assert response.status_code == 200

        # Verify link was updated
        response = self.client.get(f"/api/incidents/{incident.incident_number}/")
        data = response.json()

        assert data["external_links"]["slack"] == "https://slack.com/new"

    def test_delete_external_link_with_null(self):
        """Test deleting an external link by sending null"""
        incident = Incident.objects.create(
            title="Test",
            severity=IncidentSeverity.P1,
            status=IncidentStatus.ACTIVE,
            captain=self.captain,
            reporter=self.reporter,
        )
        ExternalLink.objects.create(
            incident=incident,
            type=ExternalLinkType.SLACK,
            url="https://slack.com/test",
        )
        ExternalLink.objects.create(
            incident=incident,
            type=ExternalLinkType.LINEAR,
            url="https://linear.app/test",
        )

        self.client.force_authenticate(user=self.captain)

        # Delete slack link, keep linear
        payload = {"external_links": {"slack": None}}
        response = self.client.patch(
            f"/api/incidents/{incident.incident_number}/", payload, format="json"
        )

        assert response.status_code == 200

        # Verify slack deleted, linear remains
        response = self.client.get(f"/api/incidents/{incident.incident_number}/")
        data = response.json()

        assert "slack" not in data["external_links"]
        assert data["external_links"]["linear"] == "https://linear.app/test"

    def test_invalid_external_link_type(self):
        """Test that invalid link types are rejected"""
        self.client.force_authenticate(user=self.captain)

        payload = {
            "title": "Test",
            "severity": "P1",
            "is_private": False,
            "captain": self.captain.email,
            "reporter": self.reporter.email,
            "external_links": {"invalid_type": "https://example.com"},
        }

        response = self.client.post("/api/incidents/", payload, format="json")
        assert response.status_code == 400
        assert "external_links" in response.json()

    def test_invalid_external_link_url(self):
        """Test that invalid URLs are rejected"""
        self.client.force_authenticate(user=self.captain)

        payload = {
            "title": "Test",
            "severity": "P1",
            "is_private": False,
            "captain": self.captain.email,
            "reporter": self.reporter.email,
            "external_links": {"slack": "not-a-valid-url"},
        }

        response = self.client.post("/api/incidents/", payload, format="json")
        assert response.status_code == 400
        assert "external_links" in response.json()

    def test_put_not_allowed(self):
        """Test that PUT returns 405 Method Not Allowed"""
        incident = Incident.objects.create(
            title="Test",
            status=IncidentStatus.ACTIVE,
            severity=IncidentSeverity.P1,
            captain=self.captain,
            reporter=self.reporter,
        )

        self.client.force_authenticate(user=self.captain)
        data = {
            "title": "Updated",
            "severity": "P2",
            "is_private": False,
            "captain": self.captain.email,
            "reporter": self.reporter.email,
        }
        response = self.client.put(f"/api/incidents/{incident.incident_number}/", data)
        assert response.status_code == 405

    def test_patch_without_external_links_preserves_existing(self):
        """Test that PATCH without external_links field preserves existing links"""
        self.client.force_authenticate(user=self.captain)

        # Create incident with external links
        payload = {
            "title": "Test",
            "severity": "P1",
            "is_private": False,
            "captain": self.captain.email,
            "reporter": self.reporter.email,
            "external_links": {
                "slack": "https://slack.com/channel",
                "linear": "https://linear.app/issue",
            },
        }
        response = self.client.post("/api/incidents/", payload, format="json")
        assert response.status_code == 201
        incident_id = response.json()["id"]

        # Verify links were created
        response = self.client.get(f"/api/incidents/{incident_id}/")
        assert len(response.json()["external_links"]) == 2

        # PATCH request without external_links should preserve existing
        patch_payload = {"title": "Updated Title"}
        response = self.client.patch(
            f"/api/incidents/{incident_id}/", patch_payload, format="json"
        )
        assert response.status_code == 200

        # Verify links still exist
        response = self.client.get(f"/api/incidents/{incident_id}/")
        data = response.json()
        assert len(data["external_links"]) == 2
        assert data["external_links"]["slack"] == "https://slack.com/channel"
        assert data["external_links"]["linear"] == "https://linear.app/issue"

    def test_update_affected_service_tags_via_patch(self):
        """Test setting affected_service_tags via PATCH"""
        Tag.objects.create(name="API", type=TagType.AFFECTED_SERVICE)
        Tag.objects.create(name="Database", type=TagType.AFFECTED_SERVICE)

        incident = Incident.objects.create(
            title="Test",
            severity=IncidentSeverity.P1,
            status=IncidentStatus.ACTIVE,
            captain=self.captain,
            reporter=self.reporter,
        )

        self.client.force_authenticate(user=self.captain)

        payload = {"affected_service_tags": ["API", "Database"]}
        response = self.client.patch(
            f"/api/incidents/{incident.incident_number}/", payload, format="json"
        )

        assert response.status_code == 200

        response = self.client.get(f"/api/incidents/{incident.incident_number}/")
        data = response.json()
        assert set(data["affected_service_tags"]) == {"API", "Database"}

    def test_update_affected_region_tags_via_patch(self):
        """Test setting affected_region_tags via PATCH"""
        Tag.objects.create(name="US-East", type=TagType.AFFECTED_REGION)
        Tag.objects.create(name="EU-West", type=TagType.AFFECTED_REGION)

        incident = Incident.objects.create(
            title="Test",
            severity=IncidentSeverity.P1,
            status=IncidentStatus.ACTIVE,
            captain=self.captain,
            reporter=self.reporter,
        )

        self.client.force_authenticate(user=self.captain)

        payload = {"affected_region_tags": ["US-East", "EU-West"]}
        response = self.client.patch(
            f"/api/incidents/{incident.incident_number}/", payload, format="json"
        )

        assert response.status_code == 200

        response = self.client.get(f"/api/incidents/{incident.incident_number}/")
        data = response.json()
        assert set(data["affected_region_tags"]) == {"US-East", "EU-West"}

    def test_update_root_cause_tags_via_patch(self):
        """Test setting root_cause_tags via PATCH"""
        Tag.objects.create(name="Human Error", type=TagType.ROOT_CAUSE)
        Tag.objects.create(name="Config Change", type=TagType.ROOT_CAUSE)

        incident = Incident.objects.create(
            title="Test",
            severity=IncidentSeverity.P1,
            status=IncidentStatus.ACTIVE,
            captain=self.captain,
            reporter=self.reporter,
        )

        self.client.force_authenticate(user=self.captain)

        payload = {"root_cause_tags": ["Human Error"]}
        response = self.client.patch(
            f"/api/incidents/{incident.incident_number}/", payload, format="json"
        )

        assert response.status_code == 200

        response = self.client.get(f"/api/incidents/{incident.incident_number}/")
        data = response.json()
        assert data["root_cause_tags"] == ["Human Error"]

    def test_replace_existing_tags_via_patch(self):
        """Test that PATCH replaces existing tags"""
        tag1 = Tag.objects.create(name="API", type=TagType.AFFECTED_SERVICE)
        tag2 = Tag.objects.create(name="Database", type=TagType.AFFECTED_SERVICE)
        Tag.objects.create(name="Frontend", type=TagType.AFFECTED_SERVICE)

        incident = Incident.objects.create(
            title="Test",
            severity=IncidentSeverity.P1,
            status=IncidentStatus.ACTIVE,
            captain=self.captain,
            reporter=self.reporter,
        )
        incident.affected_service_tags.add(tag1, tag2)

        self.client.force_authenticate(user=self.captain)

        # Replace with just Frontend
        payload = {"affected_service_tags": ["Frontend"]}
        response = self.client.patch(
            f"/api/incidents/{incident.incident_number}/", payload, format="json"
        )

        assert response.status_code == 200

        response = self.client.get(f"/api/incidents/{incident.incident_number}/")
        data = response.json()
        assert data["affected_service_tags"] == ["Frontend"]

    def test_clear_tags_with_empty_list(self):
        """Test that sending empty list clears all tags"""
        tag = Tag.objects.create(name="API", type=TagType.AFFECTED_SERVICE)

        incident = Incident.objects.create(
            title="Test",
            severity=IncidentSeverity.P1,
            status=IncidentStatus.ACTIVE,
            captain=self.captain,
            reporter=self.reporter,
        )
        incident.affected_service_tags.add(tag)

        self.client.force_authenticate(user=self.captain)

        payload = {"affected_service_tags": []}
        response = self.client.patch(
            f"/api/incidents/{incident.incident_number}/", payload, format="json"
        )

        assert response.status_code == 200

        response = self.client.get(f"/api/incidents/{incident.incident_number}/")
        data = response.json()
        assert data["affected_service_tags"] == []

    def test_patch_without_tags_preserves_existing(self):
        """Test that PATCH without tag fields preserves existing tags"""
        tag = Tag.objects.create(name="API", type=TagType.AFFECTED_SERVICE)

        incident = Incident.objects.create(
            title="Test",
            severity=IncidentSeverity.P1,
            status=IncidentStatus.ACTIVE,
            captain=self.captain,
            reporter=self.reporter,
        )
        incident.affected_service_tags.add(tag)

        self.client.force_authenticate(user=self.captain)

        # PATCH without affected_service_tags field
        payload = {"title": "Updated Title"}
        response = self.client.patch(
            f"/api/incidents/{incident.incident_number}/", payload, format="json"
        )

        assert response.status_code == 200

        response = self.client.get(f"/api/incidents/{incident.incident_number}/")
        data = response.json()
        assert data["affected_service_tags"] == ["API"]

    def test_update_tags_nonexistent_tag(self):
        """Test that using a nonexistent tag returns 400"""
        incident = Incident.objects.create(
            title="Test",
            severity=IncidentSeverity.P1,
            status=IncidentStatus.ACTIVE,
            captain=self.captain,
            reporter=self.reporter,
        )

        self.client.force_authenticate(user=self.captain)

        payload = {"affected_service_tags": ["NonexistentTag"]}
        response = self.client.patch(
            f"/api/incidents/{incident.incident_number}/", payload, format="json"
        )

        assert response.status_code == 400

    def test_update_tags_wrong_type(self):
        """Test that using a tag of wrong type returns 400"""
        Tag.objects.create(name="Human Error", type=TagType.ROOT_CAUSE)

        incident = Incident.objects.create(
            title="Test",
            severity=IncidentSeverity.P1,
            status=IncidentStatus.ACTIVE,
            captain=self.captain,
            reporter=self.reporter,
        )

        self.client.force_authenticate(user=self.captain)

        # Try to use ROOT_CAUSE tag as affected_service_tags
        payload = {"affected_service_tags": ["Human Error"]}
        response = self.client.patch(
            f"/api/incidents/{incident.incident_number}/", payload, format="json"
        )

        assert response.status_code == 400

    def test_update_tags_case_insensitive(self):
        """Test that tag matching is case-insensitive"""
        Tag.objects.create(name="API", type=TagType.AFFECTED_SERVICE)
        Tag.objects.create(name="Database", type=TagType.AFFECTED_SERVICE)

        incident = Incident.objects.create(
            title="Test",
            severity=IncidentSeverity.P1,
            status=IncidentStatus.ACTIVE,
            captain=self.captain,
            reporter=self.reporter,
        )

        self.client.force_authenticate(user=self.captain)

        # Use different casing than stored in DB
        payload = {"affected_service_tags": ["api", "DATABASE"]}
        response = self.client.patch(
            f"/api/incidents/{incident.incident_number}/", payload, format="json"
        )

        assert response.status_code == 200

        response = self.client.get(f"/api/incidents/{incident.incident_number}/")
        data = response.json()
        # Should match the tags (preserving original DB casing)
        assert set(data["affected_service_tags"]) == {"API", "Database"}

    def test_update_tags_rejects_newly_added_archived_tag(self):
        Tag.objects.create(name="us2", type=TagType.AFFECTED_REGION, archived=True)

        incident = Incident.objects.create(
            title="Test",
            severity=IncidentSeverity.P1,
            status=IncidentStatus.ACTIVE,
            captain=self.captain,
            reporter=self.reporter,
        )

        self.client.force_authenticate(user=self.captain)

        payload = {"affected_region_tags": ["us2"]}
        response = self.client.patch(
            f"/api/incidents/{incident.incident_number}/", payload, format="json"
        )

        assert response.status_code == 400
        assert incident.affected_region_tags.count() == 0

    def test_update_tags_keeps_archived_tag_already_on_incident(self):
        us2 = Tag.objects.create(
            name="us2", type=TagType.AFFECTED_REGION, archived=True
        )
        Tag.objects.create(name="us", type=TagType.AFFECTED_REGION)

        incident = Incident.objects.create(
            title="Test",
            severity=IncidentSeverity.P1,
            status=IncidentStatus.ACTIVE,
            captain=self.captain,
            reporter=self.reporter,
        )
        incident.affected_region_tags.add(us2)

        self.client.force_authenticate(user=self.captain)

        payload = {"affected_region_tags": ["us2", "us"]}
        response = self.client.patch(
            f"/api/incidents/{incident.incident_number}/", payload, format="json"
        )

        assert response.status_code == 200
        assert set(incident.affected_region_tag_names) == {"us", "us2"}


@pytest.mark.django_db
class TestTagListCreateAPIView:
    def setup_method(self):
        self.client = APIClient()
        self.user = User.objects.create_user(
            username="test@example.com",
            email="test@example.com",
            password="testpass123",
        )

    def test_list_tags_by_type(self):
        Tag.objects.create(name="API", type=TagType.AFFECTED_SERVICE)
        Tag.objects.create(name="Database", type=TagType.AFFECTED_SERVICE)
        Tag.objects.create(name="Human Error", type=TagType.ROOT_CAUSE)

        self.client.force_authenticate(user=self.user)
        response = self.client.get("/api/tags/?type=AFFECTED_SERVICE")

        assert response.status_code == 200
        assert len(response.data) == 2
        assert "API" in response.data
        assert "Database" in response.data
        assert "Human Error" not in response.data

    def test_list_root_cause_tags(self):
        Tag.objects.create(name="API", type=TagType.AFFECTED_SERVICE)
        Tag.objects.create(name="Human Error", type=TagType.ROOT_CAUSE)
        Tag.objects.create(name="Config Change", type=TagType.ROOT_CAUSE)

        self.client.force_authenticate(user=self.user)
        response = self.client.get("/api/tags/?type=ROOT_CAUSE")

        assert response.status_code == 200
        assert len(response.data) == 2
        assert "Human Error" in response.data
        assert "Config Change" in response.data
        assert "API" not in response.data

    def test_list_tags_excludes_archived(self):
        Tag.objects.create(name="us", type=TagType.AFFECTED_REGION)
        Tag.objects.create(name="us2", type=TagType.AFFECTED_REGION, archived=True)

        self.client.force_authenticate(user=self.user)
        response = self.client.get("/api/tags/?type=AFFECTED_REGION")

        assert response.status_code == 200
        assert response.data == ["us"]

    def test_list_tags_include_archived(self):
        Tag.objects.create(name="us", type=TagType.AFFECTED_REGION)
        Tag.objects.create(name="us2", type=TagType.AFFECTED_REGION, archived=True)

        self.client.force_authenticate(user=self.user)
        response = self.client.get(
            "/api/tags/?type=AFFECTED_REGION&include_archived=true"
        )

        assert response.status_code == 200
        assert set(response.data) == {"us", "us2"}

    def test_list_tags_missing_type_param(self):
        self.client.force_authenticate(user=self.user)
        response = self.client.get("/api/tags/")

        assert response.status_code == 400

    def test_list_tags_invalid_type(self):
        self.client.force_authenticate(user=self.user)
        response = self.client.get("/api/tags/?type=INVALID")

        assert response.status_code == 400

    def test_list_tags_empty_result(self):
        self.client.force_authenticate(user=self.user)
        response = self.client.get("/api/tags/?type=AFFECTED_SERVICE")

        assert response.status_code == 200
        assert response.data == []

    def test_create_tag(self):
        self.client.force_authenticate(user=self.user)
        response = self.client.post(
            "/api/tags/",
            {"name": "New Tag", "type": "AFFECTED_SERVICE"},
            format="json",
        )

        assert response.status_code == 201
        assert response.data["name"] == "New Tag"
        assert response.data["type"] == "AFFECTED_SERVICE"
        assert Tag.objects.filter(
            name="New Tag", type=TagType.AFFECTED_SERVICE
        ).exists()

    def test_create_tag_root_cause(self):
        self.client.force_authenticate(user=self.user)
        response = self.client.post(
            "/api/tags/",
            {"name": "Human Error", "type": "ROOT_CAUSE"},
            format="json",
        )

        assert response.status_code == 201
        assert response.data["name"] == "Human Error"
        assert response.data["type"] == "ROOT_CAUSE"
        assert Tag.objects.filter(name="Human Error", type=TagType.ROOT_CAUSE).exists()

    def test_create_tag_missing_name(self):
        self.client.force_authenticate(user=self.user)
        response = self.client.post(
            "/api/tags/",
            {"type": "AFFECTED_SERVICE"},
            format="json",
        )

        assert response.status_code == 400

    def test_create_tag_missing_type(self):
        self.client.force_authenticate(user=self.user)
        response = self.client.post(
            "/api/tags/",
            {"name": "New Tag"},
            format="json",
        )

        assert response.status_code == 400

    def test_create_tag_invalid_type(self):
        self.client.force_authenticate(user=self.user)
        response = self.client.post(
            "/api/tags/",
            {"name": "New Tag", "type": "INVALID"},
            format="json",
        )

        assert response.status_code == 400

    def test_create_tag_impact_type_not_allowed(self):
        self.client.force_authenticate(user=self.user)
        response = self.client.post(
            "/api/tags/",
            {"name": "New Impact", "type": "IMPACT_TYPE"},
            format="json",
        )

        assert response.status_code == 400
        assert "cannot be created via API" in str(response.data)

    def test_create_tag_duplicate_case_insensitive(self):
        Tag.objects.create(name="Database", type=TagType.AFFECTED_SERVICE)

        self.client.force_authenticate(user=self.user)
        response = self.client.post(
            "/api/tags/",
            {"name": "DATABASE", "type": "AFFECTED_SERVICE"},
            format="json",
        )

        assert response.status_code == 400

    def test_create_tag_same_name_different_type(self):
        Tag.objects.create(name="Database", type=TagType.AFFECTED_SERVICE)

        self.client.force_authenticate(user=self.user)
        response = self.client.post(
            "/api/tags/",
            {"name": "Database", "type": "ROOT_CAUSE"},
            format="json",
        )

        assert response.status_code == 201
        assert Tag.objects.filter(name="Database", type=TagType.ROOT_CAUSE).exists()

    def test_list_tags_sorted_by_usage(self):
        Tag.objects.create(name="Unused", type=TagType.AFFECTED_SERVICE)
        tag_used_once = Tag.objects.create(
            name="UsedOnce", type=TagType.AFFECTED_SERVICE
        )
        tag_used_twice = Tag.objects.create(
            name="UsedTwice", type=TagType.AFFECTED_SERVICE
        )

        inc1 = Incident.objects.create(
            title="Incident 1",
            status=IncidentStatus.ACTIVE,
            severity=IncidentSeverity.P1,
        )
        inc1.affected_service_tags.add(tag_used_once, tag_used_twice)

        inc2 = Incident.objects.create(
            title="Incident 2",
            status=IncidentStatus.ACTIVE,
            severity=IncidentSeverity.P1,
        )
        inc2.affected_service_tags.add(tag_used_twice)

        self.client.force_authenticate(user=self.user)
        response = self.client.get("/api/tags/?type=AFFECTED_SERVICE")

        assert response.status_code == 200
        assert response.data == ["UsedTwice", "UsedOnce", "Unused"]


@pytest.mark.django_db
class TestIncidentStatusRetrieveAPIView:
    """Tests for GET /api/incidents/{id}/status/."""

    def setup_method(self):
        self.client = APIClient()
        self.user = User.objects.create_user(
            username="test@example.com",
            email="test@example.com",
            password="testpass123",
        )
        self.other_user = User.objects.create_user(
            username="other@example.com",
            email="other@example.com",
            password="testpass123",
        )

    def _grant_view_all_statuses(self, user: User) -> None:
        perm = Permission.objects.get(codename="view_all_incident_statuses")
        user.user_permissions.add(perm)

    def test_returns_only_id_and_status(self):
        """Response exposes only id and status — no title or other fields."""
        incident = Incident.objects.create(
            title="Secret Title",
            description="Sensitive description",
            status=IncidentStatus.ACTIVE,
            severity=IncidentSeverity.P1,
        )

        self.client.force_authenticate(user=self.user)
        response = self.client.get(f"/api/incidents/{incident.incident_number}/status/")

        assert response.status_code == 200
        assert response.data == {
            "id": incident.incident_number,
            "status": IncidentStatus.ACTIVE,
        }

    def test_visible_user_can_read_public_incident_status(self):
        """User with normal read visibility (public incident) gets status."""
        incident = Incident.objects.create(
            title="Public",
            status=IncidentStatus.MITIGATED,
            severity=IncidentSeverity.P2,
            is_private=False,
        )

        self.client.force_authenticate(user=self.user)
        response = self.client.get(f"/api/incidents/{incident.incident_number}/status/")

        assert response.status_code == 200
        assert response.data["status"] == IncidentStatus.MITIGATED

    def test_captain_can_read_private_incident_status_via_visibility(self):
        """Captain of a private incident has visibility, so no special perm needed."""
        incident = Incident.objects.create(
            title="Private",
            status=IncidentStatus.ACTIVE,
            severity=IncidentSeverity.P1,
            is_private=True,
            captain=self.user,
        )

        self.client.force_authenticate(user=self.user)
        response = self.client.get(f"/api/incidents/{incident.incident_number}/status/")

        assert response.status_code == 200
        assert response.data["status"] == IncidentStatus.ACTIVE

    def test_user_without_visibility_or_perm_gets_404(self):
        """User who can't see a private incident and lacks the perm gets 404.

        Must be 404, not 403 — a 403 would leak that the incident exists.
        """
        incident = Incident.objects.create(
            title="Other's Private",
            status=IncidentStatus.ACTIVE,
            severity=IncidentSeverity.P1,
            is_private=True,
            captain=self.other_user,
        )

        self.client.force_authenticate(user=self.user)
        response = self.client.get(f"/api/incidents/{incident.incident_number}/status/")

        assert response.status_code == 404

    def test_user_with_view_all_perm_can_read_private_status(self):
        """User without visibility but holding view_all_incident_statuses gets through."""
        incident = Incident.objects.create(
            title="Other's Private",
            status=IncidentStatus.DONE,
            severity=IncidentSeverity.P1,
            is_private=True,
            captain=self.other_user,
        )
        self._grant_view_all_statuses(self.user)

        self.client.force_authenticate(user=self.user)
        response = self.client.get(f"/api/incidents/{incident.incident_number}/status/")

        assert response.status_code == 200
        assert response.data == {
            "id": incident.incident_number,
            "status": IncidentStatus.DONE,
        }

    def test_superuser_can_read_private_incident_status(self):
        superuser = User.objects.create_superuser(
            username="admin@example.com",
            email="admin@example.com",
            password="testpass123",
        )
        incident = Incident.objects.create(
            title="Other's Private",
            status=IncidentStatus.ACTIVE,
            severity=IncidentSeverity.P1,
            is_private=True,
            captain=self.other_user,
        )

        self.client.force_authenticate(user=superuser)
        response = self.client.get(f"/api/incidents/{incident.incident_number}/status/")

        assert response.status_code == 200
        assert response.data["status"] == IncidentStatus.ACTIVE

    def test_invalid_format_returns_400(self):
        self.client.force_authenticate(user=self.user)
        response = self.client.get("/api/incidents/INVALID-123/status/")

        assert response.status_code == 400

    def test_not_found_returns_404(self):
        self.client.force_authenticate(user=self.user)
        response = self.client.get(
            f"/api/incidents/{settings.PROJECT_KEY}-99999/status/"
        )

        assert response.status_code == 404


@pytest.mark.django_db
class TestActionItemListView:
    def setup_method(self):
        self.client = APIClient()
        self.user = User.objects.create_user(
            username="test@example.com",
            email="test@example.com",
            password="testpass123",
        )
        self.incident = Incident.objects.create(
            title="Test Incident",
            status=IncidentStatus.ACTIVE,
            severity=IncidentSeverity.P1,
        )

    def _url(self, incident_id: str) -> str:
        return f"/api/ui/incidents/{incident_id}/action-items/"

    def test_returns_action_items(self):
        ActionItem.objects.create(
            incident=self.incident,
            linear_issue_id="id-1",
            linear_identifier="ENG-1",
            title="Fix the bug",
            status=ActionItemStatus.TODO,
            relation_type=ActionItemRelationType.CHILD,
            url="https://linear.app/team/issue/ENG-1",
        )
        ActionItem.objects.create(
            incident=self.incident,
            linear_issue_id="id-2",
            linear_identifier="ENG-2",
            title="Write tests",
            status=ActionItemStatus.IN_PROGRESS,
            relation_type=ActionItemRelationType.RELATED,
            url="https://linear.app/team/issue/ENG-2",
        )

        self.client.force_authenticate(user=self.user)
        response = self.client.get(self._url(self.incident.incident_number))

        assert response.status_code == 200
        assert len(response.data) == 2
        item = response.data[0]
        assert item["linear_identifier"] == "ENG-1"
        assert item["title"] == "Fix the bug"
        assert item["status"] == "Todo"
        assert item["relation_type"] == "child"
        assert item["url"] == "https://linear.app/team/issue/ENG-1"
        assert "assignee_name" in item
        assert "assignee_avatar_url" in item

    def test_empty_list(self):
        self.client.force_authenticate(user=self.user)
        response = self.client.get(self._url(self.incident.incident_number))

        assert response.status_code == 200
        assert response.data == []

    def test_nonexistent_incident_returns_404(self):
        self.client.force_authenticate(user=self.user)
        response = self.client.get(self._url(f"{settings.PROJECT_KEY}-99999"))

        assert response.status_code == 404

    def test_invalid_incident_id_format(self):
        self.client.force_authenticate(user=self.user)
        response = self.client.get(self._url("INVALID-123"))

        assert response.status_code == 400

    def test_private_incident_not_visible_to_non_member(self):
        other_user = User.objects.create_user(
            username="other@example.com",
            email="other@example.com",
            password="testpass123",
        )
        private_incident = Incident.objects.create(
            title="Private Incident",
            status=IncidentStatus.ACTIVE,
            severity=IncidentSeverity.P1,
            is_private=True,
            captain=self.user,
        )
        ActionItem.objects.create(
            incident=private_incident,
            linear_issue_id="id-priv",
            linear_identifier="ENG-99",
            title="Secret task",
            status=ActionItemStatus.TODO,
            url="https://linear.app/team/issue/ENG-99",
        )

        with patch(
            "firetower.incidents.views.sync_incident_participants_from_slack",
            return_value=ParticipantsSyncStats(),
        ):
            self.client.force_authenticate(user=other_user)
            response = self.client.get(self._url(private_incident.incident_number))

        assert response.status_code == 404
