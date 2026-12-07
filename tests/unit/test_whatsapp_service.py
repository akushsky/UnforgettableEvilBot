"""Unit tests for the bridge HTTP client (app/whatsapp/service.py)."""

import httpx
import pytest

from app.whatsapp.service import WhatsAppService


def _service(handler) -> WhatsAppService:
    """A WhatsAppService whose shared client talks to a fake bridge."""
    service = WhatsAppService("http://bridge.test")
    service._client = httpx.AsyncClient(
        base_url="http://bridge.test", transport=httpx.MockTransport(handler)
    )
    return service


class TestWhatsAppService:
    def setup_method(self):
        self.service = WhatsAppService("http://localhost:3000")

    def teardown_method(self):
        assert not hasattr(self.service, "bridge_process")

    def test_initialization(self):
        """The service is a pure HTTP client — no bridge process management."""
        assert self.service.bridge_url == "http://localhost:3000"
        assert isinstance(self.service._client, httpx.AsyncClient)

    def test_default_bridge_url_is_loopback_ip(self):
        """127.0.0.1 avoids the localhost -> ::1 resolution pitfall."""
        service = WhatsAppService()
        assert service.bridge_url == "http://127.0.0.1:3000"

    def test_no_process_management_surface(self):
        """Regression: the container entrypoint owns the bridge process."""
        assert not hasattr(self.service, "start_bridge_if_needed")
        assert not hasattr(self.service, "get_new_messages")

    async def test_health_success(self):
        service = _service(lambda request: httpx.Response(200, json={"status": "ok"}))
        result = await service.health()
        assert result == {"ok": True, "error": None, "status": "ok"}
        await service.aclose()

    async def test_health_transport_error(self):
        def handler(request):
            raise httpx.ConnectError("refused")

        service = _service(handler)
        result = await service.health()
        assert result["ok"] is False
        assert "refused" in result["error"]
        await service.aclose()

    async def test_get_chats_empty_list_is_ok(self):
        """An empty chat list is a success, not an error."""
        service = _service(lambda request: httpx.Response(200, json={"chats": []}))
        result = await service.get_chats(1)
        assert result["ok"] is True
        assert result["chats"] == []
        await service.aclose()

    async def test_get_chats_error_has_status_code(self):
        service = _service(lambda request: httpx.Response(500, json={"error": "boom"}))
        result = await service.get_chats(1)
        assert result["ok"] is False
        assert result["error"] == "boom"
        assert result["status_code"] == 500
        await service.aclose()

    async def test_request_pairing_code_success(self):
        service = _service(
            lambda request: httpx.Response(
                200, json={"success": True, "code": "ABCD-1234"}
            )
        )
        result = await service.request_pairing_code(1, "972501234567")
        assert result["ok"] is True
        assert result["code"] == "ABCD-1234"
        await service.aclose()

    async def test_request_pairing_code_malformed_200(self):
        """A 200 without success+code is reported as a 502-level failure."""
        service = _service(lambda request: httpx.Response(200, json={"weird": 1}))
        result = await service.request_pairing_code(1, "972501234567")
        assert result["ok"] is False
        assert result["status_code"] == 502
        await service.aclose()

    async def test_disconnect_sends_reason(self):
        captured = {}

        def handler(request):
            captured["body"] = request.content
            return httpx.Response(200, json={"success": True})

        service = _service(handler)
        result = await service.disconnect(7, reason="user_suspended")
        assert result["ok"] is True
        assert b"user_suspended" in captured["body"]
        await service.aclose()

    async def test_reconnect_success(self):
        service = _service(lambda request: httpx.Response(200, json={"success": True}))
        result = await service.reconnect(7, reason="user_resumed")
        assert result["ok"] is True
        await service.aclose()

    async def test_get_metrics_text_returns_raw_text(self):
        exposition = (
            "# TYPE bridge_outbox_pending gauge\n"
            'bridge_outbox_pending{user_id="1"} 12\n'
        )
        service = _service(lambda request: httpx.Response(200, text=exposition))
        result = await service.get_metrics_text()
        assert result["ok"] is True
        assert result["error"] is None
        assert result["text"] == exposition
        await service.aclose()

    async def test_get_metrics_text_non_200(self):
        service = _service(
            lambda request: httpx.Response(401, json={"error": "unauthorized"})
        )
        result = await service.get_metrics_text()
        assert result["ok"] is False
        assert result["status_code"] == 401
        await service.aclose()

    async def test_get_metrics_text_transport_error(self):
        def handler(request):
            raise httpx.ConnectError("refused")

        service = _service(handler)
        result = await service.get_metrics_text()
        assert result["ok"] is False
        assert "refused" in result["error"]
        await service.aclose()

    async def test_aclose_closes_client(self):
        service = _service(lambda request: httpx.Response(200, json={}))
        await service.aclose()
        assert service._client.is_closed
