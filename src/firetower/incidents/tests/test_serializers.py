from datetime import UTC, datetime
from unittest.mock import patch

import pytest
from django.conf import settings
from django.contrib.auth.models import User

from firetower.incidents.models import (
    ExternalLink,
    ExternalLinkType,
    Incident,
    IncidentSeverity,
    IncidentStatus,
    Tag,
    TagType,
)
from firetower.incidents.serializers import (
    IncidentDetailUISerializer,
    IncidentListUISerializer,
    IncidentWriteSerializer,
)


@pytest.mark.django_db
class TestIncidentListUISerializer:
    def test_incident_list_serialization(self):
        """Test incident serialization for list view"""
        captain = User.objects.create_user(
            username="captain@example.com",
            email="captain@example.com",
            first_name="Jane",
            last_name="Captain",
        )
        reporter = User.objects.create_user(
            username="reporter@example.com",
            email="reporter@example.com",
            first_name="John",
            last_name="Reporter",
        )

        incident = Incident.objects.create(
            title="Test Incident",
            description="Test description",
            impact_summary="Test impact",
            status=IncidentStatus.ACTIVE,
            severity=IncidentSeverity.P1,
            is_private=False,
            captain=captain,
            reporter=reporter,
        )

        # Add tags
        area_tag = Tag.objects.create(name="API", type=TagType.AFFECTED_SERVICE)
        cause_tag = Tag.objects.create(name="Database", type=TagType.ROOT_CAUSE)
        incident.affected_service_tags.add(area_tag)
        incident.root_cause_tags.add(cause_tag)

        serializer = IncidentListUISerializer(incident)
        data = serializer.data

        # Check id is incident_number string (frontend compatibility)
        assert data["id"] == f"{settings.PROJECT_KEY}-{incident.id}"
        assert data["title"] == "Test Incident"
        assert data["status"] == IncidentStatus.ACTIVE
        assert data["severity"] == IncidentSeverity.P1


@pytest.mark.django_db
class TestIncidentDetailUISerializer:
    def test_incident_detail_serialization(self):
        """Test incident serialization for detail view (matches frontend expectations)"""
        captain = User.objects.create_user(
            username="captain@example.com",
            email="captain@example.com",
            first_name="Jane",
            last_name="Captain",
        )
        reporter = User.objects.create_user(
            username="reporter@example.com",
            email="reporter@example.com",
            first_name="John",
            last_name="Reporter",
        )
        participant = User.objects.create_user(
            username="participant@example.com",
            email="participant@example.com",
            first_name="Alice",
            last_name="Participant",
        )

        incident = Incident.objects.create(
            title="Test Incident",
            description="Test description",
            status=IncidentStatus.MITIGATED,
            severity=IncidentSeverity.P2,
            captain=captain,
            reporter=reporter,
        )
        incident.participants.add(participant)

        # Add tags
        area_tag = Tag.objects.create(name="API", type=TagType.AFFECTED_SERVICE)
        cause_tag = Tag.objects.create(name="Database", type=TagType.ROOT_CAUSE)
        incident.affected_service_tags.add(area_tag)
        incident.root_cause_tags.add(cause_tag)

        # Add external links
        ExternalLink.objects.create(
            incident=incident,
            type=ExternalLinkType.SLACK,
            url="https://slack.com/channels/incident-123",
        )

        serializer = IncidentDetailUISerializer(incident)
        data = serializer.data

        # Check id is incident_number string (frontend compatibility)
        assert data["id"] == f"{settings.PROJECT_KEY}-{incident.id}"
        assert data["title"] == "Test Incident"

        # Check participants include captain, reporter, and other participants with roles
        assert len(data["participants"]) == 3

        # First should be captain
        assert data["participants"][0]["name"] == "Jane Captain"
        assert data["participants"][0]["role"] == "Captain"
        assert "avatar_url" in data["participants"][0]

        # Second should be reporter
        assert data["participants"][1]["name"] == "John Reporter"
        assert data["participants"][1]["role"] == "Reporter"
        assert "avatar_url" in data["participants"][1]

        # Third should be participant
        assert data["participants"][2]["name"] == "Alice Participant"
        assert data["participants"][2]["role"] == "Participant"
        assert "avatar_url" in data["participants"][2]

        # Check affected_service_tags and root_cause_tags as arrays of strings
        assert "API" in data["affected_service_tags"]
        assert "Database" in data["root_cause_tags"]

        # Check external links (dict format for frontend compatibility, only includes existing links)
        assert "slack" in data["external_links"]
        assert (
            data["external_links"]["slack"] == "https://slack.com/channels/incident-123"
        )
        assert "linear" not in data["external_links"]  # Not set, so not included
        assert len(data["external_links"]) == 1


