"""Unit tests for admin routes in app/api/admin_routes.py."""

from unittest.mock import AsyncMock, Mock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.auth.admin_auth import get_admin_auth_dependency
from app.database.connection import get_db
from main import app


@pytest.fixture
def mock_db():
    """Create a mock database session for unit tests."""
    db = Mock(spec=Session)
    db.commit = Mock()
    db.rollback = Mock()
    db.add = Mock()
    db.refresh = Mock()
    return db


@pytest.fixture
def client(mock_db):
    """Create TestClient with get_db override yielding mock session."""

    def _override_get_db():
        try:
            yield mock_db
        finally:
            pass

    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_admin_auth_dependency] = lambda: True
    with TestClient(app, follow_redirects=False) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def test_admin_chat_routes_require_authentication():
    """Test that admin chat routes redirect to login without a session."""
    with TestClient(app, follow_redirects=False) as unauthenticated_client:
        response = unauthenticated_client.get(
            "/admin/users/1/chats", headers={"Accept": "text/html"}
        )

    assert response.status_code == 303
    assert response.headers["location"] == "/admin/login"


@patch("app.api.admin_routes.repository_factory")
def test_generate_digest_requires_authentication(mock_repo_factory):
    """Digest generation burns AI budget, so it must not run unauthenticated."""
    with TestClient(app, follow_redirects=False) as unauthenticated_client:
        response = unauthenticated_client.post(
            "/admin/users/1/digest/generate", headers={"Accept": "text/html"}
        )

    assert response.status_code == 303
    assert response.headers["location"] == "/admin/login"
    mock_repo_factory.get_user_repository.assert_not_called()


@patch("app.api.admin_routes.get_whatsapp_service")
@patch("app.api.admin_routes.repository_factory")
def test_get_available_chats_success(mock_repo_factory, mock_whatsapp, client):
    """Test GET /admin/users/{user_id}/chats returns chats when connected."""
    mock_user = Mock()
    mock_user.id = 1
    mock_user.whatsapp_connected = True

    mock_user_repo = Mock()
    mock_user_repo.get_by_id_or_404.return_value = mock_user
    mock_repo_factory.get_user_repository.return_value = mock_user_repo

    mock_whatsapp_svc = AsyncMock()
    mock_whatsapp_svc.get_chats = AsyncMock(
        return_value={"ok": True, "chats": [{"id": "chat1", "name": "Test Chat"}]}
    )
    mock_whatsapp.return_value = mock_whatsapp_svc

    response = client.get("/admin/users/1/chats")

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "success"
    assert "chats" in data
    assert len(data["chats"]) == 1


@patch("app.api.admin_routes.repository_factory")
def test_get_available_chats_not_connected(mock_repo_factory, client):
    """Test GET /admin/users/{user_id}/chats returns error when not connected."""
    mock_user = Mock()
    mock_user.id = 1
    mock_user.whatsapp_connected = False

    mock_user_repo = Mock()
    mock_user_repo.get_by_id_or_404.return_value = mock_user
    mock_repo_factory.get_user_repository.return_value = mock_user_repo

    response = client.get("/admin/users/1/chats")

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "error"
    assert "WhatsApp not connected" in data["message"]


@patch("app.api.admin_routes.repository_factory")
def test_add_monitored_chat_success(mock_repo_factory, client, mock_db):
    """Test POST /admin/users/{user_id}/chats/add adds new chat."""
    mock_user_repo = Mock()
    mock_user_repo.get_by_id_or_404.return_value = Mock()
    mock_repo_factory.get_user_repository.return_value = mock_user_repo

    mock_chat_repo = Mock()
    mock_chat_repo.get_by_user_and_chat_id.return_value = None
    mock_repo_factory.get_monitored_chat_repository.return_value = mock_chat_repo

    response = client.post(
        "/admin/users/1/chats/add",
        data={"chat_id": "wa_chat_123", "chat_name": "My Chat", "chat_type": "group"},
    )

    assert response.status_code == 303
    assert response.headers.get("location") == "/admin/users/1?msg=added"
    mock_db.add.assert_called_once()
    mock_db.commit.assert_called()


