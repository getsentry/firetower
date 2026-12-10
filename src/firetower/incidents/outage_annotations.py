import logging

from django.utils import timezone

from firetower.incidents.models import Incident
from firetower.integrations.services import SentryAnnotationsService

logger = logging.getLogger(__name__)


def _format_region(region: str) -> str:
    """``us-east-1`` -> ``US EAST`` for human-facing text. A trailing numeric
    segment (the zone index) is dropped."""
    parts = region.split("-")
    if parts and parts[-1].isdigit():
        parts = parts[:-1]
    return " ".join(parts).upper()


def create_outage_annotation_if_data_loss(incident: Incident) -> None:
    """Mark a data-loss outage on Sentry charts, using the incident's milestones.

    Called on every postmortem run, so later human edits to the milestones are
    pushed too. Sentry upserts on the ``incident`` tag: a re-push updates the same
    annotation's window to the latest values rather than creating a second one.

    The window is the LLM/human milestones (``time_started``/``time_mitigated``),
    falling back to ``created_at`` and now when a milestone is missing; the
    fallback is logged so we can see how often it happens. The only tag is the
    Firetower incident number, which is also the upsert key. Region is shown in
    the human text, not stored as a tag.
    """
    service = SentryAnnotationsService()
    if not service.configured or incident.is_private:
        return

    data_loss_tag = service.data_loss_impact_tag
    if data_loss_tag.lower() not in {
        name.lower() for name in incident.impact_type_tag_names
    }:
        return

    start = incident.time_started or incident.created_at
    end = incident.time_mitigated or timezone.now()
    if incident.time_started is None or incident.time_mitigated is None:
        logger.warning(
            "Outage annotation for %s falling back to created_at/now: "
            "time_started=%s time_mitigated=%s",
            incident.incident_number,
            incident.time_started,
            incident.time_mitigated,
        )
    if end <= start:
        return

    regions = incident.affected_region_tag_names
    where = f" in {', '.join(_format_region(r) for r in regions)}" if regions else ""
    service.create_outage_annotation(
        title=f"Sentry Outage{where}",
        description=(
            f"Sentry had an outage{where} that caused data loss during this window."
        ),
        start_timestamp=start,
        end_timestamp=end,
        tags={"incident": incident.incident_number},
    )
