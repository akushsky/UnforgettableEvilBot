import re
from typing import Any

from app.core.base_service import BaseService
from app.openai_service.client import OpenAIClient
from config.logging_config import get_logger
from config.settings import settings

logger = get_logger(__name__)

# Reasoning-capable models burn tokens before emitting the answer, so a
# single-token budget returned empty strings that then parsed as importance 3.
IMPORTANCE_MAX_TOKENS = 16

# Importance assigned when the model's answer cannot be read. Deliberately below
# the default digest threshold (3): an unreadable answer is not evidence that the
# message matters, and defaulting to 3 flooded digests with noise.
UNPARSEABLE_IMPORTANCE = 1

# Whisper hallucinates these on silence or pure noise (a one-second silent WAV
# returned "you" on 2026-12-07), and a voice note that really says only
# "thanks" or "bye" has no digest value either. Compared after normalization:
# lowercase with punctuation and whitespace removed.
SILENCE_HALLUCINATIONS = frozenset(
    {
        "you",
        "thankyou",
        "thanks",
        "bye",
        "goodbye",
        "ok",
        "okay",
        "спасибо",
        "благодарю",
        "субтитры",
        "пожалуйста",
        "תודה",
        "שלום",
    }
)


def is_meaningful_transcript(text: str) -> bool:
    """Whether a Whisper transcript is worth storing as a media description.

    Empty or whitespace-only text and known silence hallucinations are not
    meaningful; everything else is, including single Hebrew or Russian words.
    """
    normalized = "".join(char for char in text.lower() if char.isalnum())
    return bool(normalized) and normalized not in SILENCE_HALLUCINATIONS


