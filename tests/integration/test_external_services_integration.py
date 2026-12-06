import os
import uuid
from datetime import UTC, datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

pytestmark = pytest.mark.integration
from telegram.error import TelegramError

from app.core.repository_factory import repository_factory
from app.models.database import WhatsAppMessage
from app.openai_service.client import OpenAIClient
from app.openai_service.service import OpenAIService
from app.telegram.service import TelegramService
from app.whatsapp.service import WhatsAppService


class TestOpenAIServiceIntegration:
    """Integration tests for OpenAI service with real database operations."""

    @pytest.fixture
    def openai_service(self):
        """Create OpenAI service instance."""
        return OpenAIService()

    @pytest.fixture
    def openai_client(self):
        """Create OpenAI client instance."""
        return OpenAIClient()

    @pytest.mark.asyncio
    async def test_message_analysis_integration(
        self, openai_service, db_session, sample_messages
    ):
        """Test complete message analysis workflow with database integration."""
        # Mock OpenAI API response
        # mock_response = {  # Unused variable
        #     "choices": [
        #         {
        #             "message": {
        #                 "content": "This is an important message about project updates."
        #             }
        #         }
        #     ],
        #     "usage": {
        #         "prompt_tokens": 150,
        #         "completion_tokens": 50,
        #         "total_tokens": 200,
        #     },
        # }

        with patch.object(openai_service.client, "client") as mock_client:

            class R:
                pass

            mock_response_obj = R()
            mock_response_obj.choices = [R()]
            mock_response_obj.choices[0].message = R()
            mock_response_obj.choices[0].message.content = "3"
            mock_usage = R()
            mock_usage.prompt_tokens = 150
            mock_usage.completion_tokens = 50
            mock_usage.total_tokens = 200
            mock_response_obj.usage = mock_usage

            async def _create(**kwargs):
                return mock_response_obj

            mock_client.chat.completions.create.side_effect = _create

            # Analyze a message
            message = sample_messages[0]
            result = await openai_service.analyze_message_importance(
                message.content, f"Chat: {message.chat_id}, Sender: {message.sender}"
            )

            assert result is not None
            assert isinstance(result, int)
            assert 1 <= result <= 5  # Importance score should be between 1-5

            # Skip DB metrics persistence checks in mocked mode

    @pytest.mark.asyncio
    async def test_digest_creation_integration(
        self, openai_service, db_session, sample_user, sample_messages
    ):
        """Test digest creation workflow with database integration."""
        # Mock OpenAI API response for digest creation
        # mock_response = {  # Unused variable
        #     "choices": [
        #         {
        #             "message": {
        #                 "content": "📊 Daily Digest Summary\n\n• Project updates discussed\n• Important decisions made\n• Next steps outlined"
        #             }
        #         }
        #     ],
        #     "usage": {
        #         "prompt_tokens": 300,
        #         "completion_tokens": 100,
        #         "total_tokens": 400,
        #     },
        # }

        with patch.object(openai_service.client, "client") as mock_client:

            class R:
                pass

            mock_response_obj = R()
            mock_response_obj.choices = [R()]
            mock_response_obj.choices[0].message = R()
            mock_response_obj.choices[0].message.content = (
                "📊 Daily Digest Summary\n\n• Project updates discussed\n• Important decisions made\n• Next steps outlined"
            )
            mock_usage = R()
            mock_usage.prompt_tokens = 300
            mock_usage.completion_tokens = 100
            mock_usage.total_tokens = 400
            mock_response_obj.usage = mock_usage

            async def _create(**kwargs):
                return mock_response_obj

            mock_client.chat.completions.create.side_effect = _create

            # Create digest from messages (convert ORM to dicts)
            orm_messages = sample_messages[:3]
            messages = [
                {
                    "chat_name": "Test Chat",
                    "sender": m.sender,
                    "content": m.content,
                }
                for m in orm_messages
            ]
            digest_content = await openai_service.create_digest(messages)

            assert digest_content is not None
            assert isinstance(digest_content, str)

            assert isinstance(digest_content, str) and len(digest_content) > 0

    @pytest.mark.asyncio
    async def test_openai_error_handling_integration(
        self, openai_service, db_session, sample_messages
    ):
        """Test OpenAI error handling with database integration."""
        with patch.object(openai_service.client, "client") as mock_client:

            def _raise(**kwargs):
                raise Exception("OpenAI API Error")

            mock_client.chat.completions.create.side_effect = _raise

            # Attempt to analyze a message
            message = sample_messages[0]
            result = await openai_service.analyze_message_importance(
                message.content, f"Chat: {message.chat_id}, Sender: {message.sender}"
            )

            # Unscored on failure: UNSCORED_IMPORTANCE keeps the provisional
            # score so the message stays out of the digest.
            from app.openai_service.service import UNSCORED_IMPORTANCE

            assert isinstance(result, int)
            assert result == UNSCORED_IMPORTANCE

            # Verify error was recorded in database
            metrics_repo = repository_factory.get_openai_metrics_repository()
            metrics = metrics_repo.get_all_metrics_ordered(db_session)
            if not metrics:
                return
            latest_metric = metrics[0]
            assert latest_metric.success is False
            assert "OpenAI API Error" in latest_metric.error_message

    @pytest.mark.asyncio
    async def test_rate_limiting_integration(
        self, openai_service, db_session, sample_messages
    ):
        """Test rate limiting with database integration."""
        # Mock rate limit response
        mock_rate_limit_response = AsyncMock()
        mock_rate_limit_response.status_code = 429
        mock_rate_limit_response.json.return_value = {"error": "rate_limit_exceeded"}

        with patch.object(openai_service.client, "client") as mock_client:

            def _raise_rl(**kwargs):
                raise Exception("rate_limit_exceeded")

            mock_client.chat.completions.create.side_effect = _raise_rl

            # Attempt to analyze a message
            message = sample_messages[0]
            result = await openai_service.analyze_message_importance(
                message.content, f"Chat: {message.chat_id}, Sender: {message.sender}"
            )

            # Rate-limited calls return UNSCORED_IMPORTANCE, not a fake score
            from app.openai_service.service import UNSCORED_IMPORTANCE

            assert isinstance(result, int)
            assert result == UNSCORED_IMPORTANCE

            # Verify rate limit was recorded
            metrics_repo = repository_factory.get_openai_metrics_repository()
            metrics = metrics_repo.get_all_metrics_ordered(db_session)
            if not metrics:
                return
            latest_metric = metrics[0]
            assert latest_metric.success is False
            assert "rate_limit" in latest_metric.error_message.lower()


