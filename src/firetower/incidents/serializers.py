from dataclasses import dataclass
from typing import Any

from django.conf import settings
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.db.models.functions import Lower
from django.utils import timezone
from rest_framework import serializers

from firetower.auth.serializers import UserSerializer
from firetower.auth.services import get_or_create_user_from_email

from .action_item_periods import TIME_RANGES
from .allocation import (
    AllocatedIdentity,
    adopt_on_create_enabled,
    allocate_incident_identity,
)
from .hooks import (
    on_incident_created,
    on_incident_updated,
    on_status_channel_linked,
    on_status_channel_requested,
)
from .models import (
    USER_ADDABLE_TAG_TYPES,
    ActionItem,
    ExternalLink,
    ExternalLinkType,
    Incident,
    IncidentOrRedirect,
    IncidentStatus,
    Tag,
    TagType,
    TimelineEvent,
)
from .timeline.events import (
    record_captain_changed,
    record_incident_created,
    record_severity_changed,
    record_status_changed,
    record_title_changed,
    record_visibility_changed,
)
from .timeline.render import render_timeline_event

TAG_TYPE_TO_INCIDENT_FIELD: dict[str, str] = {
    TagType.AFFECTED_SERVICE: "affected_service_tags",
    TagType.AFFECTED_REGION: "affected_region_tags",
    TagType.ROOT_CAUSE: "root_cause_tags",
    TagType.IMPACT_TYPE: "impact_type_tags",
}


@dataclass
class ParticipantData:
    """Structure of serialized participant data."""

    name: str
    avatar_url: str | None
    role: str
    email: str


class IncidentListUISerializer(serializers.ModelSerializer):
    """
    Serializer for listing incidents.

    Minimal fields for list views - just core incident data.
    """

    # Use incident_number as "id" field for frontend
    id = serializers.CharField(source="incident_number", read_only=True)
    captain = serializers.SerializerMethodField()

    class Meta:
        model = Incident
        fields = [
            "id",
            "title",
            "description",
            "impact_summary",
            "status",
            "severity",
            "service_tier",
            "is_private",
            "created_at",
            "updated_at",
            "captain",
        ]
        read_only_fields = ["id", "created_at", "updated_at"]

    def get_captain(self, obj: Incident) -> str | None:
        if obj.captain:
            return obj.captain.get_full_name() or obj.captain.username
        return None


class ParticipantSerializer(serializers.Serializer):
    """
    Serializer for participants in incident detail view.

    Matches frontend expectation: {name, avatar_url, role, email}
    """

    name = serializers.SerializerMethodField()
    avatar_url = serializers.CharField(source="userprofile.avatar_url", read_only=True)
    role = serializers.SerializerMethodField()
    email = serializers.EmailField(read_only=True)

    def get_name(self, obj: User) -> str:
        """Get user's full name or username"""
        return obj.get_full_name() or obj.username

    def get_role(self, obj: User) -> str:
        """Get role from context, or determine based on incident"""
        # If role is explicitly provided in context, use it
        explicit_role = self.context.get("role")
        if explicit_role:
            return explicit_role

        # Otherwise determine from incident
        incident = self.context.get("incident")
        if not incident:
            return "Participant"

        if incident.captain == obj:
            return "Captain"
        elif incident.reporter == obj:
            return "Reporter"
        return "Participant"


