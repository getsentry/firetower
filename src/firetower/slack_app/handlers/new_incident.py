import logging
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from typing import Any

from django.conf import settings
from django.db import (
    InterfaceError,
    OperationalError,
    close_old_connections,
    connection,
    transaction,
)
from django.db.models import OuterRef, Subquery
from django.utils import timezone

from firetower.auth.models import ExternalProfile, ExternalProfileType
from firetower.auth.services import get_or_create_user_from_slack_id
from firetower.incidents.allocation import LinearUnavailable
from firetower.incidents.hooks import (
    HIGH_SEVERITIES,
    ChannelSetupContext,
    build_channel_topic,
    decorate_incident_channel,
    page_for_channel,
    ping_triage_bot,
)
from firetower.incidents.models import Incident, IncidentStatus, Tag, TagType
from firetower.incidents.serializers import IncidentWriteSerializer
from firetower.integrations.services import SlackService
from firetower.integrations.services.slack import escape_slack_text
from firetower.slack_app.handlers.backfill_incident import schedule_backfill
from firetower.slack_app.handlers.utils import (
    _DEFAULT_SEVERITY,
    CREATE_TAG_PREFIX,
    _extract_title,
    build_incident_form_blocks,
    parse_incident_form_values,
)

logger = logging.getLogger(__name__)
_slack_service = SlackService()
_RECENT_INCIDENT_TIMEOUT_SECONDS = 0.5
_recent_incident_executor = ThreadPoolExecutor(
    max_workers=2, thread_name_prefix="recent-incidents"
)


