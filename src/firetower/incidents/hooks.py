import logging
import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from django.conf import settings
from django.contrib.auth.models import User
from django.db import transaction
from django.utils import timezone
from django_q.tasks import Schedule

from firetower.auth.models import ExternalProfile, ExternalProfileType
from firetower.incidents.allocation import adopt_on_create_enabled
from firetower.incidents.models import (
    ExternalLink,
    ExternalLinkType,
    Incident,
    IncidentSeverity,
    IncidentStatus,
)
from firetower.incidents.services import (
    get_linear_parent_issue_state_id,
    sync_linear_parent_issue_status,
)
from firetower.integrations.services import (
    DatadogService,
    LinearService,
    PagerDutyService,
    SentryAnnotationsService,
    SlackService,
    StatuspageService,
)
from firetower.integrations.services.notion import NotionService, extract_notion_page_id
from firetower.integrations.services.slack import escape_slack_text

logger = logging.getLogger(__name__)
_slack_service = SlackService()

SLACK_CHANNEL_ID_PATTERN = re.compile(r"[CG][A-Z0-9]+")
_linear_service: LinearService | None = None


def _get_linear_service() -> LinearService:
    global _linear_service  # noqa: PLW0603
    if _linear_service is None:
        _linear_service = LinearService()
    return _linear_service


HIGH_SEVERITIES = {IncidentSeverity.P0, IncidentSeverity.P1}
LINEAR_PRIORITY_BY_SEVERITY: dict[str, int] = {
    IncidentSeverity.P0: 1,
    IncidentSeverity.P1: 2,
    IncidentSeverity.P2: 3,
    IncidentSeverity.P3: 4,
    IncidentSeverity.P4: 0,
}
ACTIVE_STATUSES = {IncidentStatus.ACTIVE, IncidentStatus.MITIGATED}
# Statuses that mean the incident has been responded to/mitigated, at which
# point any PagerDuty pages Firetower triggered should be auto-resolved.
PAGE_RESOLVE_STATUSES = {
    IncidentStatus.MITIGATED,
    IncidentStatus.DONE,
    IncidentStatus.POSTMORTEM,
    IncidentStatus.CANCELED,
}

DEFAULT_STATUSPAGE_WARNING_BUFFER_MINUTES = 0


def get_statuspage_initial_reminder_delay_minutes() -> int | None:
    statuspage = getattr(settings, "STATUSPAGE", None)
    raw = statuspage.get("INITIAL_REMINDER_DELAY_MINUTES") if statuspage else None
    return int(raw) if raw is not None else None


def get_statuspage_followup_reminder_delay_minutes() -> int | None:
    statuspage = getattr(settings, "STATUSPAGE", None)
    raw = statuspage.get("FOLLOWUP_REMINDER_DELAY_MINUTES") if statuspage else None
    return int(raw) if raw is not None else None


def get_statuspage_warning_buffer_minutes() -> int:
    statuspage = getattr(settings, "STATUSPAGE", None)
    raw = statuspage.get("WARNING_BUFFER_MINUTES") if statuspage else None
    return int(raw) if raw is not None else DEFAULT_STATUSPAGE_WARNING_BUFFER_MINUTES


@dataclass
class PolicyConfig:
    label: str
    page_label: str
    max_level: int


PAGING_POLICIES: dict[str, PolicyConfig] = {
    "IMOC": PolicyConfig(
        label="On-Call Incident Manager", page_label="IMOC", max_level=1
    ),
    "PROD_ENG": PolicyConfig(
        label="On-Call Prod Eng", page_label="PE On-Call", max_level=2
    ),
}

PD_SUMMARY_MAX_LENGTH = 1024

AUTO_INVITE_ALL_SERVICES = "*"


@dataclass
class ChannelSetupContext:
    """Primitive-arg context shared by normal and fallback incident channel setup."""

    channel_id: str
    channel_name: str
    title: str
    severity: str
    is_private: bool
    skip_paging: bool = False
    captain_slack_id: str | None = None
    captain_name: str | None = None
    reporter_slack_id: str | None = None
    description: str | None = None
    incident_url: str | None = None
    incident_number: str | None = None
    topic: str | None = None
    alert_url: str | None = None
    affected_services: list[str] = field(default_factory=list)
    force_status_channel: bool = False


def get_auto_invite_ids(affected_services: list[str]) -> list[str]:
    """Return the Slack user IDs that SLACK["AUTO_INVITE"] maps to these services.

    Service keys match tag names case-insensitively, and "*" matches every incident.
    """
    matching_keys = {AUTO_INVITE_ALL_SERVICES, *(s.lower() for s in affected_services)}
    ids: list[str] = []
    for service, user_ids in settings.SLACK.get("AUTO_INVITE", {}).items():
        if service.lower() not in matching_keys:
            continue
        for uid in user_ids:
            if uid not in ids:
                ids.append(uid)
    return ids


def page_for_channel(
    severity: str,
    dedup_prefix: str,
    title: str,
    slack_service: SlackService,
    *,
    links: list[dict[str, str]] | None = None,
    channel_id: str | None = None,
    is_private: bool = False,
    skip_paging: bool = False,
) -> set[str]:
    """Trigger PD pages for pageable severities. No DB access.

    Returns the set of policy names that were successfully paged.
    """
    paged: set[str] = set()

    if is_private or skip_paging or severity not in HIGH_SEVERITIES:
        return paged

    pd_config = settings.PAGERDUTY
    if not pd_config:
        return paged

    escalation_policies = pd_config.get("ESCALATION_POLICIES", {})

    pd_service = None

    for policy_name, policy_info in PAGING_POLICIES.items():
        policy = escalation_policies.get(policy_name)
        if not policy:
            logger.info(f"No {policy_name} escalation policy configured, skipping page")
            continue

        integration_key = policy.get("integration_key")
        if not integration_key:
            logger.info(
                f"No integration_key for {policy_name} escalation policy, skipping page"
            )
            continue

        if pd_service is None:
            try:
                pd_service = PagerDutyService()
            except Exception:
                logger.exception("Failed to initialize PagerDutyService")
                return paged

        dedup_key = f"firetower-{dedup_prefix}-{policy_name}"
        page_label = policy_info.page_label
        summary = f"[{page_label}] [{severity}] {dedup_prefix}: {title}"
        summary = summary[:PD_SUMMARY_MAX_LENGTH]

        try:
            success = pd_service.trigger_incident(
                summary, dedup_key, integration_key, links=links or []
            )
            if success:
                paged.add(policy_name)
            elif channel_id:
                slack_service.post_message(
                    channel_id,
                    f":warning: Failed to page {page_label} via PagerDuty. Please manually escalate if needed.",
                )
        except Exception:
            logger.exception(f"Failed to page {policy_name} for {dedup_prefix}")

    return paged


def _page_if_needed(
    incident: Incident,
    channel_id: str | None = None,
    *,
    skip_paging: bool = False,
) -> set[str]:
    links: list[dict[str, str]] = [
        {"href": _build_incident_url(incident), "text": "View in Firetower"}
    ]
    if channel_id:
        links.append(
            {
                "href": _slack_service.build_channel_url(channel_id),
                "text": "Slack Channel",
            }
        )
    return page_for_channel(
        incident.severity,
        incident.incident_number,
        incident.title,
        _slack_service,
        links=links,
        channel_id=channel_id,
        is_private=incident.is_private,
        skip_paging=skip_paging,
    )


def resolve_pages_for_incident(incident: Incident) -> None:
    """Resolve any PagerDuty pages Firetower triggered for this incident.

    The dedup key is deterministically rebuilt from incident_number + policy
    name, matching what page_for_channel sent at trigger time on the normal
    path, so no PD lookup or stored alert id is needed. Resolving a policy that
    never paged (or was already resolved) is a harmless 202 no-op, so we resolve
    every configured policy unconditionally.

    Intentionally NOT gated on is_private or severity, unlike the trigger path
    (page_for_channel). An incident can be paged while it is public and P0/P1
    and then have its visibility or severity changed before it is mitigated;
    gating resolve on the *current* is_private/severity would leave those
    already-fired pages open. Resolving unconditionally costs at most a couple
    of dead 202 no-op calls for incidents that never paged, which we accept in
    exchange for never missing a real page.

    Known gap: pages fired on the degraded fallback path use the Slack channel
    name as the dedup prefix (not the incident number), so they are not matched
    here. Those are cleaned up manually.
    """
    pd_config = settings.PAGERDUTY
    if not pd_config:
        return

    escalation_policies = pd_config.get("ESCALATION_POLICIES", {})

    pd_service = None

    for policy_name in PAGING_POLICIES:
        policy = escalation_policies.get(policy_name)
        if not policy:
            continue

        integration_key = policy.get("integration_key")
        if not integration_key:
            continue

        if pd_service is None:
            try:
                pd_service = PagerDutyService()
            except Exception:
                logger.exception("Failed to initialize PagerDutyService for resolve")
                return

        dedup_key = f"firetower-{incident.incident_number}-{policy_name}"
        try:
            pd_service.resolve_incident(dedup_key, integration_key)
        except Exception:
            logger.exception(
                f"Failed to resolve {policy_name} page for {incident.incident_number}"
            )