class IncidentDetailUISerializer(serializers.ModelSerializer):
    """
    Serializer for incident detail view.

    Matches frontend expectations from transformers.py
    """

    # Use incident_number as "id" field for frontend compatibility
    id = serializers.CharField(source="incident_number", read_only=True)

    # Full nested user data for captain/reporter
    # Participants with role information (includes captain and reporter)
    participants = serializers.SerializerMethodField()

    # Tags as arrays of strings (not full objects)
    affected_service_tags = serializers.ListField(
        child=serializers.CharField(),
        source="affected_service_tag_names",
        read_only=True,
    )
    root_cause_tags = serializers.ListField(
        child=serializers.CharField(), source="root_cause_tag_names", read_only=True
    )
    impact_type_tags = serializers.ListField(
        child=serializers.CharField(), source="impact_type_tag_names", read_only=True
    )
    affected_region_tags = serializers.ListField(
        child=serializers.CharField(),
        source="affected_region_tag_names",
        read_only=True,
    )

    # External links as dict for easy frontend access
    external_links = serializers.DictField(source="external_links_dict", read_only=True)

    class Meta:
        model = Incident
        fields = [
            "id",
            "title",
            "description",
            "impact_summary",
            "status",
            "severity",
            "service_tier",
            "is_private",
            "participants",
            "affected_service_tags",
            "affected_region_tags",
            "root_cause_tags",
            "impact_type_tags",
            "external_links",
            "created_at",
            "updated_at",
            "time_started",
            "time_detected",
            "time_analyzed",
            "time_mitigated",
            "time_recovered",
            "total_downtime",
        ]
        read_only_fields = [
            "id",
            "created_at",
            "updated_at",
            "time_started",
            "time_detected",
            "time_analyzed",
            "time_mitigated",
            "time_recovered",
        ]

    def get_participants(self, obj: Incident) -> list[ParticipantData]:
        """
        Get all participants with their roles, with captain and reporter at the top.

        Order:
        1. Captain (if exists)
        2. Reporter (if exists) - same user can appear twice if also captain
        3. Other participants (excluding captain/reporter)
        """
        participants_list = []
        seen_users = set()

        # Add captain first with explicit role
        if obj.captain:
            serializer = ParticipantSerializer(
                obj.captain, context={"incident": obj, "role": "Captain"}
            )
            participants_list.append(serializer.data)
            seen_users.add(obj.captain.id)

        # Add reporter second with explicit role (even if same as captain)
        if obj.reporter:
            serializer = ParticipantSerializer(
                obj.reporter, context={"incident": obj, "role": "Reporter"}
            )
            participants_list.append(serializer.data)
            seen_users.add(obj.reporter.id)

        # Add other participants (excluding those who are captain or reporter)
        for participant in obj.participants.all():
            if participant.id not in seen_users:
                serializer = ParticipantSerializer(
                    participant, context={"incident": obj, "role": "Participant"}
                )
                participants_list.append(serializer.data)
                seen_users.add(participant.id)

        return participants_list


class IncidentStatusSerializer(serializers.ModelSerializer):
    """Serializer that exposes only the incident's status."""

    id = serializers.CharField(source="incident_number", read_only=True)

    class Meta:
        model = Incident
        fields = ["id", "status"]
        read_only_fields = ["id", "status"]


class TimelineEventSerializer(serializers.ModelSerializer):
    actor = UserSerializer(read_only=True, allow_null=True)
    summary = serializers.SerializerMethodField()

    class Meta:
        model = TimelineEvent
        fields = [
            "id",
            "source",
            "event_type",
            "occurred_at",
            "created_at",
            "actor",
            "summary",
            "payload",
            "link_url",
            "external_id",
        ]
        read_only_fields = fields

    def get_summary(self, obj: TimelineEvent) -> str:
        return render_timeline_event(obj)


