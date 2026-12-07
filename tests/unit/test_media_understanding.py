import base64
from contextlib import contextmanager
from typing import cast
from unittest.mock import AsyncMock, Mock, patch

import httpx
import pytest
from fastapi.testclient import TestClient
from openai import BadRequestError
from pydantic import ValidationError
from sqlalchemy.orm import Session

from app.api.whatsapp_webhooks import analyze_and_save_message, router
from app.auth.webhook_auth import verify_bridge_secret
from app.database.connection import get_db
from app.models.database import WhatsAppMessage
from app.models.schemas import WhatsAppMediaWebhook, WhatsAppMessageWebhook
from app.openai_service.analyzer import MessageAnalyzer, is_meaningful_transcript
from app.openai_service.client import OpenAIClient
from config.settings import settings
from tests.unit.conftest import create_test_user

PNG_B64 = base64.b64encode(b"\x89PNG").decode()
OGG_B64 = base64.b64encode(b"OggS").decode()


def _image_media(**overrides):
    payload = {
        "kind": "image",
        "mimeType": "image/png",
        "base64": PNG_B64,
        "size": 4,
    }
    payload.update(overrides)
    return payload


def _make_webhook_message(**overrides) -> WhatsAppMessageWebhook:
    """Build a webhook payload with sane defaults."""
    payload = {
        "userId": "1",
        "messageId": "msg-1",
        "chatId": "123@g.us",
        "chatName": "Test Chat",
        "chatType": "group",
        "sender": "sender@s.whatsapp.net",
        "content": "hello world",
        "timestamp": "2026-01-01T10:00:00Z",
        "importance": 2,
        "hasMedia": False,
    }
    payload.update(overrides)
    return WhatsAppMessageWebhook(**payload)


def _mock_repositories(existing_message=None, chat_db_id=42, user=None):
    """Build a repository_factory mock for a monitored chat of an active user."""
    repo_factory = Mock()

    user_repo = Mock()
    user_repo.get_by_id.return_value = user or create_test_user(id=1, is_active=True)
    repo_factory.get_user_repository.return_value = user_repo

    monitored_chat = Mock()
    monitored_chat.id = chat_db_id
    chat_repo = Mock()
    chat_repo.get_by_user_and_any_chat_id.return_value = monitored_chat
    repo_factory.get_monitored_chat_repository.return_value = chat_repo

    message_repo = Mock()
    message_repo.get_by_message_id.return_value = existing_message
    repo_factory.get_whatsapp_message_repository.return_value = message_repo

    return repo_factory


@contextmanager
def _fake_db_session(db):
    """Stand in for get_db_session in background tasks."""
    yield db


def _stored_message(content="hello world") -> WhatsAppMessage:
    """A message already persisted by the webhook"""
    return WhatsAppMessage(
        chat_id=42,
        message_id="msg-1",
        sender="sender",
        content=content,
        timestamp=None,
        importance_score=2,
        has_media=True,
        is_processed=False,
        ai_analyzed=False,
    )


def _openai_service(
    importance: int = 4,
    image_description: str | None = "описание фото",
    audio_transcript: str | None = "расшифровка голоса",
):
    """Mock OpenAI service with media and importance answers."""
    service = Mock()
    service.describe_image = AsyncMock(return_value=image_description)
    service.transcribe_audio = AsyncMock(return_value=audio_transcript)
    service.analyze_message_importance = AsyncMock(return_value=importance)
    return service


def _openai_client() -> OpenAIClient:
    """An OpenAIClient with a real SDK instance to mock per test."""
    with patch("app.openai_service.client.settings") as mock_settings:
        mock_settings.OPENAI_API_KEY = "test-api-key"
        return OpenAIClient()


def _real_transcriber_service(transcript: str, importance: int = 4):
    """Mock OpenAI service whose transcribe_audio runs the real analyzer filter.

    The Whisper answer is canned, but MessageAnalyzer.transcribe_audio —
    including the silence-hallucination filter — executes for real.
    """
    client = Mock()
    client.transcribe_audio = AsyncMock(return_value=transcript)
    analyzer = MessageAnalyzer(client)
    service = _openai_service(importance=importance)
    service.transcribe_audio = analyzer.transcribe_audio
    return service