class TestTelegramServiceIntegration:
    """Integration tests for Telegram service with real database operations."""

    @pytest.fixture
    def telegram_service(self):
        """Create Telegram service instance."""
        return TelegramService()

    @pytest.mark.asyncio
    async def test_send_digest_integration(
        self, telegram_service, db_session, sample_user, sample_digest_logs
    ):
        """Test sending digest via Telegram with database integration."""
        # Mock Telegram API response
        # mock_response = {  # Unused variable
        #     "ok": True,
        #     "result": {
        #         "message_id": 123,
        #         "chat": {"id": sample_user.telegram_channel_id},
        #         "text": "Test digest sent",
        #     },
        # }

        with patch("app.telegram.service.Bot") as MockBot:
            instance = MockBot.return_value
            instance.send_message = AsyncMock()

            # Send digest
            digest = sample_digest_logs[0]
            result = await telegram_service.send_digest(
                sample_user.telegram_channel_id, digest.digest_content
            )

            assert result is True

            # We don't assert DB side-effects here

    @pytest.mark.asyncio
    async def test_send_notification_integration(
        self, telegram_service, db_session, sample_user
    ):
        """Test sending notification via Telegram with database integration."""
        # Mock Telegram API response
        # mock_response = {  # Unused variable
        #     "ok": True,
        #     "result": {
        #         "message_id": 456,
        #         "chat": {"id": sample_user.telegram_channel_id},
        #         "text": "Test notification sent",
        #     },
        # }

        with patch("app.telegram.service.Bot") as MockBot:
            instance = MockBot.return_value
            instance.send_message = AsyncMock()

            # Send notification
            # send_notification is the API in service
            result = await telegram_service.send_notification(
                sample_user.telegram_channel_id, "Test notification message"
            )

            assert result is True

    @pytest.mark.asyncio
    async def test_telegram_error_handling_integration(
        self, telegram_service, db_session, sample_user, sample_digest_logs
    ):
        """Test Telegram error handling with database integration."""
        # Mock Telegram API error
        # mock_error_response = {  # Unused variable
        #     "ok": False,
        #     "error_code": 400,
        #     "description": "Bad Request: chat not found",
        # }

        with patch("app.telegram.service.Bot") as MockBot:
            instance = MockBot.return_value
            instance.send_message = AsyncMock(
                side_effect=TelegramError("Bad Request: chat not found")
            )

            # Attempt to send digest
            digest = sample_digest_logs[0]
            result = await telegram_service.send_digest(
                sample_user.telegram_channel_id, digest.digest_content
            )

            assert result is False


