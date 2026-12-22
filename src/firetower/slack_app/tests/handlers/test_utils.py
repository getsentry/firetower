import pytest

from firetower.incidents.models import ExternalLinkType, Incident
from firetower.slack_app.handlers.utils import get_incident_from_channel

from .conftest import CHANNEL_ID, STATUS_CHANNEL_ID


class TestGetIncidentFromChannel:
    def test_returns_incident(self, incident: Incident):
        result = get_incident_from_channel(CHANNEL_ID)
        assert result == incident

    def test_returns_incident_from_status_channel(self, incident: Incident):
        result = get_incident_from_channel(STATUS_CHANNEL_ID)
        assert result == incident

    @pytest.mark.parametrize("suffix", ["/", "/p1234567890?thread_ts=123", "?x=y"])
    def test_channel_links_with_suffix_resolve(self, incident: Incident, suffix: str):
        incident.external_links.filter(type=ExternalLinkType.SLACK).update(
            url=f"https://example.slack.com/archives/{CHANNEL_ID}{suffix}"
        )

        assert get_incident_from_channel(CHANNEL_ID) == incident
        assert get_incident_from_channel(CHANNEL_ID[:-1]) is None

    def test_channel_in_query_string_does_not_resolve(self, incident: Incident):
        incident.external_links.filter(type=ExternalLinkType.SLACK).update(
            url=f"https://example.slack.com/archives/C_OTHER?next=/archives/{CHANNEL_ID}"
        )

        assert get_incident_from_channel(CHANNEL_ID) is None
        assert get_incident_from_channel("C_OTHER") == incident

    def test_returns_none_for_unknown_channel(self, db: None):
        result = get_incident_from_channel("C_UNKNOWN")
        assert result is None

    def test_returns_none_when_no_incidents(self, db: None):
        result = get_incident_from_channel(CHANNEL_ID)
        assert result is None
