import hashlib
import hmac
import secrets
import time

from fastapi import HTTPException, Request, Response, status
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.routing import APIRoute
from fastapi.templating import Jinja2Templates

from config.logging_config import get_logger
from config.settings import settings

logger = get_logger(__name__)

# Templates for admin login
templates = Jinja2Templates(directory="web/templates")

# Stateless signed-cookie sessions: "<session_id>.<expires_at>.<hmac_sha256>".
# They survive restarts and work under multiple workers; logout keeps a small
# in-memory revocation set for the lifetime of the process.
ADMIN_SESSION_TTL_SECONDS = 8 * 60 * 60
_revoked_sessions: set[str] = set()


class AdminSessionExpiredError(HTTPException):
    """401 for admin API calls made without a valid session.

    Routers mounted with AdminAuthRoute turn this into the admin-UI contract
    body {"detail": ..., "login_url": ...}; routers without it still answer a
    correct {"detail": "Admin authentication required"} 401 through the
    default HTTPException handler.
    """

    def __init__(self):
        super().__init__(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Admin authentication required",
        )


class AdminAuthRoute(APIRoute):
    """Answer expired admin sessions with the contract JSON on admin routers."""

    def get_route_handler(self):
        original_route_handler = super().get_route_handler()

        async def admin_session_handler(request: Request) -> Response:
            try:
                return await original_route_handler(request)
            except AdminSessionExpiredError as exc:
                return JSONResponse(
                    status_code=exc.status_code,
                    content={
                        "detail": "Admin authentication required",
                        "login_url": "/admin/login",
                    },
                )

        return admin_session_handler


def _session_signature(session_id: str, expires_at: str) -> str:
    secret = settings.SECRET_KEY
    if not secret:
        # Startup validation rejects a missing or short SECRET_KEY; refuse to
        # sign with an empty key rather than mint forgeable cookies.
        raise RuntimeError("SECRET_KEY is not configured - admin sessions unavailable")
    payload = f"{session_id}.{expires_at}"
    return hmac.new(
        secret.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256
    ).hexdigest()


def _parse_session_cookie(value: str | None) -> str | None:
    """Return the session id if the cookie carries a valid unexpired signature."""
    if not value:
        return None
    try:
        session_id, expires_at, signature = value.rsplit(".", 2)
        expires_ts = int(expires_at)
    except (ValueError, AttributeError):
        return None
    try:
        expected = _session_signature(session_id, expires_at)
    except RuntimeError:
        return None  # fail closed: no secret, no session
    if not hmac.compare_digest(signature, expected):
        return None
    if expires_ts <= int(time.time()):
        return None
    if session_id in _revoked_sessions:
        return None
    return session_id


def create_admin_session(request: Request) -> str:
    """Create a signed admin session cookie value.

    The returned string is self-verifying: a random session id, an expiry
    timestamp and an HMAC-SHA256 signature over both, keyed by SECRET_KEY.
    """
    session_id = secrets.token_urlsafe(32)
    expires_at = str(int(time.time()) + ADMIN_SESSION_TTL_SECONDS)
    signature = _session_signature(session_id, expires_at)
    client_host = request.client.host if request.client else "unknown"
    logger.info(f"Admin session created for {client_host}")
    return f"{session_id}.{expires_at}.{signature}"


def is_admin_authenticated(request: Request) -> bool:
    """Check if admin is authenticated"""
    return _parse_session_cookie(request.cookies.get("admin_session")) is not None


def require_admin_auth(request: Request) -> bool:
    """Require admin authentication - returns True if authenticated, raises exception otherwise"""
    if not is_admin_authenticated(request):
        # Check if this is a login attempt
        if request.url.path == "/admin/login" and request.method == "POST":
            return True  # Allow login attempts

        accept = request.headers.get("accept", "")
        if "text/html" in accept:
            # Browser navigation — send it to the login page.
            raise HTTPException(
                status_code=status.HTTP_303_SEE_OTHER,
                detail="Admin authentication required",
                headers={"Location": "/admin/login"},
            )
        # API/fetch call — answered as JSON by AdminAuthRoute.
        raise AdminSessionExpiredError()
    return True


def get_admin_auth_dependency(request: Request) -> bool:
    """FastAPI dependency for admin authentication"""
    return require_admin_auth(request)


def verify_admin_password(password: str) -> bool:
    """Verify admin password against environment variable"""
    admin_password = settings.ADMIN_PASSWORD
    if not admin_password:
        logger.error(
            "ADMIN_PASSWORD is not configured. "
            "Set a strong ADMIN_PASSWORD environment variable."
        )
        return False
    return hmac.compare_digest(password.encode("utf-8"), admin_password.encode("utf-8"))


def get_admin_login_page(request: Request) -> HTMLResponse:
    """Get admin login page"""
    return templates.TemplateResponse(
        request, "admin_login.html", context={"error": None}
    )


def get_admin_login_page_with_error(request: Request, error: str) -> HTMLResponse:
    """Get admin login page with error message"""
    return templates.TemplateResponse(
        request, "admin_login.html", context={"error": error}
    )


def logout_admin(request: Request) -> Response:
    """Logout admin by revoking the session and clearing the cookie"""
    value = request.cookies.get("admin_session")
    if value:
        try:
            session_id = value.rsplit(".", 2)[0]
        except (ValueError, AttributeError):
            session_id = value
        _revoked_sessions.add(session_id)
        logger.info("Admin session revoked")

    response = RedirectResponse(url="/admin/login", status_code=303)
    response.delete_cookie("admin_session")
    return response