@pytest.mark.django_db
class TestIncidentWriteSerializerHooks:
    @pytest.fixture(autouse=True)
    def enable_hooks(self, settings):
        settings.HOOKS_ENABLED = True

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
            first_name="John",
            last_name="Reporter",
        )

    @patch("firetower.incidents.serializers.on_incident_created")
    def test_create_calls_on_incident_created(self, mock_hook):
        serializer = IncidentWriteSerializer(
            data={
                "title": "Test",
                "severity": "P1",
                "captain": "captain@example.com",
                "reporter": "reporter@example.com",
            }
        )
        assert serializer.is_valid(), serializer.errors
        incident = serializer.save()
        mock_hook.assert_called_once_with(
            incident, skip_paging=False, alert_url="", create_status_channel=False
        )

    @patch("firetower.incidents.serializers.on_incident_created")
    def test_create_forwards_create_status_channel_to_hook(self, mock_hook):
        serializer = IncidentWriteSerializer(
            data={
                "title": "Test",
                "severity": "P2",
                "captain": "captain@example.com",
                "reporter": "reporter@example.com",
                "create_status_channel": True,
            }
        )
        assert serializer.is_valid(), serializer.errors
        incident = serializer.save()
        mock_hook.assert_called_once_with(
            incident, skip_paging=False, alert_url="", create_status_channel=True
        )

    @patch("firetower.incidents.serializers.on_status_channel_requested")
    @patch("firetower.incidents.serializers.on_incident_updated")
    def test_update_with_create_status_channel_requests_status_channel(
        self, mock_updated, mock_requested
    ):
        incident = Incident.objects.create(
            title="Test",
            severity=IncidentSeverity.P2,
            captain=self.captain,
            reporter=self.reporter,
        )
        serializer = IncidentWriteSerializer(
            instance=incident,
            data={"create_status_channel": True},
            partial=True,
        )
        assert serializer.is_valid(), serializer.errors
        serializer.save()
        mock_requested.assert_called_once_with(incident)
        mock_updated.assert_not_called()

    @patch("firetower.incidents.serializers.on_status_channel_requested")
    @patch("firetower.incidents.serializers.on_incident_updated")
    def test_update_without_create_status_channel_skips_request(
        self, mock_updated, mock_requested
    ):
        incident = Incident.objects.create(
            title="Test",
            severity=IncidentSeverity.P2,
            captain=self.captain,
            reporter=self.reporter,
        )
        serializer = IncidentWriteSerializer(
            instance=incident, data={"title": "Renamed"}, partial=True
        )
        assert serializer.is_valid(), serializer.errors
        serializer.save()
        mock_requested.assert_not_called()

    @patch("firetower.incidents.serializers.on_incident_created")
    def test_create_forwards_alert_url_to_hook(self, mock_hook):
        serializer = IncidentWriteSerializer(
            data={
                "title": "Test",
                "severity": "P1",
                "captain": "captain@example.com",
                "reporter": "reporter@example.com",
            },
            context={"alert_url": "https://sentry.io/issues/99"},
        )
        assert serializer.is_valid(), serializer.errors
        incident = serializer.save()
        mock_hook.assert_called_once_with(
            incident,
            skip_paging=False,
            alert_url="https://sentry.io/issues/99",
            create_status_channel=False,
        )

    @pytest.mark.parametrize(
        ("existing_url", "new_url", "called"),
        [
            (None, "https://slack.com/archives/C_STATUS", True),
            (
                "https://slack.com/archives/C_OLD",
                "https://slack.com/archives/C_STATUS",
                True,
            ),
            (
                "https://slack.com/archives/C_STATUS",
                "https://slack.com/archives/C_STATUS",
                False,
            ),
        ],
    )
    @patch("firetower.incidents.serializers.on_status_channel_linked")
    def test_update_calls_on_status_channel_linked_when_link_changes(
        self, mock_hook, existing_url, new_url, called
    ):
        incident = Incident.objects.create(title="Test", severity=IncidentSeverity.P2)
        if existing_url:
            ExternalLink.objects.create(
                incident=incident, type=ExternalLinkType.SLACK_STATUS, url=existing_url
            )
        serializer = IncidentWriteSerializer(
            instance=incident,
            data={"external_links": {"slack_status": new_url}},
            partial=True,
        )
        assert serializer.is_valid(), serializer.errors
        serializer.save()
        assert mock_hook.called is called

    @pytest.mark.parametrize(
        ("existing", "submitted", "added"),
        [
            ([], ["Postgres", "snuba"], ["Postgres", "snuba"]),
            (["snuba"], ["snuba", "postgres"], ["Postgres"]),
            (["snuba", "Postgres"], ["snuba"], None),
            (["snuba"], ["snuba"], None),
        ],
    )
    @patch("firetower.incidents.serializers.on_affected_services_added")
    def test_update_calls_on_affected_services_added_with_new_services(
        self, mock_hook, existing, submitted, added
    ):
        tags = {
            name: Tag.objects.create(name=name, type=TagType.AFFECTED_SERVICE)
            for name in ["Postgres", "snuba"]
        }
        incident = Incident.objects.create(title="Test", severity=IncidentSeverity.P2)
        incident.affected_service_tags.add(*(tags[name] for name in existing))
        serializer = IncidentWriteSerializer(
            instance=incident,
            data={"affected_service_tags": submitted},
            partial=True,
        )
        assert serializer.is_valid(), serializer.errors
        serializer.save()
        if added is None:
            mock_hook.assert_not_called()
        else:
            mock_hook.assert_called_once_with(incident, added)

    @patch("firetower.incidents.serializers.on_incident_updated")
    def test_update_calls_on_incident_updated_with_status(self, mock_hook):
        incident = Incident.objects.create(
            title="Test",
            severity=IncidentSeverity.P1,
            status=IncidentStatus.ACTIVE,
            captain=self.captain,
            reporter=self.reporter,
        )
        serializer = IncidentWriteSerializer(
            instance=incident,
            data={"status": "Mitigated"},
            partial=True,
        )
        assert serializer.is_valid(), serializer.errors
        serializer.save()
        mock_hook.assert_called_once_with(
            incident,
            old_title=None,
            old_status=IncidentStatus.ACTIVE,
            old_severity=None,
            captain_changed=False,
            visibility_changed=False,
            actor=None,
        )

    @pytest.mark.parametrize(
        ("data", "cleared"),
        [({"status": "Mitigated"}, True), ({"severity": "P2"}, False)],
    )
    @patch("firetower.incidents.serializers.on_incident_updated")
    def test_status_change_clears_nudge_snooze(self, mock_hook, data, cleared):
        snoozed_until = datetime(2026, 12, 1, tzinfo=UTC)
        incident = Incident.objects.create(
            title="Test",
            severity=IncidentSeverity.P1,
            status=IncidentStatus.ACTIVE,
            nudges_snoozed_until=snoozed_until,
        )
        serializer = IncidentWriteSerializer(instance=incident, data=data, partial=True)
        assert serializer.is_valid(), serializer.errors
        serializer.save()

        incident.refresh_from_db()
        assert incident.nudges_snoozed_until == (None if cleared else snoozed_until)

    @patch("firetower.incidents.serializers.on_incident_updated")
    def test_update_calls_on_incident_updated_with_severity(self, mock_hook):
        incident = Incident.objects.create(
            title="Test",
            severity=IncidentSeverity.P2,
            captain=self.captain,
            reporter=self.reporter,
        )
        serializer = IncidentWriteSerializer(
            instance=incident,
            data={"severity": "P0"},
            partial=True,
        )
        assert serializer.is_valid(), serializer.errors
        serializer.save()
        mock_hook.assert_called_once_with(
            incident,
            old_title=None,
            old_status=None,
            old_severity=IncidentSeverity.P2,
            captain_changed=False,
            visibility_changed=False,
            actor=None,
        )

    @patch("firetower.incidents.serializers.on_incident_updated")
    def test_update_calls_on_incident_updated_with_captain(self, mock_hook):
        incident = Incident.objects.create(
            title="Test",
            severity=IncidentSeverity.P1,
            captain=self.captain,
            reporter=self.reporter,
        )
        User.objects.create_user(
            username="new@example.com",
            email="new@example.com",
        )
        serializer = IncidentWriteSerializer(
            instance=incident,
            data={"captain": "new@example.com"},
            partial=True,
        )
        assert serializer.is_valid(), serializer.errors
        serializer.save()
        mock_hook.assert_called_once_with(
            incident,
            old_title=None,
            old_status=None,
            old_severity=None,
            captain_changed=True,
            visibility_changed=False,
            actor=None,
        )

    @patch("firetower.incidents.serializers.on_incident_updated")
    def test_update_no_hook_when_fields_unchanged(self, mock_hook):
        incident = Incident.objects.create(
            title="Test",
            severity=IncidentSeverity.P1,
            captain=self.captain,
            reporter=self.reporter,
        )
        serializer = IncidentWriteSerializer(
            instance=incident,
            data={"title": "Updated Title"},
            partial=True,
        )
        assert serializer.is_valid(), serializer.errors
        serializer.save()
        mock_hook.assert_called_once_with(
            incident,
            old_title="Test",
            old_status=None,
            old_severity=None,
            captain_changed=False,
            visibility_changed=False,
            actor=None,
        )

    @patch("firetower.incidents.serializers.on_incident_updated")
    def test_update_passes_actor_from_request(self, mock_hook):
        incident = Incident.objects.create(
            title="Test",
            severity=IncidentSeverity.P1,
            status=IncidentStatus.ACTIVE,
            captain=self.captain,
            reporter=self.reporter,
        )
        mock_request = type("Request", (), {"user": self.captain})()
        serializer = IncidentWriteSerializer(
            instance=incident,
            data={"status": "Mitigated"},
            partial=True,
            context={"request": mock_request},
        )
        assert serializer.is_valid(), serializer.errors
        serializer.save()
        mock_hook.assert_called_once()
        assert mock_hook.call_args[1]["actor"] == self.captain

    @patch("firetower.incidents.serializers.on_incident_updated")
    def test_update_passes_actor_from_acting_user_context(self, mock_hook):
        incident = Incident.objects.create(
            title="Test",
            severity=IncidentSeverity.P1,
            status=IncidentStatus.ACTIVE,
            captain=self.captain,
            reporter=self.reporter,
        )
        serializer = IncidentWriteSerializer(
            instance=incident,
            data={"status": "Mitigated"},
            partial=True,
            context={"acting_user": self.reporter},
        )
        assert serializer.is_valid(), serializer.errors
        serializer.save()
        mock_hook.assert_called_once()
        assert mock_hook.call_args[1]["actor"] == self.reporter

    @patch("firetower.incidents.hooks._slack_service")
    def test_update_same_status_string_does_not_fire_hook(self, mock_slack):
        incident = Incident.objects.create(
            title="Test",
            severity=IncidentSeverity.P1,
            status=IncidentStatus.ACTIVE,
            captain=self.captain,
            reporter=self.reporter,
        )
        serializer = IncidentWriteSerializer(
            instance=incident,
            data={"status": "Active"},
            partial=True,
        )
        assert serializer.is_valid(), serializer.errors
        serializer.save()
        mock_slack.post_message.assert_not_called()

    @patch("firetower.incidents.hooks._slack_service")
    def test_update_different_status_string_fires_hook(self, mock_slack):
        mock_slack.parse_channel_id_from_url.return_value = "C12345"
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
            url="https://slack.com/archives/C12345",
        )
        serializer = IncidentWriteSerializer(
            instance=incident,
            data={"status": "Mitigated"},
            partial=True,
        )
        assert serializer.is_valid(), serializer.errors
        serializer.save()
        mock_slack.post_message.assert_called_once()
        msg = mock_slack.post_message.call_args[0][1]
        assert "Active" in msg
        assert "Mitigated" in msg


