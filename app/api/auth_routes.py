import math
import time

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from app.auth.admin_auth import (
    create_admin_session,
    get_admin_login_page,
    get_admin_login_page_with_error,
    logout_admin,
    verify_admin_password,
)
from config.settings import settings

router = APIRouter(prefix="/admin", tags=["web-admin"])

# Login throttling, keyed on the TCP peer (never X-Forwarded-For — see
# RateLimiterMiddleware for why proxy headers are untrusted).
LOGIN_MAX_ATTEMPTS_PER_MINUTE = 10
LOGIN_MAX_CONSECUTIVE_FAILURES = 5
LOGIN_LOCKOUT_SECONDS = 15 * 60
ATTEMPT_WINDOW_SECONDS = 60

# Failed-verification bookkeeping: peer -> (consecutive failures, last failure ts)
_login_failures: dict[str, tuple[int, float]] = {}
# Lockout bookkeeping: peer -> monotonic expiry timestamp (wall clock)
_login_lockouts: dict[str, float] = {}
# Per-peer attempt timestamps within the sliding minute window
_login_attempts: dict[str, list[float]] = {}


def _client_peer(request: Request) -> str:
    """Bucket key: the TCP peer, never caller-supplied proxy headers."""
    return request.client.host if request.client and request.client.host else "unknown"


def _prune_login_state(now: float):
    """Drop bookkeeping entries that can no longer affect any decision."""
    for peer in [peer for peer, expiry in _login_lockouts.items() if expiry <= now]:
        _login_lockouts.pop(peer, None)
    stale_cutoff = now - LOGIN_LOCKOUT_SECONDS
    for peer in [
        peer
        for peer, (_, last_ts) in _login_failures.items()
        if last_ts <= stale_cutoff
    ]:
        _login_failures.pop(peer, None)
    for peer in [
        peer
        for peer, attempts in _login_attempts.items()
        if not attempts or attempts[-1] <= now - ATTEMPT_WINDOW_SECONDS
    ]:
        _login_attempts.pop(peer, None)


def _too_many_requests(retry_after: int) -> HTTPException:
    return HTTPException(
        status_code=429,
        detail="Too many login attempts",
        headers={"Retry-After": str(retry_after)},
    )


def _check_login_allowed(peer: str, now: float):
    """Raise 429 when the peer is locked out or over the attempt budget."""
    locked_until = _login_lockouts.get(peer, 0.0)
    if locked_until > now:
        raise _too_many_requests(max(1, int(locked_until - now) + 1))

    attempts = [
        ts for ts in _login_attempts.get(peer, []) if ts > now - ATTEMPT_WINDOW_SECONDS
    ]
    if len(attempts) >= LOGIN_MAX_ATTEMPTS_PER_MINUTE:
        oldest = min(attempts) if attempts else now
        retry_after = max(1, int(oldest + ATTEMPT_WINDOW_SECONDS - now) + 1)
        raise _too_many_requests(retry_after)
    attempts.append(now)
    _login_attempts[peer] = attempts


def _record_login_success(peer: str):
    """A good password clears the failure counter for the peer."""
    _login_failures.pop(peer, None)
    _login_lockouts.pop(peer, None)


def _record_login_failure(peer: str, now: float):
    """Count a failed verification; lock the peer out at the threshold."""
    failures, _ = _login_failures.get(peer, (0, 0.0))
    failures += 1
    _login_failures[peer] = (failures, now)
    if failures >= LOGIN_MAX_CONSECUTIVE_FAILURES:
        locked_until = now + LOGIN_LOCKOUT_SECONDS
        _login_lockouts[peer] = locked_until
        raise _too_many_requests(LOGIN_LOCKOUT_SECONDS)


def _login_lockout_page(request: Request, retry_after: int) -> HTMLResponse:
    """Login page with the throttling message, status 429 and Retry-After.

    The login form is the only caller, so a raw JSON error would strand the
    admin on a broken page — render the page with the wait time instead.
    """
    minutes = max(1, math.ceil(retry_after / 60))
    response = get_admin_login_page_with_error(
        request,
        f"Слишком много попыток входа. Повторите через {minutes} мин.",
    )
    response.status_code = 429
    response.headers["Retry-After"] = str(retry_after)
    return response


@router.get("/login", response_class=HTMLResponse)
async def admin_login_page(request: Request):
    """Admin login page"""
    return get_admin_login_page(request)


@router.post("/login")
async def admin_login(request: Request, password: str = Form(...)):
    """Admin login handler"""
    peer = _client_peer(request)
    now = time.time()
    _prune_login_state(now)
    try:
        _check_login_allowed(peer, now)
    except HTTPException as exc:
        if exc.status_code == 429:
            retry_after = int((exc.headers or {}).get("Retry-After", "60"))
            return _login_lockout_page(request, retry_after)
        raise

    if verify_admin_password(password):
        _record_login_success(peer)
        session_id = create_admin_session(request)
        response = RedirectResponse(url="/admin/users", status_code=303)
        response.set_cookie(
            "admin_session",
            session_id,
            httponly=True,
            secure=not settings.DEBUG,
            samesite="strict",
        )
        return response
    else:
        try:
            _record_login_failure(peer, now)
        except HTTPException as exc:
            if exc.status_code == 429:
                retry_after = int((exc.headers or {}).get("Retry-After", "60"))
                return _login_lockout_page(request, retry_after)
            raise
        return get_admin_login_page_with_error(
            request, "Неверный пароль администратора"
        )


@router.get("/logout")
async def admin_logout(request: Request):
    """Admin logout handler"""
    return logout_admin(request)
