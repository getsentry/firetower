from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from django.conf import settings
from django.contrib.auth.models import User
from django.db import OperationalError
from pytest_django import Settings

from firetower.auth.models import ExternalProfile, ExternalProfileType
from firetower.incidents.allocation import LinearUnavailable
from firetower.incidents.models import Incident, IncidentSeverity, Tag, TagType
from firetower.slack_app.bolt import handle_command
from firetower.slack_app.handlers.new_incident import (
    _build_new_incident_modal,
    _create_fallback_channel,
    handle_new_command,
    handle_new_incident_submission,
    handle_severity_action,
    handle_tag_options,
)
from firetower.slack_app.handlers.utils import _resolve_tag_values


@pytest.mark.django_db
class TestNewSubcommandRouting:
    def _make_body(self, text: str = "", command: str = "/ft"):
        return {"text": text, "command": command}

    def _make_command(self, command: str = "/ft", text: str = ""):
        return {"command": command, "text": text}

    @patch("firetower.slack_app.bolt.get_bolt_app")
    @patch("firetower.slack_app.bolt.statsd")
    def test_new_subcommand_routes_correctly(
        self, mock_statsd: MagicMock, mock_get_bolt_app: MagicMock
    ):
        ack = MagicMock()
        respond = MagicMock()
        body = self._make_body(text="new")
        body["trigger_id"] = "T12345"
        command = self._make_command()

        handle_command(ack=ack, body=body, command=command, respond=respond)

        ack.assert_called_once()
        mock_get_bolt_app.return_value.client.views_open.assert_called_once()


@pytest.mark.django_db
class TestNewIncidentModal:
    @patch("firetower.slack_app.bolt.get_bolt_app")
    def test_new_opens_modal(self, mock_get_bolt_app: MagicMock):
        ack = MagicMock()
        body = {"trigger_id": "T12345"}
        command = {"text": "new"}
        respond = MagicMock()

        handle_new_command(ack, body, command, respond)

        ack.assert_called_once()
        mock_get_bolt_app.return_value.client.views_open.assert_called_once()
        view = mock_get_bolt_app.return_value.client.views_open.call_args[1]["view"]
        assert view["callback_id"] == "new_incident_modal"
        assert view["type"] == "modal"

    @patch("firetower.slack_app.bolt.get_bolt_app")
    def test_new_modal_has_minimal_blocks(self, mock_get_bolt_app: MagicMock):
        """The /inc new modal should only require title + severity. Affected
        services is optional; other tag blocks are deferred to /inc mitigated
        and /inc resolved."""
        ack = MagicMock()
        body = {"trigger_id": "T12345"}
        command = {"text": "new"}
        respond = MagicMock()

        handle_new_command(ack, body, command, respond)

        view = mock_get_bolt_app.return_value.client.views_open.call_args[1]["view"]
        block_ids = [b["block_id"] for b in view["blocks"] if "block_id" in b]
        assert set(block_ids) == {
            "captain_block",
            "severity_block",
            "title_block",
            "description_block",
            "impact_summary_block",
            "alert_url_block",
            "affected_service_block",
            "options_block",
        }

    @patch("firetower.slack_app.bolt.get_bolt_app")
    def test_modal_omits_incident_page_hint(self, mock_get_bolt_app: MagicMock):
        ack = MagicMock()
        body = {"trigger_id": "T12345"}
        command = {"text": "new"}
        respond = MagicMock()

        handle_new_command(ack, body, command, respond)

        view = mock_get_bolt_app.return_value.client.views_open.call_args[1]["view"]
        rendered = str(view["blocks"])
        assert "incident page" not in rendered
        assert "Missing a service or region" not in rendered


def _get_options_block(modal: dict[str, Any]) -> dict[str, Any]:
    return next(b for b in modal["blocks"] if b.get("block_id") == "options_block")


def _option_values(modal: dict[str, Any]) -> set[str]:
    block = _get_options_block(modal)
    return {o["value"] for o in block["element"]["options"]}


def _initial_values(modal: dict[str, Any]) -> set[str]:
    block = _get_options_block(modal)
    return {o["value"] for o in block["element"].get("initial_options", [])}


class TestBuildNewIncidentModal:
    @pytest.mark.parametrize("project_key,enabled", [("TESTINC", True), ("INC", False)])
    def test_force_degraded_option_only_in_test(
        self, settings: Settings, project_key: str, enabled: bool
    ):
        settings.PROJECT_KEY = project_key
        modal = _build_new_incident_modal(
            severity="P3", selected_options={"force_degraded"}
        )
        assert ("force_degraded" in _option_values(modal)) == enabled
        assert ("force_degraded" in _initial_values(modal)) == enabled

    def test_skip_paging_option_present_for_p0(self):
        modal = _build_new_incident_modal(severity="P0")
        assert "skip_paging" in _option_values(modal)
        assert "skip_paging" not in _initial_values(modal)

    def test_skip_paging_option_present_for_p1(self):
        modal = _build_new_incident_modal(severity="P1")
        assert "skip_paging" in _option_values(modal)

    def test_skip_paging_option_absent_for_p3(self):
        modal = _build_new_incident_modal(severity="P3")
        assert "skip_paging" not in _option_values(modal)

    def test_skip_paging_option_absent_by_default(self):
        modal = _build_new_incident_modal()
        assert "skip_paging" not in _option_values(modal)

    def test_status_channel_option_present_for_low_severity(self):
        modal = _build_new_incident_modal(severity="P2")
        assert "create_status_channel" in _option_values(modal)
        assert "create_status_channel" not in _initial_values(modal)

    def test_status_channel_option_present_for_high_severity(self):
        modal = _build_new_incident_modal(severity="P1")
        assert "create_status_channel" in _option_values(modal)
        assert "create_status_channel" not in _initial_values(modal)

    def test_selected_options_preserves_status_channel_for_high_severity(self):
        modal = _build_new_incident_modal(
            severity="P0", selected_options={"create_status_channel"}
        )
        assert _initial_values(modal) == {"create_status_channel"}

    def test_private_option_always_present(self):
        modal = _build_new_incident_modal()
        assert "private" in _option_values(modal)

    def test_selected_options_preserves_private(self):
        modal = _build_new_incident_modal(
            severity="P0", selected_options={"private", "skip_paging"}
        )
        assert _initial_values(modal) == {"private", "skip_paging"}

    def test_selected_options_preserves_private_for_low_severity(self):
        modal = _build_new_incident_modal(severity="P3", selected_options={"private"})
        assert _initial_values(modal) == {"private"}

    def test_selected_options_drops_skip_paging_for_low_severity(self):
        modal = _build_new_incident_modal(
            severity="P3", selected_options={"private", "skip_paging"}
        )
        assert "skip_paging" not in _initial_values(modal)
        assert "private" in _initial_values(modal)

    def test_selected_options_empty_set_clears_defaults(self):
        modal = _build_new_incident_modal(severity="P0", selected_options=set())
        assert _initial_values(modal) == set()

    def test_severity_block_has_dispatch_action(self):
        modal = _build_new_incident_modal()
        severity_block = next(
            b for b in modal["blocks"] if b.get("block_id") == "severity_block"
        )
        assert severity_block.get("dispatch_action") is True

    def test_alert_url_block_present_and_optional(self):
        modal = _build_new_incident_modal()
        alert_url_block = next(
            b for b in modal["blocks"] if b.get("block_id") == "alert_url_block"
        )
        assert alert_url_block["optional"] is True
        assert alert_url_block["element"]["type"] == "url_text_input"
        assert alert_url_block["element"]["action_id"] == "alert_url"

    def test_affected_service_block_present_and_optional(self):
        modal = _build_new_incident_modal()
        block = next(
            b for b in modal["blocks"] if b.get("block_id") == "affected_service_block"
        )
        assert block["optional"] is True
        assert block["element"]["type"] == "multi_external_select"
        assert block["element"]["action_id"] == "affected_service_tags"


