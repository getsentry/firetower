import hashlib
import logging
import re
from collections.abc import Generator
from contextlib import contextmanager
from typing import Any

from django.conf import settings
from django.db import InterfaceError, OperationalError, connection
from django_q.tasks import Schedule

from firetower.auth.services import get_or_create_user_from_slack_id
from firetower.incidents.allocation import LinearUnavailable, adopt_on_create_enabled
from firetower.incidents.hooks import (
    build_channel_name,
    build_channel_topic,
    populate_linear_parent,
)
from firetower.incidents.models import (
    ExternalLink,
    ExternalLinkType,
    Incident,
    TagType,
)
from firetower.incidents.serializers import IncidentWriteSerializer
from firetower.incidents.services import sync_incident_participants_from_slack
from firetower.integrations.services import SlackService
from firetower.json_values import optional_str
from firetower.slack_app.handlers.utils import (
    _DEFAULT_SEVERITY,
    _resolve_tag_values,
    build_incident_form_blocks,
    parse_incident_form_values,
)

logger = logging.getLogger(__name__)
_slack_service = SlackService()
BACKFILL_CRON = "* * * * * */30"


def _backfill_schedule_name(channel_id: str) -> str:
    return f"automatic_backfill_{channel_id}"


def schedule_backfill(
    channel_id: str, slack_user_id: str, form: dict[str, Any]
) -> bool:
    try:
        Schedule.objects.get_or_create(
            name=_backfill_schedule_name(channel_id),
            defaults={
                "func": "firetower.slack_app.handlers.backfill_incident.retry_backfill",
                "kwargs": repr(
                    {
                        "channel_id": channel_id,
                        "slack_user_id": slack_user_id,
                        "form": form,
                    }
                ),
                "schedule_type": Schedule.CRON,
                "cron": BACKFILL_CRON,
                "repeats": -1,
            },
        )
    except Exception:
        logger.exception(
            "Could not schedule automatic backfill for %s; manual backfill required",
            channel_id,
        )
        return False
    logger.info("Scheduled automatic backfill for %s", channel_id)
    return True


def retry_backfill(channel_id: str, slack_user_id: str, form: dict[str, Any]) -> None:
    schedule = Schedule.objects.filter(name=_backfill_schedule_name(channel_id))
    if not schedule.exists():
        return
    try:
        incident, created = record_backfill(channel_id, slack_user_id, form)
    except (OperationalError, InterfaceError, LinearUnavailable, BackfillError) as exc:
        logger.warning(
            "Automatic backfill still pending for %s: %s",
            channel_id,
            type(exc).__name__,
        )
        return
    except Exception:
        logger.exception("Automatic backfill failed for %s", channel_id)
        return

    if created:
        logger.info(
            "Automatically backfilled channel %s as %s",
            channel_id,
            incident.incident_number,
        )
        try:
            _setup_channel_for_incident(
                incident, channel_id, slack_user_id, _slack_service.client
            )
        except Exception:
            logger.exception(
                "Failed to set up automatically backfilled channel %s", channel_id
            )
        try:
            url = f"{settings.FIRETOWER_BASE_URL}/{incident.incident_number}"
            _slack_service.post_message(
                channel_id,
                f":white_check_mark: Firetower recovered and recorded this incident: <{url}|{incident.incident_number}>.",
            )
        except Exception:
            logger.exception(
                "Failed to post automatic backfill confirmation for %s", channel_id
            )
    else:
        logger.info(
            "Channel %s already backfilled as %s", channel_id, incident.incident_number
        )
    schedule.delete()


class BackfillError(Exception):
    pass


@contextmanager
def _lock_channel(channel_id: str) -> Generator[None]:
    """Serialize manual and automatic backfills, including across bot replicas.

    Use a session lock rather than a transaction lock because incident id
    allocation must run outside an enclosing transaction.
    """
    key = int.from_bytes(
        hashlib.sha256(f"backfill:{channel_id}".encode()).digest()[:8],
        byteorder="big",
        signed=True,
    )
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_try_advisory_lock(%s)", [key])
        if not cursor.fetchone()[0]:
            raise BackfillError(
                "Backfill is already in progress. Please retry shortly."
            )
    try:
        yield
    finally:
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_unlock(%s)", [key])


def _parse_channel_id_from_args(args: str) -> str | None:
    match = re.search(r"<#(C[A-Z0-9]+)\|", args)
    if match:
        return optional_str(match.group(1))
    match = re.search(r"(C[A-Z0-9]+)", args)
    if match:
        return optional_str(match.group(1))
    return None


