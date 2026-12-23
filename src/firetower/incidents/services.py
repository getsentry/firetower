import logging
from dataclasses import dataclass, field
from datetime import timedelta

from django.conf import settings
from django.contrib.auth.models import User
from django.db import transaction
from django.utils import timezone

from firetower.auth.models import ExternalProfile, ExternalProfileType
from firetower.auth.services import (
    get_or_create_user_from_email,
    get_or_create_user_from_slack_id,
)
from firetower.incidents.models import (
    ActionItem,
    ActionItemStatus,
    ExternalLinkType,
    Incident,
    IncidentSeverity,
    IncidentStatus,
)
from firetower.integrations.services import LinearService, SlackService

logger = logging.getLogger(__name__)
_slack_service = SlackService()
_linear_service: LinearService | None = None


def _get_linear_service() -> LinearService:
    global _linear_service  # noqa: PLW0603
    if _linear_service is None:
        _linear_service = LinearService()
    return _linear_service


@dataclass
class ParticipantsSyncStats:
    """Statistics from a participant sync operation."""

    added: int = 0
    already_existed: int = 0
    errors: list[str] = field(default_factory=list)
    skipped: bool = False


def sync_incident_participants_from_slack(
    incident: Incident, force: bool = False
) -> ParticipantsSyncStats:
    """
    Sync incident participants from Slack channel members.

    Args:
        incident: Incident instance to sync
        force: If True, bypass throttle and force sync

    Returns:
        ParticipantsSyncStats dataclass with sync statistics
    """
    stats = ParticipantsSyncStats()

    if not force and incident.participants_last_synced_at:
        time_since_sync = timezone.now() - incident.participants_last_synced_at
        if time_since_sync < timedelta(
            seconds=settings.PARTICIPANT_SYNC_THROTTLE_SECONDS
        ):
            logger.info(
                f"Skipping sync for incident {incident.id} - synced {time_since_sync.total_seconds():.0f}s ago"
            )
            stats.skipped = True
            return stats

    slack_link = incident.external_links.filter(type=ExternalLinkType.SLACK).first()

    if not slack_link:
        error_msg = f"No Slack link found for incident {incident.id}"
        logger.warning(error_msg)
        stats.errors.append(error_msg)
        return stats

    channel_id = _slack_service.parse_channel_id_from_url(slack_link.url)

    if not channel_id:
        error_msg = f"Could not parse channel ID from URL: {slack_link.url}"
        logger.warning(error_msg)
        stats.errors.append(error_msg)
        return stats

    slack_member_ids = _slack_service.get_channel_members(channel_id)

    if slack_member_ids is None:
        error_msg = f"Failed to fetch channel members for {channel_id}"
        logger.error(error_msg)
        stats.errors.append(error_msg)
        return stats

    logger.info(
        f"Syncing {len(slack_member_ids)} Slack members to incident {incident.id}"
    )

    existing_participant_ids = set(incident.participants.values_list("id", flat=True))
    new_participants = []

    # Filter out bots up front so the bulk query only covers real users
    non_bot_slack_ids = [uid for uid in slack_member_ids if not uid.startswith("B")]

    # Bulk-fetch all existing ExternalProfiles in one query to avoid N+1
    known_profiles = ExternalProfile.objects.filter(
        type=ExternalProfileType.SLACK,
        external_id__in=non_bot_slack_ids,
    ).select_related("user")
    slack_id_to_user = {ep.external_id: ep.user for ep in known_profiles}

    for slack_user_id in slack_member_ids:
        if slack_user_id.startswith("B"):
            logger.info(f"Skipping bot: {slack_user_id}")
            continue

        user: User | None
        if slack_user_id in slack_id_to_user:
            logger.info(f"Found existing user for Slack ID: {slack_user_id}")
            user = slack_id_to_user[slack_user_id]
        else:
            user = get_or_create_user_from_slack_id(slack_user_id)

        if not user:
            logger.info(
                f"Skipping Slack user {slack_user_id} - could not resolve to a Firetower user"
            )
            continue

        if not user.is_active:
            continue

        if user.id in existing_participant_ids:
            stats.already_existed += 1
        else:
            new_participants.append(user)
            stats.added += 1

    if new_participants:
        incident.participants.add(*new_participants)
        logger.info(
            f"Added {len(new_participants)} new participants to incident {incident.id}"
        )

    incident.participants_last_synced_at = timezone.now()
    incident.save(update_fields=["participants_last_synced_at"])

    logger.info(
        f"Sync complete for incident {incident.id}: {stats.added} added, "
        f"{stats.already_existed} already existed, {len(stats.errors)} errors"
    )

    return stats


