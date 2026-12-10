from unittest.mock import patch

import pytest
from django.utils import timezone

from firetower.incidents.models import (
    Incident,
    IncidentSeverity,
    Tag,
    TagType,
)
from firetower.incidents.outage_annotations import (
    create_outage_annotation_if_data_loss,
)

MOCK_CONFIG = {
    "ORG_SLUG": "sentry",
    "BASE_URL": "https://sentry.io",
    "API_TOKEN": "sntrys_test",
    "DATA_LOSS_IMPACT_TAG": "data-loss",
}

_CREATE = (
    "firetower.incidents.outage_annotations."
    "SentryAnnotationsService.create_outage_annotation"
)


def _data_loss_incident(
    *, started_ago_min=60, mitigated_ago_min=10, **fields
) -> Incident:
    now = timezone.now()
    incident = Incident.objects.create(
        title="Test",
        severity=IncidentSeverity.P0,
        time_started=now - timezone.timedelta(minutes=started_ago_min),
        time_mitigated=now - timezone.timedelta(minutes=mitigated_ago_min),
        **fields,
    )
    tag, _ = Tag.objects.get_or_create(
        name="data-loss", type=TagType.IMPACT_TYPE, defaults={"approved": True}
    )
    incident.impact_type_tags.add(tag)
    return incident


@pytest.mark.django_db
class TestCreateOutageAnnotationIfDataLoss:
    def test_fires_with_milestone_window_and_incident_tag_only(self, settings):
        settings.SENTRY_ANNOTATIONS = MOCK_CONFIG
        incident = _data_loss_incident()

        with patch(_CREATE) as mock_create:
            create_outage_annotation_if_data_loss(incident)

        mock_create.assert_called_once()
        kwargs = mock_create.call_args.kwargs
        # Only the incident number is tagged; it is also Sentry's idempotency key.
        assert kwargs["tags"] == {"incident": incident.incident_number}
        assert kwargs["start_timestamp"] == incident.time_started
        assert kwargs["end_timestamp"] == incident.time_mitigated

    def test_region_in_text_not_in_tags(self, settings):
        settings.SENTRY_ANNOTATIONS = MOCK_CONFIG
        incident = _data_loss_incident()
        region = Tag.objects.create(name="us-east-1", type=TagType.AFFECTED_REGION)
        incident.affected_region_tags.add(region)

        with patch(_CREATE) as mock_create:
            create_outage_annotation_if_data_loss(incident)

        kwargs = mock_create.call_args.kwargs
        assert kwargs["tags"] == {"incident": incident.incident_number}
        assert kwargs["title"] == "Sentry Outage in US EAST"
        assert "US EAST" in kwargs["description"]

    def test_falls_back_when_milestones_missing(self, settings):
        # Milestones may be absent (LLM not run, or human left them blank). Fall
        # back to created_at/now rather than dropping the annotation.
        settings.SENTRY_ANNOTATIONS = MOCK_CONFIG
        incident = _data_loss_incident()
        incident.time_started = None
        incident.time_mitigated = None
        incident.save()

        with patch(_CREATE) as mock_create:
            create_outage_annotation_if_data_loss(incident)

        mock_create.assert_called_once()
        kwargs = mock_create.call_args.kwargs
        assert kwargs["start_timestamp"] == incident.created_at
        assert kwargs["end_timestamp"] > kwargs["start_timestamp"]

    def test_match_is_case_insensitive(self, settings):
        settings.SENTRY_ANNOTATIONS = {
            **MOCK_CONFIG,
            "DATA_LOSS_IMPACT_TAG": "DATA-LOSS",
        }
        incident = _data_loss_incident()

        with patch(_CREATE) as mock_create:
            create_outage_annotation_if_data_loss(incident)

        mock_create.assert_called_once()

    def test_skips_without_data_loss_tag(self, settings):
        settings.SENTRY_ANNOTATIONS = MOCK_CONFIG
        incident = Incident.objects.create(
            title="Test",
            severity=IncidentSeverity.P0,
            time_started=timezone.now() - timezone.timedelta(minutes=60),
            time_mitigated=timezone.now(),
        )

        with patch(_CREATE) as mock_create:
            create_outage_annotation_if_data_loss(incident)

        mock_create.assert_not_called()

    def test_skips_private_incident(self, settings):
        settings.SENTRY_ANNOTATIONS = MOCK_CONFIG
        incident = _data_loss_incident(is_private=True)

        with patch(_CREATE) as mock_create:
            create_outage_annotation_if_data_loss(incident)

        mock_create.assert_not_called()

    def test_skips_when_unconfigured(self, settings):
        settings.SENTRY_ANNOTATIONS = None
        incident = _data_loss_incident()

        with patch(_CREATE) as mock_create:
            create_outage_annotation_if_data_loss(incident)

        mock_create.assert_not_called()
