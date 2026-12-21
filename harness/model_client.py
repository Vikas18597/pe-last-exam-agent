"""Model client abstraction and provider-agnostic usage/cache telemetry parsing."""

from __future__ import annotations

from dataclasses import dataclass
import os
from typing import Any, Protocol


@dataclass
class Usage:
    """Token and prompt-cache accounting for one turn or an entire episode."""

    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0

    def add(self, other: Usage) -> None:
        self.input_tokens += other.input_tokens
        self.output_tokens += other.output_tokens
        self.cache_read_tokens += other.cache_read_tokens
        self.cache_write_tokens += other.cache_write_tokens

    @property
    def total(self) -> int:
        return self.input_tokens + self.output_tokens

    @property
    def cache_hit_rate(self) -> float:
        if self.input_tokens <= 0:
            return 0.0
        return min(1.0, self.cache_read_tokens / self.input_tokens)


def _field(obj: Any, name: str) -> Any:
    if obj is None:
        return None
    if isinstance(obj, dict):
        return obj.get(name)
    val = getattr(obj, name, None)
    if val is not None:
        return val
    extra = getattr(obj, "model_extra", None)
    if isinstance(extra, dict):
        return extra.get(name)
    return None


def _is_token_count(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool) and val >= 0


def _nonneg_int(val: Any) -> int:
    if isinstance(val, bool) or val is None:
        return 0
    if isinstance(val, (int, float)):
        return max(0, int(val))
    return 0


def parse_usage(raw: Any) -> Usage:
    """Extracts input, output, cache-read, and cache-write token counts.

    Supports OpenAI/Vertex/LiteLLM (`prompt_tokens_details.cached_tokens`),
    Responses-style (`input_tokens_details.cached_tokens`), and Anthropic
    (`cache_read_input_tokens`, `cache_creation_input_tokens`) schemas, whether
    represented as SDK Pydantic objects or plain dicts.

    When a provider omits `completion_tokens_details.reasoning_tokens` (and
    `output_tokens_details.reasoning_tokens`) but includes hidden reasoning
    tokens in `total_tokens` (as Google's OpenAI-compatible Gemini endpoint
    does), any positive `total_tokens - prompt_tokens - completion_tokens`
    remainder is added to `output_tokens` for accurate cost/telemetry tracking.
    """
    usage, _ = _parse_usage(raw)
    return usage


def _parse_usage(raw: Any) -> tuple[Usage, int]:
    if raw is None:
        return Usage(), 0

    prompt_tokens = _field(raw, "prompt_tokens")
    completion_tokens = _field(raw, "completion_tokens")
    input_n = _nonneg_int(
        prompt_tokens if prompt_tokens is not None else _field(raw, "input_tokens")
    )
    completion_n = _nonneg_int(
        completion_tokens
        if completion_tokens is not None
        else _field(raw, "output_tokens")
    )

    prompt_details = _field(raw, "prompt_tokens_details")
    input_details = _field(raw, "input_tokens_details")

    cache_read = _field(prompt_details, "cached_tokens")
    if cache_read is None:
        cache_read = _field(input_details, "cached_tokens")
    if cache_read is None:
        cache_read = _field(raw, "cache_read_input_tokens")

    cache_write = _field(raw, "cache_creation_input_tokens")
    if cache_write is None:
        cache_write = _field(prompt_details, "cache_creation_tokens")
    if cache_write is None:
        cache_write = _field(prompt_details, "cache_write_tokens")
    if cache_write is None:
        cache_write = _field(input_details, "cache_creation_tokens")

    output_n = completion_n
    total_tokens = _field(raw, "total_tokens")
    completion_details = _field(raw, "completion_tokens_details")
    output_details = _field(raw, "output_tokens_details")
    reasoning_tokens = _field(completion_details, "reasoning_tokens")
    if reasoning_tokens is None:
        reasoning_tokens = _field(output_details, "reasoning_tokens")
    if (
        reasoning_tokens is None
        and _is_token_count(total_tokens)
        and _is_token_count(prompt_tokens)
        and _is_token_count(completion_tokens)
    ):
        output_n = max(completion_n, _nonneg_int(total_tokens) - input_n)

    usage = Usage(
        input_tokens=input_n,
        output_tokens=output_n,
        cache_read_tokens=_nonneg_int(cache_read),
        cache_write_tokens=_nonneg_int(cache_write),
    )
    return usage, completion_n


@dataclass
class ModelReply:
    """One normalized chat-completion reply plus the verbatim raw message."""

    content: str
    tool_calls: list[dict[str, Any]]
    raw_message: dict[str, Any]
    finish_reason: str
    usage: Usage
    replayed_output_tokens: int | None = None


class ModelError(Exception):
    """Normalized model transport or HTTP API error."""

    def __init__(
        self,
        status: int | None,
        message: str,
        body: str = "",
        retry_after: float | None = None,
    ):
        super().__init__(message)
        self.status = status
        self.body = body
        self.retry_after = retry_after


class ModelClient(Protocol):
    async def complete(self, request: dict[str, Any]) -> ModelReply: ...


def _parse_retry_after(response: Any) -> float | None:
    headers = getattr(response, "headers", None)
    if not headers:
        return None
    raw = headers.get("retry-after")
    if not raw:
        return None
    try:
        val = float(raw)
        return val if val >= 0 else None
    except ValueError:
        return None


def _text_from_content(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text", "")))
        return "".join(parts)
    return ""


class OpenAIModelClient:
    """Async OpenAI-compatible client talking through the PLE model proxy."""

    def __init__(self, *, max_retries: int = 5, timeout: float = 1800.0):
        self._max_retries = max_retries
        self._timeout = timeout
        self._client: Any = None

    def _get_client(self) -> Any:
        if self._client is None:
            import openai  # noqa: PLC0415

            kwargs: dict[str, Any] = {
                "max_retries": self._max_retries,
                "timeout": self._timeout,
            }
            if not os.environ.get("OPENAI_BASE_URL") and os.environ.get(
                "MODEL_BASE_URL"
            ):
                kwargs["base_url"] = os.environ["MODEL_BASE_URL"]
            if not os.environ.get("OPENAI_API_KEY") and os.environ.get(
                "MODEL_API_KEY"
            ):
                kwargs["api_key"] = os.environ["MODEL_API_KEY"]
            self._client = openai.AsyncOpenAI(**kwargs)
        return self._client

    async def complete(self, request: dict[str, Any]) -> ModelReply:
        import openai  # noqa: PLC0415

        try:
            reply = await self._get_client().chat.completions.create(**request)
        except openai.APIStatusError as exc:
            body = ""
            if getattr(exc, "response", None) is not None:
                body = getattr(exc.response, "text", "") or ""
            raise ModelError(
                exc.status_code,
                str(exc),
                body=body,
                retry_after=_parse_retry_after(getattr(exc, "response", None)),
            ) from exc
        except openai.APIError as exc:
            raise ModelError(None, str(exc)) from exc

        choices = getattr(reply, "choices", None) or []
        if not choices:
            raise ModelError(None, "model returned empty choices")

        choice = choices[0]
        msg = choice.message
        raw = msg.model_dump(exclude_none=True)
        tool_calls = list(raw.get("tool_calls") or [])
        content = _text_from_content(raw.get("content"))
        finish_reason = str(getattr(choice, "finish_reason", "") or "")
        usage, replayed_output_tokens = _parse_usage(getattr(reply, "usage", None))
        return ModelReply(
            content=content,
            tool_calls=tool_calls,
            raw_message=raw,
            finish_reason=finish_reason,
            usage=usage,
            replayed_output_tokens=replayed_output_tokens,
        )
