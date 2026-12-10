from unittest.mock import patch

import pytest
from django.utils import timezone

from firetower.incidents.hooks import (
    _create_outage_annotation_if_data_loss,
    on_incident_updated,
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

MOCK_CONFIG = {
    "ORG_SLUG": "sentry",
    "BASE_URL": "https://sentry.io",
    "API_TOKEN": "sntrys_test",
    "DATA_LOSS_IMPACT_TAG": "data-loss",
}


def _incident_with_impact(*impact_names: str) -> Incident:
    incident = Incident.objects.create(title="Test", severity=IncidentSeverity.P0)
    for name in impact_names:
        # The data-loss tag is seeded by a migration, so reuse it on exact match
        # rather than recreating it; the case-insensitive constraint rejects a copy.
        tag, _ = Tag.objects.get_or_create(
            name=name, type=TagType.IMPACT_TYPE, defaults={"approved": True}
        )
        incident.impact_type_tags.add(tag)
    return incident


@pytest.mark.django_db
class TestCreateOutageAnnotationIfDataLoss:
    def test_fires_when_data_loss_tagged(self, settings):
        settings.SENTRY_ANNOTATIONS = MOCK_CONFIG
        incident = _incident_with_impact("data-loss")

        with patch(
            "firetower.incidents.hooks.SentryAnnotationsService.create_outage_annotation"
        ) as mock_create:
            _create_outage_annotation_if_data_loss(incident)

        mock_create.assert_called_once()
        kwargs = mock_create.call_args.kwargs
        assert kwargs["tags"] == {"incident": incident.incident_number}
        assert kwargs["start_timestamp"] <= kwargs["end_timestamp"]

    def test_includes_region_and_statuspage_id(self, settings):
        settings.SENTRY_ANNOTATIONS = MOCK_CONFIG
        incident = _incident_with_impact("data-loss")
        region = Tag.objects.create(name="us-east-1", type=TagType.AFFECTED_REGION)
        incident.affected_region_tags.add(region)
        ExternalLink.objects.create(
            incident=incident,
            type=ExternalLinkType.STATUSPAGE,
            url="https://status.sentry.io/incidents/yjb33bq3hmpr",
        )

        with patch(
            "firetower.incidents.hooks.SentryAnnotationsService.create_outage_annotation"
        ) as mock_create:
            _create_outage_annotation_if_data_loss(incident)

        kwargs = mock_create.call_args.kwargs
        assert kwargs["tags"] == {
            "incident": incident.incident_number,
            "region": "us-east-1",
            "statuspage_incident": "yjb33bq3hmpr",
        }
        assert kwargs["title"] == "Sentry Outage in US EAST"
        assert "US EAST" in kwargs["description"]

    def test_match_is_case_insensitive(self, settings):
        settings.SENTRY_ANNOTATIONS = {
            **MOCK_CONFIG,
            "DATA_LOSS_IMPACT_TAG": "DATA-LOSS",
        }
        incident = _incident_with_impact("data-loss")

        with patch(
            "firetower.incidents.hooks.SentryAnnotationsService.create_outage_annotation"
        ) as mock_create:
            _create_outage_annotation_if_data_loss(incident)

        mock_create.assert_called_once()

    def test_wired_into_on_incident_updated_close_edge(self, settings):
        # The production path: the serializer calls on_incident_updated, not
        # on_status_changed. Prove the annotation fires on an Active -> Mitigated close.
        settings.SENTRY_ANNOTATIONS = MOCK_CONFIG
        settings.HOOKS_ENABLED = True
        incident = _incident_with_impact("data-loss")
        incident.status = IncidentStatus.MITIGATED
        incident.save()

        with patch(
            "firetower.incidents.hooks.SentryAnnotationsService.create_outage_annotation"
        ) as mock_create:
            on_incident_updated(incident, old_status=IncidentStatus.ACTIVE)

        mock_create.assert_called_once()

    def test_not_fired_on_non_close_status_change(self, settings):
        settings.SENTRY_ANNOTATIONS = MOCK_CONFIG
        settings.HOOKS_ENABLED = True
        incident = _incident_with_impact("data-loss")
        incident.status = IncidentStatus.DONE
        incident.save()

        with patch(
            "firetower.incidents.hooks.SentryAnnotationsService.create_outage_annotation"
        ) as mock_create:
            # Mitigated -> Done is not the Active close edge.
            on_incident_updated(incident, old_status=IncidentStatus.MITIGATED)

        mock_create.assert_not_called()

    def test_skips_without_data_loss_tag(self, settings):
        settings.SENTRY_ANNOTATIONS = MOCK_CONFIG
        incident = _incident_with_impact("Latency")

        with patch(
            "firetower.incidents.hooks.SentryAnnotationsService.create_outage_annotation"
        ) as mock_create:
            _create_outage_annotation_if_data_loss(incident)

        mock_create.assert_not_called()

    def test_skips_private_incident(self, settings):
        settings.SENTRY_ANNOTATIONS = MOCK_CONFIG
        incident = _incident_with_impact("data-loss")
        incident.is_private = True
        incident.save()

        with patch(
            "firetower.incidents.hooks.SentryAnnotationsService.create_outage_annotation"
        ) as mock_create:
            _create_outage_annotation_if_data_loss(incident)

        mock_create.assert_not_called()

    def test_orders_window_when_milestones_equal(self, settings):
        settings.SENTRY_ANNOTATIONS = MOCK_CONFIG
        incident = _incident_with_impact("data-loss")
        now = timezone.now()
        incident.time_started = now
        incident.time_mitigated = now
        incident.save()

        with patch(
            "firetower.incidents.hooks.SentryAnnotationsService.create_outage_annotation"
        ) as mock_create:
            _create_outage_annotation_if_data_loss(incident)

        mock_create.assert_called_once()
        kwargs = mock_create.call_args.kwargs
        assert kwargs["end_timestamp"] > kwargs["start_timestamp"]

    def test_skips_when_unconfigured(self, settings):
        settings.SENTRY_ANNOTATIONS = None
        incident = _incident_with_impact("data-loss")

        with patch(
            "firetower.incidents.hooks.SentryAnnotationsService.create_outage_annotation"
        ) as mock_create:
            _create_outage_annotation_if_data_loss(incident)

        mock_create.assert_not_called()