def build_channel_name(incident: Incident) -> str:
    return incident.incident_number.lower()


SLACK_TOPIC_MAX_LENGTH = 250


def get_slack_user_id(user: User) -> str | None:
    profile = user.external_profiles.filter(type=ExternalProfileType.SLACK).first()
    return profile.external_id if profile else None


def build_channel_topic(incident: Incident, captain_slack_id: str | None = None) -> str:
    base_url = settings.FIRETOWER_BASE_URL
    incident_url = f"{base_url}/{incident.incident_number}"

    ic_part = ""
    if incident.captain:
        slack_id = (
            captain_slack_id
            if captain_slack_id is not None
            else get_slack_user_id(incident.captain)
        )
        if slack_id:
            ic_part = f" | IC: <@{slack_id}>"
        else:
            captain_name = incident.captain.get_full_name() or incident.captain.username
            ic_part = f" | IC: {escape_slack_text(captain_name)}"

    prefix = f"[{incident.severity}] "
    suffix = ic_part
    # Link text: "INC-2000 title"
    link_label_prefix = f"{incident.incident_number} "
    link_overhead = len(f"<{incident_url}|{link_label_prefix}>")
    max_title_len = max(
        SLACK_TOPIC_MAX_LENGTH - len(prefix) - len(suffix) - link_overhead, 0
    )
    title = escape_slack_text(incident.title)
    if len(title) > max_title_len:
        title = (title[: max_title_len - 1] + "\u2026") if max_title_len > 0 else ""
    topic = f"{prefix}<{incident_url}|{link_label_prefix}{title}>{suffix}"
    return topic[:SLACK_TOPIC_MAX_LENGTH]


def _build_incident_url(incident: Incident) -> str:
    return f"{settings.FIRETOWER_BASE_URL}/{incident.incident_number}"


def _get_channel_id(incident: Incident) -> str | None:
    slack_link = incident.external_links.filter(type=ExternalLinkType.SLACK).first()
    if not slack_link:
        return None
    return _slack_service.parse_channel_id_from_url(slack_link.url)


def _get_status_channel_id(incident: Incident) -> str | None:
    slack_link = incident.external_links.filter(
        type=ExternalLinkType.SLACK_STATUS
    ).first()
    if not slack_link:
        return None
    return _slack_service.parse_channel_id_from_url(slack_link.url)


def _set_topic_on_all_channels(incident: Incident, topic: str) -> None:
    channel_ids: list[str] = []
    try:
        channel_id = _get_channel_id(incident)
        if channel_id:
            channel_ids.append(channel_id)
    except Exception:
        logger.exception(f"Failed to get channel id for incident {incident.id}")
    try:
        status_channel_id = _get_status_channel_id(incident)
        if status_channel_id:
            channel_ids.append(status_channel_id)
    except Exception:
        logger.exception(f"Failed to get status channel id for incident {incident.id}")
    if channel_ids:
        _slack_service.set_all_channel_topics(channel_ids, topic)


def _invite_user_to_channel(
    channel_id: str, user: User, slack_user_id: str | None = None
) -> None:
    try:
        if slack_user_id is None:
            profile = user.external_profiles.filter(
                type=ExternalProfileType.SLACK
            ).first()
            slack_user_id = profile.external_id if profile else None
        if slack_user_id:
            _slack_service.invite_to_channel(channel_id, [slack_user_id])
    except Exception:
        logger.exception(f"Failed to invite user {user.id} to channel {channel_id}")


def _oncall_role_label(
    policy_name: str, policy_label: str, escalation_level: int | None
) -> str:
    if policy_name == "IMOC":
        return policy_label
    if escalation_level == 1:
        return f"{policy_label} (Primary)"
    if escalation_level == 2:
        return f"{policy_label} (Secondary)"
    if escalation_level is not None:
        return f"{policy_label} (Level {escalation_level})"
    return policy_label


def _invite_oncall_to_channel(
    severity: str,
    channel_id: str,
    slack_service: SlackService,
    *,
    is_private: bool = False,
    skip_paging: bool = False,
    paged_policies: set[str] | None = None,
) -> None:
    """Invite on-call users to a channel. No DB access."""
    if is_private or skip_paging or severity not in HIGH_SEVERITIES:
        return

    pd_config = settings.PAGERDUTY
    if not pd_config:
        return

    api_token = pd_config.get("API_TOKEN")
    if not api_token:
        logger.info("No PagerDuty API token configured, skipping oncall invite")
        return

    escalation_policies = pd_config.get("ESCALATION_POLICIES", {})

    pd_service = None
    role_entries: list[tuple[int, int, str]] = []
    users_to_invite: list[tuple[str, str]] = []

    for policy_index, (policy_name, policy_info) in enumerate(PAGING_POLICIES.items()):
        policy_label = policy_info.label
        max_level = policy_info.max_level
        policy = escalation_policies.get(policy_name)
        if not policy:
            logger.info(
                f"No {policy_name} escalation policy configured, skipping oncall invite"
            )
            continue

        policy_id = policy.get("id")
        if not policy_id:
            logger.info(
                f"No id for {policy_name} escalation policy, skipping oncall invite"
            )
            continue

        if pd_service is None:
            try:
                pd_service = PagerDutyService()
            except Exception:
                logger.exception(
                    "Failed to initialize PagerDutyService for oncall invite"
                )
                return

        try:
            oncall_users = pd_service.get_oncall_users(policy_id)
        except Exception:
            logger.exception(
                f"Failed to fetch oncall users from {policy_name} for channel {channel_id}"
            )
            continue

        oncall_users.sort(key=lambda u: u.get("escalation_level") or 999)
        seen_emails: set[str] = set()
        for oncall_user in oncall_users:
            email = oncall_user.get("email")
            escalation_level: int | None = oncall_user.get("escalation_level")
            if escalation_level is not None and escalation_level > max_level:
                continue
            if not email or email in seen_emails:
                continue
            seen_emails.add(email)
            try:
                slack_profile = slack_service.get_user_profile_by_email(email)
            except Exception:
                logger.exception(f"Failed to look up Slack user for {email}")
                continue

            if not slack_profile or not slack_profile.get("slack_user_id"):
                logger.info(f"Could not find Slack user for oncall email {email}")
                continue

            slack_user_id = slack_profile["slack_user_id"]

            label = _oncall_role_label(policy_name, policy_label, escalation_level)
            paged_suffix = (
                " (paged)"
                if paged_policies
                and policy_name in paged_policies
                and escalation_level == 1
                else ""
            )
            sort_level = escalation_level if escalation_level is not None else 999
            role_entries.append(
                (
                    policy_index,
                    sort_level,
                    f"{label}: <@{slack_user_id}>{paged_suffix}",
                )
            )
            users_to_invite.append((slack_user_id, email))

    if users_to_invite:
        invite_ids = [slack_user_id for slack_user_id, _ in users_to_invite]
        try:
            slack_service.invite_to_channel(channel_id, invite_ids)
        except Exception:
            logger.exception(f"Failed to invite oncall users to channel {channel_id}")

    if role_entries:
        role_entries.sort(key=lambda entry: (entry[0], entry[1]))
        message = "\n".join(line for _, _, line in role_entries)
        try:
            slack_service.post_message(channel_id, message)
        except Exception:
            logger.exception(
                f"Failed to post oncall role message in channel {channel_id}"
            )


def _invite_oncall_users(
    incident: Incident,
    channel_id: str,
    paged_policies: set[str] | None = None,
) -> None:
    _invite_oncall_to_channel(
        incident.severity,
        channel_id,
        _slack_service,
        is_private=incident.is_private,
        paged_policies=paged_policies,
    )


