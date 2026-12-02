"""Client integration for a local Ollama model."""
from dataclasses import dataclass
import json
import logging
import time
from urllib.parse import urlsplit

import httpx2

from app.config import settings
from app.ai.prompts import LICENSE_ANALYSIS_PROMPT


logger = logging.getLogger(__name__)


def _log_http_exception(
    message: str,
    *args: object,
    exception: BaseException,
) -> None:
    logger.error(
        f"{message} error_type=%s",
        *args,
        type(exception).__name__,
        exc_info=(type(exception), None, exception.__traceback__),
    )


class AIServiceError(RuntimeError):
    """Base class for controlled AI integration failures."""

    def __init__(
        self,
        message: str,
        *,
        endpoint: str | None = None,
        model: str | None = None,
        actual_model_name: str | None = None,
        elapsed_seconds: float | None = None,
        request_attempted: bool = False,
        http_response_received: bool = False,
        model_completed: bool = False,
        raw_response: str | None = None,
        response_status: str | None = None,
        model_response_text: str | None = None,
        failure_reason: str | None = None,
    ) -> None:
        super().__init__(message)
        self.endpoint = endpoint
        self.model = model
        self.actual_model_name = actual_model_name
        self.elapsed_seconds = elapsed_seconds
        self.request_attempted = request_attempted
        self.http_response_received = http_response_received
        self.model_completed = model_completed
        self.raw_response = raw_response
        self.response_status = response_status
        self.model_response_text = model_response_text
        self.failure_reason = failure_reason


class AIConfigurationError(AIServiceError):
    """Raised when AI configuration is invalid or AI is disabled."""


class AIServiceUnavailableError(AIServiceError):
    """Raised when Ollama cannot process a request."""


class AITimeoutError(AIServiceError):
    """Raised when Ollama does not respond before the configured timeout."""


class AIReadTimeoutError(AITimeoutError):
    """Raised when Ollama does not return data before the read timeout."""

    def __init__(
        self,
        message: str,
        *,
        endpoint: str,
        elapsed_seconds: float,
        model: str | None = None,
    ) -> None:
        super().__init__(
            message,
            endpoint=endpoint,
            model=model,
            elapsed_seconds=elapsed_seconds,
            request_attempted=True,
        )


class AIInvalidResponseError(AIServiceError):
    """Raised when Ollama returns an unusable response."""


@dataclass(frozen=True)
class OllamaConfig:
    chat_url: str
    model: str
    connect_timeout_seconds: float
    read_timeout_seconds: float
    write_timeout_seconds: float
    pool_timeout_seconds: float
    think: bool


@dataclass(frozen=True)
class AIToolCall:
    model: str
    name: str
    arguments: dict[str, object]
    raw_response: str
    actual_model_name: str | None
    endpoint: str
    elapsed_seconds: float


def get_ollama_config() -> OllamaConfig:
    """Read and validate the active Ollama configuration."""
    if settings.AI_ENABLED not in {"true", "1", "yes", "on"}:
        if settings.AI_ENABLED in {"false", "0", "no", "off"}:
            logger.error("AI analysis is disabled by configuration.")
        else:
            logger.error("AI enabled setting is invalid.")
        raise AIConfigurationError("AI analysis is disabled or misconfigured.")
    if settings.AI_PROVIDER != "ollama":
        logger.error("The configured AI provider is unsupported.")
        raise AIConfigurationError("AI analysis is misconfigured.")

    base_url = settings.OLLAMA_BASE_URL.rstrip("/")
    parsed_url = urlsplit(base_url)
    if (
        parsed_url.scheme not in {"http", "https"}
        or not parsed_url.netloc
        or parsed_url.username is not None
        or parsed_url.password is not None
        or parsed_url.query
        or parsed_url.fragment
    ):
        logger.error("The configured Ollama base URL is invalid.")
        raise AIConfigurationError("AI analysis is misconfigured.")

    model = settings.OLLAMA_MODEL.strip()
    if not model:
        logger.error("The configured Ollama model is empty.")
        raise AIConfigurationError("AI analysis is misconfigured.")

    timeouts = (
        settings.OLLAMA_CONNECT_TIMEOUT_SECONDS,
        settings.OLLAMA_READ_TIMEOUT_SECONDS,
        settings.OLLAMA_WRITE_TIMEOUT_SECONDS,
        settings.OLLAMA_POOL_TIMEOUT_SECONDS,
    )
    if any(not isinstance(value, int) or value <= 0 for value in timeouts):
        logger.error("One or more Ollama timeouts are invalid.")
        raise AIConfigurationError("AI analysis is misconfigured.")
    think_setting = settings.OLLAMA_THINK
    if think_setting not in {"true", "1", "yes", "on", "false", "0", "no", "off"}:
        logger.error("The configured Ollama thinking setting is invalid.")
        raise AIConfigurationError("AI analysis is misconfigured.")

    return OllamaConfig(
        chat_url=f"{base_url}/api/chat",
        model=model,
        connect_timeout_seconds=settings.OLLAMA_CONNECT_TIMEOUT_SECONDS,
        read_timeout_seconds=settings.OLLAMA_READ_TIMEOUT_SECONDS,
        write_timeout_seconds=settings.OLLAMA_WRITE_TIMEOUT_SECONDS,
        pool_timeout_seconds=settings.OLLAMA_POOL_TIMEOUT_SECONDS,
        think=think_setting in {"true", "1", "yes", "on"},
    )


