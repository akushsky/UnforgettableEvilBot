import hmac
import time
import weakref
from collections import defaultdict

from fastapi import HTTPException, Request
from starlette.middleware.base import BaseHTTPMiddleware

from app.auth.admin_auth import is_admin_authenticated
from config.logging_config import get_logger
from config.settings import settings

logger = get_logger(__name__)

# HTTP header name (not a credential). Avoid *SECRET* in the identifier — Bandit B105.
BRIDGE_AUTH_HEADER = "X-Bridge-Secret"
FORWARDING_HEADERS = ("X-Forwarded-For", "X-Real-IP")
LOOPBACK_ADDRESSES = frozenset({"127.0.0.1", "::1", "localhost"})

# Sliding-window length for all middleware buckets, in seconds.
WINDOW_SECONDS = 60
# Upper bound on tracked peers; excess buckets are evicted oldest-first so a
# spray of spoofed source addresses cannot grow the map without bound.
MAX_TRACKED_PEERS = 10_000

# Live middleware instances, so tests can reset the shared bucket state that
# would otherwise leak between requests of unrelated cases.
_INSTANCES: "weakref.WeakSet[RateLimiterMiddleware]" = weakref.WeakSet()


def reset_rate_limiter_state():
    """Drop every bucket in every live limiter instance (test isolation)."""
    for instance in list(_INSTANCES):
        instance.requests.clear()


class RateLimiterMiddleware(BaseHTTPMiddleware):
    """Middleware for request rate limiting"""

    def __init__(self, app, calls_per_minute: int = 60):
        """Init  .

        Args:
            app: Description of app.
            calls_per_minute: Description of calls_per_minute.
        """
        super().__init__(app)
        self.calls_per_minute = calls_per_minute
        self.requests: dict[str, list[float]] = defaultdict(list)
        _INSTANCES.add(self)

    async def dispatch(self, request: Request, call_next):
        """Dispatch.

        Args:
            request: Description of request.
            call_next: Description of call_next.
        """
        if self._is_rate_limited_path(request) and not self._is_exempt(request):
            self._enforce_limit(self._get_client_ip(request))

        response = await call_next(request)
        return response

    def _is_rate_limited_path(self, request: Request) -> bool:
        """Whether this path is covered by the middleware limiter.

        External webhook calls are limited so the bridge-facing surface cannot
        be flooded. /admin/* is limited for unauthenticated callers only — the
        authenticated admin UI legitimately polls status endpoints, and its
        session cookie is the proof it already passed the login gate.
        """
        path = request.url.path
        if path.startswith("/webhook/"):
            return True
        if path.startswith("/admin/"):
            return not is_admin_authenticated(request)
        return False

    def _enforce_limit(self, client_ip: str):
        """Record the request or reject it when the bucket is full."""
        current_time = time.time()
        cutoff_time = current_time - WINDOW_SECONDS

        timestamps = [
            req_time
            for req_time in self.requests.get(client_ip, [])
            if req_time > cutoff_time
        ]

        if len(timestamps) >= self.calls_per_minute:
            self.requests[client_ip] = timestamps
            self._prune(current_time)
            logger.info(
                f"⚠️ Rate limit protection activated for IP {client_ip} - blocking excessive requests"
            )
            raise HTTPException(
                status_code=429,
                detail=f"Rate limit exceeded. Maximum {self.calls_per_minute} requests per minute",
                headers={"Retry-After": str(WINDOW_SECONDS)},
            )

        timestamps.append(current_time)
        self.requests[client_ip] = timestamps
        self._prune(current_time)

    def _prune(self, current_time: float):
        """Keep the bucket map bounded.

        Empty per-peer lists are deleted so the map cannot accumulate stale
        keys forever; if it still exceeds MAX_TRACKED_PEERS, the buckets with
        the oldest most-recent request are evicted first.
        """
        cutoff_time = current_time - WINDOW_SECONDS
        for ip in [
            ip for ip, ts in self.requests.items() if not ts or ts[-1] <= cutoff_time
        ]:
            self.requests.pop(ip, None)

        if len(self.requests) <= MAX_TRACKED_PEERS:
            return

        eviction_budget = len(self.requests) - MAX_TRACKED_PEERS // 2
        oldest_first = sorted(self.requests, key=lambda ip: self.requests[ip][-1])[
            :eviction_budget
        ]
        for ip in oldest_first:
            self.requests.pop(ip, None)

    def _is_exempt(self, request: Request) -> bool:
        """Whether the caller is the trusted in-container bridge.

        The bridge posts one webhook per WhatsApp message and legitimately
        bursts past the per-minute budget, so it is exempted - but only when it
        proves itself with the shared secret or reaches us over the loopback
        interface it actually uses. Everything else stays rate limited.
        """
        return self._has_valid_bridge_secret(request) or self._is_loopback_peer(request)

    @staticmethod
    def _has_valid_bridge_secret(request: Request) -> bool:
        """Constant-time check of the bridge shared secret, when configured."""
        configured_secret = getattr(settings, "BRIDGE_WEBHOOK_SECRET", "") or ""
        if not configured_secret:
            return False

        provided_secret = request.headers.get(BRIDGE_AUTH_HEADER)
        if not provided_secret:
            return False

        return hmac.compare_digest(
            provided_secret.encode("utf-8"), configured_secret.encode("utf-8")
        )

    @staticmethod
    def _is_loopback_peer(request: Request) -> bool:
        """Whether the TCP peer itself is loopback.

        Deliberately ignores X-Forwarded-For / X-Real-IP: those are attacker
        controlled, so honouring them here would let any external client claim
        to be 127.0.0.1 and skip the limiter. Their mere presence also means the
        request was proxied rather than sent by the local bridge.
        """
        if any(request.headers.get(header) for header in FORWARDING_HEADERS):
            return False

        peer_host = request.client.host if request.client else None
        return bool(peer_host) and peer_host in LOOPBACK_ADDRESSES

    def _get_client_ip(self, request: Request) -> str:
        """Bucket key for the limiter: the TCP peer, never proxy headers.

        X-Forwarded-For / X-Real-IP are caller controlled, so keying buckets on
        them lets a single client mint a fresh bucket per request and bypass
        the limit entirely. Behind a real proxy this collapses all callers into
        the proxy's bucket, which throttles too much rather than too little.
        """
        return (
            request.client.host if request.client and request.client.host else "unknown"
        )
