from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Event
from typing import Any
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import pytest
from django.conf import settings
from django.contrib.auth.models import User
from django.db import connection

from firetower.auth.models import (
    ExternalProfile,
    ExternalProfileType,
    require_user_profile,
)
from firetower.incidents.models import (
    ExternalLink,
    ExternalLinkType,
    Incident,
    IncidentSeverity,
    IncidentStatus,
)
from firetower.incidents.tasks import send_stale_incident_nudges
from firetower.incidents.tasks.stale_incidents import (
    _send_postmortem_reminder,
    count_business_days,
    subtract_business_days,
)
from firetower.incidents.timeline.events import record_status_changed
from firetower.integrations.services.slack import SlackReadError

# Wednesday
NOW = datetime(2026, 11, 18, 14, 30, tzinfo=UTC)
CHANNEL_ID = "C12345"


def _ts(moment: datetime) -> str:
    return f"{moment.timestamp():.6f}"


class TestBusinessDays:
    def test_subtract_skips_weekend(self):
        monday = datetime(2026, 11, 16, 14, 0, tzinfo=UTC)
        assert subtract_business_days(monday, 1) == datetime(
            2026, 11, 13, 14, 0, tzinfo=UTC
        )
        assert subtract_business_days(monday, 2) == datetime(
            2026, 11, 12, 14, 0, tzinfo=UTC
        )

    def test_count_skips_weekend(self):
        thursday = datetime(2026, 11, 12, 14, 0, tzinfo=UTC)
        assert count_business_days(thursday, NOW) == 4