def _create_fallback_channel(
    client: Any,
    slack_user_id: str,
    form_data: dict[str, Any],
    *,
    degraded_reason: str | None = None,
) -> None:
    title = form_data["title"]
    severity = form_data["severity"]
    description = form_data.get("description", "")
    impact_summary = form_data.get("impact_summary", "")
    captain_slack_id = form_data.get("captain_slack_id")
    affected_service_tags = form_data.get("affected_service_tags", [])
    is_private = form_data.get("is_private", False)
    skip_paging = form_data.get("skip_paging", False)
    alert_url = form_data.get("alert_url", "")
    create_status_channel = form_data.get("create_status_channel", False)

    channel_name = f"{settings.PROJECT_KEY.lower()}-{uuid.uuid4().hex[:8]}"

    channel_id = _slack_service.create_channel(channel_name, is_private=is_private)
    if not channel_id:
        logger.error("Fallback channel creation failed for %s", channel_name)
        client.chat_postMessage(
            channel=slack_user_id,
            text=(
                "Something went wrong creating your incident. "
                "Please create a Slack channel manually for incident coordination "
                "and let #team-sre know."
            ),
        )
        return

    # Post and pin metadata for backfill
    metadata_lines = [
        "Incident Metadata (for backfill):",
        f"Title: {escape_slack_text(title)}",
        f"Severity: {severity}",
    ]
    if description:
        metadata_lines.append(f"Description: {escape_slack_text(description)}")
    if impact_summary:
        metadata_lines.append(f"Impact Summary: {escape_slack_text(impact_summary)}")
    if affected_service_tags:
        services = ", ".join(affected_service_tags)
        metadata_lines.append(f"Affected Services: {escape_slack_text(services)}")
    if captain_slack_id:
        metadata_lines.append(f"Captain: <@{captain_slack_id}>")
    metadata_lines.append(f"Reporter: <@{slack_user_id}>")
    metadata_lines.append(f"Private: {'yes' if is_private else 'no'}")

    metadata_text = "\n".join(metadata_lines)
    try:
        ts = _slack_service.post_message(channel_id, metadata_text)
        if ts:
            _slack_service.pin_message(channel_id, ts)
    except Exception:
        logger.exception(
            "Failed to post/pin metadata in fallback channel %s", channel_name
        )

    channel_reason = degraded_reason or "database unreachable"
    try:
        _slack_service.post_message(
            channel_id,
            f":warning: This channel was created in degraded mode ({channel_reason}). "
            "The incident has NOT been recorded in Firetower yet. Firetower will attempt "
            "automatic backfill if the database is reachable; you can also run "
            "`/ft backfill` in this channel. "
            "Note: automated escalations (sentry-sudo) will not work for this "
            "incident — page Prod Eng directly if you need to escalate.",
        )
    except Exception:
        logger.exception("Failed to post warning in fallback channel %s", channel_name)

    # Shared channel setup (guide, DD, Notion, invites, oncall, status, feed)
    ctx = ChannelSetupContext(
        channel_id=channel_id,
        channel_name=channel_name,
        title=title,
        severity=severity,
        is_private=is_private,
        skip_paging=skip_paging,
        captain_slack_id=captain_slack_id,
        reporter_slack_id=slack_user_id,
        description=description,
        alert_url=alert_url,
        force_status_channel=create_status_channel,
    )
    status_channel_id = decorate_incident_channel(ctx, _slack_service)

    # PD paging (after decoration, unlike normal path which pages early)
    try:
        channel_url = _slack_service.build_channel_url(channel_id)
        links = [{"href": channel_url, "text": "Slack Channel"}]
        page_for_channel(
            severity,
            channel_name,
            title,
            _slack_service,
            links=links,
            channel_id=channel_id,
            is_private=is_private,
            skip_paging=skip_paging,
        )
    except Exception:
        logger.exception(
            "Failed to page PagerDuty for fallback channel %s", channel_name
        )

    ping_triage_bot(ctx, _slack_service)

    scheduled = schedule_backfill(
        channel_id,
        slack_user_id,
        {**form_data, "status_channel_id": status_channel_id},
    )
    recovery_message = (
        "Firetower will retry automatically; you can also run `/ft backfill` in the channel. "
        if scheduled
        else "Automatic backfill is unavailable. Run `/ft backfill` in the channel once the issue is resolved. "
    )

    # DM the user
    dm_reason = degraded_reason or "database issue"
    try:
        client.chat_postMessage(
            channel=slack_user_id,
            text=(
                f"An incident channel has been created in degraded mode ({dm_reason}).\n"
                f"Slack channel: <#{channel_id}>\n\n"
                "The incident has NOT been recorded in Firetower yet. "
                f"{recovery_message}"
                "Automated escalations (sentry-sudo) will not work for this "
                "incident — page Prod Eng directly if you need to escalate."
            ),
        )
    except Exception:
        logger.exception("Failed to DM user about fallback channel %s", channel_name)


_PRIVATE_OPTION: dict[str, Any] = {
    "text": {"type": "plain_text", "text": "Private incident"},
    "value": "private",
}

_SKIP_PAGING_OPTION: dict[str, Any] = {
    "text": {
        "type": "plain_text",
        "text": "Skip paging IMOC/Prod Eng",
    },
    "value": "skip_paging",
}

_STATUS_CHANNEL_OPTION: dict[str, Any] = {
    "text": {"type": "plain_text", "text": "Create status channel"},
    "value": "create_status_channel",
}

_HIGH_SEVERITY_STATUS_CHANNEL_OPTION: dict[str, Any] = {
    **_STATUS_CHANNEL_OPTION,
    "description": {
        "type": "plain_text",
        "text": "Public P0/P1 incidents always get one",
    },
}


_FORCE_DEGRADED_OPTION: dict[str, Any] = {
    "text": {"type": "plain_text", "text": "Force degraded mode (test only)"},
    "value": "force_degraded",
}


def _can_force_degraded() -> bool:
    return bool(settings.PROJECT_KEY == "TESTINC")


_AFFECTED_SERVICE_BLOCK: dict[str, Any] = {
    "type": "input",
    "block_id": "affected_service_block",
    "optional": True,
    "element": {
        "type": "multi_external_select",
        "action_id": "affected_service_tags",
        "min_query_length": 0,
        "placeholder": {"type": "plain_text", "text": "Select affected services"},
    },
    "label": {"type": "plain_text", "text": "Affected Services"},
}


