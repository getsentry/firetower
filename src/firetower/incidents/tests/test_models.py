from datetime import timedelta
from importlib import import_module

import pytest
from django.apps import apps
from django.conf import settings
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.db import IntegrityError
from django.utils import timezone

from firetower.incidents.models import (
    ExternalLink,
    ExternalLinkType,
    Incident,
    IncidentCounter,
    IncidentSeverity,
    IncidentStatus,
    Tag,
    TagType,
    TimelineEvent,
    TimelineEventSource,
    TimelineEventType,
    filter_visible_to_user,
)


@pytest.mark.django_db
class TestIncident:
    def test_incident_creation(self):
        """Test basic incident creation"""
        user = User.objects.create_user(username="captain@example.com")

        incident = Incident.objects.create(
            title="Test Incident",
            description="Test description",
            status=IncidentStatus.ACTIVE,
            severity=IncidentSeverity.P1,
            captain=user,
        )

        assert incident.title == "Test Incident"
        assert incident.status == "Active"
        assert incident.severity == "P1"
        assert incident.captain == user
        assert incident.id is not None

    def test_incident_id_starts_at_2000(self):
        """Test that incident IDs start at 2000"""
        incident = Incident.objects.create(
            title="First Incident",
            status=IncidentStatus.ACTIVE,
            severity=IncidentSeverity.P2,
        )

        # Should be 2000 or higher (in case other tests ran first)
        assert incident.id >= 2000

    def test_incident_ids_are_gapless_after_failed_save(self):
        """Test that failed saves don't consume IDs (gapless sequence)"""
        incident1 = Incident.objects.create(
            title="First",
            status=IncidentStatus.ACTIVE,
            severity=IncidentSeverity.P1,
        )
        first_id = incident1.id

        # Attempt to create an incident that will fail validation (empty title)
        with pytest.raises(ValidationError):
            Incident.objects.create(
                title="",  # Invalid - will fail validation
                status=IncidentStatus.ACTIVE,
                severity=IncidentSeverity.P1,
            )

        # The counter should NOT have incremented due to the failed save
        counter = IncidentCounter.objects.get()
        assert counter.next_id == first_id + 1

        # Create another valid incident - should be exactly first_id + 1
        incident2 = Incident.objects.create(
            title="Second",
            status=IncidentStatus.ACTIVE,
            severity=IncidentSeverity.P1,
        )
        assert incident2.id == first_id + 1

    def test_incident_counter_self_heals_when_missing(self):
        """Test that a missing counter row is recreated from existing incidents"""
        incident1 = Incident.objects.create(
            title="First",
            status=IncidentStatus.ACTIVE,
            severity=IncidentSeverity.P1,
        )
        first_id = incident1.id

        # Simulate accidental deletion of counter row
        IncidentCounter.objects.all().delete()
        assert IncidentCounter.objects.count() == 0

        # Creating a new incident should self-heal and continue from correct ID
        incident2 = Incident.objects.create(
            title="Second",
            status=IncidentStatus.ACTIVE,
            severity=IncidentSeverity.P1,
        )
        assert incident2.id == first_id + 1

        # Counter should be recreated
        assert IncidentCounter.objects.count() == 1
        counter = IncidentCounter.objects.get()
        assert counter.next_id == first_id + 2

    def test_incident_number_property(self):
        """Test incident_number property returns correct format"""
        incident = Incident.objects.create(
            title="Test", status=IncidentStatus.ACTIVE, severity=IncidentSeverity.P2
        )

        assert incident.incident_number.startswith(f"{settings.PROJECT_KEY}-")
        assert incident.incident_number == f"{settings.PROJECT_KEY}-{incident.id}"

    def test_incident_str(self):
        """Test incident string representation"""
        incident = Incident.objects.create(
            title="Database Connection Pool Exhausted",
            status=IncidentStatus.ACTIVE,
            severity=IncidentSeverity.P1,
        )

        expected = f"{incident.incident_number}: Database Connection Pool Exhausted"
        assert str(incident) == expected

    def test_incident_default_ordering(self):
        """Test incidents are ordered by created_at DESC by default"""
        incident1 = Incident.objects.create(
            title="First", status=IncidentStatus.ACTIVE, severity=IncidentSeverity.P1
        )
        incident2 = Incident.objects.create(
            title="Second", status=IncidentStatus.ACTIVE, severity=IncidentSeverity.P1
        )

        incidents = list(Incident.objects.all())
        assert incidents[0] == incident2  # Most recent first
        assert incidents[1] == incident1

    def test_incident_validation_empty_title(self):
        """Test that empty title raises validation error"""
        incident = Incident(
            title="", status=IncidentStatus.ACTIVE, severity=IncidentSeverity.P1
        )

        with pytest.raises(ValidationError) as exc_info:
            incident.save()

        assert "title" in exc_info.value.message_dict

    def test_incident_validation_missing_severity(self):
        """Test that missing severity raises validation error"""
        incident = Incident(title="Test", status=IncidentStatus.ACTIVE)

        with pytest.raises(ValidationError) as exc_info:
            incident.save()

        assert "severity" in exc_info.value.message_dict

    def test_public_incident_visible_to_all(self):
        """Test public incident is visible to everyone"""
        user = User.objects.create_user(username="test@example.com")

        incident = Incident.objects.create(
            title="Public Incident",
            status=IncidentStatus.ACTIVE,
            severity=IncidentSeverity.P3,
            is_private=False,
        )

        assert incident.is_visible_to_user(user) is True

    def test_private_incident_visible_to_captain(self):
        """Test private incident is visible to captain"""
        captain = User.objects.create_user(username="captain@example.com")
        other_user = User.objects.create_user(username="other@example.com")

        incident = Incident.objects.create(
            title="Private Incident",
            status=IncidentStatus.ACTIVE,
            severity=IncidentSeverity.P1,
            is_private=True,
            captain=captain,
        )

        assert incident.is_visible_to_user(captain) is True
        assert incident.is_visible_to_user(other_user) is False

    def test_private_incident_visible_to_reporter(self):
        """Test private incident is visible to reporter"""
        reporter = User.objects.create_user(username="reporter@example.com")
        other_user = User.objects.create_user(username="other@example.com")

        incident = Incident.objects.create(
            title="Private Incident",
            status=IncidentStatus.ACTIVE,
            severity=IncidentSeverity.P1,
            is_private=True,
            reporter=reporter,
        )

        assert incident.is_visible_to_user(reporter) is True
        assert incident.is_visible_to_user(other_user) is False

    def test_private_incident_visible_to_participant(self):
        """Test private incident is visible to participant"""
        participant = User.objects.create_user(username="participant@example.com")
        other_user = User.objects.create_user(username="other@example.com")

        incident = Incident.objects.create(
            title="Private Incident",
            status=IncidentStatus.ACTIVE,
            severity=IncidentSeverity.P1,
            is_private=True,
        )
        incident.participants.add(participant)

        assert incident.is_visible_to_user(participant) is True
        assert incident.is_visible_to_user(other_user) is False

    def test_private_incident_not_visible_to_superuser(self):
        """Test private incident is not visible to uninvolved superusers"""
        superuser = User.objects.create_superuser(
            username="superuser@example.com",
            email="superuser@example.com",
            password="test123",
        )

        incident = Incident.objects.create(
            title="Private Incident",
            status=IncidentStatus.ACTIVE,
            severity=IncidentSeverity.P1,
            is_private=True,
        )

        assert incident.is_visible_to_user(superuser) is False

    def test_private_incident_visible_to_involved_superuser(self):
        """Test private incident is visible to superusers who are captain, reporter, or participant"""
        superuser = User.objects.create_superuser(
            username="superuser@example.com",
            email="superuser@example.com",
            password="test123",
        )

        # Visible as captain
        incident_captain = Incident.objects.create(
            title="Private Captain",
            status=IncidentStatus.ACTIVE,
            severity=IncidentSeverity.P1,
            is_private=True,
            captain=superuser,
        )
        assert incident_captain.is_visible_to_user(superuser) is True

        # Visible as reporter
        incident_reporter = Incident.objects.create(
            title="Private Reporter",
            status=IncidentStatus.ACTIVE,
            severity=IncidentSeverity.P1,
            is_private=True,
            reporter=superuser,
        )
        assert incident_reporter.is_visible_to_user(superuser) is True

        # Visible as participant
        incident_participant = Incident.objects.create(
            title="Private Participant",
            status=IncidentStatus.ACTIVE,
            severity=IncidentSeverity.P1,
            is_private=True,
        )
        incident_participant.participants.add(superuser)
        assert incident_participant.is_visible_to_user(superuser) is True

    def test_affected_service_tag_names_property(self):
        """Test affected_service_tag_names property returns list of tag names"""
        incident = Incident.objects.create(
            title="Test", status=IncidentStatus.ACTIVE, severity=IncidentSeverity.P1
        )

        tag1 = Tag.objects.create(name="API", type=TagType.AFFECTED_SERVICE)
        tag2 = Tag.objects.create(name="Database", type=TagType.AFFECTED_SERVICE)

        incident.affected_service_tags.add(tag1, tag2)

        names = incident.affected_service_tag_names
        assert len(names) == 2
        assert "API" in names  # Preserves original casing
        assert "Database" in names

    def test_root_cause_tag_names_property(self):
        """Test root_cause_tag_names property returns list of tag names"""
        incident = Incident.objects.create(
            title="Test", status=IncidentStatus.ACTIVE, severity=IncidentSeverity.P1
        )

        tag1 = Tag.objects.create(name="Resource Exhaustion", type=TagType.ROOT_CAUSE)
        tag2 = Tag.objects.create(name="Traffic Spike", type=TagType.ROOT_CAUSE)

        incident.root_cause_tags.add(tag1, tag2)

        names = incident.root_cause_tag_names
        assert len(names) == 2
        assert "Resource Exhaustion" in names
        assert "Traffic Spike" in names

    def test_external_links_dict_property(self):
        """Test external_links_dict property returns dict with lowercase keys"""
        incident = Incident.objects.create(
            title="Test", status=IncidentStatus.ACTIVE, severity=IncidentSeverity.P1
        )

        ExternalLink.objects.create(
            incident=incident,
            type=ExternalLinkType.SLACK,
            url="https://slack.com/channel",
        )

        links = incident.external_links_dict

        # Should only include existing links (no nulls)
        assert "slack" in links
        assert links["slack"] == "https://slack.com/channel"
        assert "jira" not in links
        assert "datadog" not in links
        assert len(links) == 1