class TestMediaSchema:
    """Validation of the optional media object on the message webhook"""

    def test_valid_image_media(self):
        message = _make_webhook_message(
            hasMedia=True, content="photo", media=_image_media()
        )

        assert message.media is not None
        assert message.media.kind == "image"
        assert message.media.mimeType == "image/png"
        assert message.media.base64 == PNG_B64
        assert message.media.size == 4

    def test_valid_audio_media(self):
        message = _make_webhook_message(
            hasMedia=True,
            content="",
            media=_image_media(kind="audio", mimeType="audio/ogg", base64=OGG_B64),
        )

        assert message.media is not None
        assert message.media.kind == "audio"

    def test_media_absent_by_default(self):
        message = _make_webhook_message()

        assert message.media is None

    def test_oversized_media_rejected(self):
        with pytest.raises(ValidationError):
            _make_webhook_message(
                hasMedia=True,
                media=_image_media(size=settings.MEDIA_MAX_BYTES + 1),
            )

    def test_exact_limit_media_accepted(self):
        message = _make_webhook_message(
            hasMedia=True,
            media=_image_media(size=settings.MEDIA_MAX_BYTES),
        )

        assert message.media.size == settings.MEDIA_MAX_BYTES

    def test_bad_kind_rejected(self):
        with pytest.raises(ValidationError):
            _make_webhook_message(hasMedia=True, media=_image_media(kind="video"))

    def test_media_model_also_rejects_bad_kind(self):
        with pytest.raises(ValidationError):
            WhatsAppMediaWebhook(
                kind="document",
                mimeType="application/pdf",
                base64=PNG_B64,
                size=4,
            )