def _build_options_block(
    severity: str, selected_values: set[str] | None = None
) -> dict[str, Any]:
    options = [_PRIVATE_OPTION]
    initial_options: list[dict[str, Any]] = []

    is_high = severity in HIGH_SEVERITIES
    if is_high:
        options.append(_SKIP_PAGING_OPTION)
        options.append(_HIGH_SEVERITY_STATUS_CHANNEL_OPTION)
    else:
        options.append(_STATUS_CHANNEL_OPTION)

    if _can_force_degraded():
        options.append(_FORCE_DEGRADED_OPTION)

    if selected_values is not None:
        initial_options.extend(o for o in options if o["value"] in selected_values)

    element: dict[str, Any] = {
        "type": "checkboxes",
        "action_id": "incident_options",
        "options": options,
    }
    if initial_options:
        element["initial_options"] = initial_options

    return {
        "type": "input",
        "block_id": "options_block",
        "optional": True,
        "element": element,
        "label": {"type": "plain_text", "text": "Options"},
    }


def _build_new_incident_modal(
    channel_id: str = "",
    user_id: str = "",
    severity: str = "",
    selected_options: set[str] | None = None,
    recent_incident_blocks: list[dict[str, Any]] | None = None,
    confirmation: bool = False,
) -> dict[str, Any]:
    blocks = build_incident_form_blocks(user_id=user_id)

    for block in blocks:
        if block.get("block_id") == "severity_block":
            block["dispatch_action"] = True

    blocks.append(_AFFECTED_SERVICE_BLOCK)
    blocks.append(_build_options_block(severity, selected_values=selected_options))

    submit_text = "Create"
    if recent_incident_blocks:
        blocks = recent_incident_blocks + blocks
        confirmation = True
        submit_text = "Create anyway"

    modal: dict[str, Any] = {
        "type": "modal",
        "callback_id": (
            "new_incident_confirmation_modal" if confirmation else "new_incident_modal"
        ),
        "title": {"type": "plain_text", "text": "New Incident"},
        "submit": {"type": "plain_text", "text": submit_text},
        "close": {"type": "plain_text", "text": "Cancel"},
        "blocks": blocks,
    }
    if channel_id:
        modal["private_metadata"] = channel_id
    return modal


def _build_recent_incident_blocks() -> list[dict[str, Any]]:
    window_minutes = settings.SLACK.get("RECENT_INCIDENT_WINDOW_MINUTES", 10)
    incidents = list(
        Incident.objects.filter(
            created_at__gte=timezone.now() - timedelta(minutes=window_minutes),
            status__in=[IncidentStatus.ACTIVE, IncidentStatus.MITIGATED],
            is_private=False,
        )
        .select_related("captain")
        .annotate(
            captain_slack_id=Subquery(
                ExternalProfile.objects.filter(
                    user_id=OuterRef("captain_id"), type=ExternalProfileType.SLACK
                ).values("external_id")[:1]
            )
        )
        .only(
            "id",
            "title",
            "severity",
            "captain__username",
            "captain__first_name",
            "captain__last_name",
        )
        .order_by("-created_at", "-id")[:10]
    )
    if not incidents:
        return []

    unit = "minute" if window_minutes == 1 else "minutes"
    blocks: list[dict[str, Any]] = [
        {
            "type": "section",
            "block_id": "recent_incidents_warning",
            "text": {
                "type": "mrkdwn",
                "text": (
                    ":warning: *Is this incident already being handled?*\n"
                    f"These incidents were opened in the last {window_minutes} {unit}. "
                    "If one matches, cancel and join "
                    "the existing incident. Otherwise, choose *Create anyway*."
                ),
            },
        }
    ]
    blocks.extend(
        {
            "type": "section",
            "block_id": f"recent_incident_{incident.id}",
            "text": {
                "type": "mrkdwn",
                "text": build_channel_topic(
                    incident,
                    captain_slack_id=incident.captain_slack_id or "",  # ty: ignore[missing-attribute] - queryset annotation; ty has no Django plugin
                ),
            },
        }
        for incident in incidents
    )
    return blocks


