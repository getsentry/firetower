from typing import Any

from rest_framework.exceptions import ValidationError

from firetower.auth.services import get_or_create_user_from_slack_id
from firetower.incidents.models import IncidentStatus
from firetower.incidents.serializers import IncidentWriteSerializer
from firetower.slack_app.handlers.utils import get_incident_from_channel


def handle_done_command(ack: Any, body: dict, command: dict, respond: Any) -> None:
    ack()
    incident = get_incident_from_channel(body.get("channel_id", ""))
    if not incident:
        respond("Could not find an incident associated with this channel.")
        return

    if incident.status != IncidentStatus.POSTMORTEM:
        respond(
            f"{incident.incident_number} is {incident.status}. Only incidents in "
            "Postmortem can be marked Done with this command."
        )
        return

    acting_user = get_or_create_user_from_slack_id(body.get("user_id", ""))
    serializer = IncidentWriteSerializer(
        instance=incident,
        data={"status": IncidentStatus.DONE},
        partial=True,
        context={
            "acting_user": acting_user,
            "expected_status": IncidentStatus.POSTMORTEM,
        },
    )
    try:
        serializer.is_valid(raise_exception=True)
        serializer.save()
    except ValidationError:
        respond(f"Could not mark {incident.incident_number} as Done. Check its status.")
        return

    respond(f"{incident.incident_number} has been marked Done.")
