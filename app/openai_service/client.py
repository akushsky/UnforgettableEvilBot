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

    async def validate_input(self, data: Any) -> bool:
        """Validate input data for OpenAI"""
        return bool(isinstance(data, str) and len(data) > 0)