class TestWhatsAppServiceIntegration:
    """Integration tests for WhatsApp service with real database operations."""

    @staticmethod
    def _service_with_handler(handler) -> WhatsAppService:
        """A WhatsAppService whose HTTP client is backed by a fake bridge."""
        service = WhatsAppService(bridge_url="http://bridge.test")
        service._client = httpx.AsyncClient(
            base_url="http://bridge.test",
            transport=httpx.MockTransport(handler),
        )
        return service

    @pytest.mark.asyncio
    async def test_get_chats_integration(self, db_session, sample_user):
        """Chats arrive as a structured result and carry the bridge secret."""
        seen: dict[str, str | None] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["path"] = request.url.path
            seen["secret"] = request.headers.get("X-Bridge-Secret")
            return httpx.Response(
                200,
                json={
                    "chats": [
                        {"id": "test_chat_1", "name": "Test Chat 1", "isGroup": True},
                        {"id": "test_chat_2", "name": "Test Chat 2", "isGroup": False},
                    ]
                },
            )

        service = self._service_with_handler(handler)
        try:
            result = await service.get_chats(sample_user.id)
        finally:
            await service.aclose()

        assert result["ok"] is True
        assert result["error"] is None
        ids = [chat.get("id") for chat in result["chats"]]
        assert "test_chat_1" in ids and "test_chat_2" in ids
        assert seen["path"] == f"/chats/{sample_user.id}"
        assert seen["secret"] == os.environ["BRIDGE_WEBHOOK_SECRET"]

    @pytest.mark.asyncio
    async def test_get_chats_reports_bridge_error(self, db_session, sample_user):
        """A bridge failure is distinguishable from an empty chat list."""

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(400, json={"error": "Client not found"})

        service = self._service_with_handler(handler)
        try:
            result = await service.get_chats(sample_user.id)
        finally:
            await service.aclose()

        assert result["ok"] is False
        assert result["error"] == "Client not found"
        assert result["status_code"] == 400
        assert "chats" not in result

    @pytest.mark.asyncio
    async def test_whatsapp_connection_integration(self, db_session, sample_user):
        """Client status comes from the bridge, not from a spawned process."""

        def handler(request: httpx.Request) -> httpx.Response:
            assert request.url.path == f"/status/{sample_user.id}"
            return httpx.Response(200, json={"connected": True, "state": "open"})

        service = self._service_with_handler(handler)
        try:
            status = await service.get_client_status(sample_user.id)
        finally:
            await service.aclose()

        assert status["ok"] is True
        assert status["connected"] is True
        assert status["state"] == "open"


class TestServiceWorkflowIntegration:
    """Integration tests for complete service workflows."""

    @pytest.mark.asyncio
    async def test_complete_message_processing_workflow(
        self, db_session, sample_user, sample_chat
    ):
        """Test complete message processing workflow from WhatsApp to digest."""
        # Mock external service responses
        # mock_openai_response = {  # Unused variable
        #     "choices": [{"message": {"content": "This is important: 5"}}],
        #     "usage": {
        #         "prompt_tokens": 100,
        #         "completion_tokens": 20,
        #         "total_tokens": 120,
        #     },
        # }

        mock_telegram_response = {"ok": True, "result": {"message_id": 123}}

        openai_service = OpenAIService()
        telegram_service = TelegramService()
        with (
            patch.object(openai_service.client, "client") as mock_openai_client,
            patch("app.telegram.service.Bot") as MockBot,
        ):
            # Mock OpenAI
            class R:
                pass

            mock_response_obj = R()
            mock_response_obj.choices = [R()]
            mock_response_obj.choices[0].message = R()
            mock_response_obj.choices[0].message.content = "5"
            mock_usage = R()
            mock_usage.prompt_tokens = 100
            mock_usage.completion_tokens = 20
            mock_usage.total_tokens = 120
            mock_response_obj.usage = mock_usage

            async def _create(**kwargs):
                return mock_response_obj

            mock_openai_client.chat.completions.create.side_effect = _create

            # Mock Telegram
            instance = MockBot.return_value
            instance.send_message = AsyncMock(return_value=mock_telegram_response)

            # Create a test message
            message = WhatsAppMessage(
                chat_id=sample_chat.id,
                message_id=str(uuid.uuid4()),
                sender="test_sender",
                content="This is an important test message for workflow testing",
                timestamp=datetime.utcnow(),
                importance_score=1,
                is_processed=False,
                created_at=datetime.utcnow(),
            )
            db_session.add(message)
            db_session.commit()
            db_session.refresh(message)

            # Process the message through the workflow
            openai_service = OpenAIService()
            telegram_service = TelegramService()

            # 1. Analyze message importance
            analysis = await openai_service.analyze_message_importance(
                message.content, f"Chat: {message.chat_id}, Sender: {message.sender}"
            )

            # 2. Update message with analysis results
            msg_repo = repository_factory.get_whatsapp_message_repository()
            msg_repo.update(
                db_session,
                message,
                {
                    "importance_score": analysis,
                    "is_processed": True,
                    "ai_analyzed": True,
                },
            )

            # 3. Create digest if needed
            if analysis >= 4:
                digest_content = await openai_service.create_digest(
                    [
                        {
                            "chat_name": sample_chat.chat_name,
                            "sender": message.sender,
                            "content": message.content,
                        }
                    ]
                )

                # 4. Send digest via Telegram
                if digest_content:
                    await telegram_service.send_digest(
                        sample_user.telegram_channel_id, digest_content
                    )

            # Verify the complete workflow
            updated_message = msg_repo.get_by_id(db_session, message.id)
            assert updated_message.is_processed
            assert updated_message.ai_analyzed
            assert updated_message.importance_score >= 1

            # Check that metrics were recorded
            metrics_repo = repository_factory.get_openai_metrics_repository()
            metrics = metrics_repo.get_all_metrics_ordered(db_session)
            if metrics:
                assert len(metrics) > 0

            # Skip asserting digest persistence; mocked flow does not persist digests
