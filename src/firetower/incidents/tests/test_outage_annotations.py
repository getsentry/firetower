from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone
from pytest_django import Settings

from firetower.incidents.models import Incident, IncidentSeverity, Tag, TagType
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


def _incident(*, data_loss: bool = True, **fields: object) -> Incident:
    now = timezone.now()
    fields.setdefault("time_started", now - timedelta(minutes=60))
    fields.setdefault("time_mitigated", now - timedelta(minutes=10))
    incident = Incident.objects.create(
        title="Test", severity=IncidentSeverity.P0, **fields
    )
    if data_loss:
        tag, _ = Tag.objects.get_or_create(
            name="data-loss", type=TagType.IMPACT_TYPE, defaults={"approved": True}
        )
        incident.impact_type_tags.add(tag)
    return incident


@pytest.mark.django_db
class TestCreateOutageAnnotationIfDataLoss:
    def test_fires_with_milestone_window_and_incident_tag_only(
        self, settings: Settings
    ):
        settings.SENTRY_ANNOTATIONS = MOCK_CONFIG
        incident = _incident()

        with patch(_CREATE) as mock_create:
            create_outage_annotation_if_data_loss(incident)

        mock_create.assert_called_once()
        kwargs = mock_create.call_args.kwargs
        # Only the incident number is tagged; it is also Sentry's idempotency key.
        assert kwargs["tags"] == {"incident": incident.incident_number}
        assert kwargs["start_timestamp"] == incident.time_started
        assert kwargs["end_timestamp"] == incident.time_mitigated

    def test_region_in_text_not_in_tags(self, settings: Settings):
        settings.SENTRY_ANNOTATIONS = MOCK_CONFIG
        incident = _incident()
        incident.affected_region_tags.add(
            Tag.objects.create(name="us-east-1", type=TagType.AFFECTED_REGION)
        )

        with patch(_CREATE) as mock_create:
            create_outage_annotation_if_data_loss(incident)

        kwargs = mock_create.call_args.kwargs
        assert kwargs["tags"] == {"incident": incident.incident_number}
        assert kwargs["title"] == "Sentry Outage in US EAST"
        assert "US EAST" in kwargs["description"]

    def test_falls_back_when_milestones_missing(self, settings: Settings):
        settings.SENTRY_ANNOTATIONS = MOCK_CONFIG
        incident = _incident(time_started=None, time_mitigated=None)

        with patch(_CREATE) as mock_create:
            create_outage_annotation_if_data_loss(incident)

        mock_create.assert_called_once()
        kwargs = mock_create.call_args.kwargs
        assert kwargs["start_timestamp"] == incident.created_at
        assert kwargs["end_timestamp"] > kwargs["start_timestamp"]

    def test_match_is_case_insensitive(self, settings: Settings):
        settings.SENTRY_ANNOTATIONS = {
            **MOCK_CONFIG,
            "DATA_LOSS_IMPACT_TAG": "DATA-LOSS",
        }

        with patch(_CREATE) as mock_create:
            create_outage_annotation_if_data_loss(_incident())

        mock_create.assert_called_once()

    @pytest.mark.parametrize(
        "config, incident_kwargs",
        [
            (MOCK_CONFIG, {"data_loss": False}),
            (MOCK_CONFIG, {"is_private": True}),
            (None, {}),
        ],
        ids=["no_data_loss_tag", "private", "unconfigured"],
    )
    def test_does_not_fire(
        self,
        settings: Settings,
        config: dict[str, str] | None,
        incident_kwargs: dict[str, bool],
    ):
        settings.SENTRY_ANNOTATIONS = config

        with patch(_CREATE) as mock_create:
            create_outage_annotation_if_data_loss(_incident(**incident_kwargs))

        mock_create.assert_not_called()
