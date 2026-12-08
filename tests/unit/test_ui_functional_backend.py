"""Unit tests for the admin-UI functional backend fixes (2026-12-07 review).

Covers: settings/create-user validation redirects, both phone key spellings,
cleanup-settings ranges, the cleanup preview, expired-session 303 vs 401,
the login lockout page, and the WhatsApp pairing-reset bridge call.
"""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock, patch
from urllib.parse import urlencode

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

import app.api.auth_routes as auth_routes
from app.auth.admin_auth import get_admin_auth_dependency
from app.core.data_cleanup import DataCleanupService
from app.database.connection import get_db
from app.models.database import (
    Base,
    DigestLog,
    MonitoredChat,
    SystemLog,
    User,
    UserSettings,
    WhatsAppMessage,
)
from app.whatsapp.service import BRIDGE_TIMEOUTS, WhatsAppService
from config.settings import settings
from main import app

SETTINGS_BASE = [
    ("digest_preference_id", "1"),
    ("telegram_channel_id", "-100123"),
    ("digest_interval_hours", "4"),
]


@pytest.fixture(autouse=True)
def _reset_login_attempts():
    """Login throttling state is module-global — keep tests isolated."""
    auth_routes._login_failures.clear()
    auth_routes._login_lockouts.clear()
    auth_routes._login_attempts.clear()
    yield
    auth_routes._login_failures.clear()
    auth_routes._login_lockouts.clear()
    auth_routes._login_attempts.clear()


@pytest.fixture
def mock_db():
    """Create a mock database session for unit tests."""
    return Mock(spec=Session)


@pytest.fixture
def client(mock_db):
    """TestClient with get_db override and admin auth satisfied."""

    def _override_get_db():
        yield mock_db

    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_admin_auth_dependency] = lambda: True
    with TestClient(app, follow_redirects=False) as test_client:
        yield test_client
    app.dependency_overrides.clear()


@pytest.fixture
def unauthenticated_client():
    """TestClient without an admin session or dependency override."""
    with TestClient(app, follow_redirects=False) as test_client:
        yield test_client


@pytest.fixture
def real_db():
    """Real in-memory SQLite session for seeded-row tests.

    StaticPool + check_same_thread=False: the TestClient runs routes on a
    worker thread, so every thread must share the one in-memory connection.
    """
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    yield session
    session.close()
    engine.dispose()


@pytest.fixture
def db_client(real_db):
    """TestClient backed by the real in-memory session."""

    def _override_get_db():
        yield real_db

    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_admin_auth_dependency] = lambda: True
    with TestClient(app, follow_redirects=False) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def _post_form(client, url, fields):
    """POST repeated form keys urlencoded.

    httpx sends data=list-of-tuples as chunked bytes without a form
    content-type, so build the urlencoded body explicitly.
    """
    return client.post(
        url,
        content=urlencode(fields),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )


def _wire_settings(mock_repo_factory, pref_name="telegram", pref_exists=True):
    """Point repository_factory at a user and a digest preference."""
    user = Mock()
    user.id = 1
    mock_user_repo = Mock()
    mock_user_repo.get_by_id_or_404.return_value = user
    mock_repo_factory.get_user_repository.return_value = mock_user_repo

    pref = Mock()
    pref.name = pref_name
    mock_pref_repo = Mock()
    mock_pref_repo.get_by_id.return_value = pref if pref_exists else None
    mock_repo_factory.get_digest_preference_repository.return_value = mock_pref_repo

    mock_phone_repo = Mock()
    mock_phone_repo.get_active_phones_for_user.return_value = []
    mock_repo_factory.get_whatsapp_phone_repository.return_value = mock_phone_repo
    return user, mock_phone_repo


def _seed_user(real_db, username, max_age_hours, chats):
    """Create a user, its settings row and monitored chats."""
    user = User(
        username=username,
        email=f"{username}@example.com",
        hashed_password="x",
    )
    real_db.add(user)
    real_db.flush()
    if max_age_hours is not None:
        real_db.add(
            UserSettings(
                user_id=user.id,
                max_message_age_hours=max_age_hours,
                min_importance_level=3,
                urgent_notifications=True,
            )
        )
    seeded = []
    for i, (chat_id, is_active) in enumerate(chats):
        chat = MonitoredChat(
            user_id=user.id,
            chat_id=chat_id,
            chat_name=f"chat {i}",
            chat_type="group",
            is_active=is_active,
        )
        real_db.add(chat)
        seeded.append(chat)
    real_db.commit()
    return user, seeded