class TestSeverityAction:
    def test_updates_view_with_skip_paging_for_p0(self):
        ack = MagicMock()
        client = MagicMock()
        body = {
            "view": {
                "id": "V_TEST",
                "callback_id": "new_incident_modal",
                "private_metadata": "",
                "state": {
                    "values": {
                        "severity_block": {
                            "severity": {
                                "selected_option": {"value": "P0"},
                            }
                        }
                    }
                },
            }
        }

        handle_severity_action(ack, body, client)

        ack.assert_called_once()
        client.views_update.assert_called_once()
        updated_view = client.views_update.call_args[1]["view"]
        assert "skip_paging" in _option_values(updated_view)
        assert "skip_paging" not in _initial_values(updated_view)

    def test_removes_skip_paging_for_p3(self):
        ack = MagicMock()
        client = MagicMock()
        body = {
            "view": {
                "id": "V_TEST",
                "callback_id": "new_incident_modal",
                "private_metadata": "",
                "state": {
                    "values": {
                        "severity_block": {
                            "severity": {
                                "selected_option": {"value": "P3"},
                            }
                        }
                    }
                },
            }
        }

        handle_severity_action(ack, body, client)

        ack.assert_called_once()
        updated_view = client.views_update.call_args[1]["view"]
        assert "skip_paging" not in _option_values(updated_view)

    def test_preserves_private_selection_on_severity_change(self):
        ack = MagicMock()
        client = MagicMock()
        body = {
            "view": {
                "id": "V_TEST",
                "callback_id": "new_incident_modal",
                "private_metadata": "",
                "state": {
                    "values": {
                        "severity_block": {
                            "severity": {
                                "selected_option": {"value": "P1"},
                            }
                        },
                        "options_block": {
                            "incident_options": {
                                "selected_options": [{"value": "private"}]
                            }
                        },
                    }
                },
            }
        }

        handle_severity_action(ack, body, client)

        updated_view = client.views_update.call_args[1]["view"]
        assert "private" in _initial_values(updated_view)

    def test_preserves_captain_initial_user_on_severity_change(self):
        ack = MagicMock()
        client = MagicMock()
        body = {
            "user": {"id": "U_OPENER"},
            "view": {
                "id": "V_TEST",
                "callback_id": "new_incident_modal",
                "private_metadata": "",
                "state": {
                    "values": {
                        "severity_block": {
                            "severity": {
                                "selected_option": {"value": "P0"},
                            }
                        },
                    }
                },
            },
        }

        handle_severity_action(ack, body, client)

        updated_view = client.views_update.call_args[1]["view"]
        captain_block = next(
            b for b in updated_view["blocks"] if b.get("block_id") == "captain_block"
        )
        assert captain_block["element"]["initial_user"] == "U_OPENER"

    def test_ignores_non_new_incident_modal(self):
        ack = MagicMock()
        client = MagicMock()
        body = {
            "view": {
                "id": "V_TEST",
                "callback_id": "other_modal",
                "state": {
                    "values": {
                        "severity_block": {
                            "severity": {
                                "selected_option": {"value": "P0"},
                            }
                        }
                    }
                },
            }
        }

        handle_severity_action(ack, body, client)

        ack.assert_called_once()
        client.views_update.assert_not_called()