class IncidentReadSerializer(serializers.ModelSerializer):
    """
    Serializer for reading incidents via the service API.

    Returns all incident data with simplified formats:
    - captain/reporter/participants as emails
    - tags as lists of strings
    - external_links as dict
    """

    id = serializers.CharField(source="incident_number", read_only=True)
    captain = serializers.SerializerMethodField()
    reporter = serializers.SerializerMethodField()
    participants = serializers.SerializerMethodField()
    affected_service_tags = serializers.ListField(
        child=serializers.CharField(),
        source="affected_service_tag_names",
        read_only=True,
    )
    root_cause_tags = serializers.ListField(
        child=serializers.CharField(), source="root_cause_tag_names", read_only=True
    )
    impact_type_tags = serializers.ListField(
        child=serializers.CharField(), source="impact_type_tag_names", read_only=True
    )
    affected_region_tags = serializers.ListField(
        child=serializers.CharField(),
        source="affected_region_tag_names",
        read_only=True,
    )
    external_links = serializers.DictField(source="external_links_dict", read_only=True)

    class Meta:
        model = Incident
        fields = [
            "id",
            "title",
            "description",
            "impact_summary",
            "status",
            "severity",
            "service_tier",
            "is_private",
            "captain",
            "reporter",
            "participants",
            "affected_service_tags",
            "affected_region_tags",
            "root_cause_tags",
            "impact_type_tags",
            "external_links",
            "created_at",
            "updated_at",
            "time_started",
            "time_detected",
            "time_analyzed",
            "time_mitigated",
            "time_recovered",
            "total_downtime",
        ]

    def get_captain(self, obj: Incident) -> str | None:
        """Return captain email or None if not set"""
        return obj.captain.email if obj.captain else None

    def get_reporter(self, obj: Incident) -> str | None:
        """Return reporter email or None if not set"""
        return obj.reporter.email if obj.reporter else None

    def get_participants(self, obj: Incident) -> list[str]:
        """Return list of participant emails"""
        return [user.email for user in obj.participants.all()]


class UserEmailField(serializers.EmailField):
    """Field that accepts email and converts to User instance."""

    def run_validation(self, data: str) -> User:
        # Validate as email first (runs email format validators)
        email = super().run_validation(data)
        # Get or create user from email (provisions from Slack if needed)
        user = get_or_create_user_from_email(email)
        if user is None:
            raise serializers.ValidationError(
                f"Could not create user with email '{email}'"
            )
        return user

    def to_representation(self, value: User | None) -> str | None:
        return value.email if value else None


