import logging
from typing import Any

from firetower.auth.services import get_or_create_user_from_slack_id
from firetower.incidents.models import Incident, IncidentSeverity, IncidentStatus
from firetower.incidents.serializers import IncidentWriteSerializer
from firetower.slack_app.handlers.utils import (
    build_incident_lifecycle_modal,
    build_incident_update_data,
    get_incident_from_channel,
    notify_submission_error,
    parse_incident_form_values,
    validate_lifecycle_form,
)

logger = logging.getLogger(__name__)

RESOLVED_CALLBACK_ID = "resolved_incident_modal"
POSTMORTEM_DONE_CALLBACK_ID = "postmortem_done_incident_modal"
RESOLVABLE_STATUSES = (IncidentStatus.ACTIVE, IncidentStatus.MITIGATED)


def _build_resolved_modal(incident: Incident, channel_id: str) -> dict[str, Any]:
    completing_postmortem = incident.status == IncidentStatus.POSTMORTEM
    view = build_incident_lifecycle_modal(
        incident=incident,
        channel_id=channel_id,
        title_text=incident.incident_number,
        callback_id=POSTMORTEM_DONE_CALLBACK_ID
        if completing_postmortem
        else RESOLVED_CALLBACK_ID,
        intro_text=(
            "After the postmortem has been run, update any details and mark the incident Done."
            if completing_postmortem
            else "This incident has been contained! Please confirm the details below."
        ),
    )
    if completing_postmortem:
        view["submit"]["text"] = "Mark Done"
    return view


def handle_resolved_command(
    ack: Any, body: dict[str, Any], command: dict[str, Any], respond: Any
) -> None:
    ack()
    channel_id = body.get("channel_id", "")
    incident = get_incident_from_channel(channel_id)
    if not incident:
        respond("Could not find an incident associated with this channel.")
        return

    if incident.status not in (*RESOLVABLE_STATUSES, IncidentStatus.POSTMORTEM):
        respond(f"{incident.incident_number} is already {incident.status}.")
        return

    trigger_id = body.get("trigger_id")
    if not trigger_id:
        respond("Could not open modal — missing trigger_id.")
        return

    from firetower.slack_app.bolt import get_bolt_app  # noqa: PLC0415

    get_bolt_app().client.views_open(
        trigger_id=trigger_id,
        view=_build_resolved_modal(incident, channel_id),
    )


def handle_resolved_submission(
    ack: Any, body: dict[str, Any], view: dict[str, Any], client: Any
) -> None:
    # Parse without resolving tags so validation touches no DB before ack().
    form = parse_incident_form_values(view, resolve_tags=False)
    channel_id = view.get("private_metadata", "")

    errors = validate_lifecycle_form(form)
    if errors:
        ack(response_action="errors", errors=errors)
        return

    ack()

    user_id = body["user"]["id"]

    # Work runs after ack() so the modal closes immediately; any failure is
    # reported back to the submitter as an ephemeral message.
    try:
        incident = get_incident_from_channel(channel_id)
        if incident is None:
            notify_submission_error(client, channel_id, user_id)
            return

        completing_postmortem = view.get("callback_id") == POSTMORTEM_DONE_CALLBACK_ID
        expected_statuses = (
            (IncidentStatus.POSTMORTEM,)
            if completing_postmortem
            else RESOLVABLE_STATUSES
        )
        if incident.status not in expected_statuses:
            client.chat_postEphemeral(
                channel=channel_id,
                user=user_id,
                text=f"The incident is now {incident.status}. Run the command again to open the current form.",
            )
            return

        captain_user = get_or_create_user_from_slack_id(form["captain_slack_id"])
        if captain_user is None:
            notify_submission_error(client, channel_id, user_id)
            return

        # Resolve/create inline tags only after validation passed.
        form = parse_incident_form_values(view)

        severity = form["severity"]
        if not completing_postmortem and severity in (
            IncidentSeverity.P0,
            IncidentSeverity.P1,
        ):
            target_status = IncidentStatus.POSTMORTEM
        else:
            target_status = IncidentStatus.DONE

        data = build_incident_update_data(form, target_status, captain_user.email)
        acting_user = get_or_create_user_from_slack_id(user_id)
        serializer = IncidentWriteSerializer(
            instance=incident,
            data=data,
            partial=True,
            context={"acting_user": acting_user, "expected_status": incident.status},
        )
        if not serializer.is_valid():
            logger.error("Resolved update failed: %s", serializer.errors)
            notify_submission_error(client, channel_id, user_id)
            return
        serializer.save()
    except Exception:
        logger.exception("Failed to process resolved submission")
        notify_submission_error(client, channel_id, user_id)
        return

    client.chat_postMessage(
        channel=channel_id,
        text=(
            f"*{incident.incident_number} marked as {target_status}*\n"
            f"Severity: {severity} | Captain: {captain_user.get_full_name()}"
        ),
    )

    # TODO: Postmortem doc generation will be added in RELENG-466 (Notion integration)
