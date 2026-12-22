from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from typing import TYPE_CHECKING, Any, ClassVar

from django.conf import settings
from django.contrib.auth.models import User
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db import models, transaction
from django.db.models import Q, QuerySet
from django.utils import timezone
from django_stubs_ext import StrOrPromise

from firetower.auth.service_accounts import is_google_service_account

if TYPE_CHECKING:
    from django.db.models.fields.related_descriptors import RelatedManager

    from firetower.incidents.allocation import AllocatedIdentity

INCIDENT_ID_START = 2000


class IncidentCounter(models.Model):
    """Stores the next available incident ID for gapless sequencing."""

    next_id = models.PositiveIntegerField(default=INCIDENT_ID_START)

    class Meta:
        db_table = "incidents_incident_counter"


def get_next_incident_id() -> int:
    """Atomically get and increment the incident ID counter."""
    with transaction.atomic():
        try:
            counter = IncidentCounter.objects.select_for_update().get(pk=1)
        except IncidentCounter.DoesNotExist:
            # Self-heal: recreate counter from existing incidents.
            # get_or_create handles the race condition where two threads both
            # hit DoesNotExist - one succeeds at create, other retries get.
            max_id = Incident.objects.aggregate(max_id=models.Max("id"))["max_id"]
            counter, _ = IncidentCounter.objects.get_or_create(
                pk=1,
                defaults={"next_id": (max_id + 1) if max_id else INCIDENT_ID_START},
            )
            # Re-lock the row after get_or_create
            counter = IncidentCounter.objects.select_for_update().get(pk=1)
        next_id = counter.next_id
        counter.next_id += 1
        counter.save()
        return next_id


class IncidentStatus(models.TextChoices):
    ACTIVE = "Active", "Active"
    MITIGATED = "Mitigated", "Mitigated"
    POSTMORTEM = "Postmortem", "Postmortem"
    DONE = "Done", "Done"
    CANCELED = "Canceled", "Canceled"


class IncidentSeverity(models.TextChoices):
    P0 = "P0", "P0"
    P1 = "P1", "P1"
    P2 = "P2", "P2"
    P3 = "P3", "P3"
    P4 = "P4", "P4"


class TimelineEventSource(models.TextChoices):
    USER = "USER", "User"
    INTERNAL = "INTERNAL", "Firetower"
    STATUSPAGE = "STATUSPAGE", "Statuspage"
    PAGERDUTY = "PAGERDUTY", "PagerDuty"


class TimelineEventType(models.TextChoices):
    NOTE = "note", "Note"
    INCIDENT_CREATED = "incident_created", "Incident created"
    STATUS_CHANGED = "status_changed", "Status changed"
    SEVERITY_CHANGED = "severity_changed", "Severity changed"
    CAPTAIN_CHANGED = "captain_changed", "Captain changed"
    TITLE_CHANGED = "title_changed", "Title changed"
    VISIBILITY_CHANGED = "visibility_changed", "Visibility changed"
    STATUSPAGE_INCIDENT_CREATED = (
        "statuspage_incident_created",
        "Statuspage incident created",
    )
    STATUSPAGE_UPDATE_POSTED = (
        "statuspage_update_posted",
        "Statuspage update posted",
    )
    PAGERDUTY_INCIDENT_TRIGGERED = (
        "pagerduty_incident_triggered",
        "PagerDuty incident triggered",
    )


class ServiceTier(models.TextChoices):
    T0 = "T0", "T0"
    T1 = "T1", "T1"
    T2 = "T2", "T2"
    T3 = "T3", "T3"
    T4 = "T4", "T4"


class TagType(models.TextChoices):
    AFFECTED_SERVICE = "AFFECTED_SERVICE", "Affected Service"
    AFFECTED_REGION = "AFFECTED_REGION", "Affected Region"
    ROOT_CAUSE = "ROOT_CAUSE", "Root Cause"
    IMPACT_TYPE = "IMPACT_TYPE", "Impact Type"


USER_ADDABLE_TAG_TYPES = [
    TagType.AFFECTED_SERVICE,
    TagType.AFFECTED_REGION,
    TagType.ROOT_CAUSE,
]