class IncidentWriteSerializer(serializers.ModelSerializer):
    """
    Serializer for creating and updating incidents via the service API.

    Required fields: title, severity, captain, reporter
    Optional fields: description, impact_summary, status, is_private (default: False),
                     external_links, affected_service_tags, affected_region_tags,
                     root_cause_tags, impact_type_tags, create_status_channel

    create_status_channel: Write-only. When true, create a status channel even if
    the incident is private or not P0/P1. On update, does nothing if one already
    exists.

    captain/reporter: Email address of the user
    external_links format: {"slack": "url", "linear": "url", ...}
    - Merges with existing links (only updates provided links)
    - Use null to delete a specific link: {"slack": null}
    - Omit external_links field to leave existing links unchanged

    affected_service_tags/affected_region_tags/root_cause_tags/impact_type_tags format: ["tag1", "tag2", ...]
    - Replaces all existing tags with the provided list
    - Tags must already exist (create via POST /api/tags/)
    - Omit field to leave existing tags unchanged
    """

    id = serializers.CharField(source="incident_number", read_only=True)
    status = serializers.CharField(required=False)
    captain = UserEmailField(required=True)
    reporter = UserEmailField(required=True)
    external_links = serializers.DictField(
        child=serializers.CharField(allow_null=True),
        required=False,
        allow_null=False,
        write_only=True,
    )
    affected_service_tags = serializers.ListField(
        child=serializers.CharField(),
        source="affected_service_tag_names",
        required=False,
    )
    root_cause_tags = serializers.ListField(
        child=serializers.CharField(), source="root_cause_tag_names", required=False
    )
    impact_type_tags = serializers.ListField(
        child=serializers.CharField(), source="impact_type_tag_names", required=False
    )
    affected_region_tags = serializers.ListField(
        child=serializers.CharField(),
        source="affected_region_tag_names",
        required=False,
    )
    create_status_channel = serializers.BooleanField(
        required=False, default=False, write_only=True
    )

    class Meta:
        model = Incident
        fields = [
            "id",
            "title",
            "description",
            "impact_summary",
            "status",
            "severity",
            "service_tier",
            "is_private",
            "captain",
            "reporter",
            "external_links",
            "affected_service_tags",
            "affected_region_tags",
            "root_cause_tags",
            "impact_type_tags",
            "time_started",
            "time_detected",
            "time_analyzed",
            "time_mitigated",
            "time_recovered",
            "total_downtime",
            "create_status_channel",
        ]
        extra_kwargs = {
            "is_private": {"required": False},
            "service_tier": {"required": False},
        }

    def validate_total_downtime(self, value: int) -> int:
        if value is not None and value < 0:
            raise serializers.ValidationError("Downtime cannot be negative.")
        return value

    def validate_status(self, value: str) -> str:
        status_map = {s.lower(): s for s in IncidentStatus.values}
        normalized = status_map.get(value.lower())
        if normalized is None:
            valid = ", ".join(IncidentStatus.values)
            raise serializers.ValidationError(
                f"Invalid status '{value}'. Must be one of: {valid}"
            )
        return normalized

    def _validate_tags_exist(self, value: list[str], tag_type: str) -> list[str]:
        value_lower = {v.lower() for v in value}
        existing = set(
            Tag.objects.filter(type=tag_type)
            .annotate(name_lower=Lower("name"))
            .filter(name_lower__in=value_lower)
            .values_list("name_lower", flat=True)
        )
        missing = [v for v in value if v.lower() not in existing]
        if missing:
            raise serializers.ValidationError(
                f"Tag '{missing[0]}' does not exist for type {tag_type}"
            )

        archived_qs = Tag.objects.filter(type=tag_type, archived=True)
        if isinstance(self.instance, Incident):
            current_tags = getattr(self.instance, TAG_TYPE_TO_INCIDENT_FIELD[tag_type])
            archived_qs = archived_qs.exclude(pk__in=current_tags.values("pk"))
        archived = set(
            archived_qs.annotate(name_lower=Lower("name"))
            .filter(name_lower__in=value_lower)
            .values_list("name_lower", flat=True)
        )
        newly_added_archived = [v for v in value if v.lower() in archived]
        if newly_added_archived:
            raise serializers.ValidationError(
                f"Tag '{newly_added_archived[0]}' is archived and can't be added"
            )
        return value

    def validate_affected_service_tags(self, value: list[str]) -> list[str]:
        return self._validate_tags_exist(value, TagType.AFFECTED_SERVICE)

    def validate_root_cause_tags(self, value: list[str]) -> list[str]:
        return self._validate_tags_exist(value, TagType.ROOT_CAUSE)

    def validate_impact_type_tags(self, value: list[str]) -> list[str]:
        return self._validate_tags_exist(value, TagType.IMPACT_TYPE)

    def validate_affected_region_tags(self, value: list[str]) -> list[str]:
        return self._validate_tags_exist(value, TagType.AFFECTED_REGION)

    def validate_external_links(
        self, value: dict[str, str | None]
    ) -> dict[str, str | None]:
        """Validate external link types and URLs"""
        valid_types = [link_type.lower() for link_type in ExternalLinkType.values]

        for link_type, url in value.items():
            if link_type.lower() not in valid_types:
                raise serializers.ValidationError(
                    f"Invalid link type '{link_type}'. Must be one of: {', '.join(valid_types)}"
                )

            # Validate URL format if not null
            if url is not None:
                url_validator = serializers.URLField()
                try:
                    url_validator.run_validation(url)
                except serializers.ValidationError as e:
                    raise serializers.ValidationError(
                        f"Invalid URL for {link_type}: {e.detail[0]}"
                    )

        return value

    def _auto_compute_downtime(self, instance: Incident, validated_data: dict) -> None:
        if "total_downtime" in validated_data:
            return
        if (
            "time_started" not in validated_data
            and "time_recovered" not in validated_data
        ):
            return
        if instance.time_started and instance.time_recovered:
            delta = instance.time_recovered - instance.time_started
            if delta.total_seconds() < 0:
                return
            instance.total_downtime = int(delta.total_seconds() / 60)
            instance.save(update_fields=["total_downtime"])

    def _get_actor(self) -> User | None:
        acting_user = self.context.get("acting_user")
        if isinstance(acting_user, User) and acting_user.is_authenticated:
            return acting_user

        request = self.context.get("request")
        request_user = request.user if request else None
        if isinstance(request_user, User) and request_user.is_authenticated:
            return request_user
        return None

    def create(self, validated_data: dict) -> Incident:
        """Create incident with external links and tags."""
        external_links_data = validated_data.pop("external_links", None)
        affected_service_tag_names = validated_data.pop(
            "affected_service_tag_names", None
        )
        affected_region_tag_names = validated_data.pop(
            "affected_region_tag_names", None
        )
        root_cause_tag_names = validated_data.pop("root_cause_tag_names", None)
        impact_type_tag_names = validated_data.pop("impact_type_tag_names", None)
        create_status_channel = validated_data.pop("create_status_channel", False)

        identity: AllocatedIdentity | None = None
        if adopt_on_create_enabled():
            identity = allocate_incident_identity()
            validated_data["id"] = identity.inc_id
            if identity.linear_issue_uuid:
                validated_data["linear_parent_issue_id"] = identity.linear_issue_uuid

        actor = self._get_actor()
        with transaction.atomic():
            incident = super().create(validated_data)

            if identity is not None:
                incident._allocated_identity = identity

            if external_links_data:
                for link_type, url in external_links_data.items():
                    if url is not None:
                        ExternalLink.objects.create(
                            incident=incident,
                            type=link_type.upper(),
                            url=url,
                        )

            if affected_service_tag_names:
                tags = Tag.objects.annotate(name_lower=Lower("name")).filter(
                    name_lower__in=[n.lower() for n in affected_service_tag_names],
                    type=TagType.AFFECTED_SERVICE,
                )
                incident.affected_service_tags.set(tags)

            if affected_region_tag_names:
                tags = Tag.objects.annotate(name_lower=Lower("name")).filter(
                    name_lower__in=[n.lower() for n in affected_region_tag_names],
                    type=TagType.AFFECTED_REGION,
                )
                incident.affected_region_tags.set(tags)

            if root_cause_tag_names:
                tags = Tag.objects.annotate(name_lower=Lower("name")).filter(
                    name_lower__in=[n.lower() for n in root_cause_tag_names],
                    type=TagType.ROOT_CAUSE,
                )
                incident.root_cause_tags.set(tags)

            if impact_type_tag_names:
                tags = Tag.objects.annotate(name_lower=Lower("name")).filter(
                    name_lower__in=[n.lower() for n in impact_type_tag_names],
                    type=TagType.IMPACT_TYPE,
                )
                incident.impact_type_tags.set(tags)

            self._auto_compute_downtime(incident, validated_data)
            record_incident_created(
                incident,
                severity=incident.severity,
                actor=actor,
                occurred_at=incident.created_at,
            )

        if settings.HOOKS_ENABLED and not self.context.get("skip_hooks"):
            on_incident_created(
                incident,
                skip_paging=self.context.get("skip_paging", False),
                alert_url=self.context.get("alert_url", ""),
                create_status_channel=create_status_channel,
            )

        return incident

    def update(self, instance: Incident, validated_data: dict) -> Incident:
        """Update an incident and its serializer-managed related data."""
        external_links_data = validated_data.pop("external_links", None)
        affected_service_tag_names = validated_data.pop(
            "affected_service_tag_names", None
        )
        affected_region_tag_names = validated_data.pop(
            "affected_region_tag_names", None
        )
        root_cause_tag_names = validated_data.pop("root_cause_tag_names", None)
        impact_type_tag_names = validated_data.pop("impact_type_tag_names", None)
        create_status_channel = validated_data.pop("create_status_channel", False)
        actor = self._get_actor()

        with transaction.atomic():
            instance = Incident.objects.select_for_update().get(pk=instance.pk)
            expected_status = self.context.get("expected_status")
            if expected_status is not None and instance.status != expected_status:
                raise serializers.ValidationError(
                    {
                        "status": f"Expected {expected_status}; incident is {instance.status}."
                    }
                )
            old_title = instance.title
            old_status = instance.status
            old_severity = instance.severity
            old_captain = instance.captain
            old_captain_id = instance.captain_id
            old_is_private = instance.is_private

            instance = super().update(instance, validated_data)

            status_channel_linked = False
            if external_links_data is not None:
                for link_type, url in external_links_data.items():
                    link_type_upper = link_type.upper()
                    if url is None:
                        ExternalLink.objects.filter(
                            incident=instance, type=link_type_upper
                        ).delete()
                    else:
                        if link_type_upper == ExternalLinkType.SLACK_STATUS:
                            status_channel_linked = not ExternalLink.objects.filter(
                                incident=instance, type=link_type_upper, url=url
                            ).exists()
                        ExternalLink.objects.update_or_create(
                            incident=instance,
                            type=link_type_upper,
                            defaults={"url": url},
                        )

            if affected_service_tag_names is not None:
                tags = Tag.objects.annotate(name_lower=Lower("name")).filter(
                    name_lower__in=[n.lower() for n in affected_service_tag_names],
                    type=TagType.AFFECTED_SERVICE,
                )
                instance.affected_service_tags.set(tags)

            if affected_region_tag_names is not None:
                tags = Tag.objects.annotate(name_lower=Lower("name")).filter(
                    name_lower__in=[n.lower() for n in affected_region_tag_names],
                    type=TagType.AFFECTED_REGION,
                )
                instance.affected_region_tags.set(tags)

            if root_cause_tag_names is not None:
                tags = Tag.objects.annotate(name_lower=Lower("name")).filter(
                    name_lower__in=[n.lower() for n in root_cause_tag_names],
                    type=TagType.ROOT_CAUSE,
                )
                instance.root_cause_tags.set(tags)

            if impact_type_tag_names is not None:
                tags = Tag.objects.annotate(name_lower=Lower("name")).filter(
                    name_lower__in=[n.lower() for n in impact_type_tag_names],
                    type=TagType.IMPACT_TYPE,
                )
                instance.impact_type_tags.set(tags)

            self._auto_compute_downtime(instance, validated_data)

            title_changed = instance.title != old_title
            status_changed = instance.status != old_status
            severity_changed = instance.severity != old_severity
            captain_changed = instance.captain_id != old_captain_id
            visibility_changed = instance.is_private != old_is_private
            tracked_changes = any(
                (
                    title_changed,
                    status_changed,
                    severity_changed,
                    captain_changed,
                    visibility_changed,
                )
            )

            if status_changed and instance.nudges_snoozed_until:
                instance.nudges_snoozed_until = None
                instance.save(update_fields=["nudges_snoozed_until"])

            if tracked_changes:
                occurred_at = timezone.now()
                if status_changed:
                    record_status_changed(
                        instance,
                        old_status,
                        instance.status,
                        actor=actor,
                        occurred_at=occurred_at,
                    )
                if severity_changed:
                    record_severity_changed(
                        instance,
                        old_severity,
                        instance.severity,
                        actor=actor,
                        occurred_at=occurred_at,
                    )
                if captain_changed:
                    record_captain_changed(
                        instance,
                        old_captain,
                        instance.captain,
                        actor=actor,
                        occurred_at=occurred_at,
                    )
                if title_changed:
                    record_title_changed(
                        instance,
                        old_title,
                        instance.title,
                        actor=actor,
                        occurred_at=occurred_at,
                    )
                if visibility_changed:
                    record_visibility_changed(
                        instance,
                        old_is_private,
                        instance.is_private,
                        actor=actor,
                        occurred_at=occurred_at,
                    )

        hooks_enabled = settings.HOOKS_ENABLED and not self.context.get("skip_hooks")
        if tracked_changes and hooks_enabled:
            on_incident_updated(
                instance,
                old_title=old_title if title_changed else None,
                old_status=old_status if status_changed else None,
                old_severity=old_severity if severity_changed else None,
                captain_changed=captain_changed,
                visibility_changed=visibility_changed,
                actor=actor,
            )

        if create_status_channel and hooks_enabled:
            on_status_channel_requested(instance)

        if status_channel_linked and hooks_enabled:
            on_status_channel_linked(instance)

        return instance


