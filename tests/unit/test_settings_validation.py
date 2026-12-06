"""Unit tests for config.settings.Settings.validate_required_settings."""

import re
from pathlib import Path

import pytest

from config.settings import Settings

REPO_ROOT = Path(__file__).resolve().parents[2]


def _settings(**overrides) -> Settings:
    """Build a Settings instance with every required value satisfied."""
    settings = Settings.__new__(Settings)
    settings.DEBUG = False
    settings.TESTING = False
    settings.OPENAI_API_KEY = "sk-test"
    settings.TELEGRAM_BOT_TOKEN = "123:abc"
    settings.SECRET_KEY = "real-secret-key-value-that-is-long-enough-42"
    settings.ADMIN_PASSWORD = "real-admin-password-9"
    settings.BRIDGE_WEBHOOK_SECRET = "bridge-secret"
    settings._validated = False

    for key, value in overrides.items():
        setattr(settings, key, value)

    return settings


def test_complete_configuration_validates():
    """A fully configured production instance passes validation."""
    settings = _settings()

    settings.validate_required_settings()

    assert settings._validated is True


@pytest.mark.parametrize("value", ["", "   ", None])
def test_missing_bridge_secret_is_rejected_outside_debug(value):
    """Without the shared secret every inbound webhook fails closed."""
    settings = _settings(BRIDGE_WEBHOOK_SECRET=value)

    with pytest.raises(ValueError) as exc_info:
        settings.validate_required_settings()

    assert "BRIDGE_WEBHOOK_SECRET" in str(exc_info.value)
    assert settings._validated is False


def test_missing_bridge_secret_is_allowed_in_debug():
    """Local development without a bridge secret still starts."""
    settings = _settings(DEBUG=True, BRIDGE_WEBHOOK_SECRET="")

    settings.validate_required_settings()

    assert settings._validated is True


def test_other_missing_variables_are_still_reported():
    """The bridge secret check does not mask the pre-existing checks."""
    settings = _settings(
        OPENAI_API_KEY=None,
        BRIDGE_WEBHOOK_SECRET="",
    )

    with pytest.raises(ValueError) as exc_info:
        settings.validate_required_settings()

    detail = str(exc_info.value)
    assert "OPENAI_API_KEY" in detail
    assert "BRIDGE_WEBHOOK_SECRET" in detail


def test_validation_is_cached():
    """Repeat calls are a no-op once the configuration validated."""
    settings = _settings()
    settings.validate_required_settings()

    settings.OPENAI_API_KEY = None
    settings.validate_required_settings()


# --- SECRET_KEY rules ---


def test_missing_secret_key_is_rejected():
    """SECRET_KEY has no default; an unset value must fail."""
    settings = _settings(SECRET_KEY=None)

    with pytest.raises(ValueError) as exc_info:
        settings.validate_required_settings()

    assert "SECRET_KEY" in str(exc_info.value)


def test_short_secret_key_is_rejected():
    """SECRET_KEY must be at least 32 characters."""
    settings = _settings(SECRET_KEY="a-real-secret")

    with pytest.raises(ValueError) as exc_info:
        settings.validate_required_settings()

    assert "SECRET_KEY" in str(exc_info.value)


@pytest.mark.parametrize(
    "value",
    [
        "your-secret-key-here-01234567890123",
        "PLEASE-CHANGE-this-key-0123456789012",
        "changeme-0123456789012345678901234",
        "example-secret-key-012345678901234",
    ],
)
def test_placeholder_secret_key_is_rejected(value):
    """Placeholder markers are rejected case-insensitively."""
    settings = _settings(SECRET_KEY=value)

    with pytest.raises(ValueError) as exc_info:
        settings.validate_required_settings()

    assert "SECRET_KEY" in str(exc_info.value)


# --- ADMIN_PASSWORD rules ---


@pytest.mark.parametrize("debug,testing", [(False, False)])
def test_admin_password_required_outside_debug_and_testing(debug, testing):
    """The admin UI has no other auth; the password is mandatory in prod."""
    settings = _settings(DEBUG=debug, TESTING=testing, ADMIN_PASSWORD="")

    with pytest.raises(ValueError) as exc_info:
        settings.validate_required_settings()

    assert "ADMIN_PASSWORD" in str(exc_info.value)


def test_admin_password_optional_in_debug():
    settings = _settings(DEBUG=True, ADMIN_PASSWORD="")

    settings.validate_required_settings()

    assert settings._validated is True


def test_admin_password_optional_when_testing():
    settings = _settings(TESTING=True, ADMIN_PASSWORD="")

    settings.validate_required_settings()

    assert settings._validated is True


def test_short_admin_password_is_rejected():
    settings = _settings(ADMIN_PASSWORD="short")

    with pytest.raises(ValueError) as exc_info:
        settings.validate_required_settings()

    assert "ADMIN_PASSWORD" in str(exc_info.value)


@pytest.mark.parametrize(
    "value",
    [
        "your-secret-password",
        "please-change-this",
        "changeme-1234567",
        "example-password-9",
    ],
)
def test_placeholder_admin_password_is_rejected(value):
    settings = _settings(ADMIN_PASSWORD=value)

    with pytest.raises(ValueError) as exc_info:
        settings.validate_required_settings()

    assert "ADMIN_PASSWORD" in str(exc_info.value)


# --- .env.example placeholders must fail validation ---


def _env_example_value(key: str) -> str:
    """Read a value out of the shipped .env.example."""
    text = (REPO_ROOT / ".env.example").read_text()
    match = re.search(rf"^{key}=(.*)$", text, re.MULTILINE)
    assert match, f"{key} not present in .env.example"
    return match.group(1).strip()


@pytest.mark.parametrize("key", ["SECRET_KEY", "ADMIN_PASSWORD"])
def test_env_example_placeholders_fail_validation(key):
    """The shipped placeholders must never pass validation."""
    settings = _settings(**{key: _env_example_value(key)})

    with pytest.raises(ValueError) as exc_info:
        settings.validate_required_settings()

    assert key in str(exc_info.value)