class TestDescribeImage:
    """Chat-completions call shape for image description"""

    @staticmethod
    def _response(content: str = "  Описание фото  ", usage: bool = True):
        mock_response = Mock()
        mock_response.choices = [Mock()]
        mock_response.choices[0].message.content = content
        if usage:
            mock_response.usage.prompt_tokens = 10
            mock_response.usage.completion_tokens = 20
            mock_response.usage.total_tokens = 30
        else:
            mock_response.usage = None
        return mock_response

    @pytest.mark.asyncio
    async def test_sends_data_uri_and_records_usage(self):
        client = _openai_client()
        client.client.chat.completions.create = AsyncMock(return_value=self._response())

        with patch("app.openai_service.client.openai_monitor") as monitor:
            result = await client.describe_image(
                b"\x89PNG", "image/png", prompt="Опиши"
            )

        assert result == "Описание фото"
        call = client.client.chat.completions.create.call_args.kwargs
        assert call["model"] == "gpt-6-luna"
        parts = call["messages"][0]["content"]
        assert parts[0] == {"type": "text", "text": "Опиши"}
        assert parts[1]["type"] == "image_url"
        assert parts[1]["image_url"]["url"] == f"data:image/png;base64,{PNG_B64}"
        monitor.record_request.assert_called_once_with(
            model="gpt-6-luna",
            input_tokens=10,
            output_tokens=20,
            success=True,
        )

    @pytest.mark.asyncio
    async def test_vision_model_setting_wins(self):
        client = _openai_client()
        client.client.chat.completions.create = AsyncMock(return_value=self._response())

        with (
            patch("app.openai_service.client.openai_monitor"),
            patch.object(settings, "OPENAI_VISION_MODEL", "gpt-6-vision-x"),
        ):
            await client.describe_image(b"\x89PNG", "image/png", prompt="p")

        call = client.client.chat.completions.create.call_args.kwargs
        assert call["model"] == "gpt-6-vision-x"

    @pytest.mark.asyncio
    async def test_falls_back_when_model_rejects_image_input(self):
        client = _openai_client()
        request = httpx.Request("POST", "https://api.openai.com/v1/chat/completions")
        rejected = BadRequestError(
            "Invalid parameter: image_url is not supported by model gpt-6-luna.",
            response=httpx.Response(400, request=request),
            body=None,
        )
        client.client.chat.completions.create = AsyncMock(
            side_effect=[rejected, self._response()]
        )

        with patch("app.openai_service.client.openai_monitor") as monitor:
            result = await client.describe_image(b"\x89PNG", "image/png", prompt="p")

        assert result == "Описание фото"
        calls = client.client.chat.completions.create.call_args_list
        assert calls[0].kwargs["model"] == "gpt-6-luna"
        assert calls[1].kwargs["model"] == "gpt-6.2-sol"
        monitor.record_request.assert_called_once_with(
            model="gpt-6.2-sol",
            input_tokens=10,
            output_tokens=20,
            success=True,
        )

    @pytest.mark.asyncio
    async def test_non_image_rejection_does_not_fall_back(self):
        client = _openai_client()
        request = httpx.Request("POST", "https://api.openai.com/v1/chat/completions")
        rejected = BadRequestError(
            "Unsupported value: 'reasoning_effort' does not support 'none' with this model.",
            response=httpx.Response(400, request=request),
            body=None,
        )
        client.client.chat.completions.create = AsyncMock(side_effect=rejected)

        with (
            patch("app.openai_service.client.openai_monitor") as monitor,
            pytest.raises(BadRequestError),
        ):
            await client.describe_image(b"\x89PNG", "image/png", prompt="p")

        # The reasoning-effort fallback retries the rejected effort with the
        # remaining candidate values, but the vision-model fallback must not
        # kick in for a non-image rejection.
        assert client.client.chat.completions.create.await_count == 3
        monitor.record_request.assert_called_once()
        recorded = monitor.record_request.call_args.kwargs
        assert recorded["model"] == "gpt-6-luna"
        assert recorded["input_tokens"] == 0
        assert recorded["output_tokens"] == 0
        assert recorded["success"] is False
        assert "reasoning_effort" in recorded["error"]

    @pytest.mark.asyncio
    async def test_empty_answer_returns_empty_string(self):
        client = _openai_client()
        client.client.chat.completions.create = AsyncMock(
            return_value=self._response(content=None)
        )

        with patch("app.openai_service.client.openai_monitor"):
            result = await client.describe_image(b"\x89PNG", "image/png")

        assert result == ""


class TestTranscribeAudio:
    """Audio transcription call shape"""

    @pytest.mark.asyncio
    async def test_sends_file_tuple_and_records_request(self):
        client = _openai_client()
        mock_response = Mock()
        mock_response.text = "  привет, это голосовое  "
        mock_response.usage = None
        client.client.audio.transcriptions.create = AsyncMock(
            return_value=mock_response
        )

        with patch("app.openai_service.client.openai_monitor") as monitor:
            result = await client.transcribe_audio(b"OggS", "audio/ogg")

        assert result == "привет, это голосовое"
        call = client.client.audio.transcriptions.create.call_args.kwargs
        assert call["model"] == "whisper-1"
        assert call["file"] == ("voice.ogg", b"OggS", "audio/ogg")
        assert "reasoning_effort" not in call
        monitor.record_request.assert_called_once_with(
            model="whisper-1",
            input_tokens=0,
            output_tokens=0,
            success=True,
        )

    @pytest.mark.asyncio
    async def test_filename_extension_comes_from_mime_subtype(self):
        client = _openai_client()
        mock_response = Mock()
        mock_response.text = "текст"
        mock_response.usage = None
        client.client.audio.transcriptions.create = AsyncMock(
            return_value=mock_response
        )

        with patch("app.openai_service.client.openai_monitor"):
            await client.transcribe_audio(b"data", "audio/ogg; codecs=opus")

        call = client.client.audio.transcriptions.create.call_args.kwargs
        assert call["file"][0] == "voice.ogg"
        assert call["file"][2] == "audio/ogg; codecs=opus"

    @pytest.mark.asyncio
    async def test_usage_tokens_recorded_when_present(self):
        client = _openai_client()
        mock_response = Mock()
        mock_response.text = "текст"
        mock_response.usage = Mock(input_tokens=5, output_tokens=3, total_tokens=8)
        client.client.audio.transcriptions.create = AsyncMock(
            return_value=mock_response
        )

        with patch("app.openai_service.client.openai_monitor") as monitor:
            await client.transcribe_audio(b"OggS", "audio/ogg")

        monitor.record_request.assert_called_once_with(
            model="whisper-1",
            input_tokens=5,
            output_tokens=3,
            success=True,
        )

    @pytest.mark.asyncio
    async def test_failure_records_and_raises(self):
        client = _openai_client()
        client.client.audio.transcriptions.create = AsyncMock(
            side_effect=Exception("transcription exploded")
        )

        with (
            patch("app.openai_service.client.openai_monitor") as monitor,
            pytest.raises(Exception, match="transcription exploded"),
        ):
            await client.transcribe_audio(b"OggS", "audio/ogg")

        monitor.record_request.assert_called_once_with(
            model="whisper-1",
            input_tokens=0,
            output_tokens=0,
            success=False,
            error="transcription exploded",
        )