def _seed_messages(real_db, chat, entries, now):
    """Create messages: entries are (age_hours, is_processed) tuples."""
    for i, (age_hours, processed) in enumerate(entries):
        real_db.add(
            WhatsAppMessage(
                chat_id=chat.id,
                message_id=f"m-{chat.id}-{i}",
                sender="sender",
                content="text",
                timestamp=now - timedelta(hours=age_hours),
                is_processed=processed,
            )
        )
    real_db.commit()


@pytest.fixture
def seeded_db(real_db):
    """Seed rows exercising every preview rule."""
    now = datetime.now(UTC).replace(tzinfo=None)

    user1, (chat1,) = _seed_user(real_db, "u1", 24, [("wa1", True)])
    _seed_messages(
        real_db,
        chat1,
        [(30, True), (30, False), (1, True)],  # 1 deletable
        now,
    )

    user2, (chat2, chat3) = _seed_user(
        real_db, "u2", 48, [("wa2", True), ("wa3", False)]
    )
    _seed_messages(real_db, chat2, [(60, True), (60, True)], now)  # 2 deletable
    _seed_messages(real_db, chat3, [(100, True)], now)  # inactive chat — kept

    _, (chat4,) = _seed_user(real_db, "u3", None, [("wa4", True)])  # default 24h
    _seed_messages(real_db, chat4, [(30, True)], now)  # 1 deletable

    real_db.add(
        DigestLog(
            user_id=user1.id,
            digest_content="old",
            message_count=1,
            created_at=now - timedelta(days=40),
        )
    )
    real_db.add(
        DigestLog(
            user_id=user2.id,
            digest_content="new",
            message_count=1,
            created_at=now - timedelta(days=1),
        )
    )
    real_db.add(
        SystemLog(
            user_id=user1.id,
            event_type="error",
            created_at=now - timedelta(days=10),
        )
    )
    real_db.add(
        SystemLog(
            user_id=None,
            event_type="info",
            created_at=now - timedelta(days=1),
        )
    )
    real_db.commit()
    return real_db