@patch("app.api.admin_routes.repository_factory")
def test_add_monitored_chat_already_exists(mock_repo_factory, client, mock_db):
    """Test POST /admin/users/{user_id}/chats/add reactivates existing inactive chat."""
    mock_user_repo = Mock()
    mock_user_repo.get_by_id_or_404.return_value = Mock()
    mock_repo_factory.get_user_repository.return_value = mock_user_repo

    existing_chat = Mock()
    existing_chat.is_active = False
    existing_chat.chat_name = "My Chat"
    mock_chat_repo = Mock()
    mock_chat_repo.get_by_user_and_chat_id.return_value = existing_chat
    mock_repo_factory.get_monitored_chat_repository.return_value = mock_chat_repo

    response = client.post(
        "/admin/users/1/chats/add",
        data={"chat_id": "wa_chat_123", "chat_name": "My Chat", "chat_type": "group"},
    )

    assert response.status_code == 303
    assert response.headers.get("location") == "/admin/users/1?msg=reactivated"
    assert existing_chat.is_active is True
    assert existing_chat.chat_name == "My Chat"
    mock_db.commit.assert_called_once()


@patch("app.api.admin_routes.repository_factory")
def test_add_monitored_chat_reactivated_name_updated(
    mock_repo_factory, client, mock_db
):
    """Test reactivation also refreshes a stale chat name."""
    mock_user_repo = Mock()
    mock_user_repo.get_by_id_or_404.return_value = Mock()
    mock_repo_factory.get_user_repository.return_value = mock_user_repo

    existing_chat = Mock()
    existing_chat.is_active = False
    existing_chat.chat_name = "Old Name"
    mock_chat_repo = Mock()
    mock_chat_repo.get_by_user_and_chat_id.return_value = existing_chat
    mock_repo_factory.get_monitored_chat_repository.return_value = mock_chat_repo

    response = client.post(
        "/admin/users/1/chats/add",
        data={"chat_id": "wa_chat_123", "chat_name": "New Name", "chat_type": "group"},
    )

    assert response.status_code == 303
    assert response.headers.get("location") == "/admin/users/1?msg=reactivated"
    assert existing_chat.is_active is True
    assert existing_chat.chat_name == "New Name"
    mock_db.add.assert_not_called()
    mock_db.commit.assert_called_once()


@patch("app.api.admin_routes.repository_factory")
def test_add_monitored_chat_active_noop(mock_repo_factory, client, mock_db):
    """Test POST /admin/users/{user_id}/chats/add is a no-op for an active chat."""
    mock_user_repo = Mock()
    mock_user_repo.get_by_id_or_404.return_value = Mock()
    mock_repo_factory.get_user_repository.return_value = mock_user_repo

    existing_chat = Mock()
    existing_chat.is_active = True
    existing_chat.chat_name = "My Chat"
    mock_chat_repo = Mock()
    mock_chat_repo.get_by_user_and_chat_id.return_value = existing_chat
    mock_repo_factory.get_monitored_chat_repository.return_value = mock_chat_repo

    response = client.post(
        "/admin/users/1/chats/add",
        data={"chat_id": "wa_chat_123", "chat_name": "My Chat", "chat_type": "group"},
    )

    assert response.status_code == 303
    assert response.headers.get("location") == "/admin/users/1?msg=exists"
    mock_db.add.assert_not_called()
    mock_db.commit.assert_not_called()


@patch("app.api.admin_routes.repository_factory")
def test_add_monitored_chat_active_name_updated(mock_repo_factory, client, mock_db):
    """Test POST /admin/users/{user_id}/chats/add updates a stale chat name."""
    mock_user_repo = Mock()
    mock_user_repo.get_by_id_or_404.return_value = Mock()
    mock_repo_factory.get_user_repository.return_value = mock_user_repo

    existing_chat = Mock()
    existing_chat.is_active = True
    existing_chat.chat_name = "Old Name"
    mock_chat_repo = Mock()
    mock_chat_repo.get_by_user_and_chat_id.return_value = existing_chat
    mock_repo_factory.get_monitored_chat_repository.return_value = mock_chat_repo

    response = client.post(
        "/admin/users/1/chats/add",
        data={"chat_id": "wa_chat_123", "chat_name": "New Name", "chat_type": "group"},
    )

    assert response.status_code == 303
    assert response.headers.get("location") == "/admin/users/1?msg=exists"
    assert existing_chat.chat_name == "New Name"
    mock_db.add.assert_not_called()
    mock_db.commit.assert_called_once()