@pytest.mark.django_db
class TestSendStaleIncidentNudges:
    @pytest.fixture(autouse=True)
    def _enable_nudges(self):
        with patch.dict(settings.SLACK, {"STALE_INCIDENT_NUDGES_ENABLED": True}):
            yield

    @pytest.fixture
    def slack(self):
        mock_slack = MagicMock()
        mock_slack.parse_channel_id_from_url.return_value = CHANNEL_ID
        mock_slack.get_channel_history.return_value = [
            {
                "type": "message",
                "user": "UFIRETOWER",
                "bot_id": "BFIRETOWER",
                "ts": _ts(NOW - timedelta(days=7)),
            }
        ]
        mock_slack.get_thread_replies.return_value = []
        mock_slack.post_message.return_value = "1234.5678"
        with patch(
            "firetower.incidents.tasks.stale_incidents.SlackService",
            return_value=mock_slack,
        ):
            yield mock_slack

    def _run(self, now: datetime = NOW) -> None:
        with patch("firetower.incidents.tasks.stale_incidents.timezone") as mock_tz:
            mock_tz.now.return_value = now
            send_stale_incident_nudges()

    def _make_captain(self, tz: str = "America/New_York") -> User:
        captain = User.objects.create_user(username="captain@example.com")
        ExternalProfile.objects.create(
            user=captain, type=ExternalProfileType.SLACK, external_id="UCAPTAIN"
        )
        require_user_profile(captain).timezone = tz
        require_user_profile(captain).save()
        return captain

    def _make_incident(
        self,
        status: str = IncidentStatus.ACTIVE,
        created_at: datetime = NOW - timedelta(days=7),
        status_changed_at: datetime | None = None,
        severity: str = IncidentSeverity.P3,
        **kwargs: User | datetime | bool,
    ) -> Incident:
        incident = Incident.objects.create(
            title="Test Incident",
            status=status,
            severity=severity,
            **kwargs,
        )
        Incident.objects.filter(pk=incident.pk).update(created_at=created_at)
        incident.refresh_from_db()
        ExternalLink.objects.create(
            incident=incident,
            type=ExternalLinkType.SLACK,
            url=f"https://sentry.slack.com/archives/{CHANNEL_ID}",
        )
        if status_changed_at:
            record_status_changed(
                incident, IncidentStatus.ACTIVE, status, occurred_at=status_changed_at
            )
        return incident

    def test_nudges_captain_of_quiet_stale_incident(self, slack: MagicMock):
        captain = self._make_captain()
        incident = self._make_incident(
            status=IncidentStatus.MITIGATED,
            status_changed_at=datetime(2026, 11, 11, 15, 0, tzinfo=UTC),
            captain=captain,
        )
        slack.get_channel_history.return_value = [
            {
                "type": "message",
                "user": "UHUMAN",
                "ts": _ts(datetime(2026, 11, 12, 10, 0, tzinfo=UTC)),
            },
            {
                "type": "message",
                "user": "UBOT",
                "bot_id": "BBOT",
                "ts": _ts(NOW - timedelta(hours=1)),
            },
            {
                "type": "message",
                "subtype": "channel_join",
                "user": "UJOINER",
                "ts": _ts(NOW - timedelta(hours=2)),
            },
        ]

        self._run()

        slack.post_message.assert_called_once()
        channel_id, message = slack.post_message.call_args.args
        assert channel_id == CHANNEL_ID
        assert message.startswith("<@UCAPTAIN> ")
        assert "*Mitigated* since Wednesday November 11" in message
        assert "for 4 business days" in message
        assert "`/inc resolved`" in message
        assert "snooze these reminders with `/inc snooze`." in message
        lines = message.split("\n")
        assert len(lines) == 3
        assert lines[1] == (
            "If it's fixed, run `/inc resolved`. "
            "If work is still ongoing, please provide an update."
        )
        assert lines[2].startswith("If this is expected to stay open")
        assert "`/inc mitigated`" not in message
        incident.refresh_from_db()
        assert incident.last_nudge_at == NOW

    def test_active_incident_suggests_mitigated_or_resolved(self, slack: MagicMock):
        self._make_incident()

        self._run()

        message = slack.post_message.call_args.args[1]
        assert "`/inc mitigated` or `/inc resolved`" in message
        assert not message.startswith("<@")

    def test_skips_when_human_posted_recently(self, slack: MagicMock):
        self._make_incident()
        slack.get_channel_history.return_value = [
            {"type": "message", "user": "UHUMAN", "ts": _ts(NOW - timedelta(hours=12))}
        ]

        self._run()

        slack.post_message.assert_not_called()

    def test_skips_when_human_replied_in_thread_recently(self, slack: MagicMock):
        self._make_incident()
        parent_ts = _ts(NOW - timedelta(days=6))
        slack.get_channel_history.return_value = [
            {
                "type": "message",
                "user": "UBOT",
                "bot_id": "BBOT",
                "ts": parent_ts,
                "latest_reply": _ts(NOW - timedelta(hours=3)),
            }
        ]
        slack.get_thread_replies.return_value = [
            {"type": "message", "user": "UHUMAN", "ts": _ts(NOW - timedelta(hours=3))}
        ]

        self._run()

        slack.get_thread_replies.assert_called_once_with(
            CHANNEL_ID, parent_ts, raise_on_error=True
        )
        slack.post_message.assert_not_called()

    def test_thread_with_only_bot_replies_counts_as_quiet(self, slack: MagicMock):
        self._make_incident()
        slack.get_channel_history.return_value = [
            {
                "type": "message",
                "user": "UBOT",
                "bot_id": "BBOT",
                "ts": _ts(NOW - timedelta(days=6)),
                "latest_reply": _ts(NOW - timedelta(hours=3)),
            }
        ]

        self._run()

        slack.post_message.assert_called_once()

    def test_skips_when_thread_read_fails(self, slack: MagicMock):
        self._make_incident()
        slack.get_channel_history.return_value = [
            {
                "type": "message",
                "user": "UBOT",
                "bot_id": "BBOT",
                "ts": _ts(NOW - timedelta(days=6)),
                "latest_reply": _ts(NOW - timedelta(hours=3)),
            }
        ]
        slack.get_thread_replies.side_effect = SlackReadError("boom")

        self._run()

        slack.post_message.assert_not_called()

    def test_shows_status_date_in_captain_timezone(self, slack: MagicMock):
        self._make_incident(
            status=IncidentStatus.MITIGATED,
            status_changed_at=datetime(2026, 11, 13, 1, 0, tzinfo=UTC),
            captain=self._make_captain("America/Los_Angeles"),
        )

        self._run(now=NOW + timedelta(hours=3))

        assert "since Thursday November 12" in slack.post_message.call_args.args[1]

    def test_skips_recent_status_change(self, slack: MagicMock):
        self._make_incident(status_changed_at=NOW - timedelta(hours=12))

        self._run()

        slack.post_message.assert_not_called()

    def test_skips_new_incident(self, slack: MagicMock):
        self._make_incident(created_at=NOW - timedelta(hours=12))

        self._run()

        slack.post_message.assert_not_called()

    def test_waits_three_business_days_between_nudges(self, slack: MagicMock):
        incident = self._make_incident(created_at=NOW - timedelta(days=14))
        Incident.objects.filter(pk=incident.pk).update(
            last_nudge_at=NOW - timedelta(days=2)
        )

        self._run()
        slack.post_message.assert_not_called()

        self._run(now=NOW + timedelta(days=1))
        slack.post_message.assert_called_once()

    def test_update_after_nudge_restarts_full_wait(self, slack: MagicMock):
        incident = self._make_incident(created_at=NOW - timedelta(days=14))
        Incident.objects.filter(pk=incident.pk).update(
            last_nudge_at=datetime(2026, 11, 13, 14, 0, tzinfo=UTC)
        )
        slack.get_channel_history.return_value = [
            {
                "type": "message",
                "user": "UHUMAN",
                "ts": _ts(datetime(2026, 11, 17, 10, 0, tzinfo=UTC)),
            }
        ]

        self._run()
        self._run(now=datetime(2026, 11, 19, 14, 0, tzinfo=UTC))
        slack.post_message.assert_not_called()

        self._run(now=datetime(2026, 11, 20, 14, 0, tzinfo=UTC))
        slack.post_message.assert_called_once()

    def test_skips_snoozed_incident_until_snooze_ends(self, slack: MagicMock):
        incident = self._make_incident()
        Incident.objects.filter(pk=incident.pk).update(
            nudges_snoozed_until=NOW + timedelta(days=1)
        )

        self._run()
        slack.post_message.assert_not_called()

        self._run(now=NOW + timedelta(days=1, hours=1))
        slack.post_message.assert_called_once()

    @pytest.mark.parametrize("severity", [IncidentSeverity.P0, IncidentSeverity.P1])
    def test_sends_each_postmortem_reminder_once_from_latest_mitigated_event(
        self, slack: MagicMock, severity: IncidentSeverity
    ):
        captain = self._make_captain()
        first_reminder = NOW + timedelta(days=7)
        deadline = NOW + timedelta(days=14)
        incident = self._make_incident(
            status=IncidentStatus.POSTMORTEM,
            severity=severity,
            created_at=NOW - timedelta(days=14),
            time_mitigated=NOW - timedelta(days=13),
            status_changed_at=NOW + timedelta(days=2),
            captain=captain,
            last_nudge_at=first_reminder - timedelta(hours=1),
        )
        record_status_changed(
            incident,
            IncidentStatus.ACTIVE,
            IncidentStatus.MITIGATED,
            occurred_at=NOW - timedelta(days=12),
        )
        record_status_changed(
            incident,
            IncidentStatus.MITIGATED,
            IncidentStatus.ACTIVE,
            occurred_at=NOW - timedelta(days=8),
        )
        record_status_changed(
            incident,
            IncidentStatus.ACTIVE,
            IncidentStatus.MITIGATED,
            occurred_at=NOW,
        )

        self._run(now=first_reminder - timedelta(seconds=1))
        slack.post_message.assert_not_called()

        with patch.dict(settings.SLACK, {"SLASH_COMMAND": "/testinc"}):
            self._run(now=first_reminder)
        slack.post_message.assert_called_once()
        channel, message = slack.post_message.call_args.args
        assert channel == CHANNEL_ID
        assert message.startswith("<@UCAPTAIN> It's been 5 business days")
        assert "since this incident was marked Mitigated" in message
        assert "run the postmortem by the end of the second week" in message
        assert "run `/testinc done`" in message

        self._run(now=first_reminder + timedelta(hours=1))
        self._run(now=deadline - timedelta(seconds=1))
        slack.post_message.assert_called_once()

        with patch.dict(settings.SLACK, {"SLASH_COMMAND": "/inc"}):
            self._run(now=deadline)
            self._run(now=deadline + timedelta(days=7))
        assert slack.post_message.call_count == 2
        message = slack.post_message.call_args.args[1]
        assert "10 business days" in message
        assert "Your postmortem meeting should have happened by now." in message
        assert "get it scheduled ASAP" in message
        assert "run `/inc done`" in message
        slack.get_channel_history.assert_not_called()
        slack.get_thread_replies.assert_not_called()
        incident.refresh_from_db()
        assert incident.postmortem_reminder_days_sent == 10
        assert incident.last_nudge_at == first_reminder - timedelta(hours=1)

    def test_postmortem_reminder_falls_back_to_postmortem_event(self, slack: MagicMock):
        self._make_incident(
            status=IncidentStatus.POSTMORTEM,
            severity=IncidentSeverity.P1,
            time_mitigated=NOW - timedelta(days=21),
            status_changed_at=NOW,
        )

        self._run(now=NOW + timedelta(days=6))
        slack.post_message.assert_not_called()

        self._run(now=NOW + timedelta(days=7))
        slack.post_message.assert_called_once()
        assert (
            "since this incident entered Postmortem"
            in slack.post_message.call_args.args[1]
        )

    def test_postmortem_reminder_without_status_events_uses_creation_time(
        self, slack: MagicMock
    ):
        self._make_incident(
            status=IncidentStatus.POSTMORTEM, severity=IncidentSeverity.P1
        )

        self._run()

        slack.post_message.assert_called_once()
        assert "since this incident was created" in slack.post_message.call_args.args[1]

    def test_postmortem_overdue_sends_only_latest_reminder_and_retries_failure(
        self, slack: MagicMock
    ):
        incident = self._make_incident(
            status=IncidentStatus.POSTMORTEM,
            severity=IncidentSeverity.P1,
            created_at=NOW - timedelta(days=22),
        )
        record_status_changed(
            incident,
            IncidentStatus.ACTIVE,
            IncidentStatus.MITIGATED,
            occurred_at=NOW - timedelta(days=21),
        )
        slack.post_message.return_value = None

        self._run()
        incident.refresh_from_db()
        assert incident.postmortem_reminder_days_sent == 0

        slack.post_message.return_value = "1234.5678"
        self._run(now=NOW + timedelta(hours=1))
        self._run(now=NOW + timedelta(hours=2))

        assert slack.post_message.call_count == 2
        for call in slack.post_message.call_args_list:
            assert "should have happened by now" in call.args[1]
        incident.refresh_from_db()
        assert incident.postmortem_reminder_days_sent == 10

    @pytest.mark.parametrize("mitigate_again", [True, False])
    def test_reopened_postmortem_starts_new_reminder_cycle(
        self, slack: MagicMock, mitigate_again: bool
    ):
        postmortem_at = NOW - timedelta(days=13)
        incident = self._make_incident(
            status=IncidentStatus.POSTMORTEM,
            severity=IncidentSeverity.P1,
            created_at=NOW - timedelta(days=21),
            status_changed_at=postmortem_at,
        )
        mitigated_at = NOW - timedelta(days=15)
        record_status_changed(
            incident,
            IncidentStatus.ACTIVE,
            IncidentStatus.MITIGATED,
            occurred_at=mitigated_at,
        )
        self._run()
        slack.post_message.assert_called_once()
        incident.refresh_from_db()
        assert incident.postmortem_reminder_anchor == mitigated_at
        assert incident.postmortem_reminder_days_sent == 10

        record_status_changed(
            incident,
            IncidentStatus.POSTMORTEM,
            IncidentStatus.ACTIVE,
            occurred_at=NOW + timedelta(days=1),
        )
        new_postmortem_at = NOW + timedelta(days=5)
        new_anchor = new_postmortem_at
        prior_status = IncidentStatus.ACTIVE
        if mitigate_again:
            new_anchor = NOW + timedelta(days=2)
            record_status_changed(
                incident,
                IncidentStatus.ACTIVE,
                IncidentStatus.MITIGATED,
                occurred_at=new_anchor,
            )
            prior_status = IncidentStatus.MITIGATED
        record_status_changed(
            incident,
            prior_status,
            IncidentStatus.POSTMORTEM,
            occurred_at=new_postmortem_at,
        )

        self._run(now=new_postmortem_at)
        slack.post_message.assert_called_once()
        self._run(now=new_anchor + timedelta(days=7))
        self._run(now=new_anchor + timedelta(days=14))
        assert slack.post_message.call_count == 3
        assert "5 business days" in slack.post_message.call_args_list[1].args[1]
        assert "10 business days" in slack.post_message.call_args_list[2].args[1]
        incident.refresh_from_db()
        assert incident.postmortem_reminder_anchor == new_anchor
        assert incident.postmortem_reminder_days_sent == 10

    @pytest.mark.parametrize(
        "changes",
        [
            {"status": IncidentStatus.DONE},
            {"severity": IncidentSeverity.P2},
            {"is_private": True},
        ],
    )
    def test_postmortem_send_rechecks_eligibility_from_database(
        self, slack: MagicMock, changes: dict[str, Any]
    ):
        incident = self._make_incident(
            status=IncidentStatus.POSTMORTEM, severity=IncidentSeverity.P1
        )
        Incident.objects.filter(pk=incident.pk).update(**changes)

        _send_postmortem_reminder(slack, incident, None, NOW)

        slack.post_message.assert_not_called()

    @pytest.mark.django_db(transaction=True)
    def test_overlapping_postmortem_sends_post_once(self, slack: MagicMock):
        if not connection.features.has_select_for_update_skip_locked:
            pytest.skip("Requires SELECT FOR UPDATE SKIP LOCKED")

        incident = self._make_incident(
            status=IncidentStatus.POSTMORTEM, severity=IncidentSeverity.P1
        )
        posting = Event()
        finish_posting = Event()

        def post_message(_channel, _message):
            posting.set()
            assert finish_posting.wait(timeout=10)
            return "1234.5678"

        def send_from_other_connection():
            try:
                _send_postmortem_reminder(slack, incident, None, NOW)
            finally:
                connection.close()

        slack.post_message.side_effect = post_message
        with ThreadPoolExecutor(max_workers=1) as executor:
            first_send = executor.submit(send_from_other_connection)
            try:
                assert posting.wait(timeout=10)
                _send_postmortem_reminder(slack, incident, None, NOW)
                slack.post_message.assert_called_once()
            finally:
                finish_posting.set()
            first_send.result(timeout=10)

        incident.refresh_from_db()
        assert incident.postmortem_reminder_anchor == incident.created_at
        assert incident.postmortem_reminder_days_sent == 5

    @pytest.mark.parametrize(
        "severity", [IncidentSeverity.P2, IncidentSeverity.P3, IncidentSeverity.P4]
    )
    def test_skips_postmortem_reminders_for_lower_severity(
        self, slack: MagicMock, severity: IncidentSeverity
    ):
        self._make_incident(
            status=IncidentStatus.POSTMORTEM,
            severity=severity,
            status_changed_at=NOW - timedelta(days=21),
        )

        self._run()

        slack.post_message.assert_not_called()

    @pytest.mark.parametrize("status", [IncidentStatus.DONE, IncidentStatus.CANCELED])
    def test_skips_closed_incidents(self, slack: MagicMock, status: IncidentStatus):
        self._make_incident(
            status=status,
            severity=IncidentSeverity.P1,
            created_at=NOW - timedelta(days=21),
        )

        self._run()

        slack.post_message.assert_not_called()

    @pytest.mark.parametrize(
        "status", [IncidentStatus.ACTIVE, IncidentStatus.POSTMORTEM]
    )
    def test_skips_private_incident(self, slack: MagicMock, status: IncidentStatus):
        self._make_incident(
            status=status,
            severity=IncidentSeverity.P1,
            is_private=True,
            created_at=NOW - timedelta(days=21),
        )

        self._run()

        slack.post_message.assert_not_called()

    def test_says_one_business_day_in_singular(self, slack: MagicMock):
        self._make_incident()
        slack.get_channel_history.return_value = [
            {
                "type": "message",
                "user": "UHUMAN",
                "ts": _ts(NOW - timedelta(days=1, hours=1)),
            }
        ]

        self._run()

        assert "for 1 business day." in slack.post_message.call_args.args[1]

    @pytest.mark.parametrize(
        "status", [IncidentStatus.MITIGATED, IncidentStatus.POSTMORTEM]
    )
    @pytest.mark.parametrize(
        ("day", "hour", "minute", "nudged"),
        [
            pytest.param(20, 0, 0, False, id="midnight"),
            pytest.param(20, 8, 59, False, id="before-opening"),
            pytest.param(20, 9, 0, True, id="opening"),
            pytest.param(20, 16, 59, True, id="before-closing"),
            pytest.param(20, 17, 0, False, id="closing"),
            pytest.param(21, 10, 0, False, id="saturday"),
        ],
    )
    def test_only_nudges_during_captain_business_hours(
        self,
        slack: MagicMock,
        status: IncidentStatus,
        day: int,
        hour: int,
        minute: int,
        nudged: bool,
    ):
        tz = "America/New_York"
        incident = self._make_incident(
            status=status,
            severity=IncidentSeverity.P1,
            created_at=NOW - timedelta(days=14),
            captain=self._make_captain(tz),
        )
        local_now = datetime(2026, 11, day, hour, minute, tzinfo=ZoneInfo(tz))

        self._run(now=local_now.astimezone(UTC))

        if nudged:
            slack.post_message.assert_called_once()
        else:
            slack.post_message.assert_not_called()
            incident.refresh_from_db()
            assert incident.last_nudge_at is None
            assert incident.postmortem_reminder_days_sent == 0

    def test_fetches_and_stores_missing_captain_timezone(self, slack: MagicMock):
        captain = self._make_captain(tz="")
        self._make_incident(captain=captain)
        slack.get_user_info.return_value = {"timezone": "America/New_York"}

        self._run()

        slack.get_user_info.assert_called_once_with("UCAPTAIN")
        require_user_profile(captain).refresh_from_db()
        assert require_user_profile(captain).timezone == "America/New_York"
        slack.post_message.assert_called_once()

    @pytest.mark.parametrize(
        "user_info", [None, {"timezone": ""}, {"timezone": "Not/AZone"}]
    )
    def test_uses_utc_when_captain_timezone_is_unknown(
        self, slack: MagicMock, user_info: dict[str, str] | None
    ):
        captain = self._make_captain(tz="")
        if user_info and user_info["timezone"]:
            require_user_profile(captain).timezone = user_info["timezone"]
            require_user_profile(captain).save()
        self._make_incident(captain=captain)
        slack.get_user_info.return_value = user_info

        self._run(now=datetime(2026, 11, 20, 8, 59, tzinfo=UTC))
        slack.post_message.assert_not_called()

        self._run(now=datetime(2026, 11, 20, 9, 0, tzinfo=UTC))
        slack.post_message.assert_called_once()

    def test_skips_weekends(self, slack: MagicMock):
        self._make_incident()

        self._run(now=datetime(2026, 11, 21, 14, 0, tzinfo=UTC))

        slack.post_message.assert_not_called()

    @pytest.mark.parametrize(
        "status", [IncidentStatus.ACTIVE, IncidentStatus.POSTMORTEM]
    )
    def test_disabled_by_default(self, slack: MagicMock, status: IncidentStatus):
        self._make_incident(
            status=status,
            severity=IncidentSeverity.P1,
            created_at=NOW - timedelta(days=21),
        )

        with patch.dict(settings.SLACK, {"STALE_INCIDENT_NUDGES_ENABLED": False}):
            self._run()

        slack.get_channel_history.assert_not_called()
        slack.post_message.assert_not_called()

    def test_skips_when_channel_history_is_unavailable(self, slack: MagicMock):
        self._make_incident()
        slack.get_channel_history.return_value = []

        self._run()

        slack.post_message.assert_not_called()

    def test_failed_post_does_not_record_nudge(self, slack: MagicMock):
        incident = self._make_incident()
        slack.post_message.return_value = None

        self._run()

        incident.refresh_from_db()
        assert incident.last_nudge_at is None
