"""Wave 11 RETAIN_HYDROGEN Stage-2 agent loop.

Preserves a byte-identical cacheable prompt prefix across turns:
- Static frozen `system_baseline.txt`
- Deterministic immutable tool schema list (`ToolRunner.schemas()`)
- Strictly append-only conversation history (no rotating timestamps or
  in-place mutations during normal solving)
- Bounded read-only `pre_exit_gate.py` completion check (at most 1 repair pass)
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import hashlib
from pathlib import Path
import re
from typing import Any

from harness import VENDOR_DIR  # noqa: F401
from harness.config import Settings
from harness.gate_bridge import PreExitGateBridge, verify_pre_exit_gate_hash
from harness.model_client import ModelClient, ModelError, ModelReply, Usage
from harness.model_rules import build_request, cache_mode_for, fingerprint
from harness.tools import ToolRunner
import taskbridge

SYSTEM_PROMPT_PATH = (
    Path(__file__).resolve().parent / "prompts" / "system_baseline.txt"
)
SYSTEM_PROMPT_SHA256 = (
    "7e302627d5d6ec264bac7d48ddc164a72194be84e179494fd1820940d5faedae"
)

RETRY_WAITS = (2.0, 4.0, 8.0, 16.0, 32.0, 60.0)
CONTEXT_FULL_RE = re.compile(
    r"context.{0,40}(length|limit|window|too long|exceed)"
    r"|prompt is too long"
    r"|maximum context"
    r"|token limit"
    r"|too many tokens",
    re.IGNORECASE,
)
CUT_KEEP = 600
WRAP_UP_NOTE = (
    "Time is almost up. Stop calling tools and write your concise final "
    "summary of every deliverable, its absolute path, and the key results."
)


def load_system_prompt() -> str:
    """Loads the frozen Wave 11 system prompt and verifies its SHA-256."""
    data = SYSTEM_PROMPT_PATH.read_bytes()
    actual = hashlib.sha256(data).hexdigest()
    if actual != SYSTEM_PROMPT_SHA256:
        raise RuntimeError(
            f"system_baseline.txt SHA-256 mismatch: {actual} != {SYSTEM_PROMPT_SHA256}"
        )
    return data.decode("utf-8")


def verify_frozen_artifacts() -> tuple[str, bytes]:
    """Fail-fast startup verification of frozen Wave 11 prompt and gate files."""
    return load_system_prompt(), verify_pre_exit_gate_hash()


def _shorten_oldest_tools(messages: list[dict[str, Any]]) -> int:
    """Emergency context-full recovery: trims the older half of long tool outputs."""
    long_indices = [
        idx
        for idx, msg in enumerate(messages)
        if msg.get("role") == "tool"
        and isinstance(msg.get("content"), str)
        and len(msg["content"]) > 2 * CUT_KEEP
    ]
    if not long_indices:
        return 0
    to_cut = long_indices[: max(1, len(long_indices) // 2)]
    for idx in to_cut:
        text = messages[idx]["content"]
        messages[idx] = {
            **messages[idx],
            "content": (
                f"{text[:CUT_KEEP]}\n"
                "[... cut to fit context; re-run the tool if needed ...]\n"
                f"{text[-CUT_KEEP:]}"
            ),
        }
    return len(to_cut)


async def _sleep_cancelable(session: Any, seconds: float) -> None:
    if seconds <= 0:
        return
    try:
        await asyncio.wait_for(session.cancelled.wait(), timeout=seconds)
    except asyncio.TimeoutError:
        return
    raise taskbridge.Cancelled()


class Agent:
    """Runs one PLE task session to completion."""

    def __init__(
        self,
        session: Any,
        client: ModelClient,
        settings: Settings,
        *,
        gate_bridge: PreExitGateBridge | None = None,
        system_prompt: str | None = None,
    ):
        self.session = session
        self.client = client
        self.settings = settings
        self.system_prompt = (
            load_system_prompt() if system_prompt is None else system_prompt
        )
        self.tools = ToolRunner(session, exec_timeout_sec=settings.exec_timeout_sec)
        self.gate_bridge = gate_bridge
        if self.gate_bridge is None and settings.pre_exit_gate:
            self.gate_bridge = PreExitGateBridge()
        self.usage = Usage()
        self.turns = 0
        self.last_text = ""

    def _in_wrap_up(self) -> bool:
        left = self.session.time_left()
        return left is not None and left <= self.settings.wrap_up_sec

    async def run(self) -> str:
        cache_mode = cache_mode_for(
            self.settings.model, self.settings.prompt_cache_control
        )
        await self.session.log(
            f"harness start: model={self.settings.model} "
            f"effort={self.settings.effort} cache_mode={cache_mode} "
            f"pre_exit_gate={self.settings.pre_exit_gate}"
        )
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": self.system_prompt},
            {"role": "user", "content": self.session.instruction},
        ]
        try:
            input_snapshot: dict[str, Any] = {}
            if self.settings.pre_exit_gate and self.gate_bridge is not None:
                input_snapshot = await self.gate_bridge.snapshot(self.session)

            final = await self._work(messages)

            if (
                self.settings.pre_exit_gate
                and self.gate_bridge is not None
                and not self.session.cancelled.is_set()
                and not self._in_wrap_up()
            ):
                gate_ok, findings, repair_prompt, meta = (
                    await self.gate_bridge.inspect(
                        self.session,
                        input_snapshot,
                        final,
                        gate_turns_used=0,
                        mode=self.settings.pre_exit_gate_mode,
                    )
                )
                codes = sorted(
                    {
                        str(f).split(":", 1)[0].strip()
                        for f in findings
                        if str(f).strip()
                    }
                )
                checked_count = len(meta.get("checked_files") or [])
                await self.session.log(
                    "pre_exit_gate: "
                    f"ok={gate_ok} mode={self.settings.pre_exit_gate_mode} "
                    f"checked={checked_count} "
                    f"findings={len(findings)} "
                    f"codes={','.join(codes) or 'none'}"
                )
                if not gate_ok and repair_prompt:
                    messages.append({"role": "user", "content": repair_prompt})
                    final = await self._work(messages)

            return final or self.last_text
        except taskbridge.Cancelled:
            await self.session.log("harness cancelled; returning latest summary")
            return self.last_text
        finally:
            await self.session.log(
                f"harness summary: turns={self.turns} "
                f"in={self.usage.input_tokens} out={self.usage.output_tokens} "
                f"cache_read={self.usage.cache_read_tokens} "
                f"cache_write={self.usage.cache_write_tokens} "
                f"cache_hit_rate={self.usage.cache_hit_rate:.3f}"
            )

    async def _work(self, messages: list[dict[str, Any]]) -> str:
        wrap_up_prompted = False
        forced_wrap_up = False
        while True:
            if self.session.cancelled.is_set():
                raise taskbridge.Cancelled()
            if (
                self.settings.max_turns is not None
                and self.turns >= self.settings.max_turns
            ):
                return self.last_text

            wrap_up = forced_wrap_up or self._in_wrap_up()
            if wrap_up and not wrap_up_prompted:
                messages.append({"role": "user", "content": WRAP_UP_NOTE})
                wrap_up_prompted = True

            try:
                reply = await self._call_with_recovery(messages, wrap_up=wrap_up)
            except asyncio.TimeoutError:
                if not wrap_up:
                    forced_wrap_up = True
                    continue
                return self.last_text
            if reply is None:
                return self.last_text

            self.turns += 1
            self.usage.add(reply.usage)
            await self.session.usage(
                self.settings.model,
                reply.usage.input_tokens,
                reply.usage.output_tokens,
                reply.usage.cache_read_tokens,
            )
            await self.session.log(
                f"turn {self.turns}: in={reply.usage.input_tokens} "
                f"out={reply.usage.output_tokens} "
                f"cache_read={reply.usage.cache_read_tokens} "
                f"cache_write={reply.usage.cache_write_tokens} "
                f"hit={reply.usage.cache_hit_rate:.3f} "
                f"tool_calls={len(reply.tool_calls)}"
            )

            if reply.content:
                self.last_text = reply.content
                self.session.final_message = reply.content

            if not reply.tool_calls or wrap_up:
                if reply.content or reply.tool_calls:
                    messages.append(reply.raw_message)
                return self.last_text

            messages.append(reply.raw_message)
            results = await self.tools.run_turn(reply.tool_calls)
            for call, output in zip(reply.tool_calls, results):
                call_id = str(call.get("id") or "")
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call_id,
                        "content": output,
                    }
                )

    async def _call_with_recovery(
        self, messages: list[dict[str, Any]], *, wrap_up: bool
    ) -> ModelReply | None:
        waits = iter(RETRY_WAITS)
        last_400_fp: str | None = None

        while True:
            request = build_request(
                self.settings.model,
                messages,
                self.tools.schemas(),
                effort=self.settings.effort,
                wrap_up=wrap_up,
                max_output_tokens=self.settings.max_output_tokens,
                cache_policy=self.settings.prompt_cache_control,
            )
            fp = fingerprint(request)
            if last_400_fp is not None and fp == last_400_fp:
                await self.session.log("model 400: request unchanged, stopping")
                return None

            try:
                return await self._call_cancelable(request, wrap_up=wrap_up)
            except ModelError as exc:
                status = exc.status
                if status == 400:
                    last_400_fp = fp
                    detail = f"{exc} {exc.body}"
                    if CONTEXT_FULL_RE.search(detail):
                        cut = _shorten_oldest_tools(messages)
                        if cut > 0:
                            await self.session.log(
                                f"context full (400): shortened {cut} old tool results"
                            )
                            continue
                    await self.session.log(
                        f"non-retryable model error (status=400): {str(exc)[:200]}"
                    )
                    return None

                retryable = (
                    status is None
                    or status in (408, 409, 429)
                    or status >= 500
                )
                wait = next(waits, None)
                if not retryable or wait is None:
                    await self.session.log(
                        f"model error (status={status}): stopping after retries"
                    )
                    return None

                if exc.retry_after is not None:
                    wait = min(max(wait, exc.retry_after), 60.0)
                left = self.session.time_left()
                if left is not None and left > self.settings.wrap_up_sec:
                    wait = min(wait, max(0.5, left - self.settings.wrap_up_sec))
                await self.session.log(
                    f"transient model error (status={status}); retrying in {wait:.1f}s"
                )
                await _sleep_cancelable(self.session, wait)

    async def _call_cancelable(
        self, request: dict[str, Any], *, wrap_up: bool
    ) -> ModelReply:
        if self.session.cancelled.is_set():
            raise taskbridge.Cancelled()

        call_task = asyncio.create_task(self.client.complete(request))
        cancel_task = asyncio.create_task(self.session.cancelled.wait())
        left = self.session.time_left()
        timeout = (
            None
            if left is None or wrap_up
            else max(1.0, left - self.settings.wrap_up_sec)
        )
        try:
            done, _ = await asyncio.wait(
                {call_task, cancel_task},
                timeout=timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if not done:
                call_task.cancel()
                raise asyncio.TimeoutError()
            if cancel_task in done and not call_task.done():
                call_task.cancel()
                raise taskbridge.Cancelled()
            return call_task.result()
        finally:
            cancel_task.cancel()
            if not call_task.done():
                call_task.cancel()
                call_task.add_done_callback(
                    lambda t: None if t.cancelled() else t.exception()
                )


def make_handler(
    client: ModelClient,
    settings: Settings,
    *,
    gate_bridge: PreExitGateBridge | None = None,
) -> Callable[[Any], Awaitable[str]]:
    """Builds the `taskbridge.run(handler)` callback."""

    async def handle(session: Any) -> str:
        agent = Agent(session, client, settings, gate_bridge=gate_bridge)
        return await agent.run()

    return handle