@patch("app.api.admin_routes.repository_factory")
def test_add_monitored_chat_non_ascii_name(mock_repo_factory, client, mock_db):
    """Test POST /admin/users/{user_id}/chats/add stores a non-ASCII name as-is."""
    chat_name = 'ז4 הורים תשפ"ז'

    mock_user_repo = Mock()
    mock_user_repo.get_by_id_or_404.return_value = Mock()
    mock_repo_factory.get_user_repository.return_value = mock_user_repo

    mock_chat_repo = Mock()
    mock_chat_repo.get_by_user_and_chat_id.return_value = None
    mock_repo_factory.get_monitored_chat_repository.return_value = mock_chat_repo

    response = client.post(
        "/admin/users/1/chats/add",
        data={"chat_id": "wa_chat_123", "chat_name": chat_name, "chat_type": "group"},
    )

    assert response.status_code == 303
    assert response.headers.get("location") == "/admin/users/1?msg=added"
    mock_db.add.assert_called_once()
    added_chat = mock_db.add.call_args.args[0]
    assert added_chat.chat_name == chat_name


@patch("app.api.admin_routes.repository_factory")
def test_remove_chat_success(mock_repo_factory, client):
    """Test POST /admin/users/{user_id}/chats/{chat_id}/remove deactivates chat."""
    mock_chat = Mock()
    mock_chat.id = 10
    mock_chat.user_id = 1
    mock_chat.is_active = True

    mock_chat_repo = Mock()
    mock_chat_repo.get_by_id.return_value = mock_chat
    mock_repo_factory.get_monitored_chat_repository.return_value = mock_chat_repo

    response = client.post("/admin/users/1/chats/10/remove")

    assert response.status_code == 303
    assert mock_chat.is_active is False


@patch("app.api.admin_routes.repository_factory")
def test_rename_chat_success(mock_repo_factory, client):
    """Test POST /admin/users/{user_id}/chats/{chat_id}/rename updates custom name."""
    mock_chat = Mock()
    mock_chat.id = 10
    mock_chat.user_id = 1
    mock_chat.custom_name = None

    mock_chat_repo = Mock()
    mock_chat_repo.get_by_id.return_value = mock_chat
    mock_repo_factory.get_monitored_chat_repository.return_value = mock_chat_repo

    response = client.post(
        "/admin/users/1/chats/10/rename",
        data={"custom_name": "My Custom Name"},
    )

    assert response.status_code == 303
    assert mock_chat.custom_name == "My Custom Name"


@patch("app.api.admin_routes.httpx")
@patch("app.api.admin_routes.repository_factory")
def test_get_qr_code(mock_repo_factory, mock_httpx, client):
    """Test GET /admin/users/{user_id}/qr returns QR code data."""
    mock_user_repo = Mock()
    mock_user_repo.get_by_id_or_404.return_value = Mock()
    mock_repo_factory.get_user_repository.return_value = mock_user_repo

    mock_response = Mock()
    mock_response.status_code = 200
    mock_response.json.return_value = {
        "qrCode": "data:image/png;base64,xxx",
        "timestamp": "123",
    }
    mock_client = AsyncMock()
    mock_client.get = AsyncMock(return_value=mock_response)
    mock_httpx.AsyncClient.return_value.__aenter__ = AsyncMock(return_value=mock_client)
    mock_httpx.AsyncClient.return_value.__aexit__ = AsyncMock(return_value=None)

    with patch("app.api.admin_routes.get_whatsapp_service") as mock_get_wa:
        response = client.get("/admin/users/1/qr")
        mock_get_wa.assert_not_called()

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "success"
    assert "qr_code" in data


