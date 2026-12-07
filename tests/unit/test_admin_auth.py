import time
from unittest.mock import Mock, patch

import pytest
from fastapi import HTTPException

from app.auth.admin_auth import (
    _revoked_sessions,
    create_admin_session,
    is_admin_authenticated,
    logout_admin,
    require_admin_auth,
    verify_admin_password,
)
from config.settings import settings


class TestAdminAuth:
    def setup_method(self):
        """Reset session revocations before each test"""
        _revoked_sessions.clear()

    def test_verify_admin_password_correct(self):
        """Test admin password verification with correct password"""
        with patch.object(settings, "ADMIN_PASSWORD", "test123"):
            assert verify_admin_password("test123") is True

    def test_verify_admin_password_incorrect(self):
        """Test admin password verification with incorrect password"""
        with patch.object(settings, "ADMIN_PASSWORD", "test123"):
            assert verify_admin_password("wrong") is False

    def test_verify_admin_password_prefix_is_rejected(self):
        """Test that a prefix of the password is not accepted"""
        with patch.object(settings, "ADMIN_PASSWORD", "test123"):
            assert verify_admin_password("test") is False
            assert verify_admin_password("test1234") is False
            assert verify_admin_password("") is False

    def test_verify_admin_password_not_configured(self):
        """Test that an unset admin password rejects every attempt"""
        with patch.object(settings, "ADMIN_PASSWORD", ""):
            assert verify_admin_password("") is False
            assert verify_admin_password("anything") is False

    def test_verify_admin_password_uses_constant_time_compare(self):
        """Test that password comparison goes through hmac.compare_digest"""
        with (
            patch.object(settings, "ADMIN_PASSWORD", "test123"),
            patch("app.auth.admin_auth.hmac.compare_digest") as mock_compare,
        ):
            mock_compare.return_value = True

            assert verify_admin_password("test123") is True
            mock_compare.assert_called_once_with(b"test123", b"test123")

    def test_verify_admin_password_non_ascii(self):
        """Test that non-ASCII passwords are compared without raising"""
        with patch.object(settings, "ADMIN_PASSWORD", "пароль"):
            assert verify_admin_password("пароль") is True
            assert verify_admin_password("parol") is False

    def test_create_admin_session(self):
        """The cookie value is an opaque signed session token"""
        mock_request = Mock()
        mock_request.client.host = "127.0.0.1"

        session_cookie = create_admin_session(mock_request)

        session_id, expires_at, signature = session_cookie.rsplit(".", 2)
        assert len(session_id) >= 43
        assert int(expires_at) > int(time.time())
        assert len(signature) == 64
        assert "admin_" not in session_cookie
        assert "127.0.0.1" not in session_cookie

    def test_create_admin_session_ids_are_unique(self):
        """Test that repeated sessions from the same client are not guessable"""
        mock_request = Mock()
        mock_request.client.host = "127.0.0.1"

        session_ids = {
            create_admin_session(mock_request).rsplit(".", 2)[0] for _ in range(10)
        }

        assert len(session_ids) == 10

    def test_create_admin_session_without_client(self):
        """Test session creation when the request has no client info"""
        mock_request = Mock()
        mock_request.client = None

        session_cookie = create_admin_session(mock_request)

        assert session_cookie.rsplit(".", 2)[0]

    def test_is_admin_authenticated_with_valid_session(self):
        """Test admin authentication with valid session"""
        mock_request = Mock()
        mock_request.client.host = "127.0.0.1"

        session_cookie = create_admin_session(mock_request)
        mock_request.cookies = {"admin_session": session_cookie}

        assert is_admin_authenticated(mock_request) is True

    def test_is_admin_authenticated_with_invalid_session(self):
        """Test admin authentication with invalid session"""
        mock_request = Mock()
        mock_request.cookies = {"admin_session": "invalid_session"}

        assert is_admin_authenticated(mock_request) is False

    def test_is_admin_authenticated_without_session(self):
        """Test admin authentication without session"""
        mock_request = Mock()
        mock_request.cookies = {}

        assert is_admin_authenticated(mock_request) is False

    def test_is_admin_authenticated_tampered_signature(self):
        """A cookie with a forged session id must be rejected"""
        mock_request = Mock()
        session_cookie = create_admin_session(mock_request)
        session_id, expires_at, _ = session_cookie.rsplit(".", 2)
        mock_request.cookies = {
            "admin_session": f"{session_id}.{expires_at}.{'0' * 64}"
        }

        assert is_admin_authenticated(mock_request) is False

    def test_is_admin_authenticated_tampered_expiry(self):
        """Extending the expiry invalidates the signature"""
        mock_request = Mock()
        session_cookie = create_admin_session(mock_request)
        session_id, _, signature = session_cookie.rsplit(".", 2)
        forged = f"{session_id}.{int(time.time()) + 10_000_000}.{signature}"
        mock_request.cookies = {"admin_session": forged}

        assert is_admin_authenticated(mock_request) is False

    def test_is_admin_authenticated_expired(self):
        """A correctly signed but expired cookie is rejected"""
        mock_request = Mock()
        with patch("app.auth.admin_auth.time") as mock_time:
            mock_time.time.return_value = time.time() - 9 * 60 * 60
            session_cookie = create_admin_session(mock_request)
        mock_request.cookies = {"admin_session": session_cookie}

        assert is_admin_authenticated(mock_request) is False

    def test_require_admin_auth_authenticated(self):
        """Test require admin auth when authenticated"""
        mock_request = Mock()
        mock_request.client.host = "127.0.0.1"

        session_cookie = create_admin_session(mock_request)
        mock_request.cookies = {"admin_session": session_cookie}

        # Should not raise exception
        assert require_admin_auth(mock_request) is True

    def test_require_admin_auth_not_authenticated(self):
        """Test require admin auth when not authenticated"""
        mock_request = Mock()
        mock_request.cookies = {}
        mock_request.url.path = "/admin/users"
        mock_request.method = "GET"
        mock_request.headers = {"accept": "text/html"}

        with pytest.raises(HTTPException) as exc_info:
            require_admin_auth(mock_request)

        assert exc_info.value.status_code == 303
        assert exc_info.value.headers["Location"] == "/admin/login"

    def test_require_admin_auth_login_attempt(self):
        """Test require admin auth allows login attempts"""
        mock_request = Mock()
        mock_request.cookies = {}
        mock_request.url.path = "/admin/login"
        mock_request.method = "POST"

        # Should not raise exception for login attempts
        assert require_admin_auth(mock_request) is True

    def test_logout_admin(self):
        """Test admin logout revokes the session"""
        mock_request = Mock()
        mock_request.client.host = "127.0.0.1"

        session_cookie = create_admin_session(mock_request)
        mock_request.cookies = {"admin_session": session_cookie}

        assert is_admin_authenticated(mock_request) is True

        response = logout_admin(mock_request)

        assert is_admin_authenticated(mock_request) is False
        assert response.status_code == 303
        assert response.headers["location"] == "/admin/login"

    def test_logout_admin_no_session(self):
        """Test admin logout when no session exists"""
        mock_request = Mock()
        mock_request.cookies = {}

        # Should not raise exception
        response = logout_admin(mock_request)

        assert response.status_code == 303
        assert response.headers["location"] == "/admin/login"
