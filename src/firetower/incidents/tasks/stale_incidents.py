import logging
from datetime import UTC, datetime, timedelta, tzinfo
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from firetower.auth.models import get_user_profile
from firetower.incidents.hooks import get_slack_user_id
from firetower.incidents.models import (
    ExternalLinkType,
    Incident,
    IncidentSeverity,
    IncidentStatus,
    TimelineEventType,
)
from firetower.incidents.tasks.decorators import datadog_log
from firetower.integrations.services.slack import SlackReadError, SlackService

logger = logging.getLogger(__name__)

STALE_STATUS_BUSINESS_DAYS = 1
QUIET_CHANNEL_BUSINESS_DAYS = 1
NUDGE_EVERY_BUSINESS_DAYS = 3
POSTMORTEM_FIRST_REMINDER_DAYS = 5
POSTMORTEM_DEADLINE_DAYS = 10
POSTMORTEM_SEVERITIES = (IncidentSeverity.P0, IncidentSeverity.P1)

HUMAN_MESSAGE_SUBTYPES = {None, "thread_broadcast", "file_share"}

STALE_INCIDENT_NUDGE_MESSAGE = (
    "{ic_mention}This incident has been *{status}* since {status_since}, and "
    "nobody has posted here for {quiet_days}.\n"
    "If it's fixed, run {commands}. "
    "If work is still ongoing, please provide an update.\n"
    "If this is expected to stay open for an extended period of time, you can "
    "snooze these reminders with {snooze_command}."
)


def subtract_business_days(moment: datetime, days: int) -> datetime:
    """Return the time `days` weekdays (Mon–Fri, in `moment`'s timezone) before `moment`."""
    result = moment
    remaining = days
    while remaining > 0:
        result -= timedelta(days=1)
        if result.weekday() < 5:
            remaining -= 1
    return result


def count_business_days(start: datetime, end: datetime) -> int:
    """Return how many whole weekdays (Mon–Fri, in `start`'s timezone) have passed from `start` to `end`."""
    days = 0
    cursor = start + timedelta(days=1)
    while cursor <= end:
        if cursor.weekday() < 5:
            days += 1
        cursor += timedelta(days=1)
    return days


def _is_human_message(message: dict[str, Any]) -> bool:
    return bool(
        message.get("type") == "message"
        and message.get("user")
        and not message.get("bot_id")
        and message.get("subtype") in HUMAN_MESSAGE_SUBTYPES
    )


def _ts_to_datetime(ts: str) -> datetime:
    return datetime.fromtimestamp(float(ts), tz=UTC)


def _last_human_activity(
    slack: SlackService,
    channel_id: str,
    history: list[dict[str, Any]],
    quiet_cutoff: datetime,
) -> datetime | None:
    """Return the latest human post in the channel history or its threads.

    Replies are only fetched for threads with a reply after `quiet_cutoff`.
    For older threads, `latest_reply` is used as an upper bound. Raises
    SlackReadError if a thread can't be read.
    """
    latest: datetime | None = None
    for message in history:
        candidates: list[datetime] = []
        if _is_human_message(message) and message.get("ts"):
            candidates.append(_ts_to_datetime(message["ts"]))
        latest_reply = message.get("latest_reply")
        if latest_reply:
            latest_reply_at = _ts_to_datetime(latest_reply)
            if latest_reply_at <= quiet_cutoff:
                candidates.append(latest_reply_at)
            else:
                candidates.extend(
                    _ts_to_datetime(reply["ts"])
                    for reply in slack.get_thread_replies(
                        channel_id, message["ts"], raise_on_error=True
                    )
                )
        for candidate in candidates:
            if latest is None or candidate > latest:
                latest = candidate
    return latest


def _last_status_change(
    incident: Incident, *, to_status: IncidentStatus | None = None
) -> datetime | None:
    events = incident.timeline_events.filter(
        event_type=TimelineEventType.STATUS_CHANGED
    )
    if to_status is not None:
        events = events.filter(payload__new=to_status)
    event = events.order_by("-occurred_at").only("occurred_at").first()
    return event.occurred_at if event else None


