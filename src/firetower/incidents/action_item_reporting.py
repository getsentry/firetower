from datetime import UTC, datetime, timedelta
from math import ceil
from typing import Any

from django.conf import settings
from django.db.models import (
    Aggregate,
    BooleanField,
    Case,
    CharField,
    Count,
    DateTimeField,
    F,
    FloatField,
    Func,
    IntegerField,
    Min,
    OuterRef,
    Q,
    QuerySet,
    Subquery,
    Value,
    When,
)
from django.db.models.functions import Cast, Coalesce, Concat, Extract

from .action_item_periods import (
    AUTO_REFRESH_MONTHS,
    TIME_RANGES,
    get_auto_refresh_cutoff,
    get_range_start,
    get_trend_periods,
)
from .models import ActionItem, ActionItemStatus, Incident
from .serializers import DashboardActionItemSerializer

STALLED_DAYS = 14
DUE_SOON_DAYS = 3
PAGE_SIZE = 10
AGING_BUCKETS = [
    ("0–7 days", 0, 8),
    ("8–14 days", 8, 15),
    ("15–30 days", 15, 31),
    ("31–60 days", 31, 61),
    ("61+ days", 61, None),
]


class Median(Aggregate):
    function = "PERCENTILE_CONT"
    template = "%(function)s(0.5) WITHIN GROUP (ORDER BY %(expressions)s)%(filter)s"
    output_field = FloatField()


def _with_deadline(items: QuerySet[ActionItem]) -> QuerySet[ActionItem]:
    linear = settings.LINEAR or {}
    priority_deadlines = []
    for priority, key in [
        (1, "ACTION_ITEM_SLO_DAYS_HIGH_PRIORITY"),
        (2, "ACTION_ITEM_SLO_DAYS_HIGH_PRIORITY"),
        (3, "ACTION_ITEM_SLO_DAYS_MEDIUM_PRIORITY"),
    ]:
        if days := linear.get(key, 0):
            priority_deadlines.append(
                When(priority=priority, then=F("created_at") + timedelta(days=days))
            )
    due_date_start = Func(
        F("linear_due_date"),
        template="(%(expressions)s::timestamp AT TIME ZONE 'UTC')",
        output_field=DateTimeField(),
    )
    return items.annotate(
        reporting_deadline=Coalesce(
            due_date_start + timedelta(days=1, microseconds=-1),
            F("linear_sla_breaches_at"),
            Case(*priority_deadlines, default=None, output_field=DateTimeField()),
            output_field=DateTimeField(),
        )
    )


