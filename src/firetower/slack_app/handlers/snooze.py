import logging
from datetime import timedelta
from typing import Any

from django.utils import timezone

from firetower.incidents.models import Incident, IncidentStatus
from firetower.slack_app.handlers.utils import (
    get_incident_from_channel,
    notify_submission_error,
)

logger = logging.getLogger(__name__)

SNOOZE_DAY_OPTIONS = (1, 3, 7, 14)
DEFAULT_SNOOZE_DAYS = 7
SNOOZABLE_STATUSES = (IncidentStatus.ACTIVE, IncidentStatus.MITIGATED)


def _day_option(days: int) -> dict[str, Any]:
    label = f"{days} day{'' if days == 1 else 's'}"
    return {"text": {"type": "plain_text", "text": label}, "value": str(days)}


def _build_snooze_modal(incident: Incident, channel_id: str) -> dict[str, Any]:
    return {
        "type": "modal",
        "callback_id": "snooze_incident_modal",
        "private_metadata": channel_id,
        "title": {"type": "plain_text", "text": incident.incident_number[:24]},
        "submit": {"type": "plain_text", "text": "Snooze"},
        "close": {"type": "plain_text", "text": "Cancel"},
        "blocks": [
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": "Pause the reminders Firetower posts when this "
                    "incident's channel goes quiet.",
                },
            },
            {
                "type": "input",
                "block_id": "days_block",
                "element": {
                    "type": "static_select",
                    "action_id": "days_select",
                    "options": [_day_option(days) for days in SNOOZE_DAY_OPTIONS],
                    "initial_option": _day_option(DEFAULT_SNOOZE_DAYS),
                },
                "label": {"type": "plain_text", "text": "Snooze for"},
            },
            {
                "type": "input",
                "block_id": "reason_block",
                "element": {
                    "type": "plain_text_input",
                    "action_id": "reason",
                    "multiline": True,
                    "placeholder": {
                        "type": "plain_text",
                        "text": "Why is this incident expected to stay open?",
                    },
                },
                "label": {"type": "plain_text", "text": "Reason"},
            },
        ],
    }


def handle_snooze_command(ack: Any, body: dict, command: dict, respond: Any) -> None:
    ack()
    channel_id = body.get("channel_id", "")
    incident = get_incident_from_channel(channel_id)
    if not incident:
        respond("Could not find an incident associated with this channel.")
        return

    if incident.status not in SNOOZABLE_STATUSES:
        respond(
            f"{incident.incident_number} is {incident.status}, so it doesn't get "
            "status nudges."
        )
        return

    trigger_id = body.get("trigger_id")
    if not trigger_id:
        respond("Could not open modal — missing trigger_id.")
        return

    from firetower.slack_app.bolt import get_bolt_app  # noqa: PLC0415

    get_bolt_app().client.views_open(
        trigger_id=trigger_id,
        view=_build_snooze_modal(incident, channel_id),
    )


def handle_snooze_submission(ack: Any, body: dict, view: dict, client: Any) -> None:
    values = view.get("state", {}).get("values", {})
    channel_id = view.get("private_metadata", "")
    selected = (
        values.get("days_block", {}).get("days_select", {}).get("selected_option")
    )
    reason = (
        values.get("reason_block", {}).get("reason", {}).get("value") or ""
    ).strip()

    errors: dict[str, str] = {}
    days = int(selected["value"]) if selected else 0
    if days not in SNOOZE_DAY_OPTIONS:
        errors["days_block"] = "Select how long to snooze for."
    if not reason:
        errors["reason_block"] = "A reason is required."
    if errors:
        ack(response_action="errors", errors=errors)
        return

    ack()

    user_id = body["user"]["id"]
    incident = get_incident_from_channel(channel_id)
    if not incident:
        notify_submission_error(client, channel_id, user_id)
        return

    Incident.objects.filter(pk=incident.pk).update(
        nudges_snoozed_until=timezone.now() + timedelta(days=days)
    )
    logger.info("Snoozed stale incident nudges for %s", incident.incident_number)

    client.chat_postMessage(
        channel=channel_id,
        text=f"<@{user_id}> snoozed incident status nudges for {days}d. "
        f"Reason: “{reason}”",
    )