def _lookup_recent_incidents() -> list[dict[str, Any]]:
    """Use a worker-owned connection and cancel slow queries on the server."""
    try:
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute("SET LOCAL statement_timeout = '500ms'")
            return _build_recent_incident_blocks()
    finally:
        connection.close()


def _check_recent_incidents() -> list[dict[str, Any]]:
    future = None
    try:
        future = _recent_incident_executor.submit(_lookup_recent_incidents)
        return future.result(timeout=_RECENT_INCIDENT_TIMEOUT_SECONDS)
    except TimeoutError:
        if future is not None:
            future.cancel()
        logger.info("Recent-incident check exceeded 500 ms; proceeding with creation")
    except Exception:
        logger.info(
            "Recent-incident check failed; proceeding with creation", exc_info=True
        )
    return []


ACTION_ID_TO_TAG_TYPE = {
    "impact_type_tags": TagType.IMPACT_TYPE,
    "affected_service_tags": TagType.AFFECTED_SERVICE,
    "affected_region_tags": TagType.AFFECTED_REGION,
}

# Tag types users can create inline from the lifecycle modals. impact_type stays
# curated since it powers dashboards, so it is intentionally excluded.
INLINE_CREATABLE_TAG_TYPES = {TagType.AFFECTED_SERVICE, TagType.AFFECTED_REGION}


def handle_tag_options(ack: Any, payload: dict[str, Any]) -> None:
    close_old_connections()
    action_id = payload.get("action_id", "")
    keyword = payload.get("value", "")

    tag_type = ACTION_ID_TO_TAG_TYPE.get(action_id)
    if not tag_type:
        ack(options=[])
        return

    qs = Tag.objects.filter(type=tag_type)
    if keyword:
        qs = qs.filter(name__icontains=keyword)

    matches = list(qs.order_by("name")[:100])
    options = [
        {"text": {"type": "plain_text", "text": tag.name}, "value": tag.name}
        for tag in matches
    ]

    stripped = keyword.strip()
    if tag_type in INLINE_CREATABLE_TAG_TYPES and stripped:
        exact_match = Tag.objects.filter(type=tag_type, name__iexact=stripped).exists()
        if not exact_match:
            # Put "+ Create" first so it survives the 100-option Slack cap even
            # when the keyword already matches a full page of existing tags.
            options.insert(
                0,
                {
                    "text": {
                        "type": "plain_text",
                        "text": f'+ Create "{stripped}"',
                    },
                    "value": f"{CREATE_TAG_PREFIX}{stripped}",
                },
            )

    # Slack rejects block_suggestion responses with more than 100 options.
    ack(options=options[:100])


def handle_new_command(
    ack: Any, body: dict[str, Any], command: dict[str, Any], respond: Any
) -> None:
    ack()
    trigger_id = body.get("trigger_id")
    if not trigger_id:
        respond("Could not open modal — missing trigger_id.")
        return

    channel_id = body.get("channel_id", "")
    user_id = body.get("user_id", "")

    from firetower.slack_app.bolt import get_bolt_app  # noqa: PLC0415

    get_bolt_app().client.views_open(
        trigger_id=trigger_id,
        view=_build_new_incident_modal(channel_id=channel_id, user_id=user_id),
    )