class TestUpdateUserSettings:
    """POST /admin/users/{id}/settings validation and phone merging."""

    @patch("app.api.user_routes.repository_factory")
    def test_valid_save_redirects_and_updates(self, mock_repo_factory, client, mock_db):
        user, _ = _wire_settings(mock_repo_factory)

        response = _post_form(client, "/admin/users/1/settings", SETTINGS_BASE)

        assert response.status_code == 303
        assert response.headers["location"] == "/admin/users/1"
        assert user.digest_preference_id == 1
        assert user.telegram_channel_id == "-100123"
        assert user.digest_interval_hours == 4
        mock_db.commit.assert_called_once()

    @patch("app.api.user_routes.repository_factory")
    def test_blank_telegram_channel_becomes_none(
        self, mock_repo_factory, client, mock_db
    ):
        user, _ = _wire_settings(mock_repo_factory)
        data = [(k, v) for k, v in SETTINGS_BASE if k != "telegram_channel_id"]
        data.append(("telegram_channel_id", "   "))

        response = _post_form(client, "/admin/users/1/settings", data)

        assert response.status_code == 303
        assert user.telegram_channel_id is None

    @patch("app.api.user_routes.repository_factory")
    @pytest.mark.parametrize("interval", ["0", "169", "abc"])
    def test_invalid_interval_redirects_without_changes(
        self, mock_repo_factory, interval, client, mock_db
    ):
        _wire_settings(mock_repo_factory)
        data = [
            (k, interval if k == "digest_interval_hours" else v)
            for k, v in SETTINGS_BASE
        ]

        response = _post_form(client, "/admin/users/1/settings", data)

        assert response.status_code == 303
        assert response.headers["location"] == "/admin/users/1?error=invalid_interval"
        mock_db.commit.assert_not_called()

    @patch("app.api.user_routes.repository_factory")
    def test_boundary_intervals_are_accepted(self, mock_repo_factory, client, mock_db):
        user, _ = _wire_settings(mock_repo_factory)
        for interval in ("1", "168"):
            data = [
                (k, interval if k == "digest_interval_hours" else v)
                for k, v in SETTINGS_BASE
            ]
            response = _post_form(client, "/admin/users/1/settings", data)
            assert response.status_code == 303
            assert response.headers["location"] == "/admin/users/1"
        assert user.digest_interval_hours == 168

    @patch("app.api.user_routes.repository_factory")
    def test_unknown_preference_redirects_without_changes(
        self, mock_repo_factory, client, mock_db
    ):
        _wire_settings(mock_repo_factory, pref_exists=False)

        response = _post_form(client, "/admin/users/1/settings", SETTINGS_BASE)

        assert response.status_code == 303
        assert response.headers["location"] == (
            "/admin/users/1?error=invalid_preference"
        )
        mock_db.commit.assert_not_called()

    @patch("app.api.user_routes.repository_factory")
    def test_non_numeric_preference_redirects(self, mock_repo_factory, client, mock_db):
        _wire_settings(mock_repo_factory)
        data = [
            (k, "x" if k == "digest_preference_id" else v) for k, v in SETTINGS_BASE
        ]

        response = _post_form(client, "/admin/users/1/settings", data)

        assert response.status_code == 303
        assert response.headers["location"] == (
            "/admin/users/1?error=invalid_preference"
        )
        mock_db.commit.assert_not_called()

    @patch("app.api.user_routes.repository_factory")
    @pytest.mark.parametrize("phone", ["123", "1234567890123456", "abc"])
    def test_invalid_phone_redirects_without_changes(
        self, mock_repo_factory, phone, client, mock_db
    ):
        _wire_settings(mock_repo_factory, pref_name="whatsapp")
        data = [*SETTINGS_BASE, ("phone_numbers", phone)]

        response = _post_form(client, "/admin/users/1/settings", data)

        assert response.status_code == 303
        assert response.headers["location"] == "/admin/users/1?error=invalid_phone"
        mock_db.commit.assert_not_called()

    @patch("app.api.user_routes.repository_factory")
    def test_phones_merged_from_both_key_spellings(
        self, mock_repo_factory, client, mock_db
    ):
        """New pages post phone_numbers; cached pages post phone_numbers[]."""
        _, phone_repo = _wire_settings(mock_repo_factory, pref_name="whatsapp")
        phone_repo.get_active_phones_for_user.return_value = [Mock(id=5)]
        data = [
            *SETTINGS_BASE,
            ("phone_numbers", "+972 50-123-4567"),
            ("phone_display_names", "Work"),
            ("phone_numbers[]", "972509999999"),
            ("phone_display_names[]", "Home"),
        ]

        response = _post_form(client, "/admin/users/1/settings", data)

        assert response.status_code == 303
        phone_repo.deactivate_phone.assert_called_once_with(mock_db, 5)
        calls = phone_repo.create_phone.call_args_list
        assert [call.args for call in calls] == [
            (mock_db, 1, "972501234567", "Work"),
            (mock_db, 1, "972509999999", "Home"),
        ]

    @patch("app.api.user_routes.repository_factory")
    def test_bracketed_phone_keys_still_work(self, mock_repo_factory, client, mock_db):
        _, phone_repo = _wire_settings(mock_repo_factory, pref_name="whatsapp")
        data = [*SETTINGS_BASE, ("phone_numbers[]", "+1 (202) 555-0123")]

        response = _post_form(client, "/admin/users/1/settings", data)

        assert response.status_code == 303
        phone_repo.create_phone.assert_called_once_with(mock_db, 1, "12025550123", None)

    @patch("app.api.user_routes.repository_factory")
    def test_blank_phone_rows_are_skipped(self, mock_repo_factory, client, mock_db):
        _, phone_repo = _wire_settings(mock_repo_factory, pref_name="whatsapp")
        data = [
            *SETTINGS_BASE,
            ("phone_numbers", ""),
            ("phone_numbers", "972501234567"),
        ]

        response = _post_form(client, "/admin/users/1/settings", data)

        assert response.status_code == 303
        phone_repo.create_phone.assert_called_once_with(
            mock_db, 1, "972501234567", None
        )

    @patch("app.api.user_routes.repository_factory")
    def test_phones_not_replaced_for_telegram_preference(
        self, mock_repo_factory, client, mock_db
    ):
        _, phone_repo = _wire_settings(mock_repo_factory, pref_name="telegram")
        data = [*SETTINGS_BASE, ("phone_numbers", "972501234567")]

        response = _post_form(client, "/admin/users/1/settings", data)

        assert response.status_code == 303
        phone_repo.create_phone.assert_not_called()
        phone_repo.deactivate_phone.assert_not_called()