@dataclass
class ActionItemsSyncStats:
    created: int = 0
    updated: int = 0
    deleted: int = 0
    errors: list[str] = field(default_factory=list)
    skipped: bool = False


def _get_action_item_slo_days(priority: int) -> int | None:
    linear = settings.LINEAR or {}
    if priority in (1, 2):
        return linear.get("ACTION_ITEM_SLO_DAYS_HIGH_PRIORITY", 14)
    if priority == 3:
        return linear.get("ACTION_ITEM_SLO_DAYS_MEDIUM_PRIORITY", 30)
    return None


def _set_action_item_sla(linear_service: LinearService, issue: dict) -> None:
    if issue["status"] not in (ActionItemStatus.TODO, ActionItemStatus.IN_PROGRESS):
        return
    if issue.get("sla_breaches_at") is not None:
        return

    created_at = issue.get("created_at")
    slo_days = _get_action_item_slo_days(issue["priority"])
    if created_at is None or not slo_days:
        return

    try:
        success = linear_service.update_issue(
            issue["id"],
            sla_started_at=created_at.isoformat(),
            sla_breaches_at=(created_at + timedelta(days=slo_days)).isoformat(),
            sla_type="all",
        )
    except Exception:
        logger.exception(
            "Failed to set Linear SLA for action item %s", issue["identifier"]
        )
        return

    if not success:
        logger.error("Failed to set Linear SLA for action item %s", issue["identifier"])


def _set_action_item_labels(
    linear_service: LinearService, issues: list[dict]
) -> list[str]:
    label_id = (settings.LINEAR or {}).get("ACTION_ITEM_LABEL_ID")
    if not issues or not label_id:
        return []

    errors = []
    for issue in issues:
        if label_id in issue.get("label_ids", []):
            continue
        try:
            success = linear_service.add_issue_label(issue["id"], label_id)
        except Exception:
            logger.exception("Failed to label action item %s", issue["identifier"])
            success = False
        if not success:
            error = f"Failed to label action item {issue['identifier']}"
            logger.warning(error)
            errors.append(error)
    return errors


def _resolve_assignees(
    issues: dict[str, dict],
) -> dict[str, User | None]:
    email_to_linear_id: dict[str, str | None] = {}
    for issue in issues.values():
        email = issue.get("assignee_email")
        if email:
            email_to_linear_id[email] = issue.get("assignee_linear_id")

    if not email_to_linear_id:
        return {}

    existing_users = {
        u.email: u for u in User.objects.filter(email__in=email_to_linear_id.keys())
    }

    resolved: dict[str, User | None] = {}
    for email, linear_id in email_to_linear_id.items():
        user = existing_users.get(email)
        if not user:
            user = get_or_create_user_from_email(email)
        if not user:
            resolved[email] = None
            continue
        resolved[email] = user
        if linear_id:
            ExternalProfile.objects.update_or_create(
                user=user,
                type=ExternalProfileType.LINEAR,
                defaults={"external_id": linear_id},
            )

    return resolved


