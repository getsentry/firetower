import logging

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

    Called after the postmortem run has backfilled milestone timestamps, so the
    window is the real started/mitigated times. If either is missing the annotation
    is skipped rather than guessed. Sentry dedupes on the ``incident`` tag, so a
    reopened-and-reclosed incident does not create a second annotation.

    The only tag is the Firetower incident number, which is also the idempotency
    key. Region is shown in the human text, not stored as a tag.
    """
    service = SentryAnnotationsService()
    if not service.configured or incident.is_private:
        return

    data_loss_tag = service.data_loss_impact_tag
    if data_loss_tag.lower() not in {
        name.lower() for name in incident.impact_type_tag_names
    }:
        return

    start = incident.time_started
    end = incident.time_mitigated
    if start is None or end is None or end <= start:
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
