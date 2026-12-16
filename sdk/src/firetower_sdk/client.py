import logging
from typing import Any

import requests

from firetower_sdk.auth import JwtAuth, JWTInterface
from firetower_sdk.enums import IncidentSeverity, IncidentStatus, ServiceTier
from firetower_sdk.exceptions import FiretowerError
from firetower_sdk.utils import get_base_url

logger = logging.getLogger(__name__)


class FiretowerClient:
    """Client for interacting with the Firetower incident management API."""

    def __init__(
        self,
        service_account: str,
        base_url: str | None = None,
    ):
        if base_url is None:
            base_url = get_base_url()
        self.base_url = base_url.rstrip("/")
        jwt_interface = JWTInterface(service_account)
        self.session = requests.Session()
        self.session.auth = JwtAuth(jwt_interface)

    def _request(
        self,
        method: str,
        endpoint: str,
        data: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
    ) -> object:
        url = f"{self.base_url}{endpoint}"
        logger.info(f"Firetower API {method} {url}")

        try:
            response = self.session.request(
                method=method,
                url=url,
                json=data,
                params=params,
                timeout=30,
            )
            response.raise_for_status()
            return response.json() if response.content else {}
        except requests.exceptions.HTTPError as e:
            status_code = e.response.status_code if e.response is not None else None
            error_msg = (
                f"Firetower API error ({status_code})"
                if status_code is not None
                else "Firetower API error"
            )
            logger.error(error_msg)
            raise FiretowerError(error_msg, status_code=status_code) from e
        except requests.exceptions.RequestException as e:
            error_msg = f"Firetower API request failed ({type(e).__name__})"
            logger.error(error_msg)
            raise FiretowerError(error_msg) from e

    def _request_object(
        self,
        method: str,
        endpoint: str,
        data: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return _json_object(self._request(method, endpoint, data=data, params=params), endpoint)

    def _request_list(self, method: str, endpoint: str) -> list[dict[str, Any]]:
        body = self._request(method, endpoint)
        if not isinstance(body, list):
            raise FiretowerError(f"Firetower API returned a non-list body for {endpoint}")
        return [_json_object(item, endpoint) for item in body]

    def create_incident(
        self,
        title: str,
        severity: IncidentSeverity,
        captain_email: str,
        reporter_email: str,
        description: str | None = None,
        impact_summary: str | None = None,
        status: IncidentStatus = IncidentStatus.ACTIVE,
        is_private: bool = False,
    ) -> str:
        """
        Create a new incident in Firetower.

        Returns the incident ID (e.g., "INC-2000").
        """
        payload: dict[str, Any] = {
            "title": title,
            "severity": severity,
            "captain": captain_email,
            "reporter": reporter_email,
            "status": status,
            "is_private": is_private,
        }

        if description is not None:
            payload["description"] = description
        if impact_summary is not None:
            payload["impact_summary"] = impact_summary

        response = self._request_object("POST", "/api/incidents/", data=payload)
        incident_id = response.get("id")
        if not isinstance(incident_id, str):
            raise FiretowerError("Firetower API response has no incident id")
        logger.info(f"Created Firetower incident {incident_id}")
        return incident_id

    def get_incident(self, incident_id: str) -> dict[str, Any]:
        """Get an incident by ID."""
        return self._request_object("GET", f"/api/incidents/{incident_id}/")

    def get_incident_action_items(self, incident_id: str) -> list[dict[str, Any]]:
        """Get all action items for an incident."""
        return self._request_list("GET", f"/api/incidents/{incident_id}/action-items/")

    def get_incident_timeline(self, incident_id: str) -> list[dict[str, Any]]:
        """Get all timeline events for an incident in chronological order."""
        return self._request_list("GET", f"/api/incidents/{incident_id}/timeline-events/")

    def get_incident_status(self, incident_id: str) -> dict[str, Any]:
        """Get the status of an incident by ID.

        Returns only the incident's id and status. Requires the
        `incidents.view_all_incident_statuses` permission on the server.
        """
        return self._request_object("GET", f"/api/incidents/{incident_id}/status/")

    def list_incidents(
        self,
        statuses: list[IncidentStatus] | None = None,
        severities: list[IncidentSeverity] | None = None,
        created_after: str | None = None,
        created_before: str | None = None,
        service_tiers: list[ServiceTier] | None = None,
        affected_service: list[str] | None = None,
        root_cause: list[str] | None = None,
        impact_type: list[str] | None = None,
        affected_region: list[str] | None = None,
        captain: list[str] | None = None,
        reporter: list[str] | None = None,
        participant: list[str] | None = None,
        page: int = 1,
    ) -> dict[str, Any]:
        """List incidents with optional filtering.

        Args:
            statuses: Filter by status (e.g., ["Active", "Mitigated"])
            severities: Filter by severity (e.g., ["P0", "P1"])
            created_after: Filter incidents created after this date (ISO 8601 format)
            created_before: Filter incidents created before this date (ISO 8601 format)
            service_tiers: Filter by service tier (e.g., ["T0", "T1"])
            affected_service: Filter by affected service tags (OR within type).
                Each tag name must be a separate list element, not comma-separated.
            root_cause: Filter by root cause tags (OR within type).
                Each tag name must be a separate list element, not comma-separated.
            impact_type: Filter by impact type tags (OR within type).
                Each tag name must be a separate list element, not comma-separated.
            affected_region: Filter by affected region tags (OR within type).
                Each tag name must be a separate list element, not comma-separated.
            captain: Filter by captain email addresses.
            reporter: Filter by reporter email addresses.
            participant: Filter by participant email addresses.
            page: Page number for pagination
        """
        params: dict[str, Any] = {"page": page}
        if statuses:
            params["status"] = statuses
        if severities:
            params["severity"] = severities
        if created_after:
            params["created_after"] = created_after
        if created_before:
            params["created_before"] = created_before
        if service_tiers:
            params["service_tier"] = service_tiers
        if affected_service:
            params["affected_service"] = affected_service
        if root_cause:
            params["root_cause"] = root_cause
        if impact_type:
            params["impact_type"] = impact_type
        if affected_region:
            params["affected_region"] = affected_region
        if captain:
            params["captain"] = captain
        if reporter:
            params["reporter"] = reporter
        if participant:
            params["participant"] = participant
        return self._request_object("GET", "/api/incidents/", params=params)

    def update_incident(self, incident_id: str, **fields: Any) -> dict[str, Any]:
        """Update an incident with arbitrary fields."""
        return self._request_object("PATCH", f"/api/incidents/{incident_id}/", data=fields)

    def update_status(self, incident_id: str, status: IncidentStatus) -> dict[str, Any]:
        """Update incident status."""
        return self.update_incident(incident_id, status=status)

    def update_severity(self, incident_id: str, severity: IncidentSeverity) -> dict[str, Any]:
        """Update incident severity."""
        return self.update_incident(incident_id, severity=severity)

    def update_captain(self, incident_id: str, captain_email: str) -> dict[str, Any]:
        """Update incident captain."""
        return self.update_incident(incident_id, captain=captain_email)

    def update_external_link(
        self, incident_id: str, link_type: str, url: str | None
    ) -> dict[str, Any]:
        """Update a single external link on an incident. Pass None to remove the link."""
        return self.update_incident(incident_id, external_links={link_type: url})

    def append_description(self, incident_id: str, text: str) -> dict[str, Any]:
        """Append text to an incident's description."""
        incident = self.get_incident(incident_id)
        current_description = incident.get("description") or ""
        new_description = f"{current_description}\n\n{text}".strip()
        return self.update_incident(incident_id, description=new_description)


def _json_object(value: object, endpoint: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise FiretowerError(f"Firetower API returned a non-object for {endpoint}")
    return {str(key): item for key, item in value.items()}