def _build_backfill_modal(channel_id: str, user_id: str = "") -> dict[str, Any]:
    return {
        "type": "modal",
        "callback_id": "backfill_incident_modal",
        "title": {"type": "plain_text", "text": "Backfill Incident"},
        "submit": {"type": "plain_text", "text": "Backfill"},
        "close": {"type": "plain_text", "text": "Cancel"},
        "blocks": build_incident_form_blocks(user_id=user_id),
        "private_metadata": channel_id,
    }


def _setup_channel_for_incident(
    incident: Any, channel_id: str, notify_user_id: str, client: Any
) -> None:
    channel_info = _slack_service.get_channel_info(channel_id)
    if channel_info and channel_info.get("is_archived"):
        logger.warning(
            "Skipping setup for archived channel %s on incident %s",
            channel_id,
            incident.id,
        )
        return

    joined = _slack_service.join_channel(channel_id)
    if not joined:
        base_url = settings.FIRETOWER_BASE_URL
        incident_url = f"{base_url}/{incident.incident_number}"
        try:
            client.chat_postMessage(
                channel=notify_user_id,
                text=(
                    f"Incident: {incident_url}\n"
                    f"The bot could not join <#{channel_id}>. "
                    f"Please invite the Firetower bot to the channel, "
                    f"then run `/ft backfill` again to retry setup."
                ),
            )
        except Exception:
            logger.exception(
                "Failed to notify user about join failure for backfill incident %s",
                incident.id,
            )
        return

    if not channel_info:
        channel_info = _slack_service.get_channel_info(channel_id)

    expected_name = build_channel_name(incident)
    if channel_info and channel_info["name"] != expected_name:
        renamed = _slack_service.rename_channel(channel_id, expected_name)
        if not renamed:
            logger.warning(
                "Failed to rename channel %s to %s for incident %s",
                channel_id,
                expected_name,
                incident.id,
            )
            try:
                client.chat_postMessage(
                    channel=channel_id,
                    text=(
                        f"The bot could not rename this channel to `{expected_name}`. "
                        f"Please rename the channel manually."
                    ),
                )
            except Exception:
                logger.exception(
                    "Failed to post rename failure message for incident %s",
                    incident.id,
                )

    try:
        _slack_service.set_channel_topic(channel_id, build_channel_topic(incident))
    except Exception:
        logger.exception(
            "Failed to set channel topic for backfill incident %s", incident.id
        )

    base_url = settings.FIRETOWER_BASE_URL
    incident_url = f"{base_url}/{incident.incident_number}"
    try:
        _slack_service.add_bookmark(channel_id, "Firetower Incident", incident_url)
    except Exception:
        logger.exception("Failed to add bookmark for backfill incident %s", incident.id)

    try:
        sync_incident_participants_from_slack(incident, force=True)
    except Exception:
        logger.exception(
            "Failed to sync participants for backfill incident %s", incident.id
        )

    try:
        client.chat_postMessage(
            channel=notify_user_id,
            text=f"Channel setup complete for {incident.incident_number}: <#{channel_id}>",
        )
    except Exception:
        logger.exception(
            "Failed to send setup complete message for backfill incident %s",
            incident.id,
        )


def handle_backfill_command(
    ack: Any, body: dict[str, Any], command: dict[str, Any], respond: Any
) -> None:
    ack()

    raw_text = (body.get("text") or "").strip()
    parts = raw_text.split(None, 1)
    args = parts[1] if len(parts) > 1 else ""

    channel_id = _parse_channel_id_from_args(args) if args else None
    if not channel_id:
        channel_id = body.get("channel_id", "")

    if not channel_id:
        respond(
            "Could not determine channel. Run this from an incident channel or specify one: `/ft backfill #channel`"
        )
        return

    channel_info = _slack_service.get_channel_info(channel_id)
    expected_prefix = f"{settings.PROJECT_KEY}-".lower()
    if not channel_info or not channel_info["name"].startswith(expected_prefix):
        respond(
            f"Backfill is only allowed on incident channels (name must start with `{expected_prefix}`)."
        )
        return

    existing_link = (
        ExternalLink.objects.filter(
            type=ExternalLinkType.SLACK,
            url__endswith=f"/archives/{channel_id}",
        )
        .select_related("incident")
        .first()
    )
    if existing_link:
        from firetower.slack_app.bolt import get_bolt_app  # noqa: PLC0415

        slack_user_id = body.get("user_id", "")
        respond(
            f"This channel is already linked to {existing_link.incident.incident_number}. Retrying channel setup..."
        )
        _setup_channel_for_incident(
            existing_link.incident,
            channel_id,
            slack_user_id,
            get_bolt_app().client,
        )
        return

    trigger_id = body.get("trigger_id")
    if not trigger_id:
        respond("Could not open modal -- missing trigger_id.")
        return

    user_id = body.get("user_id", "")

    from firetower.slack_app.bolt import get_bolt_app  # noqa: PLC0415

    get_bolt_app().client.views_open(
        trigger_id=trigger_id,
        view=_build_backfill_modal(channel_id=channel_id, user_id=user_id),
    )