class TestMeaningfulTranscript:
    """Silence hallucinations are not meaningful; real speech is"""

    @pytest.mark.parametrize(
        "transcript",
        [
            "завтра собрание в 18:00, не забудьте",
            "מחר אין בית ספר בגלל הערכת מצב",
            "принеси тетради по математике",
            # Single short Hebrew/Russian words still carry meaning
            "הדס",
            "собрание",
            "you see, the meeting moved",
        ],
    )
    def test_real_speech_is_meaningful(self, transcript):
        assert is_meaningful_transcript(transcript) is True

    @pytest.mark.parametrize(
        "transcript",
        [
            "",
            "   ",
            "you",
            "You.",
            "Thank you!",
            "Спасибо.",
            "תודה",
            "...",
            "bye",
            "OK",
            "שלום!",
        ],
    )
    def test_silence_hallucination_is_not_meaningful(self, transcript):
        assert is_meaningful_transcript(transcript) is False


class TestTranscribeAudioHallucination:
    """Analyzer drops silence hallucinations before the webhook sees them"""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("transcript", ["you", "  Thank you!  ", "Спасибо.", ""])
    async def test_hallucinated_transcript_returns_empty(self, transcript):
        client = Mock()
        client.transcribe_audio = AsyncMock(return_value=transcript)
        analyzer = MessageAnalyzer(client)

        assert await analyzer.transcribe_audio(b"OggS", "audio/ogg") == ""

    @pytest.mark.asyncio
    async def test_real_transcript_returns_stripped(self):
        client = Mock()
        client.transcribe_audio = AsyncMock(return_value="  завтра собрание в 18:00  ")
        analyzer = MessageAnalyzer(client)

        result = await analyzer.transcribe_audio(b"OggS", "audio/ogg")

        assert result == "завтра собрание в 18:00"