def _nudge_timezone(
    slack: SlackService, incident: Incident, captain_slack_id: str | None
) -> tzinfo:
    """Return the timezone that weekdays are counted in for this incident.

    That is the captain's Slack timezone, which is stored on their profile the
    first time it is fetched. Falls back to UTC when there is no captain or
    their timezone can't be found.
    """
    profile = get_user_profile(incident.captain) if incident.captain else None
    if profile is None or not captain_slack_id:
        return UTC
    if not profile.timezone:
        user_info = slack.get_user_info(captain_slack_id)
        if not user_info or not user_info.get("timezone"):
            return UTC
        profile.timezone = user_info["timezone"]
        profile.save(update_fields=["timezone"])

    try:
        return ZoneInfo(profile.timezone)
    except (ZoneInfoNotFoundError, ValueError):
        return UTC


def _build_message(
    incident: Incident,
    captain_slack_id: str | None,
    status_since: datetime,
    quiet_days: int,
) -> str:
    slash_command = settings.SLACK.get("SLASH_COMMAND", "/inc")
    if incident.status == IncidentStatus.ACTIVE:
        commands = f"`{slash_command} mitigated` or `{slash_command} resolved`"
    else:
        commands = f"`{slash_command} resolved`"

    return STALE_INCIDENT_NUDGE_MESSAGE.format(
        ic_mention=f"<@{captain_slack_id}> " if captain_slack_id else "",
        status=incident.status,
        status_since=status_since.strftime("%A %B %-d"),
        quiet_days=f"{quiet_days} business day{'' if quiet_days == 1 else 's'}",
        commands=commands,
        snooze_command=f"`{slash_command} snooze`",
    )


def _incident_channel_id(slack: SlackService, incident: Incident) -> str | None:
    slack_link = incident.external_links.filter(type=ExternalLinkType.SLACK).first()
    return slack.parse_channel_id_from_url(slack_link.url) if slack_link else None


def _postmortem_anchor(incident: Incident) -> tuple[datetime, str]:
    mitigated_at = _last_status_change(incident, to_status=IncidentStatus.MITIGATED)
    if mitigated_at is not None:
        reopened_at = _last_status_change(incident, to_status=IncidentStatus.ACTIVE)
        if reopened_at is None or mitigated_at >= reopened_at:
            return mitigated_at, "this incident was marked Mitigated"
    postmortem_at = _last_status_change(incident, to_status=IncidentStatus.POSTMORTEM)
    if postmortem_at is not None:
        return postmortem_at, "this incident entered Postmortem"
    return incident.created_at, "this incident was created"


@transaction.atomic
def _send_postmortem_reminder(
    slack: SlackService,
    incident: Incident,
    captain_slack_id: str | None,
    local_now: datetime,
) -> None:
    """Lock the incident through the send so workers and status changes cannot race."""
    current = (
        Incident.objects.select_for_update(skip_locked=True)
        .filter(
            pk=incident.pk,
            status=IncidentStatus.POSTMORTEM,
            severity__in=POSTMORTEM_SEVERITIES,
            is_private=False,
            captain_id=incident.captain_id,
        )
        .first()
    )
    if current is None:
        return

    anchor, anchor_label = _postmortem_anchor(current)
    sent = (
        current.postmortem_reminder_days_sent
        if current.postmortem_reminder_anchor == anchor
        else 0
    )
    if sent >= POSTMORTEM_DEADLINE_DAYS:
        return
    days = count_business_days(anchor.astimezone(local_now.tzinfo), local_now)

    if days >= POSTMORTEM_DEADLINE_DAYS:
        milestone = POSTMORTEM_DEADLINE_DAYS
        reminder = (
            "Your postmortem meeting should have happened by now. "
            "If it hasn't, please get it scheduled ASAP."
        )
    elif days >= POSTMORTEM_FIRST_REMINDER_DAYS:
        milestone = POSTMORTEM_FIRST_REMINDER_DAYS
        reminder = "Please run the postmortem by the end of the second week."
    else:
        return

    if sent >= milestone:
        return

    channel_id = _incident_channel_id(slack, current)
    if not channel_id:
        return

    captain_mention = f"<@{captain_slack_id}> " if captain_slack_id else ""
    cmd = settings.SLACK.get("SLASH_COMMAND", "/inc")
    message = (
        f"{captain_mention}It's been {days} business days since {anchor_label}. "
        f"{reminder}\n"
        f"If the postmortem has already happened, run `{cmd} done`."
    )
    if slack.post_message(channel_id, message) is None:
        logger.info(
            "Failed to post postmortem reminder for %s", current.incident_number
        )
        return

    Incident.objects.filter(pk=current.pk).update(
        postmortem_reminder_anchor=anchor, postmortem_reminder_days_sent=milestone
    )
    logger.info(
        "Posted %s-business-day postmortem reminder for %s",
        milestone,
        current.incident_number,
    )