@pytest.mark.django_db
class TestNewIncidentSubmission:
    def setup_method(self):
        self.user = User.objects.create_user(
            username="test@example.com",
            email="test@example.com",
            first_name="Test",
            last_name="User",
        )
        ExternalProfile.objects.create(
            user=self.user,
            type=ExternalProfileType.SLACK,
            external_id="U_TEST",
        )

    @patch("firetower.incidents.serializers.on_incident_created")
    @patch("firetower.slack_app.handlers.new_incident.get_or_create_user_from_slack_id")
    def test_creates_incident(self, mock_get_user: MagicMock, mock_hook: MagicMock):
        mock_get_user.return_value = self.user

        ack = MagicMock()
        client = MagicMock()
        body = {"user": {"id": "U_TEST"}}
        view = {
            "state": {
                "values": {
                    "title_block": {"title": {"value": "Test Incident"}},
                    "severity_block": {
                        "severity": {
                            "selected_option": {"value": "P1"},
                        }
                    },
                    "description_block": {"description": {"value": "Description"}},
                    "options_block": {"incident_options": {"selected_options": []}},
                }
            }
        }

        handle_new_incident_submission(ack, body, view, client)

        ack.assert_called_once_with()
        incident = Incident.objects.get(title="Test Incident")
        assert incident.severity == IncidentSeverity.P1
        assert incident.captain == self.user
        assert incident.reporter == self.user
        assert incident.timeline_events.get().actor == self.user
        assert incident.affected_service_tag_names == []
        client.chat_postMessage.assert_called_once()

    @patch("firetower.incidents.serializers.on_incident_created")
    @patch("firetower.slack_app.handlers.new_incident.get_or_create_user_from_slack_id")
    def test_creates_incident_with_affected_services(
        self, mock_get_user: MagicMock, mock_hook: MagicMock
    ):
        mock_get_user.return_value = self.user
        Tag.objects.create(name="API", type=TagType.AFFECTED_SERVICE)

        ack = MagicMock()
        client = MagicMock()
        body = {"user": {"id": "U_TEST"}}
        view = {
            "state": {
                "values": {
                    "title_block": {"title": {"value": "Test Incident"}},
                    "severity_block": {
                        "severity": {"selected_option": {"value": "P2"}},
                    },
                    "affected_service_block": {
                        "affected_service_tags": {
                            "selected_options": [
                                {"value": "API"},
                                {"value": "__create__:Payments"},
                            ]
                        }
                    },
                    "options_block": {"incident_options": {"selected_options": []}},
                }
            }
        }

        handle_new_incident_submission(ack, body, view, client)

        incident = Incident.objects.get(title="Test Incident")
        assert incident.affected_service_tag_names == ["API", "Payments"]

    @patch("firetower.slack_app.handlers.new_incident._slack_service")
    @patch("firetower.incidents.serializers.on_incident_created")
    @patch("firetower.slack_app.handlers.new_incident.get_or_create_user_from_slack_id")
    def test_posts_to_invoking_channel(
        self, mock_get_user: MagicMock, mock_hook: MagicMock, mock_slack_svc: MagicMock
    ):
        mock_get_user.return_value = self.user

        ack = MagicMock()
        client = MagicMock()
        body = {"user": {"id": "U_TEST"}}
        view = {
            "private_metadata": "C_INVOKE",
            "state": {
                "values": {
                    "title_block": {"title": {"value": "Test Incident"}},
                    "severity_block": {
                        "severity": {
                            "selected_option": {"value": "P1"},
                        }
                    },
                    "description_block": {"description": {"value": "Description"}},
                    "options_block": {"incident_options": {"selected_options": []}},
                }
            },
        }

        handle_new_incident_submission(ack, body, view, client)

        assert client.chat_postMessage.call_count == 2
        channels = [c[1]["channel"] for c in client.chat_postMessage.call_args_list]
        assert "C_INVOKE" in channels
        mock_slack_svc.join_channel.assert_called_once_with("C_INVOKE")

    @patch("firetower.slack_app.handlers.new_incident._slack_service")
    @patch("firetower.incidents.serializers.on_incident_created")
    @patch("firetower.slack_app.handlers.new_incident.get_or_create_user_from_slack_id")
    def test_private_incident_skips_invoking_channel(
        self, mock_get_user: MagicMock, mock_hook: MagicMock, mock_slack_svc: MagicMock
    ):
        mock_get_user.return_value = self.user

        ack = MagicMock()
        client = MagicMock()
        body = {"user": {"id": "U_TEST"}}
        view = {
            "private_metadata": "C_INVOKE",
            "state": {
                "values": {
                    "title_block": {"title": {"value": "Test Incident"}},
                    "severity_block": {
                        "severity": {
                            "selected_option": {"value": "P1"},
                        }
                    },
                    "description_block": {"description": {"value": "Description"}},
                    "options_block": {
                        "incident_options": {"selected_options": [{"value": "private"}]}
                    },
                }
            },
        }

        handle_new_incident_submission(ack, body, view, client)

        client.chat_postMessage.assert_called_once()
        assert client.chat_postMessage.call_args[1]["channel"] == "U_TEST"

    @patch("firetower.incidents.serializers.on_incident_created")
    @patch("firetower.slack_app.handlers.new_incident.get_or_create_user_from_slack_id")
    def test_skip_paging_passed_to_hook(
        self, mock_get_user: MagicMock, mock_hook: MagicMock, settings: Settings
    ):
        settings.HOOKS_ENABLED = True
        mock_get_user.return_value = self.user

        ack = MagicMock()
        client = MagicMock()
        body = {"user": {"id": "U_TEST"}}
        view = {
            "state": {
                "values": {
                    "title_block": {"title": {"value": "Self-handled P1"}},
                    "severity_block": {
                        "severity": {
                            "selected_option": {"value": "P1"},
                        }
                    },
                    "description_block": {"description": {"value": ""}},
                    "options_block": {
                        "incident_options": {
                            "selected_options": [{"value": "skip_paging"}]
                        }
                    },
                }
            }
        }

        handle_new_incident_submission(ack, body, view, client)

        mock_hook.assert_called_once()
        incident = mock_hook.call_args[0][0]
        assert incident.title == "Self-handled P1"
        assert mock_hook.call_args[1]["skip_paging"] is True

    @patch("firetower.incidents.serializers.on_incident_created")
    @patch("firetower.slack_app.handlers.new_incident.get_or_create_user_from_slack_id")
    def test_skip_paging_default_false(
        self, mock_get_user: MagicMock, mock_hook: MagicMock, settings: Settings
    ):
        settings.HOOKS_ENABLED = True
        mock_get_user.return_value = self.user

        ack = MagicMock()
        client = MagicMock()
        body = {"user": {"id": "U_TEST"}}
        view = {
            "state": {
                "values": {
                    "title_block": {"title": {"value": "Normal P1"}},
                    "severity_block": {
                        "severity": {
                            "selected_option": {"value": "P1"},
                        }
                    },
                    "description_block": {"description": {"value": ""}},
                    "options_block": {"incident_options": {"selected_options": []}},
                }
            }
        }

        handle_new_incident_submission(ack, body, view, client)

        mock_hook.assert_called_once()
        assert mock_hook.call_args[1]["skip_paging"] is False
        assert mock_hook.call_args[1]["create_status_channel"] is False

    @patch("firetower.incidents.serializers.on_incident_created")
    @patch("firetower.slack_app.handlers.new_incident.get_or_create_user_from_slack_id")
    def test_create_status_channel_passed_to_hook(
        self, mock_get_user: MagicMock, mock_hook: MagicMock, settings: Settings
    ):
        settings.HOOKS_ENABLED = True
        mock_get_user.return_value = self.user

        ack = MagicMock()
        client = MagicMock()
        body = {"user": {"id": "U_TEST"}}
        view = {
            "state": {
                "values": {
                    "title_block": {"title": {"value": "Customer-facing P2"}},
                    "severity_block": {
                        "severity": {
                            "selected_option": {"value": "P2"},
                        }
                    },
                    "description_block": {"description": {"value": ""}},
                    "options_block": {
                        "incident_options": {
                            "selected_options": [{"value": "create_status_channel"}]
                        }
                    },
                }
            }
        }

        handle_new_incident_submission(ack, body, view, client)

        mock_hook.assert_called_once()
        assert mock_hook.call_args[1]["create_status_channel"] is True

    def test_empty_title_returns_modal_error(self):
        ack = MagicMock()
        client = MagicMock()
        body = {"user": {"id": "U_TEST"}}
        view = {
            "state": {
                "values": {
                    "title_block": {"title": {"value": ""}},
                    "severity_block": {
                        "severity": {
                            "selected_option": {"value": "P1"},
                        }
                    },
                    "description_block": {"description": {"value": ""}},
                    "options_block": {"incident_options": {"selected_options": []}},
                }
            }
        }

        handle_new_incident_submission(ack, body, view, client)

        ack.assert_called_once()
        call_kwargs = ack.call_args[1]
        assert call_kwargs["response_action"] == "errors"
        client.chat_postMessage.assert_not_called()

    @patch("firetower.slack_app.handlers.new_incident.get_or_create_user_from_slack_id")
    def test_unknown_user_sends_dm(self, mock_get_user: MagicMock):
        mock_get_user.return_value = None

        ack = MagicMock()
        client = MagicMock()
        body = {"user": {"id": "U_UNKNOWN"}}
        view = {
            "state": {
                "values": {
                    "title_block": {"title": {"value": "Test"}},
                    "severity_block": {
                        "severity": {"selected_option": {"value": "P1"}}
                    },
                    "description_block": {"description": {"value": ""}},
                    "options_block": {"incident_options": {"selected_options": []}},
                }
            }
        }

        handle_new_incident_submission(ack, body, view, client)

        ack.assert_called_once_with()
        client.chat_postMessage.assert_called_once()
        msg = client.chat_postMessage.call_args[1]["text"]
        assert "Could not identify" in msg

    @pytest.fixture(autouse=False)
    def _enable_hooks(self, settings: Settings):
        settings.HOOKS_ENABLED = True

    @pytest.mark.usefixtures("_enable_hooks")
    @patch("firetower.slack_app.handlers.new_incident._create_fallback_channel")
    @patch(
        "firetower.incidents.serializers.on_incident_created",
        side_effect=OperationalError("db is down"),
    )
    @patch("firetower.slack_app.handlers.new_incident.get_or_create_user_from_slack_id")
    def test_save_failure_creates_fallback_channel(
        self, mock_get_user: MagicMock, mock_hook: MagicMock, mock_fallback: MagicMock
    ):
        mock_get_user.return_value = self.user

        ack = MagicMock()
        client = MagicMock()
        body = {"user": {"id": "U_TEST"}}
        view = {
            "state": {
                "values": {
                    "title_block": {"title": {"value": "Test Incident"}},
                    "severity_block": {
                        "severity": {
                            "selected_option": {"value": "P1"},
                        }
                    },
                    "description_block": {"description": {"value": "Description"}},
                    "impact_summary_block": {
                        "impact_summary": {"value": "Users affected"}
                    },
                    "captain_block": {"captain_select": {"selected_user": "U_CAP"}},
                    "options_block": {"incident_options": {"selected_options": []}},
                    "impact_type_block": {"impact_type_tags": {"selected_options": []}},
                    "affected_service_block": {
                        "affected_service_tags": {
                            "selected_options": [{"value": "__create__:Payments"}]
                        }
                    },
                    "affected_region_block": {
                        "affected_region_tags": {"selected_options": []}
                    },
                }
            }
        }

        handle_new_incident_submission(ack, body, view, client)

        mock_fallback.assert_called_once()
        call_args = mock_fallback.call_args
        assert call_args[0][0] is client
        assert call_args[0][1] == "U_TEST"
        form_data = call_args[0][2]
        assert form_data["title"] == "Test Incident"
        assert form_data["severity"] == "P1"
        assert form_data["description"] == "Description"
        assert form_data["captain_slack_id"] == "U_CAP"
        assert form_data["affected_service_tags"] == ["Payments"]
        assert form_data["is_private"] is False

    @patch("firetower.slack_app.handlers.new_incident._create_fallback_channel")
    @patch(
        "firetower.slack_app.handlers.new_incident.get_or_create_user_from_slack_id",
        side_effect=OperationalError("db is down"),
    )
    def test_db_down_before_save_creates_fallback_channel(
        self, mock_get_user: MagicMock, mock_fallback: MagicMock
    ):
        ack = MagicMock()
        client = MagicMock()
        body = {"user": {"id": "U_TEST"}}
        view = {
            "state": {
                "values": {
                    "title_block": {"title": {"value": "DB Down Incident"}},
                    "severity_block": {
                        "severity": {
                            "selected_option": {"value": "P0"},
                        }
                    },
                    "description_block": {
                        "description": {"value": "Everything is on fire"}
                    },
                    "impact_summary_block": {"impact_summary": {"value": "All users"}},
                    "captain_block": {"captain_select": {"selected_user": None}},
                    "options_block": {"incident_options": {"selected_options": []}},
                    "impact_type_block": {"impact_type_tags": {"selected_options": []}},
                    "affected_service_block": {
                        "affected_service_tags": {"selected_options": []}
                    },
                    "affected_region_block": {
                        "affected_region_tags": {"selected_options": []}
                    },
                }
            }
        }

        handle_new_incident_submission(ack, body, view, client)

        mock_fallback.assert_called_once()
        form_data = mock_fallback.call_args[0][2]
        assert form_data["title"] == "DB Down Incident"
        assert form_data["severity"] == "P0"

    @patch("firetower.slack_app.handlers.new_incident._create_fallback_channel")
    @patch(
        "firetower.slack_app.handlers.new_incident._create_incident_via_db",
        side_effect=LinearUnavailable,
    )
    def test_linear_unavailable_creates_fallback_channel(
        self, mock_create_db: MagicMock, mock_fallback: MagicMock
    ):
        ack = MagicMock()
        client = MagicMock()
        body = {"user": {"id": "U_TEST"}}
        view = {
            "state": {
                "values": {
                    "title_block": {"title": {"value": "Linear Down Incident"}},
                    "severity_block": {
                        "severity": {"selected_option": {"value": "P1"}}
                    },
                    "description_block": {"description": {"value": "Desc"}},
                    "impact_summary_block": {"impact_summary": {"value": "Impact"}},
                    "captain_block": {"captain_select": {"selected_user": "U_CAP"}},
                    "options_block": {"incident_options": {"selected_options": []}},
                }
            }
        }

        handle_new_incident_submission(ack, body, view, client)

        mock_fallback.assert_called_once()
        assert mock_fallback.call_args[0][1] == "U_TEST"
        form_data = mock_fallback.call_args[0][2]
        assert form_data["title"] == "Linear Down Incident"
        assert form_data["severity"] == "P1"
        assert (
            mock_fallback.call_args.kwargs["degraded_reason"]
            == "Linear was unreachable"
        )

    @pytest.mark.parametrize("project_key,enabled", [("TESTINC", True), ("INC", False)])
    @patch("firetower.slack_app.handlers.new_incident._create_fallback_channel")
    @patch(
        "firetower.slack_app.handlers.new_incident._create_incident_via_db",
        return_value=None,
    )
    def test_force_degraded_submission_only_in_test(
        self,
        mock_create_db: MagicMock,
        mock_fallback: MagicMock,
        settings: Settings,
        project_key: str,
        enabled: bool,
    ):
        settings.PROJECT_KEY = project_key
        ack = MagicMock()
        client = MagicMock()
        view = {
            "state": {
                "values": {
                    "title_block": {"title": {"value": "Test recovery"}},
                    "severity_block": {
                        "severity": {"selected_option": {"value": "P3"}}
                    },
                    "options_block": {
                        "incident_options": {
                            "selected_options": [{"value": "force_degraded"}]
                        }
                    },
                }
            },
        }
        handle_new_incident_submission(ack, {"user": {"id": "U_TEST"}}, view, client)
        ack.assert_called_once_with()
        if enabled:
            mock_create_db.assert_not_called()
            mock_fallback.assert_called_once()
            assert mock_fallback.call_args.args[2]["title"] == "Test recovery"
            assert (
                mock_fallback.call_args.kwargs["degraded_reason"]
                == "forced for testing"
            )
        else:
            mock_fallback.assert_not_called()
            mock_create_db.assert_called_once()

    @pytest.mark.usefixtures("_enable_hooks")
    @patch("firetower.slack_app.handlers.new_incident._create_fallback_channel")
    @patch(
        "firetower.incidents.serializers.on_incident_created",
        side_effect=RuntimeError("boom"),
    )
    @patch("firetower.slack_app.handlers.new_incident.get_or_create_user_from_slack_id")
    def test_non_db_save_failure_sends_dm_without_fallback(
        self, mock_get_user: MagicMock, mock_hook: MagicMock, mock_fallback: MagicMock
    ):
        mock_get_user.return_value = self.user

        ack = MagicMock()
        client = MagicMock()
        body = {"user": {"id": "U_TEST"}}
        view = {
            "state": {
                "values": {
                    "title_block": {"title": {"value": "Test Incident"}},
                    "severity_block": {
                        "severity": {
                            "selected_option": {"value": "P1"},
                        }
                    },
                    "description_block": {"description": {"value": "Description"}},
                    "options_block": {"incident_options": {"selected_options": []}},
                }
            }
        }

        handle_new_incident_submission(ack, body, view, client)

        ack.assert_called_once_with()
        mock_fallback.assert_not_called()
        client.chat_postMessage.assert_called_once()
        msg = client.chat_postMessage.call_args[1]["text"]
        assert "Something went wrong" in msg


