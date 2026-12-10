"""Tests for config loading, env-var overrides, and required-secret validation."""

import pytest
from serde.toml import from_toml

from firetower.config import ConfigError, ConfigFile, SlackConfig

# Every env var that _apply_env_overrides consults. Cleared before each test so
# ambient secrets in the CI/dev environment can't override file values or
# satisfy a deliberately-missing secret (which would flake these tests).
_SECRET_ENV_VARS = (
    "DJANGO_SECRET_KEY",
    "SALT_KEY",
    "DJANGO_PG_PASS",
    "SLACK_BOT_TOKEN",
    "SLACK_APP_TOKEN",
    "SLACK_ADMIN_TOKEN",
    "LINEAR_CLIENT_SECRET",
    "PAGERDUTY_API_TOKEN",
    "PAGERDUTY_ESCALATION_KEY_IMOC",
    "PAGERDUTY_ESCALATION_KEY_PROD_ENG",
    "STATUSPAGE_API_KEY",
    "NOTION_INTEGRATION_TOKEN",
    "OPENROUTER_API_KEY",
)


@pytest.fixture(autouse=True)
def _clear_secret_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Isolate every test from ambient secret env vars.

    Tests that need an override set it explicitly with monkeypatch.setenv after
    this fixture has cleared the baseline.
    """
    for var in _SECRET_ENV_VARS:
        monkeypatch.delenv(var, raising=False)


def _minimal_config() -> dict:
    """A minimal config dict with every required secret present in-file."""
    return {
        "project_key": "INC",
        "firetower_base_url": "http://localhost",
        "sentry_dsn": "",
        "django_secret_key": "file-django-key",
        "salt_key": "file-salt",
        "postgres": {
            "db": "firetower",
            "host": "localhost",
            "user": "postgres",
            "password": "file-pg-pass",
        },
        "slack": {
            "team_id": "T1",
            "participant_sync_throttle_seconds": 300,
            "bot_token": "file-bot",
            "app_token": "file-app",
        },
        "auth": {"iap_enabled": False, "iap_audience": ""},
    }


def test_removed_always_invited_ids_fails_loudly() -> None:
    data = _minimal_config()
    data["slack"]["always_invited_ids"] = ["U_SRE1"]
    with pytest.raises(ConfigError, match="auto_invite"):
        ConfigFile.from_dict(data)


def test_auto_invite_from_toml() -> None:
    slack = from_toml(
        SlackConfig,
        'team_id = "T1"\nparticipant_sync_throttle_seconds = 300\n'
        '[auto_invite]\n"*" = ["U_SRE1"]\nsnuba = ["U_SNUBA"]\n',
    )
    assert slack.auto_invite == {"*": ["U_SRE1"], "snuba": ["U_SNUBA"]}


def test_channel_managers_require_admin_token() -> None:
    data = _minimal_config()
    data["slack"]["channel_managers"] = ["U_MGR1"]
    with pytest.raises(ConfigError, match="SLACK_ADMIN_TOKEN"):
        ConfigFile.from_dict(data)


def test_channel_managers_admin_token_from_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SLACK_ADMIN_TOKEN", "env-admin")
    data = _minimal_config()
    data["slack"]["channel_managers"] = ["U_MGR1"]

    config = ConfigFile.from_dict(data)

    assert config.slack.channel_managers == ["U_MGR1"]
    assert config.slack.admin_token == "env-admin"


def test_secrets_from_file_load_cleanly() -> None:
    config = ConfigFile.from_dict(_minimal_config())
    assert config.django_secret_key == "file-django-key"
    assert config.slack.bot_token == "file-bot"
    assert config.postgres.password == "file-pg-pass"


@pytest.mark.parametrize("window_minutes", [None, 1, 30])
def test_recent_incident_window_from_toml(window_minutes: int | None) -> None:
    toml = 'team_id = "T1"\nparticipant_sync_throttle_seconds = 300\n'
    if window_minutes is not None:
        toml += f"recent_incident_window_minutes = {window_minutes}\n"

    config = from_toml(SlackConfig, toml)

    assert config.recent_incident_window_minutes == (
        10 if window_minutes is None else window_minutes
    )


def test_required_secret_supplied_purely_by_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A required secret absent from TOML is satisfied by its env var."""
    monkeypatch.setenv("DJANGO_SECRET_KEY", "env-django-key")
    data = _minimal_config()
    del data["django_secret_key"]  # not in file; must come from env

    config = ConfigFile.from_dict(data)

    assert config.django_secret_key == "env-django-key"