def _save_status_channel_link(incident: Incident, status_channel_id: str) -> None:
    url = _slack_service.build_channel_url(status_channel_id)
    ExternalLink.objects.update_or_create(
        incident=incident,
        type=ExternalLinkType.SLACK_STATUS,
        defaults={"url": url},
    )


def _create_status_channel_for_context(
    ctx: ChannelSetupContext,
    slack_service: SlackService,
) -> str | None:
    """Create a companion status channel. No DB access.

    Returns the status channel ID if created, None otherwise.
    """
    auto_create = not ctx.is_private and ctx.severity in HIGH_SEVERITIES
    if not auto_create and not ctx.force_status_channel:
        return None

    status_channel_name = f"{ctx.channel_name}-status"
    try:
        status_channel_id = slack_service.create_channel(
            status_channel_name, is_private=ctx.is_private
        )
    except Exception:
        logger.exception(f"Failed to create status channel {status_channel_name}")
        return None

    if not status_channel_id:
        logger.info(
            f"Status channel {status_channel_name} already exists or could not be created"
        )
        return None

    if ctx.topic:
        try:
            slack_service.set_channel_topic(status_channel_id, ctx.topic)
        except Exception:
            logger.exception(
                f"Failed to set topic on status channel {status_channel_name}"
            )

    label = ctx.incident_number or ctx.channel_name
    message_lines = [f"This is the status channel for *{label}*."]
    if ctx.incident_url and ctx.incident_number:
        message_lines.append(
            f"For detailed incident information, see "
            f"<{ctx.incident_url}|{ctx.incident_number} in Firetower>."
        )
    message_lines.append(
        f"For incident response coordination, join <#{ctx.channel_id}>."
    )
    try:
        slack_service.post_message(status_channel_id, "\n".join(message_lines))
    except Exception:
        logger.exception(
            f"Failed to post initial message in status channel {status_channel_name}"
        )

    users_to_invite: list[str] = []
    if ctx.captain_slack_id:
        users_to_invite.append(ctx.captain_slack_id)
    if ctx.reporter_slack_id and ctx.reporter_slack_id not in users_to_invite:
        users_to_invite.append(ctx.reporter_slack_id)

    if not ctx.is_private:
        for uid in get_auto_invite_ids(ctx.affected_services):
            if uid not in users_to_invite:
                users_to_invite.append(uid)

    if users_to_invite:
        try:
            slack_service.invite_to_channel(status_channel_id, users_to_invite)
        except Exception:
            logger.exception(
                f"Failed to invite users to status channel {status_channel_name}"
            )

    try:
        slack_service.post_message(
            ctx.channel_id,
            f"<#{status_channel_id}> has been created for status updates.",
        )
    except Exception:
        logger.exception(f"Failed to post status channel link in {ctx.channel_name}")

    return status_channel_id


def _create_status_channel(
    incident: Incident, main_channel_id: str, *, force: bool = False
) -> None:
    captain_slack_id = get_slack_user_id(incident.captain) if incident.captain else None
    reporter_slack_id = (
        get_slack_user_id(incident.reporter) if incident.reporter else None
    )
    ctx = ChannelSetupContext(
        channel_id=main_channel_id,
        channel_name=incident.incident_number.lower(),
        title=incident.title,
        severity=incident.severity,
        is_private=incident.is_private,
        captain_slack_id=captain_slack_id,
        reporter_slack_id=reporter_slack_id,
        incident_url=_build_incident_url(incident),
        incident_number=incident.incident_number,
        topic=build_channel_topic(incident, captain_slack_id),
        affected_services=incident.affected_service_tag_names,
        force_status_channel=force,
    )
    status_channel_id = _create_status_channel_for_context(ctx, _slack_service)
    if status_channel_id:
        _save_status_channel_link(incident, status_channel_id)


def _do_create_datadog_notebook(
    channel_name: str,
    title: str,
) -> str | None:
    """Create a Datadog notebook via the API.

    Returns the notebook URL on success, None otherwise.
    """
    service = DatadogService()
    if not service.configured:
        logger.info(
            "DatadogService not configured, skipping notebook for %s", channel_name
        )
        return None

    notebook_url = service.create_notebook(channel_name, title)
    if not notebook_url:
        logger.info("Datadog notebook creation returned no URL for %s", channel_name)
        return None

    return notebook_url


def _notify_datadog_notebook(
    channel_id: str,
    notebook_url: str,
    channel_name: str,
    slack_service: SlackService,
) -> None:
    """Post bookmark and message for a created Datadog notebook."""
    try:
        slack_service.add_bookmark(channel_id, "Datadog Notebook", notebook_url)
    except Exception:
        logger.exception(f"Failed to add Datadog bookmark for {channel_name}")
    try:
        slack_service.post_message(
            channel_id,
            f"Datadog notebook created: {notebook_url}",
        )
    except Exception:
        logger.exception(f"Failed to post Datadog notebook message for {channel_name}")


def _create_datadog_notebook(incident: Incident, channel_id: str) -> None:
    try:
        if incident.is_private:
            logger.info(f"Skipping Datadog notebook for private incident {incident.id}")
            try:
                _slack_service.post_message(
                    channel_id,
                    "Datadog notebook creation skipped due to private incident.",
                )
            except Exception:
                logger.exception(
                    f"Failed to post Datadog skip message for incident {incident.id}"
                )
            return

        notebook_url: str | None = None
        with transaction.atomic():
            # Hold the row lock across the Datadog API call so concurrent runs
            # serialize and only one notebook is created. A placeholder row is
            # inserted up front so select_for_update has something to lock.
            # Trade-off: a stuck Datadog API blocks DB writers on this row
            # until REQUEST_TIMEOUT_SECONDS.
            link, created = ExternalLink.objects.select_for_update().get_or_create(
                incident=incident,
                type=ExternalLinkType.DATADOG,
                defaults={"url": ""},
            )
            if not created and link.url:
                logger.info(
                    f"Incident {incident.id} already has a Datadog notebook, skipping"
                )
                return

            notebook_url = _do_create_datadog_notebook(
                incident.incident_number,
                incident.title,
            )
            if not notebook_url:
                link.delete()
                return

            link.url = notebook_url
            link.save(update_fields=["url"])

        _notify_datadog_notebook(
            channel_id, notebook_url, incident.incident_number, _slack_service
        )
    except Exception:
        logger.exception(
            f"Failed to create Datadog notebook for incident {incident.id}"
        )


def _do_create_troubleshooting_doc(
    channel_name: str,
    incident_url: str | None,
) -> dict | None:
    """Create a Notion troubleshooting page via the API.

    Returns the Notion page dict on success, None otherwise.
    """
    if not NotionService.is_troubleshooting_configured():
        logger.info(
            "Notion troubleshooting not configured, skipping for %s", channel_name
        )
        return None

    notion = NotionService.for_troubleshooting()
    if not notion:
        logger.warning(
            "NotionService.for_troubleshooting() returned None for %s", channel_name
        )
        return None

    page = notion.create_troubleshooting_page(channel_name, incident_url)
    if not page or not page.get("url"):
        logger.error(
            "Troubleshooting doc creation returned no URL for %s", channel_name
        )
        return None

    return page


def _notify_troubleshooting_doc(
    channel_id: str,
    page_url: str,
    channel_name: str,
    slack_service: SlackService,
) -> None:
    """Post bookmark and message for a created troubleshooting doc."""
    try:
        slack_service.add_bookmark(channel_id, "Troubleshooting Doc", page_url)
    except Exception:
        logger.exception(
            "Failed to add troubleshooting doc bookmark for %s", channel_name
        )
    try:
        slack_service.post_message(
            channel_id,
            f"A <{page_url}|Clinical Troubleshooting document> has been created. "
            "Please use this to keep track of Symptoms, Hypothesis, and Actions "
            "as you're investigating this incident.",
        )
    except Exception:
        logger.exception(
            "Failed to post troubleshooting doc message for %s", channel_name
        )