@pytest.mark.django_db
@patch("firetower.slack_app.handlers.new_incident.close_old_connections")
class TestTagOptions:
    def test_returns_matching_tags(self, _mock_close):
        Tag.objects.create(name="us-east-1", type=TagType.AFFECTED_REGION)
        Tag.objects.create(name="us-west-2", type=TagType.AFFECTED_REGION)
        Tag.objects.create(name="eu-west-1", type=TagType.AFFECTED_REGION)

        ack = MagicMock()
        payload = {"action_id": "affected_region_tags", "value": "us"}
        handle_tag_options(ack, payload)

        ack.assert_called_once()
        options = ack.call_args[1]["options"]
        assert len(options) == 3
        names = {o["text"]["text"] for o in options}
        assert names == {"us-east-1", "us-west-2", '+ Create "us"'}
        assert options[0]["value"] == "__create__:us"

    def test_empty_query_returns_all(self, _mock_close):
        Tag.objects.create(name="us-east-1", type=TagType.AFFECTED_REGION)
        Tag.objects.create(name="eu-west-1", type=TagType.AFFECTED_REGION)

        ack = MagicMock()
        payload = {"action_id": "affected_region_tags", "value": ""}
        handle_tag_options(ack, payload)

        options = ack.call_args[1]["options"]
        assert len(options) == 2

    def test_unknown_action_id_returns_empty(self, _mock_close):
        ack = MagicMock()
        payload = {"action_id": "unknown_action", "value": ""}
        handle_tag_options(ack, payload)

        ack.assert_called_once_with(options=[])

    def test_filters_by_tag_type(self, _mock_close):
        Tag.objects.create(name="us-east-1", type=TagType.AFFECTED_REGION)
        Tag.objects.create(name="api", type=TagType.AFFECTED_SERVICE)

        ack = MagicMock()
        payload = {"action_id": "affected_region_tags", "value": ""}
        handle_tag_options(ack, payload)

        options = ack.call_args[1]["options"]
        assert len(options) == 1
        assert options[0]["text"]["text"] == "us-east-1"

    def test_offers_create_option_for_service(self, _mock_close):
        ack = MagicMock()
        payload = {"action_id": "affected_service_tags", "value": "payments"}
        handle_tag_options(ack, payload)

        options = ack.call_args[1]["options"]
        assert options[0] == {
            "text": {"type": "plain_text", "text": '+ Create "payments"'},
            "value": "__create__:payments",
        }

    def test_offers_create_option_for_region(self, _mock_close):
        ack = MagicMock()
        payload = {"action_id": "affected_region_tags", "value": "ap-south-1"}
        handle_tag_options(ack, payload)

        options = ack.call_args[1]["options"]
        assert options[0]["value"] == "__create__:ap-south-1"

    def test_no_create_option_for_impact_type(self, _mock_close):
        ack = MagicMock()
        payload = {"action_id": "impact_type_tags", "value": "Brand New"}
        handle_tag_options(ack, payload)

        options = ack.call_args[1]["options"]
        assert all(not o["value"].startswith("__create__:") for o in options)

    def test_no_create_option_for_empty_keyword(self, _mock_close):
        ack = MagicMock()
        payload = {"action_id": "affected_service_tags", "value": "   "}
        handle_tag_options(ack, payload)

        options = ack.call_args[1]["options"]
        assert all(not o["value"].startswith("__create__:") for o in options)

    def test_no_create_option_for_exact_match(self, _mock_close):
        Tag.objects.create(name="API", type=TagType.AFFECTED_SERVICE)

        ack = MagicMock()
        payload = {"action_id": "affected_service_tags", "value": "api"}
        handle_tag_options(ack, payload)

        options = ack.call_args[1]["options"]
        assert all(not o["value"].startswith("__create__:") for o in options)

    def test_create_option_first_and_capped_at_100(self, _mock_close):
        for i in range(120):
            Tag.objects.create(name=f"svc-{i:03d}", type=TagType.AFFECTED_SERVICE)

        ack = MagicMock()
        payload = {"action_id": "affected_service_tags", "value": "svc"}
        handle_tag_options(ack, payload)

        options = ack.call_args[1]["options"]
        assert len(options) == 100
        assert options[0]["value"] == "__create__:svc"