@patch("app.api.admin_routes.get_whatsapp_service")
@patch("app.api.admin_routes.httpx")
@patch("app.api.admin_routes.repository_factory")
def test_get_qr_code_404_initializes_client_then_pending(
    mock_repo_factory, mock_httpx, mock_get_wa, client
):
    """No QR yet: initialize is kicked off in background, response is pending."""
    mock_user_repo = Mock()
    mock_user_repo.get_by_id_or_404.return_value = Mock()
    mock_repo_factory.get_user_repository.return_value = mock_user_repo

    missing = Mock(status_code=404, text="QR code not available", json=lambda: {})
    mock_client = AsyncMock()
    mock_client.get = AsyncMock(return_value=missing)
    mock_httpx.AsyncClient.return_value.__aenter__ = AsyncMock(return_value=mock_client)
    mock_httpx.AsyncClient.return_value.__aexit__ = AsyncMock(return_value=None)

    mock_wa = AsyncMock()
    mock_wa.initialize_client = AsyncMock(return_value={"ok": True})
    mock_get_wa.return_value = mock_wa

    response = client.get("/admin/users/1/qr")

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "pending"
    mock_wa.initialize_client.assert_awaited_once_with(1)
    assert mock_client.get.await_count == 1


@patch("app.api.admin_routes.get_whatsapp_service")
@patch("app.api.admin_routes.httpx")
@patch("app.api.admin_routes.repository_factory")
def test_get_qr_code_404_pairing_blocked_is_surfaced(
    mock_repo_factory, mock_httpx, mock_get_wa, client
):
    """A blocked bridge reports the block through the pending response."""
    mock_user_repo = Mock()
    mock_user_repo.get_by_id_or_404.return_value = Mock()
    mock_repo_factory.get_user_repository.return_value = mock_user_repo

    blocked = Mock(
        status_code=404,
        text="QR code not available",
        json=lambda: {
            "pairingBlocked": True,
            "pairingBlockReason": "blocked by WhatsApp",
        },
    )
    mock_client = AsyncMock()
    mock_client.get = AsyncMock(return_value=blocked)
    mock_httpx.AsyncClient.return_value.__aenter__ = AsyncMock(return_value=mock_client)
    mock_httpx.AsyncClient.return_value.__aexit__ = AsyncMock(return_value=None)

    mock_wa = AsyncMock()
    mock_wa.initialize_client = AsyncMock(return_value={"ok": True})
    mock_get_wa.return_value = mock_wa

    response = client.get("/admin/users/1/qr")

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "pending"
    assert data["pairing_blocked"] is True
    assert data["pairing_block_reason"] == "blocked by WhatsApp"


@patch("app.api.admin_routes.get_whatsapp_service")
@patch("app.api.admin_routes.httpx")
@patch("app.api.admin_routes.repository_factory")
def test_get_qr_code_404_initialize_failure(
    mock_repo_factory, mock_httpx, mock_get_wa, client
):
    """Initialize failure stays fire-and-forget; the UI keeps polling."""
    mock_user_repo = Mock()
    mock_user_repo.get_by_id_or_404.return_value = Mock()
    mock_repo_factory.get_user_repository.return_value = mock_user_repo

    missing = Mock(status_code=404, text="QR code not available", json=lambda: {})
    mock_client = AsyncMock()
    mock_client.get = AsyncMock(return_value=missing)
    mock_httpx.AsyncClient.return_value.__aenter__ = AsyncMock(return_value=mock_client)
    mock_httpx.AsyncClient.return_value.__aexit__ = AsyncMock(return_value=None)

    mock_wa = AsyncMock()
    mock_wa.initialize_client = AsyncMock(return_value={"ok": False})
    mock_get_wa.return_value = mock_wa

    response = client.get("/admin/users/1/qr")

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "pending"
    mock_wa.initialize_client.assert_awaited_once_with(1)
    assert mock_client.get.await_count == 1


@patch("app.api.admin_routes.httpx")
def test_check_qr_status(mock_httpx, client):
    """Test GET /admin/users/{user_id}/qr/check returns QR status."""

    mock_response = Mock()
    mock_response.status_code = 200
    mock_response.json.return_value = {"qrCode": "xxx", "timestamp": "123"}
    mock_client = AsyncMock()
    mock_client.get = AsyncMock(return_value=mock_response)
    mock_httpx.AsyncClient.return_value.__aenter__ = AsyncMock(return_value=mock_client)
    mock_httpx.AsyncClient.return_value.__aexit__ = AsyncMock(return_value=None)

    response = client.get("/admin/users/1/qr/check")

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "ready"