def _create_troubleshooting_doc(incident: Incident, channel_id: str) -> None:
    try:
        if incident.is_private:
            logger.info(
                "Skipping troubleshooting doc for private incident %s", incident.id
            )
            try:
                _slack_service.post_message(
                    channel_id,
                    "Troubleshooting doc creation skipped due to private incident.",
                )
            except Exception:
                logger.exception(
                    "Failed to post troubleshooting skip message for incident %s",
                    incident.id,
                )
            return

        with transaction.atomic():
            link, created = ExternalLink.objects.select_for_update().get_or_create(
                incident=incident,
                type=ExternalLinkType.NOTION_TROUBLESHOOTING,
                defaults={"url": ""},
            )
            if not created:
                if link.url:
                    logger.info(
                        "Incident %s already has a troubleshooting doc, skipping",
                        incident.id,
                    )
                else:
                    logger.info(
                        "Incident %s troubleshooting doc creation already in progress, skipping",
                        incident.id,
                    )
                return

        # Notion API calls happen outside the transaction to avoid holding the
        # SELECT FOR UPDATE lock while making slow external requests.
        incident_url = _build_incident_url(incident)
        page = _do_create_troubleshooting_doc(incident.incident_number, incident_url)
        if not page:
            ExternalLink.objects.filter(
                incident=incident,
                type=ExternalLinkType.NOTION_TROUBLESHOOTING,
                url="",
            ).delete()
            return

        with transaction.atomic():
            link = ExternalLink.objects.select_for_update().get(
                incident=incident,
                type=ExternalLinkType.NOTION_TROUBLESHOOTING,
            )
            if link.url:
                logger.warning(
                    "Race condition: concurrent call already created troubleshooting doc for %s",
                    incident.incident_number,
                )
                return
            link.url = page["url"]
            link.save(update_fields=["url"])

        _notify_troubleshooting_doc(
            channel_id, page["url"], incident.incident_number, _slack_service
        )
    except Exception:
        logger.exception(
            "Failed to create troubleshooting doc for incident %s", incident.id
        )
        ExternalLink.objects.filter(
            incident=incident,
            type=ExternalLinkType.NOTION_TROUBLESHOOTING,
            url="",
        ).delete()


def ping_triage_bot(ctx: ChannelSetupContext, slack_service: SlackService) -> None:
    """Invite and mention the triage bot with the alert URL.

    Callers should run this after all other channel posts so the triage bot
    message is the last thing in the channel and easy to discover.
    """
    triage_bot_user_id = settings.SLACK.get("TRIAGE_BOT_USER_ID", "")
    triage_bot_prompt = settings.SLACK.get("TRIAGE_BOT_PROMPT", "")
    if not (
        not ctx.is_private
        and ctx.alert_url
        and triage_bot_user_id
        and triage_bot_prompt
    ):
        return

    # Always invite the triage bot, if it's already a member this is a no op
    try:
        slack_service.invite_to_channel(ctx.channel_id, [triage_bot_user_id])
    except Exception:
        logger.exception(f"Failed to invite triage bot to {ctx.channel_name}")

    try:
        prompt = triage_bot_prompt.format_map(defaultdict(str, alert_url=ctx.alert_url))
        slack_service.post_message(
            ctx.channel_id,
            f"<@{triage_bot_user_id}> {prompt}",
        )
    except Exception:
        logger.exception(f"Failed to post triage bot message in {ctx.channel_name}")


def decorate_incident_channel(
    ctx: ChannelSetupContext,
    slack_service: SlackService,
    *,
    skip_datadog: bool = False,
    skip_notion: bool = False,
    paged_policies: set[str] | None = None,
) -> str | None:
    """
    Shared channel setup called by both the normal and fallback creation paths.

    When adding a new channel decoration step, add it here so both paths get it.
    The normal path passes skip_datadog=True and skip_notion=True because it
    handles those with DB-dedup logic before calling this function.
    """
    guide_message = settings.SLACK.get("INCIDENT_GUIDE_MESSAGE", "")
    if guide_message:
        try:
            slack_service.post_message(ctx.channel_id, guide_message)
        except Exception:
            logger.exception(f"Failed to post guide message in {ctx.channel_name}")

    if not skip_datadog:
        if ctx.is_private:
            try:
                slack_service.post_message(
                    ctx.channel_id,
                    "Datadog notebook creation skipped due to private incident.",
                )
            except Exception:
                logger.exception(
                    f"Failed to post Datadog skip message in {ctx.channel_name}"
                )
        else:
            try:
                notebook_url = _do_create_datadog_notebook(ctx.channel_name, ctx.title)
                if notebook_url:
                    _notify_datadog_notebook(
                        ctx.channel_id, notebook_url, ctx.channel_name, slack_service
                    )
            except Exception:
                logger.exception(
                    f"Failed to create Datadog notebook for {ctx.channel_name}"
                )

    if not skip_notion:
        if ctx.is_private:
            try:
                slack_service.post_message(
                    ctx.channel_id,
                    "Troubleshooting doc creation skipped due to private incident.",
                )
            except Exception:
                logger.exception(
                    f"Failed to post troubleshooting skip message in {ctx.channel_name}"
                )
        else:
            try:
                page = _do_create_troubleshooting_doc(
                    ctx.channel_name, ctx.incident_url
                )
                if page:
                    _notify_troubleshooting_doc(
                        ctx.channel_id,
                        page["url"],
                        ctx.channel_name,
                        slack_service,
                    )
            except Exception:
                logger.exception(
                    f"Failed to create troubleshooting doc for {ctx.channel_name}"
                )

    if ctx.captain_slack_id:
        try:
            slack_service.post_message(
                ctx.channel_id,
                f"Incident Captain: <@{ctx.captain_slack_id}>",
            )
        except Exception:
            logger.exception(f"Failed to post IC mention in {ctx.channel_name}")
    elif ctx.captain_name:
        try:
            slack_service.post_message(
                ctx.channel_id,
                f"Incident Captain: {escape_slack_text(ctx.captain_name)}",
            )
        except Exception:
            logger.exception(f"Failed to post IC mention in {ctx.channel_name}")

    if ctx.description:
        try:
            slack_service.post_message(
                ctx.channel_id,
                f"*Incident Description:*\n{escape_slack_text(ctx.description)}",
            )
        except Exception:
            logger.exception(f"Failed to post description in {ctx.channel_name}")

    ids_to_invite: list[str] = []
    if ctx.captain_slack_id:
        ids_to_invite.append(ctx.captain_slack_id)
    if ctx.reporter_slack_id and ctx.reporter_slack_id not in ids_to_invite:
        ids_to_invite.append(ctx.reporter_slack_id)
    if not ctx.is_private:
        for uid in get_auto_invite_ids(ctx.affected_services):
            if uid not in ids_to_invite:
                ids_to_invite.append(uid)
    if ids_to_invite:
        try:
            slack_service.invite_to_channel(ctx.channel_id, ids_to_invite)
        except Exception:
            logger.exception(f"Failed to invite users to {ctx.channel_name}")

    try:
        _invite_oncall_to_channel(
            ctx.severity,
            ctx.channel_id,
            slack_service,
            is_private=ctx.is_private,
            skip_paging=ctx.skip_paging,
            paged_policies=paged_policies,
        )
    except Exception:
        logger.exception(f"Failed to invite oncall users to {ctx.channel_name}")

    status_channel_id: str | None = None
    try:
        status_channel_id = _create_status_channel_for_context(ctx, slack_service)
    except Exception:
        logger.exception(f"Failed to create status channel for {ctx.channel_name}")

    feed_channel_id = settings.SLACK.get("INCIDENT_FEED_CHANNEL_ID", "")
    if feed_channel_id and not ctx.is_private:
        try:
            feed_message = f"A {ctx.severity} incident has been created"
            if ctx.reporter_slack_id:
                feed_message = f"{feed_message} by <@{ctx.reporter_slack_id}>"

            if ctx.incident_url and ctx.incident_number:
                title = (
                    f"<{ctx.incident_url}|{ctx.incident_number} "
                    f"{escape_slack_text(ctx.title)}>"
                )
            else:
                feed_message = f"{feed_message} (degraded mode)"
                title = escape_slack_text(ctx.title)

            feed_message = (
                f"{feed_message}.\n"
                f"{title}"
                f"\n\nFor those involved, please join <#{ctx.channel_id}>"
            )
            slack_service.post_message(feed_channel_id, feed_message)
        except Exception:
            logger.exception(f"Failed to post to feed channel for {ctx.channel_name}")

    return status_channel_id


def _resolve_linear_user_id(
    user: User | None, linear_service: LinearService
) -> str | None:
    if not user:
        return None
    profile = ExternalProfile.objects.filter(
        user=user, type=ExternalProfileType.LINEAR
    ).first()
    if profile:
        return profile.external_id
    linear_user = linear_service.get_user_by_email(user.email)
    if not linear_user:
        return None
    ExternalProfile.objects.get_or_create(
        user=user,
        type=ExternalProfileType.LINEAR,
        defaults={"external_id": linear_user["id"]},
    )
    return linear_user["id"]


