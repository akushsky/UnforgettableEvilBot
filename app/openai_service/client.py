import base64
from typing import Any

import openai

from app.core.base_service import BaseService
from app.core.openai_monitoring import openai_monitor
from config.logging_config import get_logger
from config.settings import settings

logger = get_logger(__name__)


class OpenAIClient(BaseService):
    """Client for working with OpenAI API - API requests only"""

    # Every current OpenAI model is a reasoning model: the API rejects
    # max_tokens and temperature for them and expects max_completion_tokens
    # plus reasoning_effort.
    REASONING_MODEL_PREFIXES = ("gpt-5", "gpt-6", "o1", "o3", "o4")

    # Retired models and models scheduled to shut down, mapped to OpenAI's
    # recommended replacements (developers.openai.com/api/docs/deprecations).
    # gpt-5, gpt-5-mini, gpt-5-nano, gpt-5-pro and o3 shut down on 2026-12-11.
    DEPRECATED_MODEL_REPLACEMENTS = {
        "gpt-5": "gpt-6.2-sol",
        "gpt-5-mini": "gpt-6.1-terra",
        "gpt-5-nano": "gpt-6-luna",
        "gpt-5-pro": "gpt-6.2-sol",
        "o3": "gpt-6.2-sol",
        "o3-pro": "gpt-6.2-sol",
        "gpt-4o": "gpt-6-luna",
        "gpt-4o-mini": "gpt-6-luna",
        "gpt-4.1": "gpt-6-luna",
        "gpt-4.1-mini": "gpt-6-luna",
    }

    REASONING_TOKEN_MULTIPLIER = 8
    # Short calls (importance scoring asks for one digit) still need a floor,
    # or the model has nothing left for the visible answer.
    REASONING_MIN_COMPLETION_TOKENS = 256
    # Image descriptions are asked for 1-3 sentences, so a small budget.
    MEDIA_DESCRIBE_MAX_TOKENS = 300
    # Tried in order when a model rejects the requested effort: GPT-5 accepts
    # "minimal", GPT-6 Luna/Terra accept "none", GPT-6.2 Sol starts at "low".
    EFFORT_FALLBACKS = ("none", "low", "medium")

    def __init__(self):
        """Init  ."""
        super().__init__()
        if not settings.OPENAI_API_KEY:
            raise ValueError("OPENAI_API_KEY is required but not configured")

        # Explicit request timeout (SDK default is 600s) and bounded retries.
        self.client = openai.AsyncOpenAI(
            api_key=settings.OPENAI_API_KEY,
            timeout=60.0,
            max_retries=2,
        )

    @classmethod
    def resolve_model(cls, model: str | None) -> str:
        """Return the model to call, substituting a retired one."""
        name = model or settings.OPENAI_MODEL
        replacement = cls.DEPRECATED_MODEL_REPLACEMENTS.get(name)
        if replacement:
            logger.warning(
                f"Model {name} is retired or scheduled to shut down; "
                f"using {replacement} instead"
            )
            return replacement
        return name

    @classmethod
    def is_reasoning_model(cls, model: str) -> bool:
        """Whether the API expects max_completion_tokens for this model."""
        return model.startswith(cls.REASONING_MODEL_PREFIXES)

    async def _create_with_effort_fallback(self, kwargs: dict, effort: str | None):
        """Call the API, stepping the reasoning effort down if it is rejected.

        Supported effort values differ per model, so a rejected value is not a
        permanent failure: retry with the next one OpenAI documents.
        """
        if effort is None:
            return await self.client.chat.completions.create(**kwargs)

        candidates = [effort] + [e for e in self.EFFORT_FALLBACKS if e != effort]
        last_error: Exception | None = None
        for candidate in candidates:
            call_kwargs = {**kwargs, "reasoning_effort": candidate}
            try:
                return await self.client.chat.completions.create(**call_kwargs)
            except openai.BadRequestError as e:
                if "reasoning_effort" not in str(e):
                    raise
                last_error = e
                logger.warning(
                    f"Model rejected reasoning_effort={candidate}: {e}; trying the next value"
                )
        raise last_error  # type: ignore[misc]

    async def make_request(
        self,
        prompt: str,
        model: str | None = None,
        max_tokens: int | None = None,
        temperature: float | None = None,
        system_message: str | None = None,
        reasoning_effort: str | None = None,
    ) -> str:
        """Execute request to OpenAI API"""
        model = self.resolve_model(model)
        max_tokens = max_tokens or settings.OPENAI_MAX_TOKENS
        temperature = temperature or settings.OPENAI_TEMPERATURE
        reasoning = self.is_reasoning_model(model)

        # Reasoning models don't support system messages;
        # prepend as context in the user prompt instead.
        if reasoning and system_message:
            prompt = f"{system_message}\n\n---\n\n{prompt}"
            system_message = None

        try:
            messages: list[dict[str, str]] = []
            if system_message:
                messages.append({"role": "system", "content": system_message})
            messages.append({"role": "user", "content": prompt})

            kwargs: dict = {
                "model": model,
                "messages": messages,
            }
            if reasoning:
                # Reasoning models spend part of max_completion_tokens on
                # internal chain-of-thought, so a short caller's budget is
                # multiplied and floored to leave room for the visible answer.
                kwargs["max_completion_tokens"] = max(
                    max_tokens * self.REASONING_TOKEN_MULTIPLIER,
                    self.REASONING_MIN_COMPLETION_TOKENS,
                )
            else:
                kwargs["max_tokens"] = max_tokens
                kwargs["temperature"] = temperature

            response = await self._create_with_effort_fallback(
                kwargs, reasoning_effort if reasoning else None
            )

            content = response.choices[0].message.content
            if not content or not content.strip():
                raise ValueError("OpenAI returned empty content")
            content = content.strip()

            # Record metrics
            if response.usage:
                openai_monitor.record_request(
                    model=model,
                    input_tokens=response.usage.prompt_tokens,
                    output_tokens=response.usage.completion_tokens,
                    success=True,
                )

                self.log_operation(
                    "openai_request",
                    {"model": model, "tokens_used": response.usage.total_tokens},
                )
            else:
                openai_monitor.record_request(
                    model=model,
                    input_tokens=0,
                    output_tokens=0,
                    success=True,
                )

                self.log_operation(
                    "openai_request",
                    {"model": model, "tokens_used": 0},
                )

            return content

        except Exception as e:
            # Record failed request
            openai_monitor.record_request(
                model=model,
                input_tokens=0,  # We don't know exact tokens for failed requests
                output_tokens=0,
                success=False,
                error=str(e),
            )

            self.logger.error(f"OpenAI API request failed: {e}")
            raise

    async def describe_image(
        self, image_bytes: bytes, mime_type: str, prompt: str | None = None
    ) -> str:
        """Describe an image through a vision-capable chat model.

        Tries OPENAI_VISION_MODEL (empty falls back to OPENAI_IMPORTANCE_MODEL)
        first; when the API rejects the call because that model does not accept
        image input, retries once with OPENAI_MODEL. Returns the stripped
        description, or "" when the model answered nothing.
        """
        data_url = (
            f"data:{mime_type};base64,{base64.b64encode(image_bytes).decode('ascii')}"
        )
        content_parts: list[dict] = []
        if prompt:
            content_parts.append({"type": "text", "text": prompt})
        content_parts.append({"type": "image_url", "image_url": {"url": data_url}})
        messages = [{"role": "user", "content": content_parts}]

        candidates = [
            self.resolve_model(
                settings.OPENAI_VISION_MODEL or settings.OPENAI_IMPORTANCE_MODEL
            )
        ]
        fallback = self.resolve_model(settings.OPENAI_MODEL)
        if fallback != candidates[0]:
            candidates.append(fallback)

        response = None
        used_model = candidates[0]
        for i, used_model in enumerate(candidates):
            kwargs: dict = {"model": used_model, "messages": messages}
            if self.is_reasoning_model(used_model):
                kwargs["max_completion_tokens"] = max(
                    self.MEDIA_DESCRIBE_MAX_TOKENS * self.REASONING_TOKEN_MULTIPLIER,
                    self.REASONING_MIN_COMPLETION_TOKENS,
                )
                effort: str | None = "low"
            else:
                kwargs["max_tokens"] = self.MEDIA_DESCRIBE_MAX_TOKENS
                kwargs["temperature"] = settings.OPENAI_TEMPERATURE
                effort = None

            try:
                response = await self._create_with_effort_fallback(kwargs, effort)
                break
            except Exception as e:
                # A BadRequestError about image input means the model simply
                # cannot see images — the fallback model may still answer.
                if (
                    isinstance(e, openai.BadRequestError)
                    and "image" in str(e).lower()
                    and i < len(candidates) - 1
                ):
                    logger.warning(
                        f"Model {used_model} rejected image input: {e}; "
                        f"trying {candidates[i + 1]}"
                    )
                    continue
                openai_monitor.record_request(
                    model=used_model,
                    input_tokens=0,
                    output_tokens=0,
                    success=False,
                    error=str(e),
                )
                self.logger.error(f"OpenAI image description failed: {e}")
                raise

        if response is None:
            # Unreachable: the last candidate raises instead of continuing.
            raise RuntimeError("No vision model candidate produced a response")

        content = response.choices[0].message.content or ""
        content = content.strip()

        if response.usage:
            openai_monitor.record_request(
                model=used_model,
                input_tokens=response.usage.prompt_tokens,
                output_tokens=response.usage.completion_tokens,
                success=True,
            )
            self.log_operation(
                "openai_request",
                {"model": used_model, "tokens_used": response.usage.total_tokens},
            )
        else:
            openai_monitor.record_request(
                model=used_model,
                input_tokens=0,
                output_tokens=0,
                success=True,
            )
            self.log_operation(
                "openai_request", {"model": used_model, "tokens_used": 0}
            )

        logger.info(f"Image described by model {used_model}")
        return content

    async def transcribe_audio(self, audio_bytes: bytes, mime_type: str) -> str:
        """Transcribe a voice message through the audio transcription endpoint.

        Returns the stripped transcript, or "" when the API answered nothing.
        """
        model = self.resolve_model(settings.OPENAI_TRANSCRIBE_MODEL)
        # OpenAI wants a filename: derive the extension from the MIME subtype
        # (audio/ogg; codecs=opus -> voice.ogg).
        extension = mime_type.split("/", 1)[-1].split(";", 1)[0].strip() or "bin"
        filename = f"voice.{extension}"

        try:
            response = await self.client.audio.transcriptions.create(
                model=model,
                file=(filename, audio_bytes, mime_type),
            )
        except Exception as e:
            openai_monitor.record_request(
                model=model,
                input_tokens=0,
                output_tokens=0,
                success=False,
                error=str(e),
            )
            self.logger.error(f"OpenAI audio transcription failed: {e}")
            raise

        usage = getattr(response, "usage", None)
        if usage:
            input_tokens = getattr(
                usage, "input_tokens", getattr(usage, "prompt_tokens", 0)
            )
            output_tokens = getattr(
                usage, "output_tokens", getattr(usage, "completion_tokens", 0)
            )
            total_tokens = getattr(
                usage,
                "total_tokens",
                (input_tokens or 0) + (output_tokens or 0),
            )
        else:
            input_tokens = output_tokens = total_tokens = 0

        openai_monitor.record_request(
            model=model,
            input_tokens=input_tokens or 0,
            output_tokens=output_tokens or 0,
            success=True,
        )
        self.log_operation(
            "openai_request",
            {"model": model, "tokens_used": total_tokens or 0},
        )

        logger.info(f"Audio transcribed by model {model}")
        return (getattr(response, "text", "") or "").strip()

    async def validate_input(self, data: Any) -> bool:
        """Validate input data for OpenAI"""
        return bool(isinstance(data, str) and len(data) > 0)