def _send_chat_payload(config: OllamaConfig, payload: dict[str, object]) -> dict[str, object]:
    timeout = httpx2.Timeout(
        connect=config.connect_timeout_seconds,
        read=config.read_timeout_seconds,
        write=config.write_timeout_seconds,
        pool=config.pool_timeout_seconds,
    )
    started_at = time.monotonic()
    try:
        response = httpx2.post(
            config.chat_url,
            json=payload,
            timeout=timeout,
        )
    except httpx2.ReadTimeout as exc:
        elapsed = time.monotonic() - started_at
        _log_http_exception(
            "Ollama read timeout endpoint=%s model=%s read_timeout_seconds=%s "
            "elapsed_seconds=%.3f",
            config.chat_url,
            config.model,
            config.read_timeout_seconds,
            elapsed,
            exception=exc,
        )
        raise AIReadTimeoutError(
            f"Ollama did not return a response within "
            f"{config.read_timeout_seconds} seconds.",
            endpoint=config.chat_url,
            elapsed_seconds=elapsed,
            model=config.model,
        ) from exc
    except httpx2.TimeoutException as exc:
        elapsed = time.monotonic() - started_at
        _log_http_exception(
            "Ollama request timed out endpoint=%s model=%s elapsed_seconds=%.3f",
            config.chat_url,
            config.model,
            elapsed,
            exception=exc,
        )
        raise AITimeoutError(
            "AI analysis timed out.",
            endpoint=config.chat_url,
            model=config.model,
            elapsed_seconds=elapsed,
            request_attempted=True,
        ) from None
    except httpx2.ConnectError as exc:
        elapsed = time.monotonic() - started_at
        _log_http_exception(
            "Ollama is unavailable endpoint=%s model=%s elapsed_seconds=%.3f",
            config.chat_url,
            config.model,
            elapsed,
            exception=exc,
        )
        raise AIServiceUnavailableError(
            "AI analysis is unavailable.",
            endpoint=config.chat_url,
            model=config.model,
            elapsed_seconds=elapsed,
            request_attempted=True,
        ) from None
    except httpx2.RequestError as exc:
        elapsed = time.monotonic() - started_at
        _log_http_exception(
            "Ollama request failed endpoint=%s model=%s elapsed_seconds=%.3f",
            config.chat_url,
            config.model,
            elapsed,
            exception=exc,
        )
        raise AIServiceUnavailableError(
            "AI analysis is unavailable.",
            endpoint=config.chat_url,
            model=config.model,
            elapsed_seconds=elapsed,
            request_attempted=True,
        ) from None

    try:
        response.raise_for_status()
    except httpx2.HTTPStatusError as exc:
        _log_http_exception(
            "Ollama returned an HTTP error endpoint=%s model=%s status=%s",
            config.chat_url,
            config.model,
            response.status_code,
            exception=exc,
        )
        raise AIServiceUnavailableError(
            "AI analysis is unavailable.",
            endpoint=config.chat_url,
            model=config.model,
            elapsed_seconds=time.monotonic() - started_at,
            request_attempted=True,
            http_response_received=True,
        ) from None

    try:
        response_payload = response.json()
    except (ValueError, httpx2.RequestError) as exc:
        _log_http_exception(
            "Ollama returned malformed JSON endpoint=%s model=%s",
            config.chat_url,
            config.model,
            exception=exc,
        )
        raise AIInvalidResponseError(
            "AI analysis returned an invalid response.",
            endpoint=config.chat_url,
            model=config.model,
            elapsed_seconds=time.monotonic() - started_at,
            request_attempted=True,
            http_response_received=True,
        ) from None

    if not isinstance(response_payload, dict):
        logger.error("Ollama returned an unexpected response structure.")
        raise AIInvalidResponseError(
            "AI analysis returned an invalid response.",
            endpoint=config.chat_url,
            model=config.model,
            elapsed_seconds=time.monotonic() - started_at,
            request_attempted=True,
            http_response_received=True,
        )
    return response_payload


def ask_ai(prompt: str) -> str:
    """Send a non-streaming chat request and return the assistant text."""
    config = get_ollama_config()
    payload: dict[str, object] = {
        "model": config.model,
        "messages": [
            {
                "role": "system",
                "content": LICENSE_ANALYSIS_PROMPT,
            },
            {"role": "user", "content": prompt},
        ],
        "stream": False,
        "format": "json",
    }
    if config.model.casefold().startswith("qwen3"):
        payload["think"] = config.think
    response_payload = _send_chat_payload(config, payload)
    message = response_payload.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, str) or not content.strip():
        logger.error("Ollama response did not contain assistant text.")
        raise AIInvalidResponseError("AI analysis returned an invalid response.")
    return content


