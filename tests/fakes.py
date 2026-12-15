"""Scripted offline model client and reply helpers for unit tests."""

from __future__ import annotations

import asyncio
import copy
import json
from typing import Any, Callable

from harness.model_client import ModelReply, Usage


def make_tool_reply(
    calls: list[tuple[str, str, dict[str, Any]]],
    *,
    content: str = "",
    usage: Usage | None = None,
    extra: dict[str, Any] | None = None,
) -> ModelReply:
    tool_calls = [
        {
            "id": call_id,
            "type": "function",
            "function": {
                "name": name,
                "arguments": json.dumps(args),
            },
        }
        for call_id, name, args in calls
    ]
    raw: dict[str, Any] = {
        "role": "assistant",
        "content": content or None,
        "tool_calls": tool_calls,
    }
    if extra:
        raw.update(copy.deepcopy(extra))
    return ModelReply(
        content=content,
        tool_calls=tool_calls,
        raw_message=raw,
        finish_reason="tool_calls",
        usage=usage or Usage(input_tokens=1000, output_tokens=100, cache_read_tokens=0),
    )


def make_text_reply(
    content: str,
    *,
    usage: Usage | None = None,
    extra: dict[str, Any] | None = None,
) -> ModelReply:
    raw: dict[str, Any] = {"role": "assistant", "content": content}
    if extra:
        raw.update(copy.deepcopy(extra))
    return ModelReply(
        content=content,
        tool_calls=[],
        raw_message=raw,
        finish_reason="stop",
        usage=usage or Usage(input_tokens=1200, output_tokens=80, cache_read_tokens=900),
    )


class ScriptedModelClient:
    """Replays scripted replies/exceptions and snapshots every outgoing request."""

    def __init__(
        self,
        steps: list[ModelReply | Exception | Callable[[dict[str, Any]], Any]],
    ):
        self._steps = list(steps)
        self.requests: list[dict[str, Any]] = []

    async def complete(self, request: dict[str, Any]) -> ModelReply:
        self.requests.append(copy.deepcopy(request))
        if not self._steps:
            raise AssertionError(
                f"ScriptedModelClient exhausted after {len(self.requests)} request(s)"
            )
        step = self._steps.pop(0)
        if callable(step):
            result = step(copy.deepcopy(request))
            if asyncio.iscoroutine(result):
                return await result
            return result
        if isinstance(step, Exception):
            raise step
        return step