class TagSerializer(serializers.ModelSerializer):
    class Meta:
        model = Tag
        fields = ["name"]

    def to_representation(self, instance: Tag) -> str:
        return instance.name


class TagCreateSerializer(serializers.ModelSerializer):
    class Meta:
        model = Tag
        fields = ["name", "type"]

    def validate_type(self, value: str) -> str:
        if value not in USER_ADDABLE_TAG_TYPES:
            raise serializers.ValidationError(
                f"Tags of type '{value}' cannot be created via API"
            )
        return value

    def create(self, validated_data: dict[str, Any]) -> Tag:
        try:
            return Tag.objects.create(**validated_data)
        except DjangoValidationError as e:
            raise serializers.ValidationError(e.message_dict)


class ActionItemSerializer(serializers.ModelSerializer):
    assignee_name = serializers.SerializerMethodField()
    assignee_avatar_url = serializers.SerializerMethodField()
    slo_deadline = serializers.SerializerMethodField()

    class Meta:
        model = ActionItem
        fields = [
            "linear_identifier",
            "title",
            "status",
            "priority",
            "relation_type",
            "assignee_name",
            "assignee_avatar_url",
            "url",
            "slo_deadline",
        ]

    def get_assignee_name(self, obj: ActionItem) -> str | None:
        if obj.assignee:
            return obj.assignee.get_full_name() or obj.assignee.username
        return None

    def get_assignee_avatar_url(self, obj: ActionItem) -> str | None:
        if obj.assignee and hasattr(obj.assignee, "userprofile"):
            return obj.assignee.userprofile.avatar_url or None
        return None

    def get_slo_deadline(self, obj: ActionItem) -> str | None:
        deadline = obj.deadline
        return deadline.isoformat() if deadline else None