def build_action_item_dashboard(
    incidents: QuerySet[Incident],
    *,
    now: datetime,
    time_range: str = "all",
    view: str = "attention",
    team: str = "",
    q: str = "",
    page: int = 1,
) -> dict[str, Any]:
    """Aggregate cached follow-ups in SQL and load only the requested queue page."""
    now = now.astimezone(UTC)
    range_start = get_range_start(time_range, now)
    items = ActionItem.objects.filter(incident__in=incidents, created_at__lte=now)
    if range_start is not None:
        items = items.filter(created_at__gte=range_start)
    items = _with_deadline(items)
    opened = Q(status__in=(ActionItemStatus.TODO, ActionItemStatus.IN_PROGRESS))
    completed = Q(
        status=ActionItemStatus.DONE,
        completed_at__lte=now,
        completed_at__gte=F("created_at"),
    )
    flags = {
        "overdue": Q(reporting_deadline__lte=now),
        "due_soon": Q(
            reporting_deadline__gt=now,
            reporting_deadline__lte=now + timedelta(days=DUE_SOON_DAYS),
        ),
        "stalled": Q(linear_updated_at__lte=now - timedelta(days=STALLED_DAYS)),
        "unassigned": Q(assignee_id__isnull=True),
        "no_priority": Q(priority=0),
    }
    attention = Q()
    for condition in flags.values():
        attention |= condition
    aggregates: dict[str, Aggregate] = {
        "open": Count("pk", filter=opened),
        "in_progress": Count("pk", filter=Q(status=ActionItemStatus.IN_PROGRESS)),
        "todo": Count("pk", filter=Q(status=ActionItemStatus.TODO)),
        "done": Count("pk", filter=Q(status=ActionItemStatus.DONE)),
        "canceled": Count("pk", filter=Q(status=ActionItemStatus.CANCELED)),
        "high_priority_open": Count("pk", filter=opened & Q(priority__in=(1, 2))),
        **{
            name: Count("pk", filter=opened & condition)
            for name, condition in flags.items()
        },
        "attention": Count("pk", filter=opened & attention),
        "created_count": Count("pk"),
        "completed_count": Count("pk", filter=completed),
        "median_completion_days": Median(
            Extract(
                F("completed_at") - F("created_at"), "epoch", output_field=FloatField()
            )
            / Value(86400.0),
            filter=completed,
        ),
        "on_time_sample": Count(
            "pk", filter=completed & Q(reporting_deadline__isnull=False)
        ),
        "unknown_activity": Count(
            "pk", filter=opened & Q(linear_updated_at__isnull=True)
        ),
        "unknown_team": Count("pk", filter=opened & Q(linear_team_id="")),
        "unknown_completion": Count(
            "pk", filter=Q(status=ActionItemStatus.DONE, completed_at__isnull=True)
        ),
        "_on_time": Count(
            "pk", filter=completed & Q(completed_at__lte=F("reporting_deadline"))
        ),
        "_first_created_at": Min("created_at"),
    }
    for index, (_, lower, upper) in enumerate(AGING_BUCKETS):
        bucket = opened & Q(created_at__lte=now - timedelta(days=lower))
        if upper is not None:
            bucket &= Q(created_at__gt=now - timedelta(days=upper))
        aggregates[f"_age_{index}"] = Count("pk", filter=bucket)
        aggregates[f"_age_overdue_{index}"] = Count(
            "pk", filter=bucket & flags["overdue"]
        )
    summary = items.aggregate(**aggregates)
    first_created_at = summary.pop("_first_created_at")
    trend_start = range_start if range_start is not None else (first_created_at or now)
    on_time = summary.pop("_on_time")
    summary["on_time_percent"] = (
        round(on_time * 100 / summary["on_time_sample"], 1)
        if summary["on_time_sample"]
        else None
    )
    if summary["median_completion_days"] is not None:
        summary["median_completion_days"] = round(summary["median_completion_days"], 1)
    aging = [
        {
            "label": label,
            "count": summary.pop(f"_age_{index}"),
            "overdue": summary.pop(f"_age_overdue_{index}"),
        }
        for index, (label, _, _) in enumerate(AGING_BUCKETS)
    ]

    trend_interval, periods = get_trend_periods(trend_start, now)
    trend_counts = items.aggregate(
        **{
            f"{kind}_{index}": Count(
                "pk",
                filter=(completed if kind == "completed" else Q())
                & Q(
                    **{f"{field}__gte": period["start"], f"{field}__lt": period["end"]}
                ),
            )
            for index, period in enumerate(periods)
            for kind, field in (
                ("created", "created_at"),
                ("completed", "completed_at"),
            )
        }
    )
    trend = [
        {
            "start": period["start"].isoformat(),
            "end": period["end"].isoformat(),
            "label": period["label"],
            "created": trend_counts[f"created_{index}"],
            "completed": trend_counts[f"completed_{index}"],
        }
        for index, period in enumerate(periods)
    ]

    first_team_item = items.filter(linear_team_id=OuterRef("linear_team_id")).order_by(
        "created_at", "id"
    )
    teams = (
        items.order_by()
        .values("linear_team_id")
        .annotate(
            key=Subquery(first_team_item.values("linear_team_key")[:1]),
            name=Subquery(first_team_item.values("linear_team_name")[:1]),
            open=Count("pk", filter=opened),
            overdue=Count("pk", filter=opened & flags["overdue"]),
            stalled=Count("pk", filter=opened & flags["stalled"]),
            completed=Count("pk", filter=Q(status=ActionItemStatus.DONE)),
            canceled=Count("pk", filter=Q(status=ActionItemStatus.CANCELED)),
            total=Count("pk"),
        )
    )
    team_rows = []
    for team_group in teams:
        group: dict[str, Any] = dict(team_group)
        team_id = group.pop("linear_team_id")
        group["id"] = team_id or "unknown"
        group["name"] = (
            (group["name"] or group["key"] or "Unnamed Linear team")
            if team_id
            else "Team not synced"
        )
        active_total = group["completed"] + group["open"]
        group["completion_rate"] = (
            round(group["completed"] * 100 / active_total, 1) if active_total else None
        )
        team_rows.append(group)
    team_rows.sort(
        key=lambda group: (
            -group["overdue"],
            -group["stalled"],
            -group["open"],
            group["name"],
            group["id"],
        )
    )

    queue = items.filter(opened)
    if view != "open":
        queue = queue.filter(attention if view == "attention" else flags[view])
    if team:
        queue = queue.filter(linear_team_id="" if team == "unknown" else team)
    if q:
        queue = queue.alias(
            search_text=Concat(
                "title",
                Value(" "),
                "linear_identifier",
                Value(" "),
                Value(f"{settings.PROJECT_KEY}-"),
                Cast("incident_id", CharField()),
                Value(" "),
                "incident__title",
                Value(" "),
                "linear_team_name",
                Value(" "),
                "linear_team_key",
                output_field=CharField(),
            )
        ).filter(search_text__icontains=q)
    queue = queue.alias(
        risk_order=Case(
            *(
                When(condition, then=index)
                for index, condition in enumerate(flags.values())
            ),
            default=len(flags),
            output_field=IntegerField(),
        ),
        priority_order=Case(When(priority=0, then=5), default=F("priority")),
    ).order_by("risk_order", "priority_order", "created_at", "id")
    queue_count = queue.count()
    pages = max(1, ceil(queue_count / PAGE_SIZE))
    page = min(page, pages)
    page_items = queue.annotate(
        **{
            f"flag_{name}": Case(
                When(condition, then=True), default=False, output_field=BooleanField()
            )
            for name, condition in flags.items()
        }
    ).select_related("incident")[(page - 1) * PAGE_SIZE : page * PAGE_SIZE]
    serializer = DashboardActionItemSerializer()
    rows = [
        {
            **serializer.to_representation(item),
            "age_days": max(0, (now - item.created_at).days),
            "idle_days": max(0, (now - item.linear_updated_at).days)
            if item.linear_updated_at
            else None,
            "flags": [name for name in flags if getattr(item, f"flag_{name}")],
        }
        for item in page_items
    ]

    linked = Q(linear_parent_issue_id__isnull=False) & ~Q(linear_parent_issue_id="")
    refresh_cutoff = get_auto_refresh_cutoff(now)
    refresh_eligible = linked & Q(created_at__gte=refresh_cutoff)
    sync_counts = Incident.objects.filter(pk__in=incidents).aggregate(
        total=Count("pk"),
        linked=Count("pk", filter=linked),
        eligible=Count("pk", filter=refresh_eligible),
        unsynced=Count(
            "pk", filter=refresh_eligible & Q(action_items_last_synced_at__isnull=True)
        ),
        stale=Count(
            "pk",
            filter=refresh_eligible
            & Q(action_items_last_synced_at__lt=now - timedelta(days=1)),
        ),
        oldest_sync_at=Min("action_items_last_synced_at", filter=linked),
    )
    oldest_sync = sync_counts["oldest_sync_at"]
    return {
        "generated_at": now.isoformat(),
        "time_range": {
            "key": time_range,
            "label": TIME_RANGES[time_range],
            "start": range_start.isoformat() if range_start is not None else None,
            "end": now.isoformat(),
        },
        "stalled_days": STALLED_DAYS,
        "due_soon_days": DUE_SOON_DAYS,
        "summary": summary,
        "trend": {"interval": trend_interval, "buckets": trend},
        "aging": aging,
        "teams": team_rows,
        "freshness": {
            "linked_incidents": sync_counts["linked"],
            "unlinked_incidents": sync_counts["total"] - sync_counts["linked"],
            "auto_refresh_months": AUTO_REFRESH_MONTHS,
            "auto_refresh_cutoff": refresh_cutoff.isoformat(),
            "outside_refresh_window_incidents": sync_counts["linked"]
            - sync_counts["eligible"],
            "unsynced_incidents": sync_counts["unsynced"],
            "stale_incidents": sync_counts["stale"],
            "oldest_sync_at": oldest_sync.isoformat() if oldest_sync else None,
        },
        "queue": {"count": queue_count, "page": page, "pages": pages, "results": rows},
    }