class TestCreateUser:
    """POST /admin/users/create validation redirects."""

    def _wire_repo(
        self, mock_repo_factory, existing_username=None, existing_email=None
    ):
        mock_user_repo = Mock()
        mock_user_repo.get_by_username.return_value = existing_username
        mock_user_repo.get_by_email.return_value = existing_email
        mock_repo_factory.get_user_repository.return_value = mock_user_repo
        return mock_user_repo

    @patch("app.api.user_routes.repository_factory")
    def test_success_redirects_and_strips_username(
        self, mock_repo_factory, client, mock_db
    ):
        self._wire_repo(mock_repo_factory)
        mock_db.add.side_effect = lambda u: setattr(u, "id", 1)

        with (
            patch("app.api.user_routes.get_password_hash", return_value="hashed"),
            patch("app.core.user_utils.create_default_user_settings"),
        ):
            response = client.post(
                "/admin/users/create",
                data={
                    "username": "  padded  ",
                    "email": "p@example.com",
                    "password": "secret123",
                },
            )

        assert response.status_code == 303
        assert response.headers["location"] == "/admin/users"
        assert mock_db.add.call_args.args[0].username == "padded"

    @patch("app.api.user_routes.repository_factory")
    @pytest.mark.parametrize("username", ["   ", "x" * 51])
    def test_invalid_username(self, mock_repo_factory, username, client, mock_db):
        self._wire_repo(mock_repo_factory)

        response = _post_form(
            client,
            "/admin/users/create",
            [
                ("username", username),
                ("email", "u@example.com"),
                ("password", "secret123"),
            ],
        )

        assert response.status_code == 303
        assert response.headers["location"] == "/admin/users?error=invalid_username"
        mock_db.add.assert_not_called()

    @patch("app.api.user_routes.repository_factory")
    @pytest.mark.parametrize(
        "email",
        ["no-at-sign", "a@b", "a b@c.d", "x" * 50 + "@" + "y" * 50 + ".com"],
    )
    def test_invalid_email(self, mock_repo_factory, email, client, mock_db):
        self._wire_repo(mock_repo_factory)

        response = client.post(
            "/admin/users/create",
            data={
                "username": "user1",
                "email": email,
                "password": "secret123",
            },
        )

        assert response.status_code == 303
        assert response.headers["location"] == "/admin/users?error=invalid_email"
        mock_db.add.assert_not_called()

    @patch("app.api.user_routes.repository_factory")
    def test_weak_password(self, mock_repo_factory, client, mock_db):
        self._wire_repo(mock_repo_factory)

        response = client.post(
            "/admin/users/create",
            data={"username": "user1", "email": "u@example.com", "password": "short"},
        )

        assert response.status_code == 303
        assert response.headers["location"] == "/admin/users?error=weak_password"
        mock_db.add.assert_not_called()

    @patch("app.api.user_routes.repository_factory")
    def test_existing_email_redirects_exists(self, mock_repo_factory, client, mock_db):
        self._wire_repo(mock_repo_factory, existing_email=Mock())

        response = client.post(
            "/admin/users/create",
            data={
                "username": "user1",
                "email": "taken@example.com",
                "password": "secret123",
            },
        )

        assert response.status_code == 303
        assert response.headers["location"] == "/admin/users?error=exists"
        mock_db.add.assert_not_called()

    @patch("app.api.user_routes.repository_factory")
    def test_unique_constraint_race_redirects_exists(
        self, mock_repo_factory, client, mock_db
    ):
        self._wire_repo(mock_repo_factory)
        mock_db.commit.side_effect = IntegrityError("insert", {}, Exception("dup"))

        with (
            patch("app.api.user_routes.get_password_hash", return_value="hashed"),
            patch("app.core.user_utils.create_default_user_settings"),
        ):
            response = client.post(
                "/admin/users/create",
                data={
                    "username": "user1",
                    "email": "u@example.com",
                    "password": "secret123",
                },
            )

        assert response.status_code == 303
        assert response.headers["location"] == "/admin/users?error=exists"
        mock_db.rollback.assert_called()


