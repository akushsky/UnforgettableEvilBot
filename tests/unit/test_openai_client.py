from unittest.mock import AsyncMock, Mock, patch

import httpx
import pytest
from openai import AsyncOpenAI, BadRequestError

from app.openai_service.client import OpenAIClient
from config.settings import settings


class TestOpenAIClient:
    def setup_method(self):
        """Set up test fixtures"""
        with patch("app.openai_service.client.settings") as mock_settings:
            mock_settings.OPENAI_API_KEY = "test-api-key"
            self.client = OpenAIClient()

    def test_initialization_success(self):
        """Test successful client initialization"""
        with patch("app.openai_service.client.settings") as mock_settings:
            mock_settings.OPENAI_API_KEY = "test-api-key"
            client = OpenAIClient()

            assert client.client is not None
            assert isinstance(client.client, AsyncOpenAI)

    def test_initialization_missing_api_key(self):
        """Test client initialization with missing API key"""
        with patch("app.openai_service.client.settings") as mock_settings:
            mock_settings.OPENAI_API_KEY = None

            with pytest.raises(
                ValueError, match="OPENAI_API_KEY is required but not configured"
            ):
                OpenAIClient()

    def test_initialization_empty_api_key(self):
        """Test client initialization with empty API key"""
        with patch("app.openai_service.client.settings") as mock_settings:
            mock_settings.OPENAI_API_KEY = ""

            with pytest.raises(
                ValueError, match="OPENAI_API_KEY is required but not configured"
            ):
                OpenAIClient()

    @pytest.mark.asyncio
    async def test_make_request_success(self):
        """Test successful API request"""
        # Mock the OpenAI response
        mock_response = Mock()
        mock_response.choices = [Mock()]
        mock_response.choices[0].message.content = "Test response"
        mock_response.usage.prompt_tokens = 10
        mock_response.usage.completion_tokens = 20
        mock_response.usage.total_tokens = 30

        # Mock the client
        self.client.client.chat.completions.create = AsyncMock(
            return_value=mock_response
        )

        # Mock the openai_monitor
        with (
            patch("app.openai_service.client.openai_monitor") as mock_monitor,
            patch.object(self.client, "log_operation") as mock_log,
        ):
            result = await self.client.make_request("Test prompt")

            assert result == "Test response"

            # Verify the API call: the default model is a reasoning model, so
            # it gets max_completion_tokens and neither max_tokens nor temperature.
            self.client.client.chat.completions.create.assert_called_once_with(
                model="gpt-6.2-sol",
                messages=[{"role": "user", "content": "Test prompt"}],
                max_completion_tokens=max(
                    settings.OPENAI_MAX_TOKENS
                    * OpenAIClient.REASONING_TOKEN_MULTIPLIER,
                    OpenAIClient.REASONING_MIN_COMPLETION_TOKENS,
                ),
            )

            # Verify metrics recording
            mock_monitor.record_request.assert_called_once_with(
                model="gpt-6.2-sol", input_tokens=10, output_tokens=20, success=True
            )

            # Verify logging
            mock_log.assert_called_once_with(
                "openai_request", {"model": "gpt-6.2-sol", "tokens_used": 30}
            )

    @pytest.mark.asyncio
    async def test_make_request_custom_parameters(self):
        """Test API request with custom parameters"""
        # Mock the OpenAI response
        mock_response = Mock()
        mock_response.choices = [Mock()]
        mock_response.choices[0].message.content = "Custom response"
        mock_response.usage.prompt_tokens = 15
        mock_response.usage.completion_tokens = 25
        mock_response.usage.total_tokens = 40

        # Mock the client
        self.client.client.chat.completions.create = AsyncMock(
            return_value=mock_response
        )

        # Mock the openai_monitor
        with patch("app.openai_service.client.openai_monitor") as mock_monitor:
            result = await self.client.make_request(
                "Custom prompt", model="gpt-4", max_tokens=200, temperature=0.7
            )

            assert result == "Custom response"

            # Verify the API call with custom parameters
            self.client.client.chat.completions.create.assert_called_once_with(
                model="gpt-4",
                messages=[{"role": "user", "content": "Custom prompt"}],
                max_tokens=200,
                temperature=0.7,
            )

            # Verify metrics recording
            mock_monitor.record_request.assert_called_once_with(
                model="gpt-4", input_tokens=15, output_tokens=25, success=True
            )

    @pytest.mark.asyncio
    async def test_make_request_failure(self):
        """Test API request failure"""
        # Mock the client to raise an exception
        self.client.client.chat.completions.create = AsyncMock(
            side_effect=Exception("API Error")
        )

        # Mock the openai_monitor
        with (
            patch("app.openai_service.client.openai_monitor") as mock_monitor,
            patch.object(self.client.logger, "error") as mock_logger,
            pytest.raises(Exception, match="API Error"),
        ):
            await self.client.make_request("Test prompt")

        # Verify failed metrics recording
        mock_monitor.record_request.assert_called_once_with(
            model="gpt-6.2-sol",
            input_tokens=0,
            output_tokens=0,
            success=False,
            error="API Error",
        )

        # Verify error logging
        mock_logger.assert_called_once_with("OpenAI API request failed: API Error")

    @pytest.mark.asyncio
    async def test_make_request_strips_whitespace(self):
        """Test that response content is stripped of whitespace"""
        # Mock the OpenAI response with whitespace
        mock_response = Mock()
        mock_response.choices = [Mock()]
        mock_response.choices[0].message.content = "  Test response  \n"
        mock_response.usage.prompt_tokens = 5
        mock_response.usage.completion_tokens = 10
        mock_response.usage.total_tokens = 15

        # Mock the client
        self.client.client.chat.completions.create = AsyncMock(
            return_value=mock_response
        )

        # Mock the openai_monitor
        with patch("app.openai_service.client.openai_monitor"):
            result = await self.client.make_request("Test prompt")

            assert result == "Test response"

    @pytest.mark.asyncio
    async def test_validate_input_valid_string(self):
        """Test input validation with valid string"""
        result = await self.client.validate_input("Valid input string")
        assert result

    @pytest.mark.asyncio
    async def test_validate_input_empty_string(self):
        """Test input validation with empty string"""
        result = await self.client.validate_input("")
        assert result is False

    @pytest.mark.asyncio
    async def test_validate_input_non_string(self):
        """Test input validation with non-string input"""
        result = await self.client.validate_input(123)
        assert result is False

        result = await self.client.validate_input(None)
        assert result is False

        result = await self.client.validate_input([])
        assert result is False

        result = await self.client.validate_input({})
        assert result is False

    @pytest.mark.asyncio
    async def test_make_request_with_system_message(self):
        """Test API request includes system message when provided"""
        mock_response = Mock()
        mock_response.choices = [Mock()]
        mock_response.choices[0].message.content = "Response"
        mock_response.usage.prompt_tokens = 10
        mock_response.usage.completion_tokens = 20
        mock_response.usage.total_tokens = 30

        self.client.client.chat.completions.create = AsyncMock(
            return_value=mock_response
        )

        with patch("app.openai_service.client.openai_monitor"):
            await self.client.make_request(
                "User prompt", model="gpt-4", system_message="You are helpful"
            )

            self.client.client.chat.completions.create.assert_called_once()
            call_kwargs = self.client.client.chat.completions.create.call_args
            messages = call_kwargs.kwargs["messages"]
            assert messages[0] == {"role": "system", "content": "You are helpful"}
            assert messages[1] == {"role": "user", "content": "User prompt"}

    @pytest.mark.asyncio
    async def test_make_request_reasoning_model_prepends_system_message(self):
        """Test that reasoning models get system message prepended to user prompt"""
        mock_response = Mock()
        mock_response.choices = [Mock()]
        mock_response.choices[0].message.content = "Response"
        mock_response.usage.prompt_tokens = 10
        mock_response.usage.completion_tokens = 20
        mock_response.usage.total_tokens = 30

        self.client.client.chat.completions.create = AsyncMock(
            return_value=mock_response
        )

        with patch("app.openai_service.client.openai_monitor"):
            await self.client.make_request(
                "User prompt", model="o3-mini", system_message="You are helpful"
            )

            call_kwargs = self.client.client.chat.completions.create.call_args
            messages = call_kwargs.kwargs["messages"]
            # No system message — it should be prepended to the user prompt
            assert len(messages) == 1
            assert messages[0]["role"] == "user"
            assert "You are helpful" in messages[0]["content"]
            assert "User prompt" in messages[0]["content"]

    @pytest.mark.asyncio
    async def test_make_request_reasoning_model_applies_min_completion_tokens(self):
        """Short max_tokens must still get a completion floor."""
        mock_response = Mock()
        mock_response.choices = [Mock()]
        mock_response.choices[0].message.content = "4"
        mock_response.usage.prompt_tokens = 5
        mock_response.usage.completion_tokens = 1
        mock_response.usage.total_tokens = 6

        self.client.client.chat.completions.create = AsyncMock(
            return_value=mock_response
        )

        with patch("app.openai_service.client.openai_monitor"):
            await self.client.make_request(
                "Rate 1-5", model="gpt-6-luna", max_tokens=16
            )

            call_kwargs = self.client.client.chat.completions.create.call_args.kwargs
            assert "max_completion_tokens" in call_kwargs
            assert call_kwargs["max_completion_tokens"] == max(
                16 * OpenAIClient.REASONING_TOKEN_MULTIPLIER,
                OpenAIClient.REASONING_MIN_COMPLETION_TOKENS,
            )
            assert call_kwargs["max_completion_tokens"] == 256
            assert "max_tokens" not in call_kwargs
            assert "temperature" not in call_kwargs

    @pytest.mark.asyncio
    async def test_retired_model_is_replaced(self):
        """A retired model must be swapped for its documented replacement."""
        mock_response = Mock()
        mock_response.choices = [Mock()]
        mock_response.choices[0].message.content = "4"
        mock_response.usage.prompt_tokens = 5
        mock_response.usage.completion_tokens = 1
        mock_response.usage.total_tokens = 6

        self.client.client.chat.completions.create = AsyncMock(
            return_value=mock_response
        )

        with patch("app.openai_service.client.openai_monitor"):
            await self.client.make_request(
                "Rate 1-5", model="gpt-5-mini", max_tokens=16
            )

            call_kwargs = self.client.client.chat.completions.create.call_args.kwargs
            assert call_kwargs["model"] == "gpt-6.1-terra"

    @pytest.mark.asyncio
    async def test_reasoning_effort_is_passed_through(self):
        """An explicit reasoning effort reaches the API."""
        mock_response = Mock()
        mock_response.choices = [Mock()]
        mock_response.choices[0].message.content = "4"
        mock_response.usage.prompt_tokens = 5
        mock_response.usage.completion_tokens = 1
        mock_response.usage.total_tokens = 6

        self.client.client.chat.completions.create = AsyncMock(
            return_value=mock_response
        )

        with patch("app.openai_service.client.openai_monitor"):
            await self.client.make_request(
                "Rate 1-5", model="gpt-6-luna", max_tokens=16, reasoning_effort="none"
            )

            call_kwargs = self.client.client.chat.completions.create.call_args.kwargs
            assert call_kwargs["reasoning_effort"] == "none"

    @pytest.mark.asyncio
    async def test_reasoning_effort_falls_back_when_rejected(self):
        """A model that rejects the effort gets the next supported value."""
        request = httpx.Request("POST", "https://api.openai.com/v1/chat/completions")
        rejected = BadRequestError(
            "Unsupported value: 'reasoning_effort' does not support 'none' with this model.",
            response=httpx.Response(400, request=request),
            body=None,
        )
        mock_response = Mock()
        mock_response.choices = [Mock()]
        mock_response.choices[0].message.content = "4"
        mock_response.usage.prompt_tokens = 5
        mock_response.usage.completion_tokens = 1
        mock_response.usage.total_tokens = 6

        self.client.client.chat.completions.create = AsyncMock(
            side_effect=[rejected, mock_response]
        )

        with patch("app.openai_service.client.openai_monitor"):
            result = await self.client.make_request(
                "Rate 1-5", model="gpt-6.2-sol", max_tokens=16, reasoning_effort="none"
            )

        assert result == "4"
        calls = self.client.client.chat.completions.create.call_args_list
        assert calls[0].kwargs["reasoning_effort"] == "none"
        assert calls[1].kwargs["reasoning_effort"] == "low"

    @pytest.mark.asyncio
    async def test_validate_input_whitespace_only(self):
        """Test input validation with whitespace-only string"""
        result = await self.client.validate_input("   \n\t  ")
        assert result  # This should be valid as it's a non-empty string


class TestOpenAIClientTimeouts:
    """The SDK client must be built with an explicit timeout and bounded retries."""

    def test_timeout_and_max_retries_configured(self):
        with patch("app.openai_service.client.settings") as mock_settings:
            mock_settings.OPENAI_API_KEY = "test-api-key"
            client = OpenAIClient()

        assert client.client.timeout == 60.0
        assert client.client.max_retries == 2