class ExternalLinkType(models.TextChoices):
    SLACK = "SLACK", "Slack"
    SLACK_STATUS = "SLACK_STATUS", "Slack Status"
    JIRA = "JIRA", "Jira"  # used for incidents imported from Jira
    DATADOG = "DATADOG", "Datadog"
    PAGERDUTY = "PAGERDUTY", "PagerDuty"
    STATUSPAGE = "STATUSPAGE", "Statuspage"
    NOTION = "NOTION", "Notion"
    NOTION_TROUBLESHOOTING = "NOTION_TROUBLESHOOTING", "Notion Troubleshooting"
    LINEAR = "LINEAR", "Linear"
    MEETING_RECORDING = "MEETING_RECORDING", "Meeting Recording"


class Tag(models.Model):
    """
    Tag for categorizing incidents.

    type determines if this is an affected service or root cause.
    Same name can exist for both types (e.g., "Database").

    Names preserve original casing but are case-insensitive unique.
    """

    name = models.CharField(max_length=100)
    type = models.CharField(max_length=20, choices=TagType.choices)
    approved = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = (("name", "type"),)
        ordering: ClassVar[list[str]] = ["name"]

    def clean(self) -> None:
        """Validate case-insensitive uniqueness"""

        if self.name:
            # Check for case-insensitive duplicates
            existing = Tag.objects.filter(
                name__iexact=self.name, type=self.type
            ).exclude(pk=self.pk)

            if existing.exists():
                first_tag = existing.first()
                assert first_tag is not None
                raise ValidationError(
                    {
                        "name": f'Tag "{first_tag.name}" already exists for this type (case-insensitive match)'
                    }
                )

    def save(self, *args: Any, **kwargs: Any) -> None:
        """Run validation before saving"""
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.name} ({self.get_type_display()})"


def format_downtime_minutes(minutes: int | None) -> str | None:
    """Return a human-readable string for a duration given in minutes (e.g. '1h 30m', '45m')."""
    if minutes is None:
        return None
    if minutes == 0:
        return "0m"
    hours = minutes // 60
    mins = minutes % 60
    parts = []
    if hours > 0:
        parts.append(f"{hours}h")
    if mins > 0:
        parts.append(f"{mins}m")
    return " ".join(parts)