class TestCleanupSettingsValidation:
    """POST /admin/users/{id}/cleanup-settings ranges."""

    def _wire(self, mock_repo_factory, mock_get_settings):
        mock_user_repo = Mock()
        mock_user_repo.get_by_id_or_404.return_value = Mock()
        mock_repo_factory.get_user_repository.return_value = mock_user_repo
        mock_get_settings.return_value = Mock()

    @patch("app.core.user_utils.get_user_settings")
    @patch("app.api.admin_routes.repository_factory")
    @pytest.mark.parametrize(
        ("max_age", "min_level"),
        [(0, 3), (8761, 3), (24, 0), (24, 6)],
    )
    def test_out_of_range_returns_400_without_changes(
        self,
        mock_repo_factory,
        mock_get_settings,
        max_age,
        min_level,
        client,
        mock_db,
    ):
        self._wire(mock_repo_factory, mock_get_settings)

        response = client.post(
            "/admin/users/1/cleanup-settings",
            data={
                "max_message_age_hours": str(max_age),
                "min_importance_level": str(min_level),
            },
        )

        assert response.status_code == 400
        data = response.json()
        assert data["status"] == "error"
        assert data["message"]
        mock_db.commit.assert_not_called()

    @patch("app.core.user_utils.get_user_settings")
    @patch("app.api.admin_routes.repository_factory")
    @pytest.mark.parametrize(
        ("max_age", "min_level"),
        [(1, 1), (8760, 5)],
    )
    def test_boundary_values_are_accepted(
        self,
        mock_repo_factory,
        mock_get_settings,
        max_age,
        min_level,
        client,
        mock_db,
    ):
        self._wire(mock_repo_factory, mock_get_settings)

        response = client.post(
            "/admin/users/1/cleanup-settings",
            data={
                "max_message_age_hours": str(max_age),
                "min_importance_level": str(min_level),
            },
        )

        assert response.status_code == 200
        assert response.json()["status"] == "success"
        settings_obj = mock_get_settings.return_value
        assert settings_obj.max_message_age_hours == max_age
        assert settings_obj.min_importance_level == min_level
        mock_db.commit.assert_called()


class TestCleanupPreview:
    """DataCleanupService.preview_cleanup and the /admin/storage/stats route."""

    async def test_preview_counts_seeded_rows(self, seeded_db):
        preview = await DataCleanupService().preview_cleanup(seeded_db)

        assert preview == {
            "messages_to_delete": 4,
            "digests_to_delete": 1,
            "system_logs_to_delete": 1,
            "retention_hours": 24,
        }

    async def test_preview_deletes_nothing(self, seeded_db):
        await DataCleanupService().preview_cleanup(seeded_db)

        assert seeded_db.query(WhatsAppMessage).count() == 7
        assert seeded_db.query(DigestLog).count() == 2
        assert seeded_db.query(SystemLog).count() == 2

    async def test_preview_empty_database(self, real_db):
        preview = await DataCleanupService().preview_cleanup(real_db)

        assert preview == {
            "messages_to_delete": 0,
            "digests_to_delete": 0,
            "system_logs_to_delete": 0,
            "retention_hours": 24,
        }

    def test_storage_stats_returns_preview(self, db_client, seeded_db):
        response = db_client.get("/admin/storage/stats")

        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "success"
        assert data["storage_stats"]["total_messages"] == 7
        assert data["preview"] == {
            "messages_to_delete": 4,
            "digests_to_delete": 1,
            "system_logs_to_delete": 1,
            "retention_hours": 24,
        }


class TestExpiredSession:
    """require_admin_auth: 303 for browser navigations, 401 JSON otherwise."""

    def test_html_request_redirects_to_login(self, unauthenticated_client):
        response = unauthenticated_client.get(
            "/admin/users",
            headers={"Accept": "text/html,application/xhtml+xml"},
        )

        assert response.status_code == 303
        assert response.headers["location"] == "/admin/login"

    def test_api_request_returns_contract_401(self, unauthenticated_client):
        response = unauthenticated_client.get(
            "/admin/users", headers={"Accept": "application/json"}
        )

        assert response.status_code == 401
        assert response.json() == {
            "detail": "Admin authentication required",
            "login_url": "/admin/login",
        }

    def test_default_accept_returns_contract_401(self, unauthenticated_client):
        response = unauthenticated_client.get("/admin/users")

        assert response.status_code == 401
        assert response.json()["login_url"] == "/admin/login"

    def test_login_post_is_still_allowed(self, unauthenticated_client):
        response = unauthenticated_client.post(
            "/admin/login", data={"password": "wrong-password"}
        )

        assert response.status_code == 200
        assert "Неверный пароль администратора" in response.text