@datadog_log
def send_stale_incident_nudges() -> None:
    """Nudge captains about quiet incidents and upcoming or overdue postmortems.

    An Active or Mitigated incident is forgotten when its status has not changed for
    STALE_STATUS_BUSINESS_DAYS and nobody has posted in its channel for
    QUIET_CHANNEL_BUSINESS_DAYS. After the first nudge, the channel must stay
    quiet for NUDGE_EVERY_BUSINESS_DAYS, so an update restarts the full wait.
    Each incident gets at most one nudge every NUDGE_EVERY_BUSINESS_DAYS, and
    none while `nudges_snoozed_until` is in the future. Runs hourly. Nudges
    only go out on weekdays at or after 09:00 and before 17:00 in the captain's
    timezone, which is also used to count business days. P0/P1 Postmortem
    reminders use the same window but do not depend on Slack activity.
    """
    if not settings.SLACK.get("STALE_INCIDENT_NUDGES_ENABLED"):
        return

    now = timezone.now()
    slack = SlackService()
    incidents = Incident.objects.filter(
        Q(status__in=[IncidentStatus.ACTIVE, IncidentStatus.MITIGATED])
        | Q(
            status=IncidentStatus.POSTMORTEM,
            severity__in=POSTMORTEM_SEVERITIES,
        ),
        is_private=False,
    ).select_related("captain__userprofile")

    for incident in incidents:
        captain_slack_id = (
            get_slack_user_id(incident.captain) if incident.captain else None
        )
        tz = _nudge_timezone(slack, incident, captain_slack_id)
        local_now = now.astimezone(tz)
        if local_now.weekday() >= 5 or not 9 <= local_now.hour < 17:
            continue

        if incident.status == IncidentStatus.POSTMORTEM:
            _send_postmortem_reminder(slack, incident, captain_slack_id, local_now)
            continue

        stale_cutoff = subtract_business_days(local_now, STALE_STATUS_BUSINESS_DAYS)
        nudge_cutoff = subtract_business_days(local_now, NUDGE_EVERY_BUSINESS_DAYS)
        quiet_cutoff = (
            nudge_cutoff
            if incident.last_nudge_at
            else subtract_business_days(local_now, QUIET_CHANNEL_BUSINESS_DAYS)
        )

        if incident.last_nudge_at and incident.last_nudge_at > nudge_cutoff:
            continue
        if incident.nudges_snoozed_until and incident.nudges_snoozed_until > now:
            continue

        status_since = (
            _last_status_change(incident) or incident.created_at
        ).astimezone(tz)
        if status_since > stale_cutoff:
            continue

        channel_id = _incident_channel_id(slack, incident)
        if not channel_id:
            continue

        history = slack.get_channel_history(channel_id)
        if not history:
            logger.info(
                "No channel history for %s, skipping stale incident nudge",
                incident.incident_number,
            )
            continue
        try:
            last_activity = _last_human_activity(
                slack, channel_id, history, quiet_cutoff
            )
        except SlackReadError:
            logger.info(
                "Couldn't read threads for %s, skipping stale incident nudge",
                incident.incident_number,
            )
            continue
        quiet_since = max(
            last_activity or incident.created_at, incident.created_at
        ).astimezone(tz)
        if quiet_since > quiet_cutoff:
            continue

        message = _build_message(
            incident,
            captain_slack_id,
            status_since,
            count_business_days(quiet_since, local_now),
        )
        if slack.post_message(channel_id, message) is None:
            logger.info(
                "Failed to post stale incident nudge for %s",
                incident.incident_number,
            )
            continue

        Incident.objects.filter(pk=incident.pk).update(last_nudge_at=now)
        logger.info("Posted stale incident nudge for %s", incident.incident_number)