@pytest.mark.django_db
class TestAutoComputeDowntime:
    @pytest.fixture(autouse=True)
    def disable_hooks(self, settings):
        settings.HOOKS_ENABLED = False

    def setup_method(self):
        self.captain = User.objects.create_user(
            username="captain@example.com",
            email="captain@example.com",
        )
        self.reporter = User.objects.create_user(
            username="reporter@example.com",
            email="reporter@example.com",
        )

    def _base_data(self, **overrides):
        data = {
            "title": "Test",
            "severity": "P1",
            "captain": "captain@example.com",
            "reporter": "reporter@example.com",
        }
        data.update(overrides)
        return data

    def test_update_computes_downtime_when_both_milestones_set(self):
        incident = Incident.objects.create(
            title="Test",
            severity=IncidentSeverity.P1,
            captain=self.captain,
            reporter=self.reporter,
            time_started=datetime(2026, 1, 1, 10, 0, tzinfo=UTC),
        )
        serializer = IncidentWriteSerializer(
            instance=incident,
            data={"time_recovered": "2026-01-01T11:30:00Z"},
            partial=True,
        )
        assert serializer.is_valid(), serializer.errors
        updated = serializer.save()
        assert updated.total_downtime == 90

    def test_update_does_not_override_explicit_downtime(self):
        incident = Incident.objects.create(
            title="Test",
            severity=IncidentSeverity.P1,
            captain=self.captain,
            reporter=self.reporter,
            time_started=datetime(2026, 1, 1, 10, 0, tzinfo=UTC),
        )
        serializer = IncidentWriteSerializer(
            instance=incident,
            data={
                "time_recovered": "2026-01-01T11:30:00Z",
                "total_downtime": 45,
            },
            partial=True,
        )
        assert serializer.is_valid(), serializer.errors
        updated = serializer.save()
        assert updated.total_downtime == 45

    def test_update_no_downtime_when_only_one_milestone(self):
        incident = Incident.objects.create(
            title="Test",
            severity=IncidentSeverity.P1,
            captain=self.captain,
            reporter=self.reporter,
        )
        serializer = IncidentWriteSerializer(
            instance=incident,
            data={"time_started": "2026-01-01T10:00:00Z"},
            partial=True,
        )
        assert serializer.is_valid(), serializer.errors
        updated = serializer.save()
        assert updated.total_downtime is None

    def test_create_computes_downtime_when_both_milestones_provided(self):
        serializer = IncidentWriteSerializer(
            data=self._base_data(
                time_started="2026-01-01T10:00:00Z",
                time_recovered="2026-01-01T12:15:00Z",
            )
        )
        assert serializer.is_valid(), serializer.errors
        incident = serializer.save()
        assert incident.total_downtime == 135

    def test_update_computes_when_started_already_exists(self):
        incident = Incident.objects.create(
            title="Test",
            severity=IncidentSeverity.P1,
            captain=self.captain,
            reporter=self.reporter,
            time_started=datetime(2026, 1, 1, 10, 0, tzinfo=UTC),
            time_recovered=datetime(2026, 1, 1, 11, 0, tzinfo=UTC),
            total_downtime=60,
        )
        serializer = IncidentWriteSerializer(
            instance=incident,
            data={"time_recovered": "2026-01-01T13:00:00Z"},
            partial=True,
        )
        assert serializer.is_valid(), serializer.errors
        updated = serializer.save()
        assert updated.total_downtime == 180

    def test_no_auto_compute_when_recovered_before_started(self):
        incident = Incident.objects.create(
            title="Test",
            severity=IncidentSeverity.P1,
            captain=self.captain,
            reporter=self.reporter,
            time_started=datetime(2026, 1, 1, 12, 0, tzinfo=UTC),
        )
        serializer = IncidentWriteSerializer(
            instance=incident,
            data={"time_recovered": "2026-01-01T10:00:00Z"},
            partial=True,
        )
        assert serializer.is_valid(), serializer.errors
        updated = serializer.save()
        assert updated.total_downtime is None

    def test_unrelated_update_preserves_manual_downtime(self):
        incident = Incident.objects.create(
            title="Test",
            severity=IncidentSeverity.P1,
            captain=self.captain,
            reporter=self.reporter,
            time_started=datetime(2026, 1, 1, 10, 0, tzinfo=UTC),
            time_recovered=datetime(2026, 1, 1, 11, 30, tzinfo=UTC),
            total_downtime=45,
        )
        serializer = IncidentWriteSerializer(
            instance=incident,
            data={"title": "Updated Title"},
            partial=True,
        )
        assert serializer.is_valid(), serializer.errors
        updated = serializer.save()
        assert updated.total_downtime == 45