def ask_ai_with_system(prompt: str, system_prompt: str) -> str:
    """Use the configured model with a task-specific system instruction."""
    config = get_ollama_config()
    payload: dict[str, object] = {
        "model": config.model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": prompt},
        ],
        "stream": False,
        "format": "json",
    }
    if config.model.casefold().startswith("qwen3"):
        payload["think"] = config.think
    response_payload = _send_chat_payload(config, payload)
    message = response_payload.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, str) or not content.strip():
        logger.error("Ollama response did not contain assistant text.")
        raise AIInvalidResponseError("AI analysis returned an invalid response.")
    return content


def ask_ai_for_tool_call(
    prompt: str,
    system_prompt: str,
    tools: list[dict[str, object]],
) -> AIToolCall:
    """Ask the configured model to select one declared, constrained tool."""
    config = get_ollama_config()
    payload: dict[str, object] = {
        "model": config.model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": prompt},
        ],
        "tools": tools,
        "stream": False,
    }
    if config.model.casefold().startswith("qwen3"):
        payload["think"] = config.think
    started_at = time.monotonic()
    response_payload = _send_chat_payload(config, payload)
    elapsed = time.monotonic() - started_at
    actual_model = response_payload.get("model")
    actual_model_name = (
        actual_model if isinstance(actual_model, str) and actual_model else None
    )
    model_completed = response_payload.get("done") is True
    raw_response = json.dumps(response_payload, ensure_ascii=False)
    response_metadata = {
        "endpoint": config.chat_url,
        "model": config.model,
        "actual_model_name": actual_model_name,
        "elapsed_seconds": elapsed,
        "request_attempted": True,
        "http_response_received": True,
        "model_completed": model_completed,
        "raw_response": raw_response,
    }
    if not model_completed:
        logger.error(
            "Ollama returned an incomplete tool-selection response "
            "endpoint=%s model=%s elapsed_seconds=%.3f",
            config.chat_url,
            config.model,
            elapsed,
        )
        raise AIInvalidResponseError(
            "AI agent returned an incomplete response.",
            **response_metadata,
        )

    message = response_payload.get("message")
    tool_calls = message.get("tool_calls") if isinstance(message, dict) else None
    if isinstance(tool_calls, list) and len(tool_calls) > 1:
        failure_reason = (
            f"The model returned {len(tool_calls)} tool calls; this agent "
            "accepts one validated tool call per request."
        )
        logger.error(
            "Ollama tool selection failed endpoint=%s model=%s "
            "status=MULTIPLE_TOOL_CALLS reason=%s",
            config.chat_url,
            config.model,
            failure_reason,
        )
        raise AIInvalidResponseError(
            failure_reason,
            **response_metadata,
            response_status="MULTIPLE_TOOL_CALLS",
            model_response_text=(
                message.get("content")
                if isinstance(message, dict)
                and isinstance(message.get("content"), str)
                else None
            ),
            failure_reason=failure_reason,
        )
    if isinstance(tool_calls, list) and len(tool_calls) == 1:
        tool_call = tool_calls[0]
        function = tool_call.get("function") if isinstance(tool_call, dict) else None
        name = function.get("name") if isinstance(function, dict) else None
        arguments = function.get("arguments") if isinstance(function, dict) else None
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments)
            except json.JSONDecodeError:
                arguments = None
        if isinstance(name, str) and isinstance(arguments, dict):
            return AIToolCall(
                model=config.model,
                name=name,
                arguments=arguments,
                raw_response=raw_response,
                actual_model_name=actual_model_name,
                endpoint=config.chat_url,
                elapsed_seconds=elapsed,
            )

    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, str):
        try:
            fallback = json.loads(content)
        except json.JSONDecodeError:
            fallback = None
        if isinstance(fallback, dict):
            name = fallback.get("tool")
            arguments = fallback.get("arguments")
            if isinstance(name, str) and isinstance(arguments, dict):
                return AIToolCall(
                    model=config.model,
                    name=name,
                    arguments=arguments,
                    raw_response=raw_response,
                    actual_model_name=actual_model_name,
                    endpoint=config.chat_url,
                    elapsed_seconds=elapsed,
                )

    content = message.get("content") if isinstance(message, dict) else None
    has_plain_text = isinstance(content, str) and bool(content.strip())
    response_status = (
        "NO_TOOL_CALL" if has_plain_text and not tool_calls else "INVALID_TOOL_CALL"
    )
    failure_reason = (
        "The model completed successfully but returned assistant text instead of "
        "a tool call."
        if response_status == "NO_TOOL_CALL"
        else "The model response did not contain exactly one valid tool call."
    )
    logger.error(
        "Ollama tool selection failed endpoint=%s model=%s status=%s "
        "reason=%s response_text=%r",
        config.chat_url,
        config.model,
        response_status,
        failure_reason,
        content if has_plain_text else None,
    )
    raise AIInvalidResponseError(
        failure_reason,
        **response_metadata,
        response_status=response_status,
        model_response_text=content if has_plain_text else None,
        failure_reason=failure_reason,
    )