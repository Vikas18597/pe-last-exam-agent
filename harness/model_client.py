"""Model client abstraction and provider-agnostic usage/cache telemetry parsing."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import json
import math
import os
import re
from typing import Any, Protocol

CONTEXT_FULL_RE = re.compile(
    r"context.{0,40}(length|limit|window|too long|exceed|overflow)"
    r"|prompt is too long"
    r"|maximum context"
    r"|token limit"
    r"|too many tokens",
    re.IGNORECASE,
)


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

    Output usage may include hidden reasoning that is not replayed as context.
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
    # Content-free notes for the episode log; only streamed replies set them.
    warnings: tuple[str, ...] = ()


class ModelError(Exception):
    """Normalized model transport or HTTP API error."""

    def __init__(
        self,
        status: int | None,
        message: str,
        body: str = "",
        retry_after: str | float | None = None,
    ):
        super().__init__(message)
        self.status = status
        self.body = body
        self.retry_after = _normalize_retry_after(retry_after)


class ModelClient(Protocol):
    async def complete(self, request: dict[str, Any]) -> ModelReply: ...

    async def complete_streamed(
        self, request: dict[str, Any], *, deadline: float | None = None
    ) -> ModelReply: ...


def _normalize_retry_after(raw: str | float | None) -> float | None:
    if raw is None:
        return None
    try:
        val = float(raw)
        return val if math.isfinite(val) and val >= 0 else None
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


def _http_status_error(exc: Any) -> ModelError:
    body = ""
    if getattr(exc, "response", None) is not None:
        body = getattr(exc.response, "text", "") or ""
    return ModelError(
        exc.status_code,
        str(exc),
        body=body,
        retry_after=exc.response.headers.get("retry-after"),
    )


def _build_reply(
    message: Any, finish_reason: str, usage: Any, *, warnings: tuple[str, ...] = ()
) -> ModelReply:
    raw = message.model_dump(exclude_none=True)
    parsed_usage, replayed_output_tokens = _parse_usage(usage)
    return ModelReply(
        content=_text_from_content(raw.get("content")),
        tool_calls=list(raw.get("tool_calls") or []),
        raw_message=raw,
        finish_reason=finish_reason,
        usage=parsed_usage,
        replayed_output_tokens=replayed_output_tokens,
        warnings=warnings,
    )


def _stream_error_status(body: Any) -> int | None:
    """Recovers the HTTP status an error event carries in its JSON body."""
    if not isinstance(body, dict):
        return None
    for key in ("code", "status", "status_code"):
        value = body.get(key)
        if isinstance(value, str) and value.isdecimal():
            value = int(value)
        if _is_token_count(value) and 400 <= value <= 599:
            return value
    return None


# In-stream error `type` or `code` values that mark a bad request (organizer's set).
_BAD_REQUEST = frozenset(
    {"invalid_request_error", "context_length_exceeded", "invalid_value", "invalid_prompt"}
)


def _stream_error(body: Any) -> ModelError:
    """Classifies an in-stream error event without repeating its text."""
    status = _stream_error_status(body)
    fields = body if isinstance(body, dict) else {}
    names = {value for value in (fields.get("type"), fields.get("code")) if isinstance(value, str)}
    if status is None and names & _BAD_REQUEST:
        status = 400
    message = fields.get("message")
    if "context_length_exceeded" in names or (
        isinstance(message, str) and CONTEXT_FULL_RE.search(message)
    ):
        return ModelError(status, "model stream reported a context overflow")
    return ModelError(status, "model stream reported an error")


# Token counts `_parse_usage` reads, by container (None is the usage object).
_USAGE_COUNTS: dict[str | None, tuple[str, ...]] = {
    None: (
        "prompt_tokens", "input_tokens", "completion_tokens", "output_tokens",
        "total_tokens", "cache_read_input_tokens", "cache_creation_input_tokens",
    ),
    "prompt_tokens_details": ("cached_tokens", "cache_creation_tokens", "cache_write_tokens"),
    "input_tokens_details": ("cached_tokens", "cache_creation_tokens"),
    "completion_tokens_details": ("reasoning_tokens",),
    "output_tokens_details": ("reasoning_tokens",),
}
_REASONING_COUNTS = frozenset(
    {"completion_tokens_details.reasoning_tokens", "output_tokens_details.reasoning_tokens"}
)


def _usage_counts(usage: dict[str, Any]) -> set[str] | None:
    """Names the token counts a usage report supplies, or None if one is malformed."""
    supplied = set()
    for container, names in _USAGE_COUNTS.items():
        part = usage if container is None else usage.get(container)
        if part is None:
            continue
        if not isinstance(part, dict):
            return None
        for name in names:
            value = part.get(name)
            if value is None:
                continue
            if not _is_token_count(value):
                return None
            supplied.add(name if container is None else f"{container}.{name}")
    return supplied


def _usage_complete(counts: set[str]) -> bool:
    return bool(counts & {"prompt_tokens", "input_tokens"}) and bool(
        counts & {"completion_tokens", "output_tokens"}
    )


# How long a finished reply waits for trailing usage or the end of the stream.
STREAM_TAIL_SEC = 5.0
# Head start on the caller's deadline, so a finished reply is never cancelled.
STREAM_RETURN_MARGIN_SEC = 0.5

# Text the API sends in fragments, joined only at their documented place. Any
# other repeated string is an opaque value (signature, id, name, vendor data)
# that joining would corrupt, so its last value wins.
_JOINED_KEYS = {
    "message": frozenset({"content", "refusal", "reasoning", "reasoning_content"}),
    "function": frozenset({"arguments"}),
}
_SIGNATURE_KEY = "thought_signature"
# What the finish reason completes; only extras such as signatures may follow it.
_FROZEN_KEYS = frozenset().union(*_JOINED_KEYS.values()) | {"role", "id", "type", "name"}


class _MalformedChunk(ValueError):
    pass


def _expect(value: Any, kind: type) -> Any:
    if value is not None and not isinstance(value, kind):
        raise _MalformedChunk()
    return value


def _without_none(fields: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in fields.items() if value is not None}


class _StreamAssembler:
    """Merges chat-completion chunks into one non-streamed message."""

    def __init__(self) -> None:
        self.finish_reason = ""
        self.usage: dict[str, Any] | None = None
        self._usage_counts: set[str] = set()
        self._usage_rejected = False
        self._message: dict[str, Any] = {}
        self._calls: list[dict[str, Any]] = []
        self._call_indexes: list[int | None] = []
        self._by_index: dict[int, int] = {}
        self._last: int | None = None
        self._replaced_signatures: list[tuple[int, int]] = []
        self._late_output = False

    def add(self, chunk: Any) -> None:
        # Validate the whole chunk first so a malformed one changes nothing.
        if not hasattr(chunk, "model_dump"):
            raise _MalformedChunk()
        data = chunk.model_dump(exclude_unset=True, warnings=False)
        usage = _expect(data.get("usage"), dict)
        choice: dict[str, Any] = {}
        for item in _expect(data.get("choices"), list) or []:
            if not isinstance(item, dict):
                raise _MalformedChunk()
            if not item.get("index"):
                choice = item
                break
        delta = dict(_expect(choice.get("delta"), dict) or {})
        finish_reason = _expect(choice.get("finish_reason"), str)
        fragments = _expect(delta.pop("tool_calls", None), list) or []
        _expect(delta.get("content"), str)
        for fragment in fragments:
            if not isinstance(fragment, dict):
                raise _MalformedChunk()
            _expect(fragment.get("index"), int)
            _expect(fragment.get("id"), str)
            function = _expect(fragment.get("function"), dict) or {}
            _expect(function.get("name"), str)
            _expect(function.get("arguments"), str)

        if usage and any(value is not None for value in usage.values()):
            self._take_usage(usage)
        self._merge(self._message, delta, "message")
        for fragment in fragments:
            self._add_call_fragment(fragment)
        if finish_reason and not self.finish_reason:
            self.finish_reason = finish_reason

    def _take_usage(self, usage: dict[str, Any]) -> None:
        # A good report is only replaced by an equally complete, valid one;
        # a malformed count is never taken as a verified zero.
        counts = _usage_counts(usage)
        if self.usage is not None and (
            counts is None
            or (_usage_complete(self._usage_counts) and not _usage_complete(counts))
            or ("total_tokens" in self._usage_counts and "total_tokens" not in counts)
            or (self._usage_counts & _REASONING_COUNTS and not counts & _REASONING_COUNTS)
        ):
            self._usage_rejected = True
        elif counts is not None:
            self.usage, self._usage_counts = usage, counts

    def message(self) -> dict[str, Any]:
        message = {"role": "assistant", **_without_none(self._message)}
        if self._calls:
            calls = self._calls
            indexes = self._call_indexes
            if None not in indexes and len(set(indexes)) == len(indexes):
                calls = [calls[i] for i in sorted(range(len(calls)), key=indexes.__getitem__)]
            message["tool_calls"] = [
                {"type": "function", **_without_none(call)} for call in calls
            ]
            # Empty text chunks around tool calls stand for "no content".
            if not message.get("content"):
                message.pop("content", None)
        return message

    def warnings(self) -> tuple[str, ...]:
        notes = []
        if self.usage is None:
            notes.append("usage unknown for this reply (not a verified zero)")
        if self._replaced_signatures:
            lengths = ",".join(f"{old}->{new}" for old, new in self._replaced_signatures)
            notes.append(
                "thought_signature changed; kept the last value "
                f"(count={len(self._replaced_signatures)} lengths={lengths})"
            )
        if self._late_output:
            notes.append("ignored output sent after the finish reason")
        if self._usage_rejected:
            notes.append("ignored a later usage report that was incomplete or malformed")
        return tuple(notes)

    def _find_call(
        self, index: int | None, call_id: str, function: dict[str, Any]
    ) -> int | None:
        position = None
        if index is None:
            if not call_id:
                position = self._last
        else:
            position = self._by_index.get(index)
            if position is not None and call_id:
                known_id = self._calls[position].get("id")
                if known_id and call_id != known_id:
                    position = None
        if position is None and call_id:
            for candidate in reversed(range(len(self._calls))):
                # The same id under another free index is a separate call.
                if self._calls[candidate].get("id") == call_id and (
                    index is None
                    or index in self._by_index
                    or self._call_indexes[candidate] is None
                ):
                    return candidate
        if position is not None and not call_id and self._another_call(position, function):
            return None
        return position

    def _another_call(self, position: int, function: dict[str, Any]) -> bool:
        """Whether an id-less fragment naming a function starts a new call."""
        name = function.get("name")
        known = (self._calls[position].get("function") or {}).get("name")
        if not name or not known:
            return False
        if name != known:
            return True
        if not (function.get("arguments") or "").strip():
            return False
        try:
            arguments = json.loads(self._calls[position]["function"].get("arguments") or "")
        except (ValueError, RecursionError):
            return False
        return isinstance(arguments, dict)

    def _add_call_fragment(self, fragment: dict[str, Any]) -> None:
        fragment = dict(fragment)
        index = fragment.pop("index", None)
        position = self._find_call(
            index, fragment.get("id") or "", fragment.get("function") or {}
        )
        if position is None:
            if self.finish_reason:
                self._late_output = True
                return
            position = len(self._calls)
            self._calls.append({})
            self._call_indexes.append(index)
        if index is not None:
            self._by_index[index] = position
            if self._call_indexes[position] is None:
                self._call_indexes[position] = index
        self._last = position
        self._merge(self._calls[position], fragment, "call")

    def _merge(
        self, target: dict[str, Any], update: dict[str, Any], level: str = "extra"
    ) -> None:
        joined = _JOINED_KEYS.get(level, frozenset())
        for key, value in update.items():
            current = target.get(key)
            child = "function" if level == "call" and key == "function" else "extra"
            if self.finish_reason and level != "extra" and key in _FROZEN_KEYS:
                self._late_output |= bool(value) and value != current
            elif current is None:
                if isinstance(value, dict):
                    target[key] = {}
                    self._merge(target[key], value, child)
                else:
                    target[key] = value
            elif value is None or value == "":
                continue
            elif key in joined and isinstance(current, str) and isinstance(value, str):
                target[key] = current + value
            elif value == current:
                continue
            elif isinstance(current, dict) and isinstance(value, dict):
                self._merge(current, value, child)
            elif isinstance(current, list) and isinstance(value, list):
                current.extend(value)
            else:
                if key == _SIGNATURE_KEY and current:
                    self._replaced_signatures.append((len(str(current)), len(str(value))))
                target[key] = value


class OpenAIModelClient:
    """Async OpenAI-compatible client talking through the PLE model proxy."""

    def __init__(self, *, max_retries: int = 0, timeout: float = 1800.0):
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
            raise _http_status_error(exc) from exc
        except openai.APIError as exc:
            raise ModelError(None, str(exc)) from exc

        choices = getattr(reply, "choices", None) or []
        if not choices:
            raise ModelError(None, "model returned empty choices")

        choice = choices[0]
        return _build_reply(
            choice.message,
            str(getattr(choice, "finish_reason", "") or ""),
            getattr(reply, "usage", None),
        )

    async def complete_streamed(
        self, request: dict[str, Any], *, deadline: float | None = None
    ) -> ModelReply:
        """Streams one completion and returns the same reply `complete` would.

        `deadline` is the event-loop time at which the caller gives up. It only
        shortens the wait for trailing usage once the reply has finished; the
        caller still owns cancelling a stream that never finishes.
        """
        import openai  # noqa: PLC0415
        from openai.types.chat import ChatCompletionMessage  # noqa: PLC0415

        loop = asyncio.get_running_loop()
        assembler = _StreamAssembler()
        stream: Any = None
        try:
            stream = await self._get_client().chat.completions.create(
                **request, stream=True, stream_options={"include_usage": True}
            )
            async with asyncio.timeout_at(None) as tail:
                async for chunk in stream:
                    finished_before = bool(assembler.finish_reason)
                    assembler.add(chunk)
                    if assembler.finish_reason and not finished_before:
                        limit = loop.time() + STREAM_TAIL_SEC
                        if deadline is not None:
                            limit = min(limit, deadline - STREAM_RETURN_MARGIN_SEC)
                        tail.reschedule(limit)
        except openai.APIStatusError as exc:
            raise _http_status_error(exc) from exc
        except (openai.APIError, ValueError, TimeoutError) as exc:
            if stream is None:
                if isinstance(exc, openai.APIError):
                    raise ModelError(None, str(exc)) from exc
                raise
            # Once finished, the reply stands however its stream ends.
            if not assembler.finish_reason:
                if isinstance(exc, openai.APIError):
                    raise _stream_error(exc.body) from None
                raise ModelError(None, "malformed model stream chunk") from None
        finally:
            if stream is not None:
                try:
                    await stream.close()
                except Exception:
                    pass

        if not assembler.finish_reason:
            raise ModelError(None, "model stream ended before a finish reason")
        return _build_reply(
            ChatCompletionMessage.construct(**assembler.message()),
            assembler.finish_reason,
            assembler.usage,
            warnings=assembler.warnings(),
        )