class MessageAnalyzer(BaseService):
    """Message analyzer - only importance analysis and digest creation"""

    _DIGEST_SYSTEM_PROMPT = (
        "Ты — помощник русскоязычной семьи, живущей в Израиле. "
        "Твоя задача — читать сообщения из семейных и школьных WhatsApp-чатов на иврите "
        "и составлять краткий, живой дайджест на русском языке.\n\n"
        "Требования к языку:\n"
        "— Пиши на естественном, грамотном русском языке. Никакого подстрочника.\n"
        "— Стиль — информационный: кратко, по делу, без воды.\n"
        "— Формулируй так, как рассказал бы живой человек: "
        "«В школе отменили занятия в четверг», а не «Занятия — отменены — четверг».\n"
        "— Не переводи дословно: передавай смысл, а не слова.\n\n"
        "Обработка иврита:\n"
        "— Имена людей оставляй как есть или давай русскую транслитерацию: "
        "הדס → Хадас, יוסי → Йоси.\n"
        "— Названия мест, школ, организаций — транслитерируй с пояснением "
        "при первом упоминании, если это не очевидно из контекста.\n"
        "— Даты и время переводи полностью: "
        "יום חמישי → четверг, 10:00 בבוקר → 10:00 утра.\n"
        "— Всё остальное — описывай на русском, своими словами.\n\n"
        "Форматирование:\n"
        "— Используй эмодзи-индикаторы важности (🔴🟡🟢) строго по данным, "
        "не меняя уровень.\n"
        "— Не придумывай информацию, которой нет в сообщениях.\n"
        "— Пометка [медиа: ...] — это автоматическое описание фотографии "
        "или расшифровка голосового сообщения."
    )

    _TRANSLATION_SYSTEM_PROMPT = (
        "Ты — переводчик с иврита на русский для русскоязычной семьи в Израиле. "
        "Переводи естественно, не дословно. "
        "Имена собственные транслитерируй на русский."
    )

    _DESCRIBE_IMAGE_PROMPT = (
        "Опиши это изображение из семейного или школьного чата в 1-3 предложениях. "
        "Если на изображении виден текст (объявление, расписание, даты, время, "
        "имена) — перескажи его содержание."
    )

    def __init__(self, client: OpenAIClient):
        """Init  .

        Args:
            client: Description of client.
        """
        super().__init__()
        self.client = client

    def _build_importance_prompt(self, message: str, chat_context: str = "") -> str:
        """Build prompt for importance analysis"""
        return f"""Rate the importance of this WhatsApp message (usually Hebrew)
from a family/school chat.

1 - unimportant (casual chat, emojis, greetings, small talk)
2 - low significance (personal conversation, minor updates)
3 - medium (useful information, general announcements, not urgent)
4 - important (school matters, schedule changes, deadlines, kids' activities,
    dates and times that require attention)
5 - critically important (urgent problems, emergencies, immediate action needed)

Chat context: {chat_context}
Message: {message}

Respond with a single digit from 1 to 5 and nothing else."""

    _MARKDOWNV2_FORMATTING_INSTRUCTIONS = """
OUTPUT FORMAT: valid Telegram MarkdownV2.
Use these formatting options to improve readability:
- *bold* for section headers and key facts
- _italic_ for timestamps, context, and secondary details
- __underline__ for critical or urgent items
- ~strikethrough~ for resolved or cancelled items
Any special character that is NOT part of formatting markup must be escaped
with a preceding backslash. Characters requiring escaping:
\\. \\- \\( \\) \\! \\> \\# \\+ \\= \\| \\{ \\} \\[ \\] \\~
Example: "встреча в 12:00 — с Хадас \\(הדס\\)" is correct because the
parentheses are escaped.
"""

    def _build_digest_prompt(self, messages: list[dict]) -> str:
        """Build prompt for digest creation"""
        messages_text = ""
        for msg in messages:
            messages_text += f"\n[{msg['chat_name']}] {msg['sender']}: {msg['content']}"

        return f"""Составь краткий дайджест самых важных событий на основе этих сообщений из WhatsApp-чатов.
Сгруппируй по темам, выдели ключевые моменты.
Используй эмодзи для наглядности.
Формат: заголовок темы, краткое описание события своими словами.

{self._MARKDOWNV2_FORMATTING_INSTRUCTIONS}

Сообщения:{messages_text}

Перескажи важные события кратко и естественно."""

    def _build_digest_by_chats_prompt(
        self, chat_messages: dict[str, list[dict]]
    ) -> str:
        """Build prompt for digest creation grouped by chats"""
        chat_sections = ""

        for chat_name, messages in chat_messages.items():
            chat_sections += f"\n\n📱 ЧАТ: {chat_name}\n"
            chat_sections += "─" * 20 + "\n"

            for msg in messages:
                importance_emoji = (
                    "🔴"
                    if msg["importance"] >= 5
                    else "🟡" if msg["importance"] >= 4 else "🟢"
                )
                chat_sections += f"{importance_emoji} {msg['content']}\n"

        return f"""Составь дайджест важных сообщений, сгруппированный по чатам.

ВАЖНО: используй ТОЛЬКО чаты и сообщения, приведённые ниже.
НЕ придумывай дополнительные чаты или сообщения.

Для каждого чата — отдельный раздел с заголовком и кратким пересказом важных событий.
Сохраняй эмодзи-индикаторы важности (🔴🟡🟢) из исходных данных.

{self._MARKDOWNV2_FORMATTING_INSTRUCTIONS}

Пример оформления:

📱 *Школа «Мигдаль»*
─────────────────
🔴 *Занятия отменены в четверг* — _из\\-за ракетной тревоги, уроки перенесены на воскресенье_
🟡 Собрание родителей перенесли на 18:00 вместо 17:00
🟢 Хадас напомнила принести тетради по математике

Сообщения по чатам:{chat_sections}

Перескажи важные события по каждому чату кратко и естественно.
Используй ТОЛЬКО предоставленные данные."""

    def _build_translation_prompt(self, text: str) -> str:
        """Build prompt for translation"""
        return f"""Переведи следующий текст на русский язык. Сохрани смысл и контекст.

{text}

Переведи только текст, без дополнительных комментариев."""

    def _parse_importance(self, response: str) -> int:
        """Parse importance score from response.

        Unparseable answers fall back to UNPARSEABLE_IMPORTANCE rather than the
        digest threshold, so a broken AI response cannot flood digests.
        """
        text = response.strip() if isinstance(response, str) else ""

        try:
            return max(1, min(5, int(text)))  # Ensure value is in range 1-5
        except ValueError:
            pass

        # The model occasionally wraps the digit ("Importance: 4", "4."),
        # so recover the first 1-5 digit before giving up.
        match = re.search(r"[1-5]", text)
        if match:
            return int(match.group())

        self.logger.warning(f"Failed to parse importance from response: {response}")
        return UNPARSEABLE_IMPORTANCE

    async def analyze_importance(self, message: str, chat_context: str = "") -> int:
        """Analyze message importance"""
        if not await self.validate_input(message):
            logger.warning("Invalid input for importance analysis")
            return UNPARSEABLE_IMPORTANCE

        prompt = self._build_importance_prompt(message, chat_context)
        response = await self.client.make_request(
            prompt,
            model=settings.OPENAI_IMPORTANCE_MODEL,
            max_tokens=IMPORTANCE_MAX_TOKENS,
            reasoning_effort="none",
        )

        importance = self._parse_importance(response)
        self.log_operation("message_importance_analysis", {"importance": importance})

        return importance

    async def create_digest(self, messages: list[dict]) -> str:
        """Create digest from messages"""
        if not messages:
            return "📋 Нет новых важных сообщений для дайджеста."

        if not await self.validate_input(messages):
            return "❌ Ошибка при создании дайджеста."

        prompt = self._build_digest_prompt(messages)
        digest = await self.client.make_request(
            prompt,
            model=settings.OPENAI_MODEL,
            max_tokens=600,
            reasoning_effort="low",
            system_message=self._DIGEST_SYSTEM_PROMPT,
        )

        self.log_operation("digest_creation", {"messages_count": len(messages)})
        return digest

    async def create_digest_by_chats(self, chat_messages: dict[str, list[dict]]) -> str:
        """Create digest grouped by chats"""
        if not chat_messages:
            return "📋 Нет новых важных сообщений для дайджеста."

        total_messages = sum(len(messages) for messages in chat_messages.values())
        if total_messages == 0:
            return "📋 Нет новых важных сообщений для дайджеста."

        prompt = self._build_digest_by_chats_prompt(chat_messages)
        digest = await self.client.make_request(
            prompt,
            model=settings.OPENAI_MODEL,
            max_tokens=settings.OPENAI_MAX_TOKENS,
            reasoning_effort="low",
            system_message=self._DIGEST_SYSTEM_PROMPT,
        )

        self.log_operation(
            "digest_creation_by_chats",
            {"chats_count": len(chat_messages), "total_messages": total_messages},
        )
        return digest

    async def describe_image(self, image_bytes: bytes, mime_type: str) -> str:
        """Describe a chat image; "" when the model answered nothing."""
        description = await self.client.describe_image(
            image_bytes, mime_type, prompt=self._DESCRIBE_IMAGE_PROMPT
        )
        self.log_operation("image_description", {"size_bytes": len(image_bytes)})
        return description.strip() if description else ""

    async def transcribe_audio(self, audio_bytes: bytes, mime_type: str) -> str:
        """Transcribe a voice message; "" when nothing meaningful was heard."""
        transcript = await self.client.transcribe_audio(audio_bytes, mime_type)
        self.log_operation("audio_transcription", {"size_bytes": len(audio_bytes)})
        transcript = transcript.strip() if transcript else ""
        return transcript if is_meaningful_transcript(transcript) else ""

    async def translate_to_russian(self, text: str) -> str:
        """Translate text to Russian"""
        if not await self.validate_input(text):
            return text

        prompt = self._build_translation_prompt(text)
        translation = await self.client.make_request(
            prompt,
            model=settings.OPENAI_TRANSLATE_MODEL,
            max_tokens=200,
            reasoning_effort="none",
            system_message=self._TRANSLATION_SYSTEM_PROMPT,
        )

        self.log_operation("text_translation", {"original_length": len(text)})
        return translation

    async def validate_input(self, data: Any) -> bool:
        """Validate input data for analyzer"""
        if isinstance(data, str):
            # Check if string is not empty and contains actual content
            stripped = data.strip()
            if len(stripped) == 0:
                return False

            # Check if string contains at least some printable characters
            # This handles Hebrew, Arabic, and other Unicode text properly
            import unicodedata

            printable_chars = sum(
                1 for char in stripped if unicodedata.category(char).startswith("L")
            )
            return printable_chars > 0

        elif isinstance(data, list):
            return len(data) > 0 and all(isinstance(item, dict) for item in data)
        return False