class TestFallbackChannel:
    @pytest.fixture(autouse=True)
    def mock_schedule_backfill(self):
        with patch(
            "firetower.slack_app.handlers.new_incident.schedule_backfill",
            return_value=True,
        ) as schedule:
            yield schedule

    @patch(
        "firetower.slack_app.handlers.new_incident.decorate_incident_channel",
        return_value="C_STATUS",
    )
    @patch("firetower.slack_app.handlers.new_incident._slack_service")
    def test_schedules_backfill_for_existing_channel(
        self,
        mock_slack: MagicMock,
        mock_decorate: MagicMock,
        mock_schedule_backfill: MagicMock,
    ):
        mock_slack.create_channel.return_value = "C_FALLBACK"
        form = self._base_form_data()
        client = MagicMock()

        _create_fallback_channel(client, "U_REPORTER", form)

        mock_schedule_backfill.assert_called_once_with(
            "C_FALLBACK",
            "U_REPORTER",
            {**form, "status_channel_id": "C_STATUS"},
        )
        assert "retry automatically" in client.chat_postMessage.call_args.kwargs["text"]

    @patch("firetower.slack_app.handlers.new_incident._slack_service")
    def test_scheduling_failure_prompts_manual_backfill(
        self, mock_slack: MagicMock, mock_schedule_backfill: MagicMock
    ):
        mock_slack.create_channel.return_value = "C_FALLBACK"
        mock_schedule_backfill.return_value = False
        client = MagicMock()
        _create_fallback_channel(client, "U_REPORTER", self._base_form_data())
        assert (
            "Automatic backfill is unavailable"
            in client.chat_postMessage.call_args.kwargs["text"]
        )
        assert "/ft backfill" in client.chat_postMessage.call_args.kwargs["text"]

    def _base_form_data(self) -> dict[str, Any]:
        return {
            "title": "DB is on fire",
            "severity": "P1",
            "description": "Everything is broken",
            "impact_summary": "All users affected",
            "captain_slack_id": "U_CAPTAIN",
            "is_private": False,
        }

    @patch("firetower.slack_app.handlers.new_incident._slack_service")
    def test_creates_channel_with_uuid_name(self, mock_slack_svc: MagicMock):
        mock_slack_svc.create_channel.return_value = "C_FALLBACK"
        mock_slack_svc.post_message.return_value = "1234.5678"
        mock_slack_svc.pin_message.return_value = True
        mock_slack_svc.build_channel_url.return_value = (
            "https://sentry.slack.com/archives/C_FALLBACK"
        )
        client = MagicMock()

        _create_fallback_channel(client, "U_REPORTER", self._base_form_data())

        # First create_channel call is the incident channel;
        # a second call may happen for the status channel (P0/P1).
        first_call = mock_slack_svc.create_channel.call_args_list[0]
        channel_name = first_call[0][0]
        prefix = f"{settings.PROJECT_KEY.lower()}-"
        assert channel_name.startswith(prefix)
        assert len(channel_name) == len(prefix) + 8  # prefix + 8 hex chars

    @patch("firetower.slack_app.handlers.new_incident._slack_service")
    def test_posts_and_pins_metadata(self, mock_slack_svc: MagicMock):
        mock_slack_svc.create_channel.return_value = "C_FALLBACK"
        mock_slack_svc.post_message.return_value = "1234.5678"
        mock_slack_svc.pin_message.return_value = True
        mock_slack_svc.build_channel_url.return_value = (
            "https://sentry.slack.com/archives/C_FALLBACK"
        )
        client = MagicMock()

        _create_fallback_channel(client, "U_REPORTER", self._base_form_data())

        first_call = mock_slack_svc.post_message.call_args_list[0]
        metadata_text = first_call[0][1]
        assert "Title: DB is on fire" in metadata_text
        assert "Severity: P1" in metadata_text
        assert "Description: Everything is broken" in metadata_text
        assert "Impact Summary: All users affected" in metadata_text
        assert "Captain: <@U_CAPTAIN>" in metadata_text
        assert "Reporter: <@U_REPORTER>" in metadata_text
        assert "Private: no" in metadata_text
        assert "Affected Services" not in metadata_text
        mock_slack_svc.pin_message.assert_called_once_with("C_FALLBACK", "1234.5678")

    @patch("firetower.slack_app.handlers.new_incident._slack_service")
    def test_metadata_includes_affected_services(self, mock_slack_svc: MagicMock):
        mock_slack_svc.create_channel.return_value = "C_FALLBACK"
        mock_slack_svc.post_message.return_value = "1234.5678"
        client = MagicMock()

        form_data = self._base_form_data()
        form_data["affected_service_tags"] = ["API", "Payments"]

        _create_fallback_channel(client, "U_REPORTER", form_data)

        metadata_text = mock_slack_svc.post_message.call_args_list[0][0][1]
        assert "Affected Services: API, Payments" in metadata_text

    @patch("firetower.slack_app.handlers.new_incident._slack_service")
    def test_posts_degraded_mode_warning(self, mock_slack_svc: MagicMock):
        mock_slack_svc.create_channel.return_value = "C_FALLBACK"
        mock_slack_svc.post_message.return_value = "1234.5678"
        mock_slack_svc.pin_message.return_value = True
        mock_slack_svc.build_channel_url.return_value = (
            "https://sentry.slack.com/archives/C_FALLBACK"
        )
        client = MagicMock()

        _create_fallback_channel(client, "U_REPORTER", self._base_form_data())

        warning_calls = [
            c
            for c in mock_slack_svc.post_message.call_args_list
            if "degraded mode" in str(c)
        ]
        assert len(warning_calls) >= 1

    @patch("firetower.slack_app.handlers.new_incident._slack_service")
    def test_posts_guide_message(self, mock_slack_svc: MagicMock, settings: Settings):
        settings.SLACK = {
            **settings.SLACK,
            "INCIDENT_GUIDE_MESSAGE": "Welcome to incident response!",
        }
        mock_slack_svc.create_channel.return_value = "C_FALLBACK"
        mock_slack_svc.post_message.return_value = "1234.5678"
        mock_slack_svc.pin_message.return_value = True
        mock_slack_svc.build_channel_url.return_value = (
            "https://sentry.slack.com/archives/C_FALLBACK"
        )
        client = MagicMock()

        _create_fallback_channel(client, "U_REPORTER", self._base_form_data())

        guide_calls = [
            c
            for c in mock_slack_svc.post_message.call_args_list
            if "Welcome to incident response!" in str(c)
        ]
        assert len(guide_calls) == 1

    @patch("firetower.slack_app.handlers.new_incident._slack_service")
    def test_invites_captain_reporter_and_wildcard_auto_invite(
        self, mock_slack_svc: MagicMock, settings: Settings
    ):
        settings.SLACK = {
            **settings.SLACK,
            "AUTO_INVITE": {"*": ["U_ALWAYS"], "snuba": ["U_SNUBA"]},
        }
        mock_slack_svc.create_channel.return_value = "C_FALLBACK"
        mock_slack_svc.post_message.return_value = "1234.5678"
        mock_slack_svc.pin_message.return_value = True
        mock_slack_svc.build_channel_url.return_value = (
            "https://sentry.slack.com/archives/C_FALLBACK"
        )
        client = MagicMock()

        _create_fallback_channel(client, "U_REPORTER", self._base_form_data())

        mock_slack_svc.invite_to_channel.assert_any_call(
            "C_FALLBACK", ["U_CAPTAIN", "U_REPORTER", "U_ALWAYS"]
        )

    @patch("firetower.slack_app.handlers.new_incident._slack_service")
    def test_dms_user_with_channel_link(self, mock_slack_svc: MagicMock):
        mock_slack_svc.create_channel.return_value = "C_FALLBACK"
        mock_slack_svc.post_message.return_value = "1234.5678"
        mock_slack_svc.pin_message.return_value = True
        mock_slack_svc.build_channel_url.return_value = (
            "https://sentry.slack.com/archives/C_FALLBACK"
        )
        client = MagicMock()

        _create_fallback_channel(client, "U_REPORTER", self._base_form_data())

        client.chat_postMessage.assert_called_once()
        dm_text = client.chat_postMessage.call_args[1]["text"]
        assert "degraded mode" in dm_text
        assert "<#C_FALLBACK>" in dm_text

    @patch("firetower.slack_app.handlers.new_incident._slack_service")
    def test_channel_creation_failure_sends_manual_dm(self, mock_slack_svc: MagicMock):
        mock_slack_svc.create_channel.return_value = None
        client = MagicMock()

        _create_fallback_channel(client, "U_REPORTER", self._base_form_data())

        client.chat_postMessage.assert_called_once()
        dm_text = client.chat_postMessage.call_args[1]["text"]
        assert "Slack channel manually" in dm_text
        mock_slack_svc.post_message.assert_not_called()

    @patch("firetower.slack_app.handlers.new_incident._slack_service")
    def test_private_incident_skips_feed_and_external_resources(
        self, mock_slack_svc: MagicMock, settings: Settings
    ):
        settings.SLACK = {
            **settings.SLACK,
            "INCIDENT_FEED_CHANNEL_ID": "C_FEED",
        }
        mock_slack_svc.create_channel.return_value = "C_FALLBACK"
        mock_slack_svc.post_message.return_value = "1234.5678"
        mock_slack_svc.pin_message.return_value = True
        mock_slack_svc.build_channel_url.return_value = (
            "https://sentry.slack.com/archives/C_FALLBACK"
        )
        client = MagicMock()

        form_data = self._base_form_data()
        form_data["is_private"] = True

        _create_fallback_channel(client, "U_REPORTER", form_data)

        # Only one create_channel call (the main channel, no status channel)
        assert mock_slack_svc.create_channel.call_count == 1
        # No feed channel message
        feed_calls = [
            c for c in mock_slack_svc.post_message.call_args_list if c[0][0] == "C_FEED"
        ]
        assert len(feed_calls) == 0

    @patch("firetower.slack_app.handlers.new_incident._slack_service")
    def test_non_private_posts_to_feed_channel(
        self, mock_slack_svc: MagicMock, settings: Settings
    ):
        settings.SLACK = {
            **settings.SLACK,
            "INCIDENT_FEED_CHANNEL_ID": "C_FEED",
        }
        mock_slack_svc.create_channel.return_value = "C_FALLBACK"
        mock_slack_svc.post_message.return_value = "1234.5678"
        mock_slack_svc.pin_message.return_value = True
        mock_slack_svc.build_channel_url.return_value = (
            "https://sentry.slack.com/archives/C_FALLBACK"
        )
        client = MagicMock()

        _create_fallback_channel(client, "U_REPORTER", self._base_form_data())

        feed_calls = [
            c for c in mock_slack_svc.post_message.call_args_list if c[0][0] == "C_FEED"
        ]
        assert len(feed_calls) == 1
        assert "degraded mode" in feed_calls[0][0][1]
        assert "DB is on fire" in feed_calls[0][0][1]

    @patch("firetower.slack_app.handlers.new_incident.page_for_channel")
    @patch("firetower.slack_app.handlers.new_incident._slack_service")
    def test_skip_paging_skips_page_for_channel(
        self, mock_slack_svc: MagicMock, mock_page: MagicMock
    ):
        mock_slack_svc.create_channel.return_value = "C_FALLBACK"
        mock_slack_svc.post_message.return_value = "1234.5678"
        mock_slack_svc.pin_message.return_value = True
        mock_slack_svc.build_channel_url.return_value = (
            "https://sentry.slack.com/archives/C_FALLBACK"
        )
        client = MagicMock()

        form_data = self._base_form_data()
        form_data["skip_paging"] = True

        _create_fallback_channel(client, "U_REPORTER", form_data)

        mock_page.assert_called_once()
        assert mock_page.call_args[1]["skip_paging"] is True

    @patch("firetower.slack_app.handlers.new_incident.ping_triage_bot")
    @patch("firetower.slack_app.handlers.new_incident.page_for_channel")
    @patch("firetower.slack_app.handlers.new_incident.decorate_incident_channel")
    @patch("firetower.slack_app.handlers.new_incident._slack_service")
    def test_pings_triage_bot_after_channel_setup(
        self,
        mock_slack_svc: MagicMock,
        mock_decorate: MagicMock,
        mock_page: MagicMock,
        mock_ping: MagicMock,
    ):
        mock_slack_svc.create_channel.return_value = "C_FALLBACK"
        mock_slack_svc.post_message.return_value = "1234.5678"
        mock_slack_svc.build_channel_url.return_value = (
            "https://sentry.slack.com/archives/C_FALLBACK"
        )
        manager = MagicMock()
        manager.attach_mock(mock_decorate, "decorate")
        manager.attach_mock(mock_page, "page")
        manager.attach_mock(mock_ping, "ping")
        client = MagicMock()

        form_data = self._base_form_data()
        form_data["alert_url"] = "https://sentry.io/issues/12345"

        _create_fallback_channel(client, "U_REPORTER", form_data)

        call_order = [c[0] for c in manager.mock_calls]
        assert call_order == ["decorate", "page", "ping"]
        ctx = mock_ping.call_args[0][0]
        assert ctx.alert_url == "https://sentry.io/issues/12345"

    @patch("firetower.slack_app.handlers.new_incident.decorate_incident_channel")
    @patch("firetower.slack_app.handlers.new_incident._slack_service")
    def test_passes_alert_url_to_channel_setup_context(
        self, mock_slack_svc: MagicMock, mock_decorate: MagicMock
    ):
        mock_slack_svc.create_channel.return_value = "C_FALLBACK"
        mock_slack_svc.post_message.return_value = "1234.5678"
        mock_slack_svc.pin_message.return_value = True
        mock_slack_svc.build_channel_url.return_value = (
            "https://sentry.slack.com/archives/C_FALLBACK"
        )
        client = MagicMock()

        form_data = self._base_form_data()
        form_data["alert_url"] = "https://sentry.io/issues/12345"

        _create_fallback_channel(client, "U_REPORTER", form_data)

        mock_decorate.assert_called_once()
        ctx = mock_decorate.call_args[0][0]
        assert ctx.alert_url == "https://sentry.io/issues/12345"


