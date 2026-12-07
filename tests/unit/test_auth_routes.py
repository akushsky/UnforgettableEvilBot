"""Unit tests for auth routes in app/api/auth_routes.py."""

from unittest.mock import patch

import pytest
from fastapi.responses import HTMLResponse
from fastapi.testclient import TestClient

from main import app


@pytest.fixture
def client():
    """Create TestClient for the main app."""
    return TestClient(app)


class TestAdminLoginPage:
    """Tests for GET /admin/login."""

    @patch("app.api.auth_routes.get_admin_login_page")
    def test_login_page_returns_html(self, mock_get_login_page, client):
        """Test that login page returns HTML content."""
        mock_get_login_page.return_value = HTMLResponse(
            content="<html><body>Login</body></html>"
        )

        response = client.get("/admin/login")

        assert response.status_code == 200
        assert "Login" in response.text
        mock_get_login_page.assert_called_once()


class TestAdminLoginPost:
    """Tests for POST /admin/login."""

    @patch("app.api.auth_routes.create_admin_session")
    @patch("app.api.auth_routes.verify_admin_password")
    def test_login_success_sets_cookie_and_redirects(
        self, mock_verify_password, mock_create_session, client
    ):
        """Test successful login sets cookie and redirects to /admin/users."""
        mock_verify_password.return_value = True
        mock_create_session.return_value = "session-123"

        response = client.post(
            "/admin/login",
            data={"password": "correct-password"},
            follow_redirects=False,
        )

        assert response.status_code == 303
        assert response.headers["location"] == "/admin/users"
        assert "admin_session" in response.headers.get("set-cookie", "")
        mock_verify_password.assert_called_once_with("correct-password")
        mock_create_session.assert_called_once()

    @patch("app.api.auth_routes.get_admin_login_page_with_error")
    @patch("app.api.auth_routes.verify_admin_password")
    def test_login_failure_returns_error(
        self, mock_verify_password, mock_get_login_with_error, client
    ):
        """Test failed login returns login page with error."""
        mock_verify_password.return_value = False
        mock_get_login_with_error.return_value = (
            "<html><body>Invalid password</body></html>"
        )

        response = client.post(
            "/admin/login",
            data={"password": "wrong-password"},
        )

        assert response.status_code == 200
        assert "Invalid password" in response.text
        mock_verify_password.assert_called_once_with("wrong-password")
        mock_get_login_with_error.assert_called_once()
        assert mock_get_login_with_error.call_args[0][1] == (
            "Неверный пароль администратора"
        )


class TestAdminLogout:
    """Tests for GET /admin/logout."""

    @patch("app.api.auth_routes.logout_admin")
    def test_logout_clears_session(self, mock_logout, client):
        """Test logout redirects to login page and clears session."""
        from fastapi.responses import RedirectResponse

        mock_response = RedirectResponse(url="/admin/login", status_code=303)
        mock_response.delete_cookie = lambda x: None
        mock_logout.return_value = mock_response

        response = client.get("/admin/logout", follow_redirects=False)

        assert response.status_code == 303
        assert response.headers["location"] == "/admin/login"
        mock_logout.assert_called_once()


class TestAdminLoginLockout:
    """Brute-force protection on POST /admin/login, keyed on the TCP peer."""

    @pytest.fixture(autouse=True)
    def _reset_login_state(self):
        import app.api.auth_routes as auth_routes

        auth_routes._login_failures.clear()
        auth_routes._login_lockouts.clear()
        auth_routes._login_attempts.clear()
        yield
        auth_routes._login_failures.clear()
        auth_routes._login_lockouts.clear()
        auth_routes._login_attempts.clear()

    @patch("app.api.auth_routes.get_admin_login_page_with_error")
    @patch("app.api.auth_routes.verify_admin_password")
    def test_five_failures_lock_out_the_peer(
        self, mock_verify_password, mock_error_page, client
    ):
        """Five consecutive bad passwords lock the peer out for 15 minutes."""
        mock_verify_password.return_value = False
        mock_error_page.return_value = HTMLResponse("no")

        for _ in range(4):
            response = client.post("/admin/login", data={"password": "wrong"})
            assert response.status_code == 200

        response = client.post("/admin/login", data={"password": "wrong"})
        assert response.status_code == 429
        assert response.headers.get("Retry-After") is not None

        # The lockout also blocks a subsequent correct password.
        mock_verify_password.return_value = True
        response = client.post("/admin/login", data={"password": "right"})
        assert response.status_code == 429

    @patch("app.api.auth_routes.create_admin_session")
    @patch("app.api.auth_routes.get_admin_login_page_with_error")
    @patch("app.api.auth_routes.verify_admin_password")
    def test_successful_login_resets_failure_counter(
        self, mock_verify_password, mock_error_page, mock_create_session, client
    ):
        """A good login clears the consecutive-failure count."""
        mock_error_page.return_value = HTMLResponse("no")
        mock_create_session.return_value = "session-1"

        mock_verify_password.return_value = False
        for _ in range(4):
            client.post("/admin/login", data={"password": "wrong"})

        mock_verify_password.return_value = True
        response = client.post(
            "/admin/login", data={"password": "right"}, follow_redirects=False
        )
        assert response.status_code == 303

        # Four more failures must not lock out — the counter restarted at 0.
        mock_verify_password.return_value = False
        for _ in range(4):
            response = client.post("/admin/login", data={"password": "wrong"})
            assert response.status_code == 200

    @patch("app.api.auth_routes.create_admin_session")
    @patch("app.api.auth_routes.verify_admin_password")
    def test_ten_attempts_per_minute_cap(
        self, mock_verify_password, mock_create_session, client
    ):
        """Eleven attempts inside a minute get a 429 with Retry-After."""
        mock_verify_password.return_value = True
        mock_create_session.return_value = "session-1"

        for _ in range(10):
            response = client.post(
                "/admin/login", data={"password": "right"}, follow_redirects=False
            )
            assert response.status_code == 303

        response = client.post("/admin/login", data={"password": "right"})
        assert response.status_code == 429
        assert response.headers.get("Retry-After") is not None