@patch("app.api.admin_routes.httpx")
@patch("app.api.admin_routes.repository_factory")
def test_get_whatsapp_status(mock_repo_factory, mock_httpx, client):
    """Test GET /admin/users/{user_id}/whatsapp/status returns status."""
    mock_user = Mock()
    mock_user.id = 1
    mock_user.whatsapp_connected = True

    mock_user_repo = Mock()
    mock_user_repo.get_by_id_or_404.return_value = mock_user
    mock_repo_factory.get_user_repository.return_value = mock_user_repo

    mock_response = Mock()
    mock_response.status_code = 200
    mock_response.json.return_value = {
        "connected": True,
        "pairingStopped": False,
        "pairingStopReason": None,
        "awaitingPairing": False,
    }
    mock_client = AsyncMock()
    mock_client.get = AsyncMock(return_value=mock_response)
    mock_httpx.AsyncClient.return_value.__aenter__ = AsyncMock(return_value=mock_client)
    mock_httpx.AsyncClient.return_value.__aexit__ = AsyncMock(return_value=None)

    response = client.get("/admin/users/1/whatsapp/status")

    assert response.status_code == 200
    data = response.json()
    assert "whatsapp_connected" in data
    assert "status" in data
    assert data["pairing_stopped"] is False


@patch("app.api.admin_routes.httpx")
@patch("app.api.admin_routes.repository_factory")
def test_get_whatsapp_status_forwards_pairing_stopped(
    mock_repo_factory, mock_httpx, client
):
    """Budget exhaustion from the bridge must reach the admin UI."""
    mock_user = Mock()
    mock_user.id = 1
    mock_user.whatsapp_connected = False

    mock_user_repo = Mock()
    mock_user_repo.get_by_id_or_404.return_value = mock_user
    mock_repo_factory.get_user_repository.return_value = mock_user_repo

    mock_response = Mock()
    mock_response.status_code = 200
    mock_response.json.return_value = {
        "connected": False,
        "pairingStopped": True,
        "pairingStopReason": "pairing budget exhausted (3)",
        "awaitingPairing": True,
    }
    mock_client = AsyncMock()
    mock_client.get = AsyncMock(return_value=mock_response)
    mock_httpx.AsyncClient.return_value.__aenter__ = AsyncMock(return_value=mock_client)
    mock_httpx.AsyncClient.return_value.__aexit__ = AsyncMock(return_value=None)

    response = client.get("/admin/users/1/whatsapp/status")

    assert response.status_code == 200
    data = response.json()
    assert data["pairing_stopped"] is True
    assert "budget exhausted" in data["pairing_stop_reason"]
    assert data["awaiting_pairing"] is True


def test_pair_code_requires_authentication():
    """Pair-code must not run unauthenticated."""
    with TestClient(app, follow_redirects=False) as unauthenticated_client:
        response = unauthenticated_client.post(
            "/admin/users/1/pair-code",
            json={"phone": "972501234567"},
            headers={"Accept": "text/html"},
        )

    assert response.status_code == 303
    assert response.headers["location"] == "/admin/login"


@patch("app.api.admin_routes.get_whatsapp_service")
@patch("app.api.admin_routes.repository_factory")
def test_pair_code_missing_phone_returns_400(mock_repo_factory, mock_whatsapp, client):
    mock_user = Mock()
    mock_user.id = 1
    mock_user.whatsapp_connected = False
    mock_user_repo = Mock()
    mock_user_repo.get_by_id_or_404.return_value = mock_user
    mock_repo_factory.get_user_repository.return_value = mock_user_repo

    response = client.post("/admin/users/1/pair-code", json={"phone": "  "})

    assert response.status_code == 400
    assert response.json()["status"] == "error"
    mock_whatsapp.assert_not_called()