class Incident(models.Model):
    """
    Core incident model.

    The id field is the numeric identifier (2000, 2001, etc.) and is exposed
    as "INC-{id}" via the incident_number property.
    """

    _allocated_identity: "AllocatedIdentity | None" = None

    timeline_events: "RelatedManager[TimelineEvent]"
    action_items: "RelatedManager[ActionItem]"
    external_links: "RelatedManager[ExternalLink]"

    # Primary key - numeric ID (2000, 2001, etc.)
    # Uses IncidentCounter for gapless sequential IDs
    id = models.PositiveIntegerField(primary_key=True)

    # Core fields
    title = models.CharField(max_length=500)
    description = models.TextField(blank=True)
    impact_summary = models.TextField(blank=True)

    # Status and severity
    status = models.CharField(
        max_length=20, choices=IncidentStatus.choices, default=IncidentStatus.ACTIVE
    )
    severity = models.CharField(max_length=2, choices=IncidentSeverity.choices)
    service_tier = models.CharField(
        max_length=2, choices=ServiceTier.choices, null=True, blank=True
    )

    # Privacy
    is_private = models.BooleanField(default=False)

    # Timestamps
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    participants_last_synced_at = models.DateTimeField(null=True, blank=True)
    action_items_last_synced_at = models.DateTimeField(null=True, blank=True)
    linear_parent_issue_id = models.CharField(max_length=255, null=True, blank=True)

    # Milestone timestamps (for postmortem)
    total_downtime = models.IntegerField(
        null=True, blank=True, help_text="Total downtime in minutes"
    )
    time_started = models.DateTimeField(null=True, blank=True)
    time_detected = models.DateTimeField(null=True, blank=True)
    time_analyzed = models.DateTimeField(null=True, blank=True)
    time_mitigated = models.DateTimeField(null=True, blank=True)
    time_recovered = models.DateTimeField(null=True, blank=True)
    last_nudge_at = models.DateTimeField(null=True, blank=True)
    nudges_snoozed_until = models.DateTimeField(null=True, blank=True)
    postmortem_reminder_anchor = models.DateTimeField(null=True, blank=True)
    postmortem_reminder_days_sent = models.PositiveSmallIntegerField(
        default=0, db_default=0
    )

    # Relationships
    captain = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="incidents_as_captain",
    )
    reporter = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="incidents_as_reporter",
    )
    participants = models.ManyToManyField(
        User, blank=True, related_name="incidents_as_participant"
    )

    # Tags (many-to-many)
    # Django ManyToManyField descriptor type is too complex for mypy (var-annotated)
    affected_service_tags = models.ManyToManyField(  # type: ignore[var-annotated]
        Tag,
        blank=True,
        related_name="incidents_by_affected_service",
        limit_choices_to={"type": "AFFECTED_SERVICE"},
    )
    root_cause_tags = models.ManyToManyField(  # type: ignore[var-annotated]
        Tag,
        blank=True,
        related_name="incidents_by_root_cause",
        limit_choices_to={"type": "ROOT_CAUSE"},
    )
    impact_type_tags = models.ManyToManyField(  # type: ignore[var-annotated]
        Tag,
        blank=True,
        related_name="incidents_by_impact_type",
        limit_choices_to={"type": "IMPACT_TYPE"},
    )
    affected_region_tags = models.ManyToManyField(  # type: ignore[var-annotated]
        Tag,
        blank=True,
        related_name="incidents_by_affected_region",
        limit_choices_to={"type": "AFFECTED_REGION"},
    )

    class Meta:
        ordering: ClassVar[list[str]] = ["-created_at"]
        indexes = (
            models.Index(fields=["status", "-created_at"]),
            models.Index(fields=["severity", "-created_at"]),
        )
        permissions: ClassVar[list[tuple[str, StrOrPromise]]] = [
            (
                "view_all_incident_statuses",
                "Can view status of all incidents, including private",
            ),
        ]

    @property
    def incident_number(self) -> str:
        """Return formatted incident number (e.g., 'INC-2000')"""

        return f"{settings.PROJECT_KEY}-{self.id}"

    @property
    def affected_service_tag_names(self) -> list[str]:
        """Return list of affected service names (uses prefetch cache if available)"""
        return sorted(tag.name for tag in self.affected_service_tags.all())

    @property
    def root_cause_tag_names(self) -> list[str]:
        """Return list of root cause names (uses prefetch cache if available)"""
        return sorted(tag.name for tag in self.root_cause_tags.all())

    @property
    def impact_type_tag_names(self) -> list[str]:
        """Return list of impact type tag names (uses prefetch cache if available)"""
        return sorted(tag.name for tag in self.impact_type_tags.all())

    @property
    def affected_region_tag_names(self) -> list[str]:
        """Return list of affected region names (uses prefetch cache if available)"""
        return sorted(tag.name for tag in self.affected_region_tags.all())

    @property
    def total_downtime_display(self) -> str | None:
        """Return total downtime as a human-readable string (e.g. '1h 30m', '45m')."""
        return format_downtime_minutes(self.total_downtime)

    @property
    def external_links_dict(self) -> dict[str, str]:
        """Return external links as dict with lowercase keys (only includes existing links)"""
        links: dict[str, str] = {}
        for link in self.external_links.all():
            links[link.type.lower()] = link.url
        return links

    def is_visible_to_user(self, user: User) -> bool:
        if is_google_service_account(user):
            return not self.is_private

        if not self.is_private:
            return True

        if user in [self.captain, self.reporter]:
            return True

        if self.participants.filter(id=user.id).exists():
            return True

        return False

    def clean(self) -> None:
        """Custom validation"""

        if not self.title or not self.title.strip():
            raise ValidationError({"title": "Title cannot be empty"})

        if not self.severity:
            raise ValidationError({"severity": "Severity must be set"})

    def save(self, *args: Any, **kwargs: Any) -> None:
        """Override save to run validation and assign gapless ID"""
        with transaction.atomic():
            if self._state.adding and self.id is None:
                from firetower.incidents.allocation import (  # noqa: PLC0415
                    adopt_on_create_enabled,
                )

                if adopt_on_create_enabled():
                    raise ImproperlyConfigured(
                        "incident id must come from allocate_incident_identity()"
                    )
                self.id = get_next_incident_id()
            self.full_clean()
            super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.incident_number}: {self.title}"


class TimelineEvent(models.Model):
    incident = models.ForeignKey(
        Incident, on_delete=models.CASCADE, related_name="timeline_events"
    )
    source = models.CharField(max_length=16, choices=TimelineEventSource.choices)
    event_type = models.CharField(max_length=64, choices=TimelineEventType.choices)
    occurred_at = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)
    actor = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="timeline_events_authored",
    )
    payload = models.JSONField(default=dict, blank=True)
    link_url = models.URLField(max_length=1000, blank=True, default="")
    external_id = models.CharField(max_length=255, blank=True, default="")

    class Meta:
        ordering: ClassVar[list[str]] = ["occurred_at", "id"]

    def __str__(self) -> str:
        return f"{self.incident.incident_number}: {self.get_event_type_display()}"