def handle_backfill_submission(
    ack: Any, body: dict[str, Any], view: dict[str, Any], client: Any
) -> None:
    form = parse_incident_form_values(view)

    if not form["title"]:
        ack(
            response_action="errors",
            errors={"title_block": "This field is required."},
        )
        return

    ack()

    channel_id = view.get("private_metadata", "")
    slack_user_id = body.get("user", {}).get("id", "")

    try:
        incident, created = record_backfill(channel_id, slack_user_id, form)
    except LinearUnavailable:
        logger.warning("Linear unavailable during backfill incident allocation")
        client.chat_postMessage(
            channel=slack_user_id,
            text=(
                "Linear was temporarily unreachable, so the incident was not created. "
                "Please retry `/ft backfill` shortly."
            ),
        )
        return
    except BackfillError as exc:
        client.chat_postMessage(channel=slack_user_id, text=str(exc))
        return
    except Exception:
        logger.exception("Failed to create backfill incident from Slack modal")
        client.chat_postMessage(
            channel=slack_user_id,
            text="Something went wrong creating the backfill incident. Please try again.",
        )
        return

    if not created:
        client.chat_postMessage(
            channel=slack_user_id,
            text=f"This channel is already linked to {incident.incident_number}.",
        )
        return

    _setup_channel_for_incident(incident, channel_id, slack_user_id, client)


def record_backfill(
    channel_id: str, slack_user_id: str, form: dict[str, Any]
) -> tuple[Incident, bool]:
    """Record an existing Slack channel without replaying incident creation hooks."""
    with _lock_channel(channel_id):
        existing_link = (
            ExternalLink.objects.filter(
                type=ExternalLinkType.SLACK,
                url__endswith=f"/archives/{channel_id}",
            )
            .select_related("incident")
            .first()
        )
        if existing_link:
            return existing_link.incident, False
        return _create_backfill(channel_id, slack_user_id, form), True


def _create_backfill(
    channel_id: str, slack_user_id: str, form: dict[str, Any]
) -> Incident:
    user = get_or_create_user_from_slack_id(slack_user_id)
    if not user:
        raise BackfillError(
            "Could not identify your Firetower account. Please try again."
        )

    captain_email = user.email
    if form["captain_slack_id"]:
        captain_user = get_or_create_user_from_slack_id(form["captain_slack_id"])
        if captain_user:
            captain_email = captain_user.email

    channel_url = _slack_service.build_channel_url(channel_id)
    channel_info = _slack_service.get_channel_info(channel_id)
    # Default to private when channel info is unavailable to avoid leaking
    # sensitive incident details if the Slack API call fails transiently.
    is_private = form.get("is_private", False) or (
        channel_info.get("is_private", True) if channel_info else True
    )
    external_links = {"slack": channel_url}
    if status_channel_id := form.get("status_channel_id"):
        external_links["slack_status"] = _slack_service.build_channel_url(
            status_channel_id
        )

    data: dict[str, Any] = {
        "title": form["title"],
        "severity": form["severity"] or _DEFAULT_SEVERITY.value,
        "description": form["description"],
        "impact_summary": form["impact_summary"],
        "captain": captain_email,
        "reporter": user.email,
        "is_private": is_private,
        "external_links": external_links,
        "affected_service_tags": _resolve_tag_values(
            form.get(
                "affected_service_tag_values", form.get("affected_service_tags", [])
            ),
            TagType.AFFECTED_SERVICE,
        ),
    }

    serializer = IncidentWriteSerializer(
        data=data, context={"skip_hooks": True, "acting_user": user}
    )
    if not serializer.is_valid():
        logger.error("Backfill incident validation failed: %s", serializer.errors)
        raise BackfillError(
            "Something went wrong validating the incident. Please try again."
        )

    incident = serializer.save()
    if not isinstance(incident, Incident):
        raise TypeError("IncidentWriteSerializer.save returned a non-Incident")

    # Backfill uses skip_hooks=True, so the populate path never runs via the
    # hook. Populate the adopted Linear parent here so backfilled incidents get
    # their parent issue too.
    if adopt_on_create_enabled() and incident.linear_parent_issue_id:
        identity = getattr(incident, "_allocated_identity", None)
        if identity is not None:
            try:
                populate_linear_parent(
                    incident, identity.linear_url, channel_id=channel_id
                )
            except Exception:
                logger.exception(
                    "Failed to populate Linear parent for backfill incident %s",
                    incident.id,
                )

    return incident