def _linear_issue_title(incident: Incident, sync_identifiers: bool = False) -> str:
    if incident.is_private:
        if sync_identifiers:
            return "Private Incident"
        return f"[{incident.incident_number}] Private Incident"
    if sync_identifiers:
        return incident.title
    return f"[{incident.incident_number}] {incident.title}"


def _sync_notion_metadata(incident: Incident) -> None:
    if incident.is_private or not NotionService.is_configured():
        return
    try:
        notion_link = incident.external_links.filter(
            type=ExternalLinkType.NOTION
        ).first()
        if not notion_link or not notion_link.url:
            return
        page_id = extract_notion_page_id(notion_link.url)
        if not page_id:
            logger.warning(
                "Could not parse Notion page ID for incident %s", incident.id
            )
            return
        notion = NotionService.from_settings()
        if notion:
            notion.update_postmortem_page(
                page_id=page_id,
                incident_number=incident.incident_number,
                incident_title=incident.title,
                incident_url=_build_incident_url(incident),
                incident_date=incident.created_at,
                severity=incident.severity,
                captain_email=incident.captain.email if incident.captain else None,
            )
    except Exception:
        logger.exception("Failed to sync Notion metadata for incident %s", incident.id)


def _sync_linear_title(incident: Incident) -> None:
    if not settings.LINEAR or not incident.linear_parent_issue_id:
        return
    sync_identifiers = settings.LINEAR.get("SYNC_IDENTIFIERS", False)
    try:
        linear_service = _get_linear_service()
        linear_service.update_issue(
            incident.linear_parent_issue_id,
            title=_linear_issue_title(incident, sync_identifiers=sync_identifiers),
        )
    except Exception:
        logger.exception(
            f"Failed to update Linear issue title for incident {incident.id}"
        )


def _sync_linear_assignee(incident: Incident) -> None:
    if not settings.LINEAR or not incident.linear_parent_issue_id:
        return
    try:
        linear_service = _get_linear_service()
        captain_linear_id = _resolve_linear_user_id(incident.captain, linear_service)
        linear_service.update_issue(
            incident.linear_parent_issue_id, assignee_id=captain_linear_id
        )
    except Exception:
        logger.exception(
            f"Failed to update Linear issue assignee for incident {incident.id}"
        )


def _sync_linear_priority(incident: Incident) -> None:
    if not settings.LINEAR or not incident.linear_parent_issue_id:
        return
    try:
        _get_linear_service().update_issue(
            incident.linear_parent_issue_id,
            priority=LINEAR_PRIORITY_BY_SEVERITY[incident.severity],
        )
    except Exception:
        logger.exception(
            f"Failed to update Linear issue priority for incident {incident.id}"
        )


LINEAR_PARENT_DESCRIPTION = (
    "Add action items as sub-issues (child issues) of this ticket to have "
    "them tracked by Firetower. "
    "Do not update title, status or captain here; use Firetower for those.\n\n"
    "This ticket's status mirrors the associated Firetower incident and is "
    "independent of its action items. "
    "If you have questions, please reach out to #team-sre."
)


MAX_CLAIM_ATTEMPTS = 5


def claim_linear_issue(
    linear_service: LinearService,
    incident: Incident,
    team_id: str,
    project_id: str | None,
) -> dict[str, Any] | None:
    identifier = incident.incident_number

    for _ in range(MAX_CLAIM_ATTEMPTS):
        issue = linear_service.get_issue(identifier)
        if issue:
            return issue
        # Created issue may get a different identifier; discard it and retry lookup
        result = linear_service.create_issue("Placeholder", "", team_id, project_id)
        if not result:
            logger.warning(
                f"Failed to create placeholder Linear issue for {identifier}"
            )
            return None

    return None


def populate_linear_parent(
    incident: Incident, url: str, *, channel_id: str | None = None
) -> None:
    """Populate a pre-claimed / adopted Linear parent issue.

    ``incident.linear_parent_issue_id`` is an already-verified match for the
    incident number, so this updates it directly by uuid via the default
    LinearService (outside the allocation lock) and never looks the issue up by
    identifier — so it can never clobber a moved/aliased issue. Every Linear
    call is best-effort and non-fatal.
    """
    ExternalLink.objects.update_or_create(
        incident=incident,
        type=ExternalLinkType.LINEAR,
        defaults={"url": url},
    )

    linear_config = settings.LINEAR
    uuid = incident.linear_parent_issue_id
    if not linear_config or not uuid:
        return

    linear_service = _get_linear_service()

    try:
        state_id = get_linear_parent_issue_state_id(incident, linear_service)
        captain_linear_id = _resolve_linear_user_id(incident.captain, linear_service)
        linear_service.update_issue(
            uuid,
            title=_linear_issue_title(incident, sync_identifiers=True),
            description=LINEAR_PARENT_DESCRIPTION,
            state_id=state_id,
            assignee_id=captain_linear_id,
            priority=LINEAR_PRIORITY_BY_SEVERITY[incident.severity],
        )
    except Exception:
        logger.exception(
            f"Failed to update adopted Linear issue for incident {incident.id}"
        )

    try:
        incident_url = _build_incident_url(incident)
        linear_service.create_attachment(
            uuid, incident_url, f"Firetower: {incident.incident_number}"
        )
    except Exception:
        logger.exception(
            f"Failed to create Linear attachment for incident {incident.id}"
        )

    if channel_id and url:
        try:
            _slack_service.add_bookmark(channel_id, "Linear Issue", url)
        except Exception:
            logger.exception(
                f"Failed to add Linear bookmark for incident {incident.id}"
            )


def create_linear_parent_issue(
    incident: Incident, *, channel_id: str | None = None
) -> None:
    # Adopt-on-create: the allocator already claimed/created a matching Linear
    # parent whose uuid is on the incident. Populate it directly by uuid (no
    # lookup by identifier, so it can never clobber a moved/aliased issue) and
    # skip the legacy claim/create path entirely.
    #
    # This only applies when the incident actually has a parent uuid. New
    # incidents always do under the flag (the allocator sets it before this
    # hook runs). The one flag-on caller that arrives WITHOUT a uuid is the
    # backfill in sync_action_items_from_linear (incidents predating Linear
    # integration); those fall through to the legacy claim path below, which
    # claims their existing INC-N placeholder. That is safe because every such
    # parentless incident has a clean, correctly-identified INC-N Placeholder
    # (never moved), so the claim resolves to the right issue.
    if adopt_on_create_enabled() and incident.linear_parent_issue_id:
        identity = getattr(incident, "_allocated_identity", None)
        url = identity.linear_url if identity is not None else None
        if not url:
            try:
                issue = _get_linear_service().get_issue(incident.linear_parent_issue_id)
                url = issue.get("url") if issue else None
            except Exception:
                logger.exception(
                    f"Failed to resolve Linear url for incident {incident.id}"
                )
                url = None
        if url:
            populate_linear_parent(incident, url, channel_id=channel_id)
        return

    linear_config = settings.LINEAR
    if not linear_config:
        return
    team_id = str(linear_config.get("TEAM_ID", ""))
    if not team_id:
        return

    linear_link, created = ExternalLink.objects.get_or_create(
        incident=incident,
        type=ExternalLinkType.LINEAR,
        defaults={"url": ""},
    )
    if not created and incident.linear_parent_issue_id:
        logger.info(f"Incident {incident.id} already has a Linear link, skipping")
        return

    try:
        linear_service = _get_linear_service()
        project_id = str(linear_config.get("PROJECT_ID", "")) or None
        sync_identifiers = linear_config.get("SYNC_IDENTIFIERS", False)
        title = _linear_issue_title(incident, sync_identifiers=sync_identifiers)

        captain_linear_id = _resolve_linear_user_id(incident.captain, linear_service)

        if sync_identifiers:
            issue = claim_linear_issue(linear_service, incident, team_id, project_id)
            if not issue:
                linear_link.delete()
                logger.warning(
                    f"Failed to claim Linear issue for incident {incident.id}"
                )
                return

            state_id = get_linear_parent_issue_state_id(incident, linear_service)
            if not linear_service.update_issue(
                issue["id"],
                title=title,
                description=LINEAR_PARENT_DESCRIPTION,
                state_id=state_id,
                assignee_id=captain_linear_id,
                priority=LINEAR_PRIORITY_BY_SEVERITY[incident.severity],
            ):
                linear_link.delete()
                logger.warning(
                    f"Failed to update claimed Linear issue for incident {incident.id}"
                )
                return
        else:
            state_id = get_linear_parent_issue_state_id(incident, linear_service)
            issue = linear_service.create_issue(
                title,
                LINEAR_PARENT_DESCRIPTION,
                team_id,
                project_id,
                state_id=state_id,
                assignee_id=captain_linear_id,
                priority=LINEAR_PRIORITY_BY_SEVERITY[incident.severity],
            )
            if not issue:
                linear_link.delete()
                logger.warning(
                    f"Failed to create Linear issue for incident {incident.id}"
                )
                return

        linear_link.url = issue["url"]
        linear_link.save(update_fields=["url"])

        incident.linear_parent_issue_id = issue["id"]
        incident.save(update_fields=["linear_parent_issue_id"])
    except Exception:
        linear_link.delete()
        logger.exception(
            f"Failed to create Linear parent issue for incident {incident.id}"
        )
        return

    try:
        incident_url = _build_incident_url(incident)
        linear_service.create_attachment(
            issue["id"], incident_url, f"Firetower: {incident.incident_number}"
        )
    except Exception:
        logger.exception(
            f"Failed to create Linear attachment for incident {incident.id}"
        )

    if channel_id and linear_link.url:
        try:
            _slack_service.add_bookmark(channel_id, "Linear Issue", linear_link.url)
        except Exception:
            logger.exception(
                f"Failed to add Linear bookmark for incident {incident.id}"
            )


