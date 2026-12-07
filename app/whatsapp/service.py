import httpx

from config.logging_config import get_logger
from config.settings import settings

logger = get_logger(__name__)

# HTTP header name (not a credential). Avoid *SECRET* in the identifier — Bandit B105.
BRIDGE_AUTH_HEADER = "X-Bridge-Secret"
DEFAULT_BRIDGE_URL = "http://127.0.0.1:3000"

# Per-endpoint call budgets. Pairing and chat listing can be slow on a cold
# session; health and status must answer fast or something is wrong.
BRIDGE_TIMEOUTS = {
    "health": 2.0,
    "initialize": 5.0,
    "pair_code": 30.0,
    "status": 5.0,
    "chats": 30.0,
    "disconnect": 10.0,
    "reconnect": 10.0,
    "cleanup": 15.0,
    "metrics": 5.0,
}


def bridge_headers() -> dict[str, str]:
    """Auth header for calls to the bridge, when a shared secret is set."""
    secret = (getattr(settings, "BRIDGE_WEBHOOK_SECRET", "") or "").strip()
    return {BRIDGE_AUTH_HEADER: secret} if secret else {}


def _error_message(response: httpx.Response) -> str:
    """Prefer the bridge's structured error body over raw text."""
    try:
        body = response.json()
        if isinstance(body, dict) and body.get("error"):
            return str(body["error"])
    except (ValueError, TypeError):
        pass
    return response.text


class WhatsAppService:
    """HTTP client for the Node.js WhatsApp bridge.

    The bridge process is owned by the container entrypoint
    (docker/start.sh); this class only talks to it. Every method returns a
    structured result of the form {"ok": bool, "error": str | None, ...} so a
    bridge failure is distinguishable from an empty result.
    """

    def __init__(self, bridge_url: str = DEFAULT_BRIDGE_URL):
        """Initialize the service.

        Args:
            bridge_url: Base URL of the WhatsApp bridge service.
        """
        self.bridge_url = bridge_url.rstrip("/")
        self._client = httpx.AsyncClient(base_url=self.bridge_url)

    async def aclose(self):
        """Close the shared HTTP client."""
        await self._client.aclose()

    async def _request(self, method: str, path: str, timeout: float, **kwargs) -> dict:
        """One bridge call with auth header, timeout and structured errors."""
        try:
            response = await self._client.request(
                method, path, headers=bridge_headers(), timeout=timeout, **kwargs
            )
        except httpx.HTTPError as e:
            logger.error(f"Bridge {method} {path} failed: {e}")
            return {"ok": False, "error": str(e)}

        if response.status_code != 200:
            error = _error_message(response)
            logger.error(
                f"Bridge {method} {path} returned {response.status_code}: {error}"
            )
            return {
                "ok": False,
                "error": error,
                "status_code": response.status_code,
            }

        try:
            data = response.json()
        except ValueError:
            data = {}
        if not isinstance(data, dict):
            return {"ok": True, "error": None, "data": data}
        return {"ok": True, "error": None, **data}

    async def health(self) -> dict:
        """Bridge liveness probe."""
        return await self._request("GET", "/health", timeout=BRIDGE_TIMEOUTS["health"])

    async def get_metrics_text(self) -> dict:
        """Raw Prometheus exposition from GET /metrics.

        The endpoint answers text/plain, so the shared _request helper (which
        parses JSON) does not apply; the result keeps the same
        {"ok": bool, "error": str | None, ...} shape.
        """
        try:
            response = await self._client.get(
                "/metrics",
                headers=bridge_headers(),
                timeout=BRIDGE_TIMEOUTS["metrics"],
            )
        except httpx.HTTPError as e:
            logger.error(f"Bridge GET /metrics failed: {e}")
            return {"ok": False, "error": str(e)}

        if response.status_code != 200:
            error = _error_message(response)
            logger.error(
                f"Bridge GET /metrics returned {response.status_code}: {error}"
            )
            return {
                "ok": False,
                "error": error,
                "status_code": response.status_code,
            }

        return {"ok": True, "error": None, "text": response.text}

    async def initialize_client(self, user_id: int) -> dict:
        """Start client initialization on the bridge."""
        return await self._request(
            "POST", f"/initialize/{user_id}", timeout=BRIDGE_TIMEOUTS["initialize"]
        )

    async def request_pairing_code(self, user_id: int, phone: str) -> dict:
        """Request a WhatsApp link-with-phone pairing code via the bridge."""
        result = await self._request(
            "POST",
            f"/pair-code/{user_id}",
            timeout=BRIDGE_TIMEOUTS["pair_code"],
            json={"phone": phone},
        )
        if not result["ok"]:
            return result

        if result.get("success") and result.get("code"):
            return result

        return {
            "ok": False,
            "error": result.get("error") or "Malformed pairing code response",
            "status_code": 502,
        }

    async def get_client_status(self, user_id: int) -> dict:
        """Get client status"""
        return await self._request(
            "GET", f"/status/{user_id}", timeout=BRIDGE_TIMEOUTS["status"]
        )

    async def get_chats(self, user_id: int) -> dict:
        """Get a list of all user's chats"""
        return await self._request(
            "GET", f"/chats/{user_id}", timeout=BRIDGE_TIMEOUTS["chats"]
        )

    async def disconnect(self, user_id: int, reason: str | None = None) -> dict:
        """Disconnect a user's client on the bridge."""
        kwargs = {"json": {"reason": reason}} if reason else {}
        return await self._request(
            "POST",
            f"/disconnect/{user_id}",
            timeout=BRIDGE_TIMEOUTS["disconnect"],
            **kwargs,
        )

    async def cleanup_session(self, user_id: int) -> dict:
        """Delete the user's bridge session so they can pair again."""
        return await self._request(
            "POST", f"/cleanup/{user_id}", timeout=BRIDGE_TIMEOUTS["cleanup"]
        )

    async def reconnect(self, user_id: int, reason: str | None = None) -> dict:
        """Ask the bridge to reconnect a user's client."""
        kwargs = {"json": {"reason": reason}} if reason else {}
        return await self._request(
            "POST",
            f"/reconnect/{user_id}",
            timeout=BRIDGE_TIMEOUTS["reconnect"],
            **kwargs,
        )