def handle_severity_action(ack: Any, body: dict[str, Any], client: Any) -> None:
    ack()
    view = body.get("view", {})
    if view.get("callback_id") not in {
        "new_incident_modal",
        "new_incident_confirmation_modal",
    }:
        return

    values = view.get("state", {}).get("values", {})
    selected_option = (
        values.get("severity_block", {}).get("severity", {}).get("selected_option")
    )
    severity = selected_option.get("value") if selected_option else ""
    channel_id = view.get("private_metadata", "")
    user_id = body.get("user", {}).get("id", "")

    prior_selections = (
        values.get("options_block", {})
        .get("incident_options", {})
        .get("selected_options")
        or []
    )
    selected_values = {opt.get("value") for opt in prior_selections}

    new_view = _build_new_incident_modal(
        channel_id=channel_id,
        user_id=user_id,
        severity=severity,
        selected_options=selected_values,
        recent_incident_blocks=[
            block
            for block in view.get("blocks", [])
            if block.get("block_id", "").startswith("recent_incident")
        ],
        confirmation=view.get("callback_id") == "new_incident_confirmation_modal",
    )

    client.views_update(view_id=view["id"], view=new_view)


def _create_incident_via_db(
    form: dict[str, Any],
    slack_user_id: str,
    is_private: bool,
    client: Any,
    *,
    skip_paging: bool = False,
    create_status_channel: bool = False,
) -> "Incident | None":
    """Run all DB-dependent work to create an incident.

    Returns the Incident on success, None if a non-DB error was already
    handled (user notified), and lets OperationalError propagate so the
    caller can trigger the fallback channel.
    """

    user = get_or_create_user_from_slack_id(slack_user_id)
    if not user:
        client.chat_postMessage(
            channel=slack_user_id,
            text="Could not identify your Firetower account. Please try again or create the incident manually.",
        )
        return None

    captain_email = user.email
    if form["captain_slack_id"]:
        captain_user = get_or_create_user_from_slack_id(form["captain_slack_id"])
        if captain_user:
            captain_email = captain_user.email

    data: dict[str, Any] = {
        "title": form["title"],
        "severity": form["severity"] or _DEFAULT_SEVERITY.value,
        "description": form["description"],
        "impact_summary": form["impact_summary"],
        "affected_service_tags": form["affected_service_tags"],
        "captain": captain_email,
        "reporter": user.email,
        "is_private": is_private,
        "create_status_channel": create_status_channel,
    }

    serializer = IncidentWriteSerializer(
        data=data,
        context={
            "skip_paging": skip_paging,
            "alert_url": form.get("alert_url", ""),
            "acting_user": user,
        },
    )
    if not serializer.is_valid():
        logger.error(f"Incident validation failed: {serializer.errors}")
        client.chat_postMessage(
            channel=slack_user_id,
            text="Something went wrong validating your incident. Please try again.",
        )
        return None

    incident = serializer.save()
    if not isinstance(incident, Incident):
        raise TypeError("IncidentWriteSerializer.save returned a non-Incident")
    return incident


def _fallback_form_data(
    view: dict[str, Any],
    *,
    is_private: bool,
    skip_paging: bool,
    create_status_channel: bool,
) -> dict[str, Any]:
    """Build the degraded-mode channel form data from a submitted modal view."""
    form = parse_incident_form_values(view, resolve_tags=False)
    selected_services = (
        view.get("state", {})
        .get("values", {})
        .get("affected_service_block", {})
        .get("affected_service_tags", {})
        .get("selected_options")
        or []
    )
    return {
        "title": form["title"],
        "severity": form["severity"] or _DEFAULT_SEVERITY.value,
        "description": form["description"],
        "impact_summary": form["impact_summary"],
        "captain_slack_id": form["captain_slack_id"],
        "affected_service_tags": form["affected_service_tags"],
        "affected_service_tag_values": [
            option["value"] for option in selected_services
        ],
        "is_private": is_private,
        "skip_paging": skip_paging,
        "create_status_channel": create_status_channel,
        "alert_url": form.get("alert_url", ""),
    }