def _schedule_statuspage_reminder(
    incident: Incident,
    reference_time: datetime | None = None,
    allow_update: bool = False,
) -> None:
    if incident.is_private or incident.severity not in HIGH_SEVERITIES:
        return

    delay_minutes = get_statuspage_initial_reminder_delay_minutes()
    if delay_minutes is None:
        return

    if reference_time is None:
        reference_time = incident.created_at

    schedule_name = f"statuspage_reminder_{incident.id}"
    offset_minutes = max(0, delay_minutes - get_statuspage_warning_buffer_minutes())
    next_run = reference_time + timedelta(minutes=offset_minutes)
    defaults = {
        "func": "firetower.incidents.tasks.send_statuspage_reminder",
        "kwargs": f'{{"incident_id": {incident.id}, "scheduled_at": "{reference_time.isoformat()}"}}',
        "schedule_type": Schedule.ONCE,
        "next_run": next_run,
        "repeats": -1,
    }
    if allow_update:
        Schedule.objects.update_or_create(name=schedule_name, defaults=defaults)
    else:
        Schedule.objects.get_or_create(name=schedule_name, defaults=defaults)


def cancel_statuspage_followup_reminder(incident: Incident) -> None:
    Schedule.objects.filter(name=f"statuspage_followup_reminder_{incident.id}").delete()


def schedule_statuspage_followup_reminder(
    incident: Incident, *, reschedule_count: int = 0
) -> None:
    if (
        incident.is_private
        or incident.severity not in HIGH_SEVERITIES
        or incident.status != IncidentStatus.ACTIVE
    ):
        return

    delay_minutes = get_statuspage_followup_reminder_delay_minutes()
    if delay_minutes is None:
        return

    schedule_name = f"statuspage_followup_reminder_{incident.id}"
    now = timezone.now()
    offset_minutes = max(1, delay_minutes - get_statuspage_warning_buffer_minutes())
    Schedule.objects.update_or_create(
        name=schedule_name,
        defaults={
            "func": "firetower.incidents.tasks.send_statuspage_followup_reminder",
            "kwargs": (
                f'{{"incident_id": {incident.id},'
                f' "scheduled_at": "{now.isoformat()}",'
                f' "reschedule_count": {reschedule_count}}}'
            ),
            "schedule_type": Schedule.ONCE,
            "next_run": now + timedelta(minutes=offset_minutes),
            "repeats": -1,
        },
    )


def on_incident_created(
    incident: Incident,
    *,
    skip_paging: bool = False,
    alert_url: str = "",
    create_status_channel: bool = False,
) -> None:
    # Use get_or_create to atomically claim the ExternalLink row before calling
    # the Slack API.  If two concurrent requests both reach this point, only one
    # will get created=True; the other bails out without creating a second channel.
    slack_link = None
    created = False
    try:
        slack_link, created = ExternalLink.objects.get_or_create(
            incident=incident,
            type=ExternalLinkType.SLACK,
            defaults={"url": ""},
        )
    except Exception:
        logger.exception(
            f"Failed to get or create Slack ExternalLink for incident {incident.id}"
        )
    channel_id = None
    if not created and slack_link is not None:
        logger.info(
            f"Incident {incident.id} already has a Slack link, skipping channel creation"
        )
    elif created and slack_link is not None:
        try:
            channel_id = _slack_service.create_channel(
                build_channel_name(incident), is_private=incident.is_private
            )
            if not channel_id:
                slack_link.delete()
                logger.error(
                    f"Failed to create Slack channel for incident {incident.id}"
                )
            else:
                channel_url = _slack_service.build_channel_url(channel_id)
                slack_link.url = channel_url
                slack_link.save(update_fields=["url"])
        except Exception:
            slack_link.delete()
            channel_id = None
            logger.exception(
                f"Failed to create Slack channel for incident {incident.id}"
            )

    paged_policies: set[str] = set()
    try:
        paged_policies = _page_if_needed(
            incident, channel_id=channel_id, skip_paging=skip_paging
        )
    except Exception:
        logger.exception(f"Failed to page for incident {incident.id}")

    if channel_id:
        captain_slack_id = (
            get_slack_user_id(incident.captain) if incident.captain else None
        )

        try:
            _slack_service.set_channel_topic(
                channel_id, build_channel_topic(incident, captain_slack_id)
            )
        except Exception:
            logger.exception(f"Failed to set channel topic for incident {incident.id}")

        incident_url = _build_incident_url(incident)

        try:
            _slack_service.add_bookmark(channel_id, "Firetower Incident", incident_url)
        except Exception:
            logger.exception(f"Failed to add bookmark for incident {incident.id}")

        captain_name = None
        if incident.captain and not captain_slack_id:
            captain_name = incident.captain.get_full_name() or incident.captain.username

        reporter_slack_id = (
            get_slack_user_id(incident.reporter) if incident.reporter else None
        )

        ctx = ChannelSetupContext(
            channel_id=channel_id,
            channel_name=incident.incident_number.lower(),
            title=incident.title,
            severity=incident.severity,
            is_private=incident.is_private,
            skip_paging=skip_paging,
            captain_slack_id=captain_slack_id,
            captain_name=captain_name,
            reporter_slack_id=reporter_slack_id,
            description=incident.description,
            incident_url=incident_url,
            incident_number=incident.incident_number,
            topic=build_channel_topic(incident, captain_slack_id),
            alert_url=alert_url,
            affected_services=incident.affected_service_tag_names,
            force_status_channel=create_status_channel,
        )
        status_channel_id = decorate_incident_channel(
            ctx,
            _slack_service,
            skip_datadog=True,
            skip_notion=True,
            paged_policies=paged_policies,
        )
        if status_channel_id:
            _save_status_channel_link(incident, status_channel_id)

        # DB-dedup Datadog/Notion after shared decoration so the guide message
        # appears first in the channel.
        _create_datadog_notebook(incident, channel_id)
        _create_troubleshooting_doc(incident, channel_id)

        ping_triage_bot(ctx, _slack_service)

    try:
        create_linear_parent_issue(incident, channel_id=channel_id)
    except Exception:
        logger.exception(
            f"Failed to create Linear parent issue for incident {incident.id}"
        )

    try:
        _schedule_statuspage_reminder(incident)
    except Exception:
        logger.exception(
            f"Failed to schedule statuspage reminder for incident {incident.id}"
        )