class ActionItemStatus(models.TextChoices):
    TODO = "Todo", "Todo"
    IN_PROGRESS = "In Progress", "In Progress"
    DONE = "Done", "Done"
    CANCELED = "Canceled", "Canceled"


class ActionItemRelationType(models.TextChoices):
    CHILD = "child", "Child"
    RELATED = "related", "Related"
    BLOCKED_BY = "blocked_by", "Blocked By"
    BLOCKS = "blocks", "Blocks"
    DUPLICATE = "duplicate", "Duplicate"


class ActionItem(models.Model):
    incident = models.ForeignKey(
        Incident, on_delete=models.CASCADE, related_name="action_items"
    )
    linear_issue_id = models.CharField(max_length=255)
    linear_identifier = models.CharField(max_length=25)
    title = models.CharField(max_length=500)
    status = models.CharField(
        max_length=20, choices=ActionItemStatus.choices, default=ActionItemStatus.TODO
    )
    relation_type = models.CharField(
        max_length=20,
        choices=ActionItemRelationType.choices,
        default=ActionItemRelationType.CHILD,
    )
    assignee = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="action_items",
    )
    priority = models.IntegerField(default=0)
    url = models.URLField(max_length=500)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)
    last_nag = models.DateTimeField(null=True, blank=True)
    linear_updated_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    linear_team_id = models.CharField(max_length=255, blank=True, default="")
    linear_team_key = models.CharField(max_length=25, blank=True, default="")
    linear_team_name = models.CharField(max_length=255, blank=True, default="")
    linear_due_date = models.DateField(null=True, blank=True)
    linear_sla_breaches_at = models.DateTimeField(null=True, blank=True)

    @property
    def slo_deadline(self) -> datetime | None:
        linear = settings.LINEAR or {}
        days_by_priority = {
            1: linear.get("ACTION_ITEM_SLO_DAYS_HIGH_PRIORITY", 0),
            2: linear.get("ACTION_ITEM_SLO_DAYS_HIGH_PRIORITY", 0),
            3: linear.get("ACTION_ITEM_SLO_DAYS_MEDIUM_PRIORITY", 0),
        }
        days = days_by_priority.get(self.priority)
        return self.created_at + timedelta(days=days) if days else None

    @property
    def deadline(self) -> datetime | None:
        if self.linear_due_date is not None:
            return datetime.combine(self.linear_due_date, time.max, tzinfo=UTC)
        if self.linear_sla_breaches_at is not None:
            return self.linear_sla_breaches_at
        return self.slo_deadline

    @property
    def deadline_source(self) -> str | None:
        if self.linear_due_date is not None:
            return "linear_due_date"
        if self.linear_sla_breaches_at is not None:
            return "linear_sla"
        return "priority_slo" if self.slo_deadline is not None else None

    class Meta:
        ordering: ClassVar[list[str]] = ["created_at"]
        unique_together = (("incident", "linear_issue_id"),)

    def __str__(self) -> str:
        return f"{self.linear_identifier}: {self.title}"


class ExternalLink(models.Model):
    """
    Links to external resources related to an incident.

    One link per type per incident (e.g., one Slack channel link).
    """

    incident = models.ForeignKey(
        Incident, on_delete=models.CASCADE, related_name="external_links"
    )
    type = models.CharField(max_length=30, choices=ExternalLinkType.choices)
    url = models.URLField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = (("incident", "type"),)

    def __str__(self) -> str:
        return f"{self.incident.incident_number} - {self.type}"


def filter_visible_to_user(
    queryset: QuerySet[Incident], user: User
) -> QuerySet[Incident]:
    """
    Filter incidents queryset to only those visible to user.

    Args:
        queryset: Incident queryset to filter
        user: User to check visibility for

    Returns:
        Filtered queryset
    """
    # Anonymous users see no incidents. IAP should prevent this, but just in case.
    if not user.is_authenticated:
        return queryset.none()

    if is_google_service_account(user):
        return queryset.filter(is_private=False)

    return queryset.filter(
        Q(is_private=False) | Q(captain=user) | Q(reporter=user) | Q(participants=user)
    ).distinct()


@dataclass
class IncidentOrRedirect:
    incident: Incident | None = None
    redirect: str | None = None

    def __post_init__(self) -> None:
        if self.incident and self.redirect:
            raise ValueError("Cannot have both incident and redirect")
        if not self.incident and not self.redirect:
            raise ValueError("Must have either incident or redirect")