def handle_new_incident_submission(
    ack: Any, body: dict[str, Any], view: dict[str, Any], client: Any
) -> None:
    values = view.get("state", {}).get("values", {})
    option_selections = (
        values.get("options_block", {})
        .get("incident_options", {})
        .get("selected_options")
        or []
    )
    selected_values = {opt.get("value") for opt in option_selections}
    is_private = "private" in selected_values
    skip_paging = "skip_paging" in selected_values
    create_status_channel = "create_status_channel" in selected_values

    title = _extract_title(view)
    if not title:
        ack(
            response_action="errors",
            errors={"title_block": "This field is required."},
        )
        return

    slack_user_id = body.get("user", {}).get("id", "")

    if view.get("callback_id") == "new_incident_modal":
        recent_incident_blocks = _check_recent_incidents()
        if recent_incident_blocks:
            selected_severity = (
                values.get("severity_block", {})
                .get("severity", {})
                .get("selected_option")
            )
            ack(
                response_action="update",
                view=_build_new_incident_modal(
                    channel_id=view.get("private_metadata", ""),
                    user_id=slack_user_id,
                    severity=selected_severity["value"] if selected_severity else "",
                    selected_options=selected_values,
                    recent_incident_blocks=recent_incident_blocks,
                ),
            )
            return

    ack()

    if _can_force_degraded() and "force_degraded" in selected_values:
        form_data = _fallback_form_data(
            view,
            is_private=is_private,
            skip_paging=skip_paging,
            create_status_channel=create_status_channel,
        )
        _create_fallback_channel(
            client, slack_user_id, form_data, degraded_reason="forced for testing"
        )
        return

    try:
        form = parse_incident_form_values(view)
        incident = _create_incident_via_db(
            form,
            slack_user_id,
            is_private,
            client,
            skip_paging=skip_paging,
            create_status_channel=create_status_channel,
        )
    except (OperationalError, InterfaceError):
        logger.exception(
            "Database unreachable during incident creation from Slack modal"
        )
        form_data = _fallback_form_data(
            view,
            is_private=is_private,
            skip_paging=skip_paging,
            create_status_channel=create_status_channel,
        )
        _create_fallback_channel(client, slack_user_id, form_data)
        return
    except LinearUnavailable:
        logger.exception(
            "Linear unavailable during incident id allocation from Slack modal"
        )
        form_data = _fallback_form_data(
            view,
            is_private=is_private,
            skip_paging=skip_paging,
            create_status_channel=create_status_channel,
        )
        _create_fallback_channel(
            client,
            slack_user_id,
            form_data,
            degraded_reason="Linear was unreachable",
        )
        return
    except Exception:
        logger.exception("Failed to create incident from Slack modal")
        client.chat_postMessage(
            channel=slack_user_id,
            text="Something went wrong creating your incident. Please try again or create the incident manually.",
        )
        return

    if incident is None:
        return

    try:
        base_url = settings.FIRETOWER_BASE_URL
        incident_url = f"{base_url}/{incident.incident_number}"
        slack_link = incident.external_links_dict.get("slack", "")

        channel_id = (
            _slack_service.parse_channel_id_from_url(slack_link) if slack_link else None
        )

        dm_message = "The incident has been created, details below.\n\n"
        dm_message += f"Incident: {incident_url}\n"
        if channel_id:
            dm_message += f"Slack channel: <#{channel_id}>"

        client.chat_postMessage(channel=slack_user_id, text=dm_message)

        invoking_channel = view.get("private_metadata", "")
        feed_channel_id = settings.SLACK.get("INCIDENT_FEED_CHANNEL_ID", "")
        if (
            invoking_channel
            and not is_private
            and invoking_channel != slack_user_id
            and invoking_channel != feed_channel_id
            and not invoking_channel.startswith("D")  # skip DM channels
        ):
            channel_message = (
                f"A {incident.severity} incident has been created by <@{slack_user_id}>.\n"
                f"<{incident_url}|{incident.incident_number} {escape_slack_text(incident.title)}>"
            )
            if channel_id:
                channel_message += (
                    f"\n\nFor those involved, please join <#{channel_id}>"
                )
            _slack_service.join_channel(invoking_channel)
            client.chat_postMessage(channel=invoking_channel, text=channel_message)
    except Exception:
        logger.exception("Failed to send incident creation notifications")