@patch("app.api.admin_routes.get_whatsapp_service")
@patch("app.api.admin_routes.repository_factory")
def test_pair_code_connected_user_returns_409(mock_repo_factory, mock_whatsapp, client):
    mock_user = Mock()
    mock_user.id = 1
    mock_user.whatsapp_connected = True
    mock_user_repo = Mock()
    mock_user_repo.get_by_id_or_404.return_value = mock_user
    mock_repo_factory.get_user_repository.return_value = mock_user_repo

    response = client.post("/admin/users/1/pair-code", json={"phone": "972501234567"})

    assert response.status_code == 409
    assert response.json()["status"] == "error"
    mock_whatsapp.assert_not_called()


@patch("app.api.admin_routes.get_whatsapp_service")
@patch("app.api.admin_routes.repository_factory")
def test_pair_code_success(mock_repo_factory, mock_whatsapp, client):
    mock_user = Mock()
    mock_user.id = 1
    mock_user.whatsapp_connected = False
    mock_user_repo = Mock()
    mock_user_repo.get_by_id_or_404.return_value = mock_user
    mock_repo_factory.get_user_repository.return_value = mock_user_repo

    mock_svc = AsyncMock()
    mock_svc.request_pairing_code = AsyncMock(
        return_value={
            "ok": True,
            "success": True,
            "code": "12345678",
            "phone": "972501234567",
            "timestamp": "2026-08-31T00:00:00Z",
        }
    )
    mock_whatsapp.return_value = mock_svc

    response = client.post("/admin/users/1/pair-code", json={"phone": "972501234567"})

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "success"
    assert data["code"] == "12345678"
    mock_svc.request_pairing_code.assert_awaited_once()


@patch("app.api.admin_routes.get_whatsapp_service")
@patch("app.api.admin_routes.repository_factory")
def test_pair_code_bridge_400_maps_to_400(mock_repo_factory, mock_whatsapp, client):
    mock_user = Mock()
    mock_user.id = 1
    mock_user.whatsapp_connected = False
    mock_user_repo = Mock()
    mock_user_repo.get_by_id_or_404.return_value = mock_user
    mock_repo_factory.get_user_repository.return_value = mock_user_repo

    mock_svc = AsyncMock()
    mock_svc.request_pairing_code = AsyncMock(
        return_value={
            "ok": False,
            "error": "phone is required (digits, min 8)",
            "status_code": 400,
        }
    )
    mock_whatsapp.return_value = mock_svc

    response = client.post("/admin/users/1/pair-code", json={"phone": "12"})

    assert response.status_code == 400
    assert response.json()["status"] == "error"


@patch("app.api.admin_routes.repository_factory")
def test_update_whatsapp_status(mock_repo_factory, client):
    """update-status is a no-op: the bridge owns connection state now."""
    mock_user = Mock()
    mock_user.id = 1
    mock_user.whatsapp_connected = False

    mock_user_repo = Mock()
    mock_user_repo.get_by_id_or_404.return_value = mock_user
    mock_repo_factory.get_user_repository.return_value = mock_user_repo

    response = client.post(
        "/admin/users/1/whatsapp/update-status",
        json={"connected": True},
    )

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "success"
    assert "No-op" in data["message"]
    assert mock_user.whatsapp_connected is False


def _digest_candidate(preference_name=None, telegram_channel_id="-100123"):
    """A user that passes the active/connected checks of the digest endpoint."""
    mock_user = Mock()
    mock_user.id = 1
    mock_user.is_active = True
    mock_user.whatsapp_connected = True
    mock_user.telegram_channel_id = telegram_channel_id
    if preference_name is None:
        mock_user.digest_preference = None
    else:
        preference = Mock()
        preference.name = preference_name
        mock_user.digest_preference = preference
    return mock_user


def _wire_digest_user(mock_repo_factory, mock_user, phone_numbers=()):
    """Point repository_factory at the given user and WhatsApp phone list."""
    mock_user_repo = Mock()
    mock_user_repo.get_by_id_or_404.return_value = mock_user
    mock_repo_factory.get_user_repository.return_value = mock_user_repo

    mock_phone_repo = Mock()
    mock_phone_repo.get_phone_numbers_for_user.return_value = list(phone_numbers)
    mock_repo_factory.get_whatsapp_phone_repository.return_value = mock_phone_repo