@pytest.mark.django_db
class TestTimelineEvent:
    def test_enums_and_string(self):
        incident = Incident.objects.create(title="Test", severity=IncidentSeverity.P1)
        event = TimelineEvent.objects.create(
            incident=incident,
            source=TimelineEventSource.INTERNAL,
            event_type=TimelineEventType.INCIDENT_CREATED,
            occurred_at=timezone.now(),
            payload={"severity": "P1"},
        )

        assert TimelineEventSource.values == [
            "USER",
            "INTERNAL",
            "STATUSPAGE",
            "PAGERDUTY",
        ]
        assert len(TimelineEventType.values) == 10
        assert str(event) == f"{incident.incident_number}: Incident created"

    def test_ordering_cascade_and_actor_set_null(self):
        actor = User.objects.create_user(username="actor@example.com")
        incident = Incident.objects.create(title="Test", severity=IncidentSeverity.P1)
        later = timezone.now()
        earlier = later - timedelta(minutes=1)
        second = TimelineEvent.objects.create(
            incident=incident,
            source=TimelineEventSource.INTERNAL,
            event_type=TimelineEventType.STATUS_CHANGED,
            occurred_at=later,
            actor=actor,
        )
        first = TimelineEvent.objects.create(
            incident=incident,
            source=TimelineEventSource.INTERNAL,
            event_type=TimelineEventType.INCIDENT_CREATED,
            occurred_at=earlier,
            actor=actor,
        )

        assert list(TimelineEvent.objects.all()) == [first, second]
        actor.delete()
        first.refresh_from_db()
        assert first.actor is None

        incident.delete()
        assert TimelineEvent.objects.count() == 0