class TestAnalyzeAndSaveMessageMedia:
    """Media description feeds the stored analysis text"""

    @pytest.mark.asyncio
    async def test_image_with_caption_scores_caption_plus_description(self):
        db = Mock(spec=Session)
        stored = _stored_message()
        repo_factory = _mock_repositories(existing_message=stored)
        openai_service = _openai_service(image_description="маршрутка в 9:00")
        message = _make_webhook_message(
            content="смотри что прислали",
            hasMedia=True,
            media=_image_media(),
        )

        with (
            patch("app.api.whatsapp_webhooks.repository_factory", repo_factory),
            patch(
                "app.database.connection.get_db_session",
                lambda: _fake_db_session(db),
            ),
            patch(
                "app.api.whatsapp_webhooks.get_openai_service",
                return_value=openai_service,
            ),
        ):
            await analyze_and_save_message(message, 42, "1")

        openai_service.describe_image.assert_awaited_once_with(b"\x89PNG", "image/png")
        openai_service.transcribe_audio.assert_not_awaited()
        analysis_arg = openai_service.analyze_message_importance.await_args[0][0]
        assert analysis_arg == "смотри что прислали\n[медиа: маршрутка в 9:00]"
        assert stored.content == "смотри что прислали\n[медиа: маршрутка в 9:00]"
        assert stored.importance_score == 4
        assert stored.ai_analyzed is True

    @pytest.mark.asyncio
    async def test_image_without_caption_scores_description_only(self):
        db = Mock(spec=Session)
        stored = _stored_message(content="[media]")
        repo_factory = _mock_repositories(existing_message=stored)
        openai_service = _openai_service(image_description="расписание уроков")
        message = _make_webhook_message(
            content=None,
            hasMedia=True,
            media=_image_media(),
        )

        with (
            patch("app.api.whatsapp_webhooks.repository_factory", repo_factory),
            patch(
                "app.database.connection.get_db_session",
                lambda: _fake_db_session(db),
            ),
            patch(
                "app.api.whatsapp_webhooks.get_openai_service",
                return_value=openai_service,
            ),
        ):
            await analyze_and_save_message(message, 42, "1")

        analysis_arg = openai_service.analyze_message_importance.await_args[0][0]
        assert analysis_arg == "[медиа: расписание уроков]"
        assert stored.content == "[медиа: расписание уроков]"
        assert stored.ai_analyzed is True

    @pytest.mark.asyncio
    async def test_audio_is_transcribed_not_described(self):
        db = Mock(spec=Session)
        stored = _stored_message(content="[media]")
        repo_factory = _mock_repositories(existing_message=stored)
        openai_service = _openai_service(audio_transcript="завтра собрание в 18:00")
        message = _make_webhook_message(
            content="",
            hasMedia=True,
            media=_image_media(kind="audio", mimeType="audio/ogg", base64=OGG_B64),
        )

        with (
            patch("app.api.whatsapp_webhooks.repository_factory", repo_factory),
            patch(
                "app.database.connection.get_db_session",
                lambda: _fake_db_session(db),
            ),
            patch(
                "app.api.whatsapp_webhooks.get_openai_service",
                return_value=openai_service,
            ),
        ):
            await analyze_and_save_message(message, 42, "1")

        openai_service.transcribe_audio.assert_awaited_once_with(b"OggS", "audio/ogg")
        openai_service.describe_image.assert_not_awaited()
        analysis_arg = openai_service.analyze_message_importance.await_args[0][0]
        assert analysis_arg == "[медиа: завтра собрание в 18:00]"
        assert stored.content == "[медиа: завтра собрание в 18:00]"

    @pytest.mark.asyncio
    async def test_hallucinated_transcript_without_caption_closes_out(self):
        """A silence hallucination leaves no analysable text: today's close-out"""
        db = Mock(spec=Session)
        stored = _stored_message(content="[media]")
        repo_factory = _mock_repositories(existing_message=stored)
        openai_service = _real_transcriber_service("you")
        message = _make_webhook_message(
            content="",
            hasMedia=True,
            media=_image_media(kind="audio", mimeType="audio/ogg", base64=OGG_B64),
        )

        with (
            patch("app.api.whatsapp_webhooks.repository_factory", repo_factory),
            patch(
                "app.database.connection.get_db_session",
                lambda: _fake_db_session(db),
            ),
            patch(
                "app.api.whatsapp_webhooks.get_openai_service",
                return_value=openai_service,
            ),
        ):
            await analyze_and_save_message(message, 42, "1")

        openai_service.analyze_message_importance.assert_not_awaited()
        assert "[медиа" not in (stored.content or "")
        assert cast("bool", stored.is_processed) is True
        assert cast("bool", stored.ai_analyzed) is False

    @pytest.mark.asyncio
    async def test_hallucinated_transcript_with_caption_keeps_caption_only(self):
        """Hallucinated transcript drops out; the caption is scored alone"""
        db = Mock(spec=Session)
        stored = _stored_message()
        repo_factory = _mock_repositories(existing_message=stored)
        openai_service = _real_transcriber_service("Thank you!")
        message = _make_webhook_message(
            content="слушай голосовое",
            hasMedia=True,
            media=_image_media(kind="audio", mimeType="audio/ogg", base64=OGG_B64),
        )

        with (
            patch("app.api.whatsapp_webhooks.repository_factory", repo_factory),
            patch(
                "app.database.connection.get_db_session",
                lambda: _fake_db_session(db),
            ),
            patch(
                "app.api.whatsapp_webhooks.get_openai_service",
                return_value=openai_service,
            ),
        ):
            await analyze_and_save_message(message, 42, "1")

        analysis_arg = openai_service.analyze_message_importance.await_args[0][0]
        assert analysis_arg == "слушай голосовое"
        assert stored.content == "слушай голосовое"
        assert "[медиа" not in stored.content

    @pytest.mark.asyncio
    async def test_media_failure_falls_back_to_caption(self):
        """A failed description scores the caption exactly like today"""
        db = Mock(spec=Session)
        stored = _stored_message()
        repo_factory = _mock_repositories(existing_message=stored)
        openai_service = _openai_service(image_description=None)
        message = _make_webhook_message(
            content="смотри что прислали",
            hasMedia=True,
            media=_image_media(),
        )

        with (
            patch("app.api.whatsapp_webhooks.repository_factory", repo_factory),
            patch(
                "app.database.connection.get_db_session",
                lambda: _fake_db_session(db),
            ),
            patch(
                "app.api.whatsapp_webhooks.get_openai_service",
                return_value=openai_service,
            ),
        ):
            await analyze_and_save_message(message, 42, "1")

        analysis_arg = openai_service.analyze_message_importance.await_args[0][0]
        assert analysis_arg == "смотри что прислали"
        assert stored.content == "смотри что прислали"
        assert stored.ai_analyzed is True

    @pytest.mark.asyncio
    async def test_media_failure_without_caption_closes_out(self):
        """No caption and no description takes today's unanalysable path"""
        db = Mock(spec=Session)
        stored = _stored_message(content="[media]")
        repo_factory = _mock_repositories(existing_message=stored)
        openai_service = _openai_service(image_description=None)
        message = _make_webhook_message(
            content=None,
            hasMedia=True,
            media=_image_media(),
        )

        with (
            patch("app.api.whatsapp_webhooks.repository_factory", repo_factory),
            patch(
                "app.database.connection.get_db_session",
                lambda: _fake_db_session(db),
            ),
            patch(
                "app.api.whatsapp_webhooks.get_openai_service",
                return_value=openai_service,
            ),
        ):
            await analyze_and_save_message(message, 42, "1")

        openai_service.analyze_message_importance.assert_not_awaited()
        assert stored.is_processed is True
        assert stored.ai_analyzed is False

    @pytest.mark.asyncio
    async def test_invalid_base64_falls_back_to_caption(self):
        db = Mock(spec=Session)
        stored = _stored_message()
        repo_factory = _mock_repositories(existing_message=stored)
        openai_service = _openai_service()
        message = _make_webhook_message(
            content="подпись",
            hasMedia=True,
            media=_image_media(base64="!!!not-base64!!!"),
        )

        with (
            patch("app.api.whatsapp_webhooks.repository_factory", repo_factory),
            patch(
                "app.database.connection.get_db_session",
                lambda: _fake_db_session(db),
            ),
            patch(
                "app.api.whatsapp_webhooks.get_openai_service",
                return_value=openai_service,
            ),
        ):
            await analyze_and_save_message(message, 42, "1")

        openai_service.describe_image.assert_not_awaited()
        analysis_arg = openai_service.analyze_message_importance.await_args[0][0]
        assert analysis_arg == "подпись"

    @pytest.mark.asyncio
    async def test_no_media_is_unchanged(self):
        db = Mock(spec=Session)
        stored = _stored_message()
        repo_factory = _mock_repositories(existing_message=stored)
        openai_service = _openai_service()
        message = _make_webhook_message()

        with (
            patch("app.api.whatsapp_webhooks.repository_factory", repo_factory),
            patch(
                "app.database.connection.get_db_session",
                lambda: _fake_db_session(db),
            ),
            patch(
                "app.api.whatsapp_webhooks.get_openai_service",
                return_value=openai_service,
            ),
        ):
            await analyze_and_save_message(message, 42, "1")

        openai_service.describe_image.assert_not_awaited()
        openai_service.transcribe_audio.assert_not_awaited()
        analysis_arg = openai_service.analyze_message_importance.await_args[0][0]
        assert analysis_arg == "hello world"
        assert stored.content == "hello world"

    @pytest.mark.asyncio
    async def test_media_processing_skipped_when_disabled(self):
        db = Mock(spec=Session)
        stored = _stored_message(content="[media]")
        repo_factory = _mock_repositories(existing_message=stored)
        openai_service = _openai_service()
        message = _make_webhook_message(
            content=None,
            hasMedia=True,
            media=_image_media(),
        )

        with (
            patch("app.api.whatsapp_webhooks.repository_factory", repo_factory),
            patch(
                "app.database.connection.get_db_session",
                lambda: _fake_db_session(db),
            ),
            patch(
                "app.api.whatsapp_webhooks.get_openai_service",
                return_value=openai_service,
            ),
            patch.object(settings, "MEDIA_DESCRIPTION_ENABLED", False),
        ):
            await analyze_and_save_message(message, 42, "1")

        openai_service.describe_image.assert_not_awaited()
        openai_service.analyze_message_importance.assert_not_awaited()
        assert stored.is_processed is True