LINEAR_STATE_BY_INCIDENT_STATUS: dict[str, str] = {
    IncidentStatus.ACTIVE: "in_progress",
    IncidentStatus.MITIGATED: "in_progress",
    IncidentStatus.POSTMORTEM: "in_review",
    IncidentStatus.DONE: "done",
    IncidentStatus.CANCELED: "canceled",
}


def get_linear_parent_issue_state_id(
    incident: Incident, linear_service: LinearService
) -> str | None:
    """Return the Linear workflow state that represents an incident's status."""
    linear_config = settings.LINEAR
    if not linear_config:
        return None

    team_id = str(linear_config.get("TEAM_ID", ""))
    target_state = LINEAR_STATE_BY_INCIDENT_STATUS.get(incident.status)
    if not team_id or not target_state:
        return None

    states = linear_service.get_workflow_states(team_id)
    return states.get(target_state) if states else None


def sync_linear_parent_issue_status(incident: Incident) -> None:
    """Set the Linear parent issue state from the incident, never its action items."""
    if not settings.LINEAR or not incident.linear_parent_issue_id:
        return

    linear_service = _get_linear_service()
    target_state = LINEAR_STATE_BY_INCIDENT_STATUS.get(incident.status)
    state_id = get_linear_parent_issue_state_id(incident, linear_service)
    if not target_state or not state_id:
        return

    parent_issue = linear_service.get_issue(incident.linear_parent_issue_id)
    if not parent_issue or parent_issue.get("state_id") == state_id:
        return

    if linear_service.update_issue(incident.linear_parent_issue_id, state_id=state_id):
        return

    logger.warning(
        "Failed to set Linear parent %s to %s for incident %s",
        incident.linear_parent_issue_id,
        target_state,
        incident.incident_number,
    )


def sync_action_items_from_linear(
    incident: Incident, force: bool = False
) -> ActionItemsSyncStats:
    stats = ActionItemsSyncStats()

    if not incident.linear_parent_issue_id:
        # Backfill for incidents created before Linear integration
        from firetower.incidents.hooks import (  # noqa: PLC0415
            create_linear_parent_issue,
        )

        create_linear_parent_issue(incident)
        incident.refresh_from_db(fields=["linear_parent_issue_id"])
        if not incident.linear_parent_issue_id:
            stats.skipped = True
            return stats

    if not force and incident.action_items_last_synced_at:
        time_since_sync = timezone.now() - incident.action_items_last_synced_at
        if time_since_sync < timedelta(
            seconds=settings.ACTION_ITEM_SYNC_THROTTLE_SECONDS
        ):
            logger.info(
                f"Skipping action item sync for incident {incident.id} - synced {time_since_sync.total_seconds():.0f}s ago"
            )
            stats.skipped = True
            return stats

    linear_service = _get_linear_service()
    parent_id = incident.linear_parent_issue_id

    children = linear_service.get_child_issues(parent_id)
    if children is None:
        error_msg = f"Failed to fetch child issues for incident {incident.id}"
        logger.warning(error_msg)
        stats.errors.append(error_msg)
        return stats

    return reconcile_action_items(incident, children, linear_service)


def reconcile_action_items(
    incident: Incident,
    children: list[dict],
    linear_service: LinearService,
    *,
    skip_if_changed: bool = False,
) -> ActionItemsSyncStats:
    """Apply a complete set of Linear children to the incident."""
    all_issues = {issue["id"]: issue for issue in children}
    logger.info(f"Syncing {len(all_issues)} Linear issues to incident {incident.id}")
    assignee_map = _resolve_assignees(all_issues)

    with transaction.atomic():
        current = Incident.objects.select_for_update(no_key=True).get(pk=incident.pk)
        if skip_if_changed and (
            current.linear_parent_issue_id != incident.linear_parent_issue_id
            or current.action_items_last_synced_at
            != incident.action_items_last_synced_at
        ):
            logger.info(
                "Skipping stale action item snapshot for incident %s", incident.pk
            )
            return ActionItemsSyncStats(skipped=True)

        stats = _store_action_items(current, all_issues, assignee_map)
    incident.action_items_last_synced_at = current.action_items_last_synced_at

    stats.errors.extend(
        _set_action_item_labels(linear_service, list(all_issues.values()))
    )

    if current.severity in (IncidentSeverity.P0, IncidentSeverity.P1):
        for issue in all_issues.values():
            _set_action_item_sla(linear_service, issue)

    logger.info(
        f"Action item sync complete for incident {incident.id}: "
        f"{stats.created} created, {stats.updated} updated, {stats.deleted} deleted"
    )

    return stats