@pytest.mark.django_db
class TestTag:
    def test_tag_creation(self):
        """Test creating a tag"""
        tag = Tag.objects.create(name="API", type=TagType.AFFECTED_SERVICE)

        assert tag.name == "API"  # Preserves original casing
        assert tag.type == "AFFECTED_SERVICE"
        assert tag.created_at is not None

    def test_tag_unique_together(self):
        """Test same name can exist for different tag types"""
        Tag.objects.create(name="Database", type=TagType.AFFECTED_SERVICE)
        Tag.objects.create(name="Database", type=TagType.ROOT_CAUSE)

        assert Tag.objects.filter(name="Database").count() == 2

    def test_tag_unique_constraint(self):
        """Test duplicate name+type combination is not allowed"""
        Tag.objects.create(name="API", type=TagType.AFFECTED_SERVICE)

        # Now raises ValidationError from clean() instead of IntegrityError
        with pytest.raises(ValidationError):
            Tag.objects.create(name="API", type=TagType.AFFECTED_SERVICE)

    def test_tag_case_insensitive_uniqueness(self):
        """Test tags are case-insensitive unique"""
        Tag.objects.create(name="Database", type=TagType.AFFECTED_SERVICE)

        # Should raise validation error for case-insensitive duplicates
        with pytest.raises(ValidationError):
            Tag.objects.create(name="database", type=TagType.AFFECTED_SERVICE)

        with pytest.raises(ValidationError):
            Tag.objects.create(name="DATABASE", type=TagType.AFFECTED_SERVICE)

        # But same name with different type should work
        tag = Tag.objects.create(name="database", type=TagType.ROOT_CAUSE)
        assert tag.name == "database"

    def test_tag_ordering(self):
        """Test tags are ordered alphabetically by name"""
        Tag.objects.create(name="Zebra", type=TagType.AFFECTED_SERVICE)
        Tag.objects.create(name="Apple", type=TagType.AFFECTED_SERVICE)
        Tag.objects.create(name="Banana", type=TagType.AFFECTED_SERVICE)

        tags = list(Tag.objects.filter(type=TagType.AFFECTED_SERVICE))
        assert tags[0].name == "Apple"
        assert tags[1].name == "Banana"
        assert tags[2].name == "Zebra"

    def test_tag_str(self):
        """Test tag string representation"""
        tag = Tag.objects.create(name="API", type=TagType.AFFECTED_SERVICE)

        assert str(tag) == "API (Affected Service)"

    def test_data_loss_impact_type_migration_is_idempotent(self):
        migration = import_module(
            "firetower.incidents.migrations.0031_add_data_loss_impact_type_tag"
        )
        tags = Tag.objects.filter(
            name=migration.DATA_LOSS_TAG_NAME, type=TagType.IMPACT_TYPE
        )
        assert tags.get().approved

        migration.add_data_loss_tag(apps, None)
        assert tags.count() == 1