class TestWebhookRouteAcceptsMedia:
    """The /message route accepts a payload carrying media"""

    def test_route_accepts_media_payload(self):
        from fastapi import FastAPI

        app = FastAPI()
        app.include_router(router)
        app.dependency_overrides[verify_bridge_secret] = lambda: True

        db = Mock(spec=Session)

        def _override_db():
            yield db

        app.dependency_overrides[get_db] = _override_db

        openai_service = _openai_service(image_description="фото школы")
        stored = _stored_message(content="[media]")
        # Fresh message: nothing stored at the webhook pre-check, the row the
        # webhook inserted is found when the background task runs.
        repo_factory = _mock_repositories()
        repo_factory.get_whatsapp_message_repository().get_by_message_id.side_effect = [
            None,
            stored,
        ]

        payload = {
            "userId": "1",
            "messageId": "msg-media",
            "chatId": "123@g.us",
            "chatName": "Test Chat",
            "chatType": "group",
            "sender": "sender@s.whatsapp.net",
            "content": "",
            "timestamp": "2026-01-01T10:00:00Z",
            "importance": 2,
            "hasMedia": True,
            "media": {
                "kind": "image",
                "mimeType": "image/png",
                "base64": PNG_B64,
                "size": 4,
            },
        }

        try:
            with (
                TestClient(app) as client,
                patch(
                    "app.api.whatsapp_webhooks.repository_factory",
                    repo_factory,
                ),
                patch(
                    "app.database.connection.get_db_session",
                    lambda: _fake_db_session(db),
                ),
                patch(
                    "app.api.whatsapp_webhooks.get_openai_service",
                    return_value=openai_service,
                ),
            ):
                response = client.post("/webhook/whatsapp/message", json=payload)
        finally:
            app.dependency_overrides.clear()

        assert response.status_code == 200
        assert response.json()["status"] == "success"
        # TestClient runs the background task before returning, so the
        # description already reached the stored content.
        assert stored.content == "[медиа: фото школы]"

    def test_route_rejects_oversized_media(self):
        from fastapi import FastAPI

        app = FastAPI()
        app.include_router(router)
        app.dependency_overrides[verify_bridge_secret] = lambda: True

        payload = {
            "userId": "1",
            "messageId": "msg-big",
            "chatId": "123@g.us",
            "timestamp": "2026-01-01T10:00:00Z",
            "hasMedia": True,
            "media": {
                "kind": "image",
                "mimeType": "image/png",
                "base64": PNG_B64,
                "size": settings.MEDIA_MAX_BYTES + 1,
            },
        }

        try:
            with TestClient(app) as client:
                response = client.post("/webhook/whatsapp/message", json=payload)
        finally:
            app.dependency_overrides.clear()

        assert response.status_code == 422
