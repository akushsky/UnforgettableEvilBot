import os

import pytest


def pytest_configure(config):
    """Set safe environment defaults before any test module is imported."""
    os.environ.setdefault("DATABASE_URL", "sqlite:///test.db")
    os.environ.setdefault("OPENAI_API_KEY", "test-key")
    os.environ.setdefault("ADMIN_PASSWORD", "test-password")
    os.environ.setdefault("TELEGRAM_BOT_TOKEN", "test-bot-token")
    os.environ.setdefault("SECRET_KEY", "test-secret-key-for-unit-tests-0123456789")
    # Required outside DEBUG since the bridge webhooks fail closed without it.
    os.environ.setdefault("BRIDGE_WEBHOOK_SECRET", "test-bridge-secret")


@pytest.fixture(autouse=True)
def _reset_shared_rate_limiter():
    """Keep the app's middleware bucket from leaking between tests.

    All TestClient calls share one TCP peer ("testclient"), so without a
    reset the unauthenticated /admin/* budget would be exhausted by
    unrelated tests running within the same minute.
    """
    from app.middleware.rate_limiter import reset_rate_limiter_state

    reset_rate_limiter_state()
    yield
    reset_rate_limiter_state()
