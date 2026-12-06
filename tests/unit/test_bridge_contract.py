"""Contract tests for the bridge HTTP client against a fake bridge.

Verifies the request shapes the Python side sends (paths, auth header,
per-endpoint timeouts) and the structured result shape every method returns,
using httpx.MockTransport so no real bridge is needed.
"""

import httpx
import pytest

from app.whatsapp.service import BRIDGE_TIMEOUTS, WhatsAppService


@pytest.fixture
def recorded():
    """Request log shared by the fake-bridge tests."""
    return []


def _service(recorded, response_factory, monkeypatch, secret="bridge-secret"):
    monkeypatch.setattr("app.whatsapp.service.settings.BRIDGE_WEBHOOK_SECRET", secret)

    def handler(request):
        recorded.append(request)
        return response_factory(request)

    service = WhatsAppService("http://bridge.test")
    service._client = httpx.AsyncClient(
        base_url="http://bridge.test", transport=httpx.MockTransport(handler)
    )
    return service


def _ok(json_body=None):
    return lambda request: httpx.Response(200, json=json_body or {"success": True})


class TestRequestShape:
    """Every call hits the expected bridge path with the shared secret."""

    @pytest.mark.parametrize(
        ("method_name", "args", "expected_method", "expected_path"),
        [
            ("health", (), "GET", "/health"),
            ("initialize_client", (3,), "POST", "/initialize/3"),
            ("get_client_status", (3,), "GET", "/status/3"),
            ("get_chats", (3,), "GET", "/chats/3"),
            ("disconnect", (3,), "POST", "/disconnect/3"),
            ("reconnect", (3,), "POST", "/reconnect/3"),
            (
                "request_pairing_code",
                (3, "972501234567"),
                "POST",
                "/pair-code/3",
            ),
        ],
    )
    async def test_endpoint_path(
        self, recorded, monkeypatch, method_name, args, expected_method, expected_path
    ):
        service = _service(recorded, _ok(), monkeypatch)

        await getattr(service, method_name)(*args)

        assert len(recorded) == 1
        request = recorded[0]
        assert request.method == expected_method
        assert request.url.path == expected_path
        assert request.headers["X-Bridge-Secret"] == "bridge-secret"
        await service.aclose()

    async def test_pair_code_sends_phone_json(self, recorded, monkeypatch):
        service = _service(
            recorded, _ok({"success": True, "code": "1234-5678"}), monkeypatch
        )

        await service.request_pairing_code(3, "972501234567")

        import json as _json

        assert _json.loads(recorded[0].content) == {"phone": "972501234567"}
        await service.aclose()

    async def test_disconnect_sends_reason_json(self, recorded, monkeypatch):
        service = _service(recorded, _ok(), monkeypatch)

        await service.disconnect(3, reason="user_suspended")

        import json as _json

        assert _json.loads(recorded[0].content) == {"reason": "user_suspended"}
        await service.aclose()

    async def test_no_secret_no_header(self, recorded, monkeypatch):
        """DEBUG setups without a configured secret send no auth header."""
        service = _service(recorded, _ok(), monkeypatch, secret="")

        await service.health()

        assert "X-Bridge-Secret" not in recorded[0].headers
        await service.aclose()


class TestTimeouts:
    """Each endpoint gets the budget the spec assigns it."""

    @pytest.mark.parametrize(
        ("method_name", "args", "expected_timeout"),
        [
            ("health", (), BRIDGE_TIMEOUTS["health"]),
            ("initialize_client", (1,), BRIDGE_TIMEOUTS["initialize"]),
            ("request_pairing_code", (1, "972501234567"), BRIDGE_TIMEOUTS["pair_code"]),
            ("get_client_status", (1,), BRIDGE_TIMEOUTS["status"]),
            ("get_chats", (1,), BRIDGE_TIMEOUTS["chats"]),
            ("disconnect", (1,), BRIDGE_TIMEOUTS["disconnect"]),
            ("reconnect", (1,), BRIDGE_TIMEOUTS["reconnect"]),
        ],
    )
    async def test_timeout_budget(
        self, recorded, monkeypatch, method_name, args, expected_timeout
    ):
        timeouts_seen = []

        def handler(request):
            timeouts_seen.append(request.extensions.get("timeout"))
            return httpx.Response(200, json={"success": True, "code": "X-1"})

        monkeypatch.setattr("app.whatsapp.service.settings.BRIDGE_WEBHOOK_SECRET", "s")
        service = WhatsAppService("http://bridge.test")
        service._client = httpx.AsyncClient(
            base_url="http://bridge.test", transport=httpx.MockTransport(handler)
        )

        await getattr(service, method_name)(*args)

        assert timeouts_seen, "fake bridge saw no request"
        timeout_ext = timeouts_seen[0]
        assert timeout_ext is not None
        for budget in timeout_ext.values():
            assert budget == expected_timeout
        await service.aclose()


class TestStructuredResults:
    """ok/error shape: a bridge error is never confused with an empty result."""

    async def test_empty_chat_list_is_not_an_error(self, recorded, monkeypatch):
        service = _service(recorded, _ok({"chats": []}), monkeypatch)

        result = await service.get_chats(1)

        assert result["ok"] is True
        assert result["error"] is None
        assert result["chats"] == []
        await service.aclose()

    async def test_bridge_error_body_is_returned(self, recorded, monkeypatch):
        service = _service(
            recorded,
            lambda request: httpx.Response(500, json={"error": "no client"}),
            monkeypatch,
        )

        result = await service.get_client_status(1)

        assert result["ok"] is False
        assert result["error"] == "no client"
        assert result["status_code"] == 500
        await service.aclose()

    async def test_transport_failure_is_structured(self, monkeypatch):
        def handler(request):
            raise httpx.ConnectError("connection refused")

        monkeypatch.setattr("app.whatsapp.service.settings.BRIDGE_WEBHOOK_SECRET", "s")
        service = WhatsAppService("http://bridge.test")
        service._client = httpx.AsyncClient(
            base_url="http://bridge.test", transport=httpx.MockTransport(handler)
        )

        result = await service.get_chats(1)

        assert result["ok"] is False
        assert "connection refused" in result["error"]
        await service.aclose()

    async def test_pair_code_bridge_failure_passthrough(self, recorded, monkeypatch):
        service = _service(
            recorded,
            lambda request: httpx.Response(400, json={"error": "bad phone"}),
            monkeypatch,
        )

        result = await service.request_pairing_code(1, "12")

        assert result["ok"] is False
        assert result["error"] == "bad phone"
        assert result["status_code"] == 400
        await service.aclose()
