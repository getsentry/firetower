import logging
from typing import Any

from firetower.auth.models import ExternalProfile, ExternalProfileType
from firetower.incidents.models import (
    ExternalLinkType,
    Incident,
    IncidentStatus,
)
from firetower.integrations.services.slack import escape_slack_text, is_slack_guest

logger = logging.getLogger(__name__)


def _format_incident_line(
    incident: Incident, slack_url: str | None, captain_slack_id: str | None
) -> str:
    if captain_slack_id:
        ic_display = f"<@{captain_slack_id}>"
    elif incident.captain:
        ic_name = incident.captain.get_full_name() or incident.captain.username
        ic_display = escape_slack_text(ic_name)
    else:
        ic_display = "unassigned"

    inc_tag = f"#{incident.incident_number.lower()}"
    if slack_url:
        inc_tag = f"<{slack_url}|{inc_tag}>"

    title = escape_slack_text(incident.title)
    return f"{inc_tag} | [{incident.severity}] {title} | IC: {ic_display}"


def handle_list_command(
    ack: Any,
    body: dict[str, Any],
    command: dict[str, Any],
    respond: Any,
    client: Any = None,
) -> None:
    ack()

    user_id = body.get("user_id", "")
    if client and user_id and is_slack_guest(client, user_id):
        respond(
            "This command is not available to guest users.", response_type="ephemeral"
        )
        return

    incidents = (
        Incident.objects.filter(
            status__in=[IncidentStatus.ACTIVE, IncidentStatus.MITIGATED],
            is_private=False,
        )
        .select_related("captain")
        .prefetch_related("external_links")
        .order_by("-created_at")
    )

    slack_urls: dict[int, str] = {}
    for inc in incidents:
        for link in inc.external_links.all():
            if link.type == ExternalLinkType.SLACK:
                slack_urls[inc.id] = link.url
                break

    captain_slack_ids: dict[int, str] = dict(
        ExternalProfile.objects.filter(
            user_id__in={inc.captain_id for inc in incidents if inc.captain_id},
            type=ExternalProfileType.SLACK,
        ).values_list("user_id", "external_id")
    )

    active = [i for i in incidents if i.status == IncidentStatus.ACTIVE]
    mitigated = [i for i in incidents if i.status == IncidentStatus.MITIGATED]

    if not active and not mitigated:
        respond("No active or mitigated incidents.", response_type="ephemeral")
        return

    sections: list[str] = []
    if active:
        lines = [
            _format_incident_line(
                i,
                slack_urls.get(i.id),
                captain_slack_ids.get(i.captain_id) if i.captain_id else None,
            )
            for i in active
        ]
        sections.append("*Active Incidents*\n" + "\n".join(lines))
    if mitigated:
        lines = [
            _format_incident_line(
                i,
                slack_urls.get(i.id),
                captain_slack_ids.get(i.captain_id) if i.captain_id else None,
            )
            for i in mitigated
        ]
        sections.append("*Mitigated Incidents*\n" + "\n".join(lines))

    respond("\n\n".join(sections), response_type="ephemeral")