class ActionItemDashboardQuerySerializer(serializers.Serializer):
    time_range = serializers.ChoiceField(choices=TIME_RANGES, default="all")
    severity = serializers.ChoiceField(
        choices=["P0", "P1", "P2", "P3", "P4"], required=False
    )
    view = serializers.ChoiceField(
        choices=[
            "attention",
            "open",
            "overdue",
            "due_soon",
            "stalled",
            "unassigned",
            "no_priority",
        ],
        default="attention",
    )
    team = serializers.CharField(max_length=36, required=False)
    q = serializers.CharField(max_length=200, required=False, allow_blank=True)
    page = serializers.IntegerField(min_value=1, max_value=100000, default=1)

    def validate_team(self, value: str) -> str:
        if value == "unknown":
            return value
        return str(serializers.UUIDField().run_validation(value))


class DashboardActionItemSerializer(ActionItemSerializer):
    incident_id = serializers.CharField(source="incident.incident_number")
    incident_title = serializers.CharField(source="incident.title")
    incident_severity = serializers.CharField(source="incident.severity")
    deadline_source = serializers.CharField(read_only=True, allow_null=True)
    due_date = serializers.DateField(
        source="linear_due_date", read_only=True, allow_null=True
    )

    class Meta(ActionItemSerializer.Meta):
        fields = [
            *[
                field
                for field in ActionItemSerializer.Meta.fields
                if not field.startswith("assignee_")
            ],
            "id",
            "incident_id",
            "incident_title",
            "incident_severity",
            "linear_team_id",
            "linear_team_key",
            "linear_team_name",
            "deadline_source",
            "due_date",
            "created_at",
            "linear_updated_at",
        ]


class IncidentOrRedirectReadSerializer(serializers.Serializer):
    def to_representation(self, instance: IncidentOrRedirect) -> dict[str, Any]:
        serializer = IncidentDetailUISerializer()
        if instance.incident:
            return {
                "incident": serializer.to_representation(instance.incident),
            }
        return {
            "redirect": instance.redirect,
        }
