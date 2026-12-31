"""Stage-2 agent loop for a single evaluator task.

See ``docs/competition-notes.md`` (The harness interface) for the frozen
control and opt-in runtime contract.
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
from harness.context_elision import (
    ElisionState,
    elide_messages_in_place,
    message_char_length,
    proactive_stage_for,
)
from harness.gate_bridge import (
    PreExitGateBridge,
    verify_pre_exit_gate_hash,
)
from harness.model_client import ModelClient, ModelError, ModelReply, Usage
from harness.model_rules import build_request, cache_mode_for
from harness.tools import ToolRunner
import taskbridge

SYSTEM_PROMPT_PATH = (
    Path(__file__).resolve().parent / "prompts" / "system_baseline.txt"
)
SYSTEM_PROMPT_SHA256 = (
    "7e302627d5d6ec264bac7d48ddc164a72194be84e179494fd1820940d5faedae"
)

RETRY_WAITS = (2.0, 4.0, 8.0, 16.0, 32.0, 60.0)
MAX_RETRY_WAIT_SEC = 60.0
RETRY_SAFETY_MARGIN_SEC = 5.0
WRAP_UP_MIN_RETRY_WINDOW_SEC = 15.0
CONTEXT_FULL_RE = re.compile(
    r"context.{0,40}(length|limit|window|too long|exceed|overflow)"
    r"|prompt is too long"
    r"|maximum context"
    r"|token limit"
    r"|too many tokens"
    r"|exceeds the available context size"
    r"|exceed_context_size_error",
    re.IGNORECASE,
)
TIME_PACING_NOTE = (
    "Time pacing notice: approximately 20% of the episode wall-time budget "
    "remains. Prioritize finishing and verifying your final deliverables "
    "over starting new exploration."
)
WRAP_UP_NOTE = (
    "Time is almost up. Stop calling tools and write your concise final "
    "summary of every deliverable, its absolute path, and the key results."
)
MAX_CUT_RETRIES = 2
_CUT_CALLS_DISCARDED = (
    "Your last reply hit the output limit and was discarded. No tool ran."
)
CUT_NOTES = {
    "tool_calls": _CUT_CALLS_DISCARDED
    + " Write large files in smaller parts, and send only complete tool calls.",
    "text": (
        "Your last reply hit the output limit. Continue exactly where it "
        "stopped, without repeating anything."
    ),
    "hidden_reasoning": (
        "Your last reply hit the output limit before any visible output. Give a "
        "concise, complete answer or make a smaller set of tool calls."
    ),
}
CUT_WRAP_UP_NOTES = {
    "tool_calls": _CUT_CALLS_DISCARDED
    + " Tools are now off. Write a concise, complete final summary as text.",
    "text": (
        "Your last reply hit the output limit. Continue exactly where it "
        "stopped, without repeating anything, and finish in a few sentences. "
        "Do not call tools."
    ),
    "hidden_reasoning": (
        "Your last reply hit the output limit before any visible output. Write a "
        "concise, complete final summary now. Do not call tools."
    ),
}


class _WrapUpRetryLimit(asyncio.TimeoutError):
    pass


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
    ):
        self.session = session
        self.client = client
        self.settings = settings
        self.system_prompt = load_system_prompt()
        self._elision = ElisionState() if settings.enable_overflow_elision else None
        self.tools = ToolRunner(
            session,
            exec_timeout_sec=settings.exec_timeout_sec,
            enable_surgical_tools=settings.enable_surgical_tools,
            written_paths=self._elision.written_paths if self._elision else None,
            wrap_up_sec=settings.wrap_up_sec,
        )
        self.gate_bridge = (
            PreExitGateBridge() if gate_bridge is None else gate_bridge
        )
        self.usage = Usage()
        self.turns = 0
        self.last_text = ""
        self._episode_budget_sec: float | None = None
        self._time_pacing_noticed: bool = False
        self._last_turn_input_tokens: int = 0
        self._last_turn_output_tokens: int = 0
        self._chars_at_last_reply: int = 0
        self._wrap_up_forced: bool = False
        self._wrap_up_retry: tuple[ModelError, float | None, float] | None = None

    def _in_wrap_up(self) -> bool:
        if self._wrap_up_forced:
            return True
        left = self.session.time_left()
        return left is not None and left <= self.settings.wrap_up_sec

    def _retry_budget(self, left: float | None, wrap_up: bool) -> float | None:
        if left is None:
            return None
        reserve = (
            WRAP_UP_MIN_RETRY_WINDOW_SEC
            if wrap_up
            else self.settings.wrap_up_sec + RETRY_SAFETY_MARGIN_SEC
        )
        return left - reserve

    @staticmethod
    def _retry_window_closed(budget: float | None, wrap_up: bool) -> bool:
        if budget is None:
            return False
        return budget < 0 if wrap_up else budget <= 0

    def _estimate_context_tokens(self, messages: list[dict[str, Any]]) -> int:
        chars = message_char_length(messages)
        char_est = chars // 4
        if self._last_turn_input_tokens <= 0:
            return char_est
        delta_chars = chars - self._chars_at_last_reply
        observed_est = max(
            0,
            self._last_turn_input_tokens
            + self._last_turn_output_tokens
            + (delta_chars // 4),
        )
        return max(char_est, observed_est)

    async def run(self) -> str:
        cache_mode = cache_mode_for(self.settings.model)
        await self.session.log(
            f"harness start: model={self.settings.model} "
            f"effort={self.settings.effort} cache_mode={cache_mode}"
        )
        if self.settings.enable_time_pacing:
            initial_left = self.session.time_left()
            if (
                initial_left is not None
                and initial_left > self.settings.wrap_up_sec
            ):
                self._episode_budget_sec = float(initial_left)
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": self.system_prompt},
            {"role": "user", "content": self.session.instruction},
        ]
        try:
            input_snapshot = await self.gate_bridge.snapshot(self.session)

            final = await self._work(messages)

            if not self.session.cancelled.is_set() and not self._in_wrap_up():
                gate_ok, findings, repair_prompt, meta = (
                    await self.gate_bridge.inspect(
                        self.session,
                        input_snapshot,
                        final,
                        gate_turns_used=0,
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
                if meta.get("gate_error"):
                    error_type = str(meta["gate_error"]).split(":", 1)[0]
                    await self.session.log(
                        f"pre_exit_gate: gate_error={error_type}"
                    )
                elif meta.get("skipped"):
                    await self.session.log(
                        f"pre_exit_gate: skipped={meta['skipped']}"
                    )
                else:
                    await self.session.log(
                        f"pre_exit_gate: ok={gate_ok} checked={checked_count} "
                        f"findings={len(findings)} "
                        f"codes={','.join(codes) or 'none'}"
                    )
                if not gate_ok and repair_prompt:
                    messages.append({"role": "user", "content": repair_prompt})
                    final = await self._work(messages, require_final=True)

            return final or self.last_text
        except ModelError as exc:
            self.session.final_message = ""
            await self.session.log(f"harness failed: {exc}")
            raise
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

    def _append_reply(self, messages: list[dict[str, Any]], reply: ModelReply) -> None:
        messages.append(reply.raw_message)
        if self._elision is not None:
            self._last_turn_input_tokens = reply.usage.input_tokens
            self._last_turn_output_tokens = (
                reply.replayed_output_tokens
                if reply.replayed_output_tokens is not None
                else reply.usage.output_tokens
            )
            self._chars_at_last_reply = message_char_length(messages)

    async def _work(
        self,
        messages: list[dict[str, Any]],
        *,
        require_final: bool = False,
    ) -> str:
        wrap_up_prompted = False
        cuts = 0
        wrap_up_retry_spent = False
        wrap_up_api_retries = (0, 0)
        pieces: list[str] = []
        while True:
            if self.session.cancelled.is_set():
                raise taskbridge.Cancelled()
            wrap_up = self._in_wrap_up()
            if wrap_up and not wrap_up_prompted:
                messages.append({"role": "user", "content": WRAP_UP_NOTE})
                wrap_up_prompted = True
                await self.session.log(
                    f"wrap_up_started: reason={'forced' if self._wrap_up_forced else 'time'}"
                )
                # The note asks for a whole new summary, not a continuation.
                pieces.clear()

            try:
                reply, retry_counts = await self._call_with_recovery(
                    messages, wrap_up=wrap_up, retry_counts=wrap_up_api_retries
                )
                if wrap_up:
                    wrap_up_api_retries = retry_counts
            except asyncio.TimeoutError as exc:
                if not wrap_up:
                    self._wrap_up_forced = True
                    continue
                reason = "count" if isinstance(exc, _WrapUpRetryLimit) else "deadline"
                await self.session.log(f"wrap_up_exhausted: reason={reason}")
                if require_final or not self.last_text.strip():
                    detail = "after wrap-up retry limit" if reason == "count" else "before deadline"
                    raise ModelError(None, f"no final model output {detail}") from None
                # Deliberate: an error outcome would drop the final message graders read.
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
            if (reply.content or "").strip():
                await self.session.log(f"text of turn {self.turns}: {reply.content}")

            if reply.finish_reason == "length":
                cuts += 1
                if reply.tool_calls:
                    case = "tool_calls"
                elif (reply.content or "").strip():
                    case = "text"
                else:
                    case = "hidden_reasoning"
                await self.session.log(f"output_limit_cut: case={case} consecutive={cuts}")
                left = self.session.time_left()
                if not wrap_up or (
                    not self._wrap_up_forced
                    and not wrap_up_retry_spent
                    and (left is None or left > 0)
                ):
                    if case == "text":
                        self._append_reply(messages, reply)
                        pieces.append(reply.content)
                    else:
                        pieces.clear()
                    note: str | None
                    if wrap_up:
                        wrap_up_retry_spent = True
                        note = CUT_WRAP_UP_NOTES[case]
                    elif cuts > MAX_CUT_RETRIES:
                        self._wrap_up_forced = True
                        # WRAP_UP_NOTE follows and already asks for the summary.
                        note = _CUT_CALLS_DISCARDED if case == "tool_calls" else None
                    else:
                        note = CUT_NOTES[case]
                    if note is not None:
                        messages.append({"role": "user", "content": note})
                    continue

            expected_finish = "tool_calls" if reply.tool_calls else "stop"
            if reply.finish_reason != expected_finish or (
                wrap_up and reply.tool_calls and (require_final or pieces)
            ):
                raise ModelError(
                    None,
                    "incomplete model output "
                    f"(finish_reason={reply.finish_reason!r})",
                )

            cuts = 0
            self._append_reply(messages, reply)

            if not reply.tool_calls or wrap_up:
                final_text = reply.content or ""
                if not final_text.strip():
                    raise ModelError(None, "empty final model output")
                final_text = "".join(pieces) + final_text
                self.last_text = final_text
                self.session.final_message = final_text
                return final_text

            # After a cut, this text is only the tail of a longer message.
            if not pieces and reply.content and reply.content.strip():
                self.last_text = reply.content
                self.session.final_message = reply.content
            pieces.clear()

            written_before = len(self._elision.written_paths) if self._elision else 0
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
            if self._elision and len(self._elision.written_paths) != written_before:
                self._elision.refresh_known_files(messages)

    async def _call_with_recovery(
        self, messages: list[dict[str, Any]], *, wrap_up: bool, retry_counts: tuple[int, int]
    ) -> tuple[ModelReply, tuple[int, int]]:
        retry_count, dispatched_retries = retry_counts
        retry_error: ModelError | None = None
        waited = 0.0
        not_before_left: float | None = None
        applied_stage = 0
        first_attempt = True
        elision = self._elision

        if wrap_up and self._wrap_up_retry is not None:
            retry_error, not_before_left, waited = self._wrap_up_retry
            self._wrap_up_retry = None
            left = self.session.time_left()
            if left is not None and not_before_left is not None:
                wait = min(left - not_before_left, left - WRAP_UP_MIN_RETRY_WINDOW_SEC)
                if wait > 0:
                    await _sleep_cancelable(self.session, wait)
                    waited += wait

        while True:
            if (
                not wrap_up
                and not self._time_pacing_noticed
                and self._episode_budget_sec is not None
            ):
                left = self.session.time_left()
                if (
                    left is not None
                    and self.settings.wrap_up_sec < left <= 0.20 * self._episode_budget_sec
                ):
                    messages.append({"role": "user", "content": TIME_PACING_NOTE})
                    self._time_pacing_noticed = True
                    await self.session.log(f"time_pacing: noticed remaining_sec={left:.1f}")

            if first_attempt and elision is not None:
                applied_stage = proactive_stage_for(
                    self._estimate_context_tokens(messages),
                    self.settings.context_budget_tokens,
                )
                if applied_stage:
                    res = elide_messages_in_place(
                        messages, stage=applied_stage, state=elision
                    )
                    if res.freed_chars > 0:
                        await self.session.log(
                            f"context_elision: stage={applied_stage} freed_chars={res.freed_chars}"
                        )
            first_attempt = False
            request = build_request(
                self.settings.model,
                messages,
                self.tools.schemas(),
                effort=self.settings.effort,
                wrap_up=wrap_up,
                max_output_tokens=self.settings.max_output_tokens,
            )
            left = self.session.time_left()
            retry_log = None
            if retry_error is not None:
                status = retry_error.status
                if self._retry_window_closed(self._retry_budget(left, wrap_up), wrap_up):
                    if status == 400:
                        raise retry_error from None
                    if not wrap_up:
                        self._wrap_up_retry = retry_error, not_before_left, waited
                        await self.session.log(
                            f"model error (status={status}): retry budget exhausted"
                        )
                    raise asyncio.TimeoutError() from retry_error
                dispatched_retries += 1
                # A 400 only gets here as an elision replay, already logged as context_elision.
                if status != 400:
                    retry_log = (
                        f"transient model error (status={status}); "
                        f"retrying in {waited:.1f}s (attempt={dispatched_retries})"
                    )
            try:
                reply = await self._call_cancelable(
                    request, wrap_up=wrap_up, left=left, retry_log=retry_log
                )
                return reply, (retry_count, dispatched_retries)
            except asyncio.TimeoutError:
                if retry_error is not None and retry_error.status == 400:
                    raise retry_error from None
                raise
            except ModelError as exc:
                status = exc.status
                retry_error = exc
                not_before_left = None
                waited = 0.0
                if status == 400:
                    detail = f"{exc} {exc.body}"
                    if CONTEXT_FULL_RE.search(detail):
                        if elision is None:
                            raise ModelError(
                                400,
                                "model context overflow; stopping without rewriting history",
                            ) from None
                        recovered = False
                        while applied_stage < 3:
                            applied_stage += 1
                            res = elide_messages_in_place(
                                messages, stage=applied_stage, state=elision
                            )
                            if res.freed_chars > 0:
                                await self.session.log(
                                    f"context_elision: stage={applied_stage} "
                                    f"freed_chars={res.freed_chars}"
                                )
                                recovered = True
                                break
                        if recovered:
                            retry_error = ModelError(
                                400, "model context overflow; replay stopped at deadline"
                            )
                            continue
                        raise ModelError(
                            400,
                            "model context overflow; unrecoverable after stage 3 elision",
                        ) from None
                    await self.session.log(
                        f"non-retryable model error (status=400): {str(exc)[:200]}"
                    )
                    raise

                retryable = (
                    status is None
                    or status in (408, 409, 429)
                    or 500 <= status < 600
                )
                if not retryable:
                    await self.session.log(
                        f"model error (status={status}): stopping after retries"
                    )
                    raise

                retry_after = exc.retry_after
                left = self.session.time_left()
                budget = self._retry_budget(left, wrap_up)
                if wrap_up and budget is not None:
                    if budget <= 0:
                        raise asyncio.TimeoutError() from exc
                    if retry_count >= len(RETRY_WAITS):
                        raise _WrapUpRetryLimit() from exc
                if left is None and retry_count >= len(RETRY_WAITS):
                    await self.session.log(f"model error (status={status}): stopping after retries")
                    raise

                if left is not None and retry_after is not None:
                    not_before_left = left - min(retry_after, MAX_RETRY_WAIT_SEC)
                backoff = RETRY_WAITS[min(retry_count, len(RETRY_WAITS) - 1)]
                wait = min(max(backoff, retry_after or 0.0), MAX_RETRY_WAIT_SEC)
                if budget is not None:
                    wait = min(wait, budget)
                if wait > 0:
                    await _sleep_cancelable(self.session, wait)
                    waited = wait
                retry_count += 1

    async def _call_cancelable(
        self, request: dict[str, Any], *, wrap_up: bool, left: float | None,
        retry_log: str | None = None,
    ) -> ModelReply:
        if self.session.cancelled.is_set():
            raise taskbridge.Cancelled()

        if left is None:
            timeout: float | None = None
        elif wrap_up:
            if left <= 0:
                raise asyncio.TimeoutError()
            timeout = left
        else:
            budget = left - self.settings.wrap_up_sec
            if budget <= 0:
                raise asyncio.TimeoutError()
            timeout = budget

        loop = asyncio.get_running_loop()
        deadline = None if timeout is None else loop.time() + timeout

        call_task = asyncio.create_task(self.client.complete(request))
        log_task = (
            asyncio.create_task(self.session.log(retry_log))
            if retry_log is not None else None
        )
        cancel_task = asyncio.create_task(self.session.cancelled.wait())
        try:
            done, _ = await asyncio.wait(
                {call_task, cancel_task},
                timeout=None if deadline is None else deadline - loop.time(),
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
            if log_task is not None:
                log_task.cancel()
                await asyncio.gather(log_task, return_exceptions=True)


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