@pytest.mark.django_db
class TestExternalLink:
    def test_external_link_creation(self):
        """Test creating external link"""
        incident = Incident.objects.create(
            title="Test", status=IncidentStatus.ACTIVE, severity=IncidentSeverity.P1
        )

        link = ExternalLink.objects.create(
            incident=incident,
            type=ExternalLinkType.SLACK,
            url="https://slack.com/channel",
        )

        assert link.incident == incident
        assert link.type == "SLACK"
        assert link.url == "https://slack.com/channel"
        assert link.created_at is not None

    def test_external_link_unique_together(self):
        """Test incident can only have one link per type"""
        incident = Incident.objects.create(
            title="Test", status=IncidentStatus.ACTIVE, severity=IncidentSeverity.P1
        )

        ExternalLink.objects.create(
            incident=incident,
            type=ExternalLinkType.SLACK,
            url="https://slack.com/channel1",
        )

        with pytest.raises(IntegrityError):
            ExternalLink.objects.create(
                incident=incident,
                type=ExternalLinkType.SLACK,
                url="https://slack.com/channel2",
            )

    def test_external_link_multiple_types(self):
        """Test incident can have multiple links of different types"""
        incident = Incident.objects.create(
            title="Test", status=IncidentStatus.ACTIVE, severity=IncidentSeverity.P1
        )

        slack = ExternalLink.objects.create(
            incident=incident, type=ExternalLinkType.SLACK, url="https://slack.com"
        )

        linear = ExternalLink.objects.create(
            incident=incident, type=ExternalLinkType.LINEAR, url="https://linear.app"
        )

        assert incident.external_links.count() == 2
        assert slack in incident.external_links.all()
        assert linear in incident.external_links.all()

    def test_external_link_str(self):
        """Test external link string representation"""
        incident = Incident.objects.create(
            title="Test", status=IncidentStatus.ACTIVE, severity=IncidentSeverity.P1
        )

        link = ExternalLink.objects.create(
            incident=incident, type=ExternalLinkType.SLACK, url="https://slack.com"
        )

        assert str(link) == f"{incident.incident_number} - SLACK"