@pytest.mark.django_db
class TestResolveTagValues:
    def test_collapses_existing_and_create_of_same_name(self):
        Tag.objects.create(name="Payments", type=TagType.AFFECTED_SERVICE)

        resolved = _resolve_tag_values(
            ["Payments", "__create__:payments"],
            TagType.AFFECTED_SERVICE,
        )

        assert resolved == ["Payments"]

    def test_collapses_create_values_differing_only_in_case(self):
        resolved = _resolve_tag_values(
            ["__create__:Payments", "__create__:payments"],
            TagType.AFFECTED_SERVICE,
        )

        assert resolved == ["Payments"]
        assert (
            Tag.objects.filter(
                type=TagType.AFFECTED_SERVICE, name__iexact="payments"
            ).count()
            == 1
        )

    def test_preserves_order(self):
        resolved = _resolve_tag_values(
            ["__create__:beta", "__create__:alpha"],
            TagType.AFFECTED_SERVICE,
        )

        assert resolved == ["beta", "alpha"]

    def test_resolve_false_strips_prefix_without_db(self):
        resolved = _resolve_tag_values(
            ["__create__:payments", "us-east-1", "__create__:   "],
            TagType.AFFECTED_SERVICE,
            resolve_tags=False,
        )

        assert resolved == ["payments", "us-east-1"]
        assert not Tag.objects.filter(type=TagType.AFFECTED_SERVICE).exists()

    def test_skips_empty_after_strip(self):
        resolved = _resolve_tag_values(
            ["__create__:   ", "__create__:payments"],
            TagType.AFFECTED_SERVICE,
        )

        assert resolved == ["payments"]

    def test_reuses_existing_tag_case_insensitively(self):
        Tag.objects.create(name="Payments", type=TagType.AFFECTED_SERVICE)

        resolved = _resolve_tag_values(
            ["__create__:payments"],
            TagType.AFFECTED_SERVICE,
        )

        assert resolved == ["Payments"]
        assert Tag.objects.filter(type=TagType.AFFECTED_SERVICE).count() == 1