@patch("app.scheduler.digest_scheduler.DigestScheduler")
@patch("app.core.digest_delivery.repository_factory")
@patch("app.api.admin_routes.repository_factory")
def test_generate_digest(
    mock_repo_factory, mock_delivery_repo_factory, mock_scheduler_cls, client
):
    """Test POST /admin/users/{user_id}/digest/generate creates digest."""
    from app.core.digest_delivery import DigestSendResult

    _wire_digest_user(mock_repo_factory, _digest_candidate())
    _wire_digest_user(mock_delivery_repo_factory, _digest_candidate())

    mock_scheduler = AsyncMock()
    mock_scheduler.create_and_send_digest = AsyncMock(
        return_value=DigestSendResult.sent(telegram_sent=True)
    )
    mock_scheduler_cls.return_value = mock_scheduler

    response = client.post("/admin/users/1/digest/generate")

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "success"
    assert data["outcome"] == "sent"


@patch("app.scheduler.digest_scheduler.DigestScheduler")
@patch("app.core.digest_delivery.repository_factory")
@patch("app.api.admin_routes.repository_factory")
def test_generate_digest_allowed_for_whatsapp_only_user(
    mock_repo_factory, mock_delivery_repo_factory, mock_scheduler_cls, client
):
    """A WhatsApp-preference user with phones needs no Telegram channel."""
    from app.core.digest_delivery import DigestSendResult

    user = _digest_candidate(preference_name="whatsapp", telegram_channel_id=None)
    phones = ["+972500000000"]
    _wire_digest_user(mock_repo_factory, user, phone_numbers=phones)
    _wire_digest_user(mock_delivery_repo_factory, user, phone_numbers=phones)

    mock_scheduler = AsyncMock()
    mock_scheduler.create_and_send_digest = AsyncMock(
        return_value=DigestSendResult.sent(whatsapp_sent=True)
    )
    mock_scheduler_cls.return_value = mock_scheduler

    response = client.post("/admin/users/1/digest/generate")

    assert response.status_code == 200
    assert response.json()["status"] == "success"
    assert response.json()["outcome"] == "sent"


@patch("app.scheduler.digest_scheduler.DigestScheduler")
@patch("app.core.digest_delivery.repository_factory")
@patch("app.api.admin_routes.repository_factory")
def test_generate_digest_reports_skipped_when_nothing_to_send(
    mock_repo_factory, mock_delivery_repo_factory, mock_scheduler_cls, client
):
    """No chats / no important messages must not claim the digest was sent."""
    from app.core.digest_delivery import DigestSendResult

    _wire_digest_user(mock_repo_factory, _digest_candidate())
    _wire_digest_user(mock_delivery_repo_factory, _digest_candidate())

    mock_scheduler = AsyncMock()
    mock_scheduler.create_and_send_digest = AsyncMock(
        return_value=DigestSendResult.skipped("No important messages to digest")
    )
    mock_scheduler_cls.return_value = mock_scheduler

    response = client.post("/admin/users/1/digest/generate")

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "skipped"
    assert data["outcome"] == "skipped"
    assert "отправлен" not in data["message"].lower()
    assert (
        "important" in data["message"].lower() or "сообщен" in data["message"].lower()
    )


@patch("app.scheduler.digest_scheduler.DigestScheduler")
@patch("app.core.digest_delivery.repository_factory")
@patch("app.api.admin_routes.repository_factory")
def test_generate_digest_reports_failed_delivery(
    mock_repo_factory, mock_delivery_repo_factory, mock_scheduler_cls, client
):
    """Delivery failure must surface as error, not success."""
    from app.core.digest_delivery import DigestSendResult

    _wire_digest_user(mock_repo_factory, _digest_candidate())
    _wire_digest_user(mock_delivery_repo_factory, _digest_candidate())

    mock_scheduler = AsyncMock()
    mock_scheduler.create_and_send_digest = AsyncMock(
        return_value=DigestSendResult.failed("Telegram send failed")
    )
    mock_scheduler_cls.return_value = mock_scheduler

    response = client.post("/admin/users/1/digest/generate")

    assert response.status_code == 400
    data = response.json()
    assert data["status"] == "error"
    assert data["outcome"] == "failed"
    assert "Telegram" in data["message"] or "failed" in data["message"].lower()