def _create_outage_annotation_if_data_loss(incident: Incident) -> None:
    """On the close edge, mark a data-loss outage on Sentry charts.

    Data loss is read from the captain's impact-type tags, which are already
    required on every incident, so this needs no new field. Private incidents are
    skipped. The window is the incident's own started/mitigated milestones, with
    created_at and now as fallbacks.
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
    # Sentry rejects a range whose end is not after its start. Milestones can be
    # unset or out of order, so fall back to a window that ends now.
    if end <= start:
        end = timezone.now()
    if end <= start:
        return

    regions = incident.affected_region_tag_names
    tags = {"incident": incident.incident_number}
    if regions:
        tags["region"] = ", ".join(regions)
    statuspage_id = _statuspage_incident_id(incident)
    if statuspage_id:
        tags["statuspage_incident"] = statuspage_id

    display_regions = ", ".join(_format_region(r) for r in regions)
    where = f" in {display_regions}" if regions else ""
    service.create_outage_annotation(
        title=f"Sentry Outage{where}",
        description=(
            f"Sentry had an outage{where} that caused data loss during this window."
        ),
        start_timestamp=start,
        end_timestamp=end,
        tags=tags,
    )


def _format_region(region: str) -> str:
    """``us-east-1`` -> ``US EAST`` for human-facing text. A trailing numeric
    segment (the zone index) is dropped; the raw value stays in the region tag."""
    parts = region.split("-")
    if parts and parts[-1].isdigit():
        parts = parts[:-1]
    return " ".join(parts).upper()


def _statuspage_incident_id(incident: Incident) -> str | None:
    """The public status.sentry.io incident id, parsed from the incident's
    statuspage link (the last path segment of its /incidents/<id> URL)."""
    url = incident.external_links_dict.get("statuspage")
    if not url:
        return None
    return StatuspageService().extract_incident_id_from_url(url)


def on_status_changed(incident: Incident, old_status: str) -> None:
    channel_id: str | None = None
    try:
        channel_id = _get_channel_id(incident)
        if not channel_id:
            return

        incident_url = _build_incident_url(incident)
        _slack_service.post_message(
            channel_id,
            f"Incident status updated: {old_status} -> {incident.status}\n<{incident_url}|View in Firetower>",
        )
    except Exception:
        logger.exception(f"Error in on_status_changed for incident {incident.id}")

    if (
        incident.status
        in (IncidentStatus.MITIGATED, IncidentStatus.DONE, IncidentStatus.POSTMORTEM)
        and channel_id
    ):
        try:
            from firetower.slack_app.bolt import get_bolt_app  # noqa: PLC0415
            from firetower.slack_app.handlers.dumpslack import (  # noqa: PLC0415
                trigger_slack_dump_async,
            )

            trigger_slack_dump_async(get_bolt_app().client, channel_id, incident)
        except Exception:
            logger.exception(f"Failed to trigger slack dump for incident {incident.id}")


def on_severity_changed(incident: Incident, old_severity: str) -> None:
    try:
        channel_id = _get_channel_id(incident)
        if channel_id:
            try:
                topic = build_channel_topic(incident)
                _set_topic_on_all_channels(incident, topic)
            except Exception:
                logger.exception(
                    f"Failed to set channel topic for incident {incident.id}"
                )
            incident_url = _build_incident_url(incident)
            _slack_service.post_message(
                channel_id,
                f"Incident severity updated: {old_severity} -> {incident.severity}\n<{incident_url}|View in Firetower>",
            )
    except Exception:
        logger.exception(f"Error in on_severity_changed for incident {incident.id}")

    _sync_linear_priority(incident)

    if (
        old_severity not in HIGH_SEVERITIES
        and incident.severity in HIGH_SEVERITIES
        and incident.status in ACTIVE_STATUSES
    ):
        try:
            channel_id = _get_channel_id(incident)
        except Exception:
            logger.exception(f"Failed to get channel id for incident {incident.id}")
            channel_id = None

        paged_policies: set[str] = set()
        try:
            paged_policies = _page_if_needed(incident, channel_id=channel_id)
        except Exception:
            logger.exception(f"Failed to page for incident {incident.id}")

        if channel_id:
            try:
                _invite_oncall_users(
                    incident, channel_id, paged_policies=paged_policies
                )
            except Exception:
                logger.exception(
                    f"Failed to invite oncall users for incident {incident.id}"
                )

            try:
                _create_status_channel(incident, channel_id)
            except Exception:
                logger.exception(
                    f"Failed to create status channel for incident {incident.id}"
                )

        try:
            _schedule_statuspage_reminder(
                incident, reference_time=timezone.now(), allow_update=True
            )
        except Exception:
            logger.exception(
                f"Failed to schedule statuspage reminder for incident {incident.id}"
            )

        try:
            schedule_statuspage_followup_reminder(incident)
        except Exception:
            logger.exception(
                f"Failed to schedule statuspage followup reminder for incident {incident.id}"
            )


def on_title_changed(incident: Incident) -> None:
    try:
        channel_id = _get_channel_id(incident)
        if channel_id:
            topic = build_channel_topic(incident)
            _set_topic_on_all_channels(incident, topic)
    except Exception:
        logger.exception(f"Error in on_title_changed for incident {incident.id}")

    _sync_linear_title(incident)


def on_status_channel_linked(incident: Incident) -> None:
    """Sync the topic of a status channel that was linked by hand.

    Firetower does not join the channel on its own, since the link is
    caller-editable. When it isn't a member, ask the incident channel to
    invite it.
    """
    try:
        status_channel_id = _get_status_channel_id(incident)
        if not status_channel_id or not SLACK_CHANNEL_ID_PATTERN.fullmatch(
            status_channel_id
        ):
            return
        if _slack_service.set_channel_topic(
            status_channel_id, build_channel_topic(incident)
        ):
            return
        channel_id = _get_channel_id(incident)
        if channel_id:
            _slack_service.post_message(
                channel_id,
                f"Firetower can't update the status channel <#{status_channel_id}>. "
                "Run `/invite @Firetower` there so Firetower can keep its topic "
                "and updates in sync.",
            )
    except Exception:
        logger.exception(
            f"Error in on_status_channel_linked for incident {incident.id}"
        )


def _is_incidents_own_channel(incident: Incident, channel_id: str) -> bool:
    """Verify channel_id actually names this incident's own channel before
    allowing an admin-privileged action on it. Incident external links are
    caller-editable, so this guards against a spoofed link pointing an admin
    API call at an arbitrary workspace channel."""
    channel_info = _slack_service.get_channel_info(channel_id)
    if not channel_info:
        return False
    return channel_info.get("name") == build_channel_name(incident)


def on_visibility_changed(incident: Incident) -> None:
    try:
        channel_id = _get_channel_id(incident)
        if channel_id:
            visibility = "private" if incident.is_private else "public"
            incident_url = _build_incident_url(incident)
            converted = _is_incidents_own_channel(
                incident, channel_id
            ) and _slack_service.convert_channel_privacy(
                channel_id, incident.is_private
            )
            if converted:
                message = (
                    f"This incident has been marked as *{visibility}* in Firetower, "
                    f"and this channel has been converted to {visibility}.\n"
                    f"<{incident_url}|View in Firetower>"
                )
            else:
                message = (
                    f"This incident has been marked as *{visibility}* in Firetower. "
                    f"If you want to make this channel {visibility}, you will need a Slack admin to make the change.\n"
                    f"<{incident_url}|View in Firetower>"
                )
            _slack_service.post_message(channel_id, message)
    except Exception:
        logger.exception(f"Error in on_visibility_changed for incident {incident.id}")

    _sync_linear_title(incident)


def on_captain_changed(incident: Incident) -> None:
    try:
        channel_id = _get_channel_id(incident)
        if not channel_id:
            return

        topic = build_channel_topic(incident)
        _set_topic_on_all_channels(incident, topic)

        incident_url = _build_incident_url(incident)
        if incident.captain:
            slack_id = get_slack_user_id(incident.captain)
            if slack_id:
                captain_ref = f"<@{slack_id}>"
            else:
                captain_ref = escape_slack_text(
                    incident.captain.get_full_name() or incident.captain.username
                )
            _slack_service.post_message(
                channel_id,
                f"Incident captain updated to {captain_ref}\n<{incident_url}|View in Firetower>",
            )
            _invite_user_to_channel(channel_id, incident.captain)

            status_channel_id = _get_status_channel_id(incident)
            if status_channel_id:
                _invite_user_to_channel(
                    status_channel_id, incident.captain, slack_user_id=slack_id
                )
    except Exception:
        logger.exception(f"Error in on_captain_changed for incident {incident.id}")


def on_incident_updated(
    incident: Incident,
    *,
    old_title: str | None = None,
    old_status: str | None = None,
    old_severity: str | None = None,
    captain_changed: bool = False,
    visibility_changed: bool = False,
    actor: User | None = None,
) -> None:
    channel_id: str | None = None
    try:
        channel_id = _get_channel_id(incident)
    except Exception:
        logger.exception(
            f"Error getting channel id in on_incident_updated for incident {incident.id}"
        )

    # --- Set topic once if any topic-relevant field changed ---
    if channel_id and (
        old_title is not None or old_severity is not None or captain_changed
    ):
        try:
            topic = build_channel_topic(incident)
        except Exception:
            topic = None
            logger.exception(
                f"Error building channel topic in on_incident_updated for incident {incident.id}"
            )

        if topic:
            _set_topic_on_all_channels(incident, topic)

    # --- Build combined notification lines ---
    lines: list[str] = []

    if old_status is not None:
        lines.append(f"- Status: {old_status} -> {incident.status}")

    if old_severity is not None:
        lines.append(f"- Severity: {old_severity} -> {incident.severity}")

    if captain_changed and incident.captain is not None:
        slack_id = get_slack_user_id(incident.captain)
        if slack_id:
            captain_ref = f"<@{slack_id}>"
        else:
            captain_ref = escape_slack_text(
                incident.captain.get_full_name() or incident.captain.username
            )
        lines.append(f"- Captain: {captain_ref}")

    if lines and channel_id:
        # Build header
        if actor and actor.is_authenticated:
            actor_slack_id = get_slack_user_id(actor)
            if actor_slack_id:
                header = f"<@{actor_slack_id}> updated incident:"
            else:
                actor_name = escape_slack_text(actor.get_full_name() or actor.username)
                header = f"{actor_name} updated incident:"
        else:
            header = "Incident updated:"

        incident_url = _build_incident_url(incident)
        body = "\n".join(lines)
        message = f"{header}\n{body}\n<{incident_url}|View in Firetower>"
        try:
            _slack_service.post_message(channel_id, message)
        except Exception:
            logger.exception(
                f"Error posting combined message in on_incident_updated for incident {incident.id}"
            )

    # --- Visibility gets its own separate message (same as on_visibility_changed) ---
    if visibility_changed and channel_id:
        try:
            visibility = "private" if incident.is_private else "public"
            incident_url = _build_incident_url(incident)
            converted = _is_incidents_own_channel(
                incident, channel_id
            ) and _slack_service.convert_channel_privacy(
                channel_id, incident.is_private
            )
            if converted:
                vis_message = (
                    f"This incident has been marked as *{visibility}* in Firetower, "
                    f"and this channel has been converted to {visibility}.\n"
                    f"<{incident_url}|View in Firetower>"
                )
            else:
                vis_message = (
                    f"This incident has been marked as *{visibility}* in Firetower. "
                    f"If you want to make this channel {visibility}, you will need a Slack admin to make the change.\n"
                    f"<{incident_url}|View in Firetower>"
                )
            _slack_service.post_message(channel_id, vis_message)
        except Exception:
            logger.exception(
                f"Error posting visibility message in on_incident_updated for incident {incident.id}"
            )

    # --- Side effects ---

    if old_title is not None or old_severity is not None or captain_changed:
        _sync_notion_metadata(incident)

    # Status change: mirror the lifecycle state to the Linear parent ticket.
    if old_status is not None:
        try:
            sync_linear_parent_issue_status(incident)
        except Exception:
            logger.exception(
                f"Failed to sync Linear parent status for incident {incident.id}"
            )

    # Status change: trigger slack dump for resolve-like statuses
    if (
        old_status is not None
        and incident.status
        in (IncidentStatus.MITIGATED, IncidentStatus.DONE, IncidentStatus.POSTMORTEM)
        and channel_id
    ):
        try:
            from firetower.slack_app.bolt import get_bolt_app  # noqa: PLC0415
            from firetower.slack_app.handlers.dumpslack import (  # noqa: PLC0415
                trigger_slack_dump_async,
            )

            trigger_slack_dump_async(get_bolt_app().client, channel_id, incident)
        except Exception:
            logger.exception(
                f"Failed to trigger slack dump in on_incident_updated for incident {incident.id}"
            )

    # Close edge into a mitigated/terminal state: record a data-loss outage
    # annotation on Sentry charts. Channel-independent, so it is not gated on
    # channel_id above.
    if old_status == IncidentStatus.ACTIVE and incident.status in (
        IncidentStatus.MITIGATED,
        IncidentStatus.DONE,
        IncidentStatus.POSTMORTEM,
    ):
        try:
            _create_outage_annotation_if_data_loss(incident)
        except Exception:
            logger.exception(
                f"Failed to create outage annotation in on_incident_updated for incident {incident.id}"
            )

    # Status change into a mitigated/terminal state: resolve any PD pages we sent.
    # Best-effort so a PagerDuty hiccup never breaks the incident update.
    # resolve_pages_for_incident is intentionally severity- and visibility-
    # agnostic (see its docstring): severity/visibility can change after the
    # page fired, so gating on current values could strand an open page.
    if (
        old_status is not None
        and old_status in ACTIVE_STATUSES
        and incident.status in PAGE_RESOLVE_STATUSES
    ):
        try:
            resolve_pages_for_incident(incident)
        except Exception:
            logger.exception(
                f"Failed to resolve pages in on_incident_updated for incident {incident.id}"
            )

    if old_status is not None and old_status != incident.status:
        try:
            if incident.status == IncidentStatus.ACTIVE:
                schedule_statuspage_followup_reminder(incident)
            elif old_status == IncidentStatus.ACTIVE:
                cancel_statuspage_followup_reminder(incident)
        except Exception:
            logger.exception(
                f"Failed to update statuspage followup reminder in on_incident_updated for incident {incident.id}"
            )

    if old_severity is not None:
        _sync_linear_priority(incident)

    # Severity escalation: page, invite oncall, create status channel, schedule reminders
    if (
        old_severity is not None
        and old_severity not in HIGH_SEVERITIES
        and incident.severity in HIGH_SEVERITIES
        and incident.status in ACTIVE_STATUSES
    ):
        paged_policies: set[str] = set()
        try:
            paged_policies = _page_if_needed(incident, channel_id=channel_id)
        except Exception:
            logger.exception(
                f"Failed to page in on_incident_updated for incident {incident.id}"
            )

        if channel_id:
            try:
                _invite_oncall_users(
                    incident, channel_id, paged_policies=paged_policies
                )
            except Exception:
                logger.exception(
                    f"Failed to invite oncall users in on_incident_updated for incident {incident.id}"
                )

            try:
                _create_status_channel(incident, channel_id)
            except Exception:
                logger.exception(
                    f"Failed to create status channel in on_incident_updated for incident {incident.id}"
                )

        try:
            _schedule_statuspage_reminder(
                incident, reference_time=timezone.now(), allow_update=True
            )
        except Exception:
            logger.exception(
                f"Failed to schedule statuspage reminder in on_incident_updated for incident {incident.id}"
            )

        try:
            schedule_statuspage_followup_reminder(incident)
        except Exception:
            logger.exception(
                f"Failed to schedule statuspage followup in on_incident_updated for incident {incident.id}"
            )

    # Captain change: invite captain to channels
    if captain_changed and incident.captain is not None and channel_id:
        try:
            _invite_user_to_channel(channel_id, incident.captain)
        except Exception:
            logger.exception(
                f"Failed to invite captain in on_incident_updated for incident {incident.id}"
            )

        try:
            status_channel_id = _get_status_channel_id(incident)
            if status_channel_id:
                slack_id = get_slack_user_id(incident.captain)
                _invite_user_to_channel(
                    status_channel_id, incident.captain, slack_user_id=slack_id
                )
        except Exception:
            logger.exception(
                f"Failed to invite captain to status channel in on_incident_updated for incident {incident.id}"
            )

    # Title or visibility change: sync linear
    if old_title is not None or visibility_changed:
        _sync_linear_title(incident)

    # Captain change: sync linear assignee
    if captain_changed:
        _sync_linear_assignee(incident)


def on_status_channel_requested(incident: Incident) -> None:
    """Create a status channel for an existing incident if it doesn't have one yet."""
    try:
        channel_id = _get_channel_id(incident)
        if not channel_id or _get_status_channel_id(incident):
            return
        _create_status_channel(incident, channel_id, force=True)
    except Exception:
        logger.exception(
            f"Failed to create requested status channel for incident {incident.id}"
        )