@pytest.mark.django_db
class TestFilterVisibleToUser:
    def test_superuser_cannot_see_private_incidents(self):
        """Test superusers cannot see private incidents they are not involved in"""
        superuser = User.objects.create_superuser(
            username="superuser@example.com",
            email="superuser@example.com",
            password="test123",
        )

        public = Incident.objects.create(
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

        queryset = Incident.objects.all()
        filtered = filter_visible_to_user(queryset, superuser)

        assert filtered.count() == 1
        assert public in filtered

    def test_regular_user_sees_public_and_own_private(self):
        """Test regular users see public incidents and their own private ones"""
        user = User.objects.create_user(username="user@example.com")
        other_user = User.objects.create_user(username="other@example.com")

        public = Incident.objects.create(
            title="Public",
            status=IncidentStatus.ACTIVE,
            severity=IncidentSeverity.P1,
            is_private=False,
        )

        user_private = Incident.objects.create(
            title="User Private",
            status=IncidentStatus.ACTIVE,
            severity=IncidentSeverity.P1,
            is_private=True,
            captain=user,
        )

        other_private = Incident.objects.create(
            title="Other Private",
            status=IncidentStatus.ACTIVE,
            severity=IncidentSeverity.P1,
            is_private=True,
            captain=other_user,
        )

        queryset = Incident.objects.all()
        filtered = filter_visible_to_user(queryset, user)

        assert filtered.count() == 2
        assert public in filtered
        assert user_private in filtered
        assert other_private not in filtered

    def test_google_service_account_never_sees_private_incidents(self):
        service_account = User.objects.create_user(
            username="123456789@cloudbuild.gserviceaccount.com",
            email="123456789@cloudbuild.gserviceaccount.com",
        )
        public = Incident.objects.create(
            title="Public",
            status=IncidentStatus.ACTIVE,
            severity=IncidentSeverity.P1,
            is_private=False,
        )
        private = Incident.objects.create(
            title="Private",
            status=IncidentStatus.ACTIVE,
            severity=IncidentSeverity.P1,
            is_private=True,
            captain=service_account,
            reporter=service_account,
        )
        private.participants.add(service_account)

        filtered = filter_visible_to_user(Incident.objects.all(), service_account)

        assert public.is_visible_to_user(service_account)
        assert not private.is_visible_to_user(service_account)
        assert list(filtered) == [public]

    def test_participant_sees_private_incident(self):
        """Test participants can see private incidents they're involved in"""
        participant = User.objects.create_user(username="participant@example.com")
        other_user = User.objects.create_user(username="other@example.com")

        private = Incident.objects.create(
            title="Private",
            status=IncidentStatus.ACTIVE,
            severity=IncidentSeverity.P1,
            is_private=True,
        )
        private.participants.add(participant)

        other_private = Incident.objects.create(
            title="Other Private",
            status=IncidentStatus.ACTIVE,
            severity=IncidentSeverity.P1,
            is_private=True,
            captain=other_user,
        )

        queryset = Incident.objects.all()
        filtered = filter_visible_to_user(queryset, participant)

        assert filtered.count() == 1
        assert private in filtered
        assert other_private not in filtered