def _store_action_items(
    incident: Incident,
    all_issues: dict[str, dict],
    assignee_map: dict[str, User | None],
) -> ActionItemsSyncStats:
    existing = {ai.linear_issue_id: ai for ai in incident.action_items.all()}
    to_create: list[ActionItem] = []
    to_update: list[ActionItem] = []
    seen_linear_ids: set[str] = set()

    update_fields = [
        "linear_identifier",
        "title",
        "status",
        "priority",
        "relation_type",
        "assignee",
        "url",
        "created_at",
        "updated_at",
        "linear_updated_at",
        "completed_at",
        "linear_team_id",
        "linear_team_key",
        "linear_team_name",
        "linear_due_date",
        "linear_sla_breaches_at",
    ]

    for issue in all_issues.values():
        seen_linear_ids.add(issue["id"])
        assignee = assignee_map.get(issue.get("assignee_email", ""))
        created_at = issue.get("created_at")

        if issue["id"] in existing:
            ai = existing[issue["id"]]
            ai.linear_identifier = issue["identifier"]
            ai.title = issue["title"]
            ai.status = issue["status"]
            ai.priority = issue["priority"]
            ai.relation_type = issue["relation_type"]
            ai.assignee = assignee
            ai.url = issue["url"]
            ai.linear_updated_at = issue.get("linear_updated_at")
            ai.completed_at = issue.get("completed_at")
            ai.linear_team_id = issue.get("linear_team_id") or ""
            ai.linear_team_key = issue.get("linear_team_key") or ""
            ai.linear_team_name = issue.get("linear_team_name") or ""
            ai.linear_due_date = issue.get("due_date")
            ai.linear_sla_breaches_at = issue.get("sla_breaches_at")
            if created_at is not None:
                ai.created_at = created_at
            ai.updated_at = timezone.now()
            to_update.append(ai)
        else:
            to_create.append(
                ActionItem(
                    incident=incident,
                    linear_issue_id=issue["id"],
                    linear_identifier=issue["identifier"],
                    title=issue["title"],
                    status=issue["status"],
                    priority=issue["priority"],
                    relation_type=issue["relation_type"],
                    assignee=assignee,
                    url=issue["url"],
                    created_at=created_at or timezone.now(),
                    linear_updated_at=issue.get("linear_updated_at"),
                    completed_at=issue.get("completed_at"),
                    linear_team_id=issue.get("linear_team_id") or "",
                    linear_team_key=issue.get("linear_team_key") or "",
                    linear_team_name=issue.get("linear_team_name") or "",
                    linear_due_date=issue.get("due_date"),
                    linear_sla_breaches_at=issue.get("sla_breaches_at"),
                )
            )

    if to_create:
        ActionItem.objects.bulk_create(to_create)
    if to_update:
        ActionItem.objects.bulk_update(to_update, update_fields)

    deleted_count, _ = (
        ActionItem.objects.filter(incident=incident)
        .exclude(linear_issue_id__in=seen_linear_ids)
        .delete()
    )

    incident.action_items_last_synced_at = timezone.now()
    incident.save(update_fields=["action_items_last_synced_at"])
    return ActionItemsSyncStats(
        created=len(to_create), updated=len(to_update), deleted=deleted_count
    )