@patch("app.core.digest_delivery.repository_factory")
@patch("app.api.admin_routes.repository_factory")
def test_generate_digest_rejected_without_delivery_channel(
    mock_repo_factory, mock_delivery_repo_factory, client
):
    """No Telegram channel and no WhatsApp phones means nowhere to deliver."""
    user = _digest_candidate(preference_name="whatsapp", telegram_channel_id=None)
    _wire_digest_user(mock_repo_factory, user, phone_numbers=[])
    _wire_digest_user(mock_delivery_repo_factory, user, phone_numbers=[])

    response = client.post("/admin/users/1/digest/generate")

    assert response.status_code == 400
    assert response.json()["status"] == "error"


@patch("app.core.digest_delivery.repository_factory")
@patch("app.api.admin_routes.repository_factory")
def test_generate_digest_rejected_whatsapp_pref_despite_telegram(
    mock_repo_factory, mock_delivery_repo_factory, client
):
    """WhatsApp preference with no phones must not fall back to Telegram."""
    user = _digest_candidate(preference_name="whatsapp", telegram_channel_id="-100123")
    _wire_digest_user(mock_repo_factory, user, phone_numbers=[])
    _wire_digest_user(mock_delivery_repo_factory, user, phone_numbers=[])

    response = client.post("/admin/users/1/digest/generate")

    assert response.status_code == 400
    assert response.json()["status"] == "error"


@patch("app.api.admin_routes.repository_factory")
def test_get_digests(mock_repo_factory, client):
    """Test GET /admin/users/{user_id}/digests returns digest logs."""
    mock_user_repo = Mock()
    mock_user_repo.get_by_id_or_404.return_value = Mock()
    mock_repo_factory.get_user_repository.return_value = mock_user_repo

    mock_digest = Mock()
    mock_digest.id = 1
    mock_digest.digest_content = "hello"
    mock_digest.message_count = 3
    mock_digest.telegram_sent = False
    mock_digest.whatsapp_sent = True
    mock_digest.created_at.isoformat.return_value = "2024-01-01T00:00:00"

    mock_digest_repo = Mock()
    mock_digest_repo.get_digests_for_period.return_value = [mock_digest]
    mock_repo_factory.get_digest_log_repository.return_value = mock_digest_repo

    response = client.get("/admin/users/1/digests")

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "success"
    assert "digests" in data
    assert data["digests"][0]["whatsapp_sent"] is True
    assert data["digests"][0]["telegram_sent"] is False


@patch("app.core.data_cleanup.cleanup_service")
@patch("app.api.admin_routes.repository_factory")
def test_storage_stats(mock_repo_factory, mock_cleanup, client):
    """Test GET /admin/storage/stats returns storage statistics."""
    mock_cleanup.get_storage_stats = AsyncMock(
        return_value={"total_messages": 100, "storage_mb": 50}
    )
    mock_cleanup.preview_cleanup = AsyncMock(
        return_value={
            "messages_to_delete": 0,
            "digests_to_delete": 0,
            "system_logs_to_delete": 0,
            "retention_hours": 24,
        }
    )

    response = client.get("/admin/storage/stats")

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "success"
    assert "storage_stats" in data


@patch("app.core.data_cleanup.cleanup_service")
def test_storage_cleanup(mock_cleanup, client):
    """Test POST /admin/storage/cleanup runs cleanup."""
    mock_cleanup.run_full_cleanup = AsyncMock(
        return_value={"deleted": 10, "freed_mb": 5}
    )

    response = client.post("/admin/storage/cleanup")

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "success"
    assert "cleanup_results" in data


@patch("app.api.admin_routes.httpx")
def test_system_status(mock_httpx, client):
    """Test GET /admin/system/status returns system status."""

    mock_response = Mock()
    mock_response.status_code = 200
    mock_response.json.return_value = {"status": "ok"}
    mock_client = AsyncMock()
    mock_client.get = AsyncMock(return_value=mock_response)
    mock_httpx.AsyncClient.return_value.__aenter__ = AsyncMock(return_value=mock_client)
    mock_httpx.AsyncClient.return_value.__aexit__ = AsyncMock(return_value=None)

    response = client.get("/admin/system/status")

    assert response.status_code == 200
    data = response.json()
    assert "fastapi" in data
    assert "bridge" in data