class TestLoginLockoutPage:
    """Lockouts render the login page with status 429, not raw JSON."""

    def test_five_failures_render_login_page_with_429(self, unauthenticated_client):
        for _ in range(4):
            response = unauthenticated_client.post(
                "/admin/login", data={"password": "wrong"}
            )
            assert response.status_code == 200

        response = unauthenticated_client.post(
            "/admin/login", data={"password": "wrong"}
        )

        assert response.status_code == 429
        assert "Слишком много попыток входа" in response.text
        assert "мин." in response.text
        assert response.headers["Retry-After"] == "900"

    def test_attempt_budget_render_login_page_with_429(
        self, unauthenticated_client, monkeypatch
    ):
        # CI exports its own ADMIN_PASSWORD and conftest only sets a default,
        # so pin the password here instead of relying on the environment.
        monkeypatch.setattr(settings, "ADMIN_PASSWORD", "test-password")
        for _ in range(10):
            response = unauthenticated_client.post(
                "/admin/login",
                data={"password": "test-password"},
            )
            assert response.status_code == 303

        response = unauthenticated_client.post(
            "/admin/login", data={"password": "test-password"}
        )

        assert response.status_code == 429
        assert "Слишком много попыток входа" in response.text
        assert response.headers.get("Retry-After") is not None


class TestWhatsAppCleanup:
    """Pairing reset: service call plus the admin route."""

    async def test_cleanup_session_calls_bridge(self):
        service = WhatsAppService("http://bridge.test")
        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "message": "Client cleaned up successfully",
            "userId": "1",
        }
        service._client.request = AsyncMock(return_value=mock_response)

        result = await service.cleanup_session(1)

        service._client.request.assert_awaited_once()
        args, kwargs = service._client.request.await_args
        assert args[:2] == ("POST", "/cleanup/1")
        assert kwargs["timeout"] == BRIDGE_TIMEOUTS["cleanup"]
        assert result["ok"] is True
        await service.aclose()

    @patch("app.api.admin_routes.get_whatsapp_service")
    @patch("app.api.admin_routes.repository_factory")
    def test_cleanup_route_success(
        self, mock_repo_factory, mock_get_wa, client, mock_db
    ):
        user = Mock()
        user.whatsapp_connected = True
        mock_user_repo = Mock()
        mock_user_repo.get_by_id_or_404.return_value = user
        mock_repo_factory.get_user_repository.return_value = mock_user_repo

        svc = AsyncMock()
        svc.cleanup_session = AsyncMock(return_value={"ok": True})
        mock_get_wa.return_value = svc

        response = client.post("/admin/users/1/whatsapp/cleanup")

        assert response.status_code == 200
        assert response.json() == {"status": "success"}
        svc.cleanup_session.assert_awaited_once_with(1)
        assert user.whatsapp_connected is False
        mock_db.commit.assert_called_once()

    @patch("app.api.admin_routes.get_whatsapp_service")
    @patch("app.api.admin_routes.repository_factory")
    def test_cleanup_route_bridge_error(
        self, mock_repo_factory, mock_get_wa, client, mock_db
    ):
        mock_user_repo = Mock()
        mock_user_repo.get_by_id_or_404.return_value = Mock()
        mock_repo_factory.get_user_repository.return_value = mock_user_repo

        svc = AsyncMock()
        svc.cleanup_session = AsyncMock(
            return_value={"ok": False, "error": "session busy"}
        )
        mock_get_wa.return_value = svc

        response = client.post("/admin/users/1/whatsapp/cleanup")

        assert response.status_code == 502
        assert response.json() == {"status": "error", "message": "session busy"}
        mock_db.commit.assert_not_called()


class TestAddMonitoredChat:
    """chat_name is truncated to the 200-char column instead of a 500."""

    @patch("app.api.admin_routes.repository_factory")
    def test_long_chat_name_is_truncated(self, mock_repo_factory, client, mock_db):
        mock_user_repo = Mock()
        mock_user_repo.get_by_id_or_404.return_value = Mock()
        mock_repo_factory.get_user_repository.return_value = mock_user_repo

        mock_chat_repo = Mock()
        mock_chat_repo.get_by_user_and_chat_id.return_value = None
        mock_repo_factory.get_monitored_chat_repository.return_value = mock_chat_repo

        response = client.post(
            "/admin/users/1/chats/add",
            data={
                "chat_id": "wa_chat_1",
                "chat_name": "x" * 250,
                "chat_type": "group",
            },
        )

        assert response.status_code == 303
        assert response.headers["location"] == "/admin/users/1?msg=added"
        assert mock_db.add.call_args.args[0].chat_name == "x" * 200
