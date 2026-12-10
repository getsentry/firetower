import logging
from datetime import datetime

import requests
from django.conf import settings

logger = logging.getLogger(__name__)

REQUEST_TIMEOUT_SECONDS = 15


class SentryAnnotationsService:
    """Writes outage range annotations to the Sentry timeseries annotations API.

    One Sentry service-account token, scoped to the Sentry org, authenticates as a
    bearer token. The annotation marks the outage window on Sentry charts so a
    reader can see why the data moved.
    """

    def __init__(self) -> None:
        config = getattr(settings, "SENTRY_ANNOTATIONS", None)
        if not config:
            self.org_slug = ""
            self.base_url = ""
            self.api_token = ""
            self.data_loss_impact_tag = ""
            self.configured = False
            logger.warning("SentryAnnotationsService initialized without configuration")
            return

        self.org_slug = config["ORG_SLUG"]
        self.base_url = config["BASE_URL"].rstrip("/")
        self.api_token = config["API_TOKEN"]
        self.data_loss_impact_tag = config["DATA_LOSS_IMPACT_TAG"]
        self.configured = bool(self.org_slug and self.base_url and self.api_token)

        if not self.configured:
            logger.warning(
                "SentryAnnotationsService missing org slug, base URL, or token"
            )

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.api_token}",
            "Content-Type": "application/json",
        }

    def _endpoint(self) -> str:
        return f"{self.base_url}/api/0/organizations/{self.org_slug}/timeseries-annotations/"

    def create_outage_annotation(
        self,
        title: str,
        description: str,
        start_timestamp: datetime,
        end_timestamp: datetime,
        tags: dict[str, str] | None = None,
    ) -> dict | None:
        """Create one range annotation for a closed outage. Returns the created row,
        or None when not configured. Raises on an API error so the caller can log it.
        """
        if not self.configured:
            logger.warning(
                "SentryAnnotationsService not configured; skipping annotation"
            )
            return None

        payload: dict = {
            "annotationType": "sentry_outage",
            "intervalType": "range",
            "title": title,
            "description": description,
            "startTimestamp": start_timestamp.isoformat(),
            "endTimestamp": end_timestamp.isoformat(),
            "scope": "global",
            "severity": "high",
        }
        if tags:
            payload["tags"] = tags

        response = requests.post(
            self._endpoint(),
            json=payload,
            headers=self._headers(),
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
        if not response.ok:
            logger.error(
                "Sentry create_outage_annotation failed: %s %s",
                response.status_code,
                response.text,
            )
        response.raise_for_status()
        return response.json()