def test_env_wins_over_file(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SLACK_BOT_TOKEN", "env-bot")
    config = ConfigFile.from_dict(_minimal_config())
    assert config.slack.bot_token == "env-bot"


def test_empty_env_falls_back_to_file(monkeypatch: pytest.MonkeyPatch) -> None:
    """An empty env var must not blank out a real file value."""
    monkeypatch.setenv("SLACK_BOT_TOKEN", "")
    config = ConfigFile.from_dict(_minimal_config())
    assert config.slack.bot_token == "file-bot"


def test_missing_required_secret_from_both_raises() -> None:
    data = _minimal_config()
    del data["django_secret_key"]  # absent from file, no env var set

    with pytest.raises(ConfigError, match="DJANGO_SECRET_KEY"):
        ConfigFile.from_dict(data)


def test_salt_satisfied_by_salt_keys_when_salt_key_empty() -> None:
    data = _minimal_config()
    data["salt_key"] = ""
    data["salt_keys"] = ["rotated-salt"]

    config = ConfigFile.from_dict(data)

    assert config.salt_key == ""
    assert config.salt_keys == ["rotated-salt"]


def test_missing_salt_entirely_raises() -> None:
    data = _minimal_config()
    data["salt_key"] = ""

    with pytest.raises(ConfigError, match="SALT_KEY"):
        ConfigFile.from_dict(data)


def test_optional_section_absent_is_not_required() -> None:
    """No [pagerduty]/[statuspage]/[notion] section => their tokens aren't required."""
    config = ConfigFile.from_dict(_minimal_config())
    assert config.pagerduty is None
    assert config.statuspage is None
    assert config.notion is None


def test_present_section_requires_its_token() -> None:
    data = _minimal_config()
    data["statuspage"] = {"page_id": "p1", "url": "https://s.io/", "api_key": ""}

    with pytest.raises(ConfigError, match="STATUSPAGE_API_KEY"):
        ConfigFile.from_dict(data)


def test_present_section_token_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STATUSPAGE_API_KEY", "env-sp-key")
    data = _minimal_config()
    data["statuspage"] = {"page_id": "p1", "url": "https://s.io/", "api_key": ""}

    config = ConfigFile.from_dict(data)

    assert config.statuspage is not None
    assert config.statuspage.api_key == "env-sp-key"


def test_genai_api_key_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", "env-openrouter-key")
    data = _minimal_config()
    data["genai"] = {"api_key": ""}

    config = ConfigFile.from_dict(data)

    assert config.genai is not None
    assert config.genai.api_key == "env-openrouter-key"


def test_pagerduty_escalation_key_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PAGERDUTY_ESCALATION_KEY_IMOC", "env-imoc-key")
    data = _minimal_config()
    data["pagerduty"] = {
        "api_token": "file-pd-token",
        "escalation_policies": {"IMOC": {"id": "PABC123"}},
    }

    config = ConfigFile.from_dict(data)

    assert config.pagerduty is not None
    assert (
        config.pagerduty.escalation_policies["IMOC"].integration_key == "env-imoc-key"
    )


def test_multiple_missing_secrets_all_reported() -> None:
    data = _minimal_config()
    del data["django_secret_key"]
    data["postgres"]["password"] = ""

    with pytest.raises(ConfigError) as exc_info:
        ConfigFile.from_dict(data)

    message = str(exc_info.value)
    assert "DJANGO_SECRET_KEY" in message
    assert "DJANGO_PG_PASS" in message
