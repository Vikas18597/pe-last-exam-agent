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
from harness import d_evg
from harness.config import Settings
from harness.context_elision import (
    ElisionState,
    elide_messages_in_place,
    message_char_length,
    proactive_stage_for,
)
from harness.gate_bridge import (
    PreExitGateBridge,
    _roots_for,
    verify_pre_exit_gate_hash,
)
from harness.model_client import ModelClient, ModelError, ModelReply, Usage
from harness.model_rules import build_request, cache_mode_for
from harness.snapshot import rollback_via_session, snapshot_via_session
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
    r"context.{0,40}(length|limit|window|too long|exceed|overflow)"
    r"|prompt is too long"
    r"|maximum context"
    r"|token limit"
    r"|too many tokens",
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

    def _in_wrap_up(self) -> bool:
        left = self.session.time_left()
        return left is not None and left <= self.settings.wrap_up_sec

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
                if self.settings.enable_d_evg:
                    final = await self._run_d_evg(messages, input_snapshot, final)
                else:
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
                        final = await self._work(messages)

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

    async def _run_d_evg(
        self,
        messages: list[dict[str, Any]],
        input_snapshot: dict[str, Any] | None,
        final: str,
    ) -> str:
        """Runs shared D-EVG with pre-repair snapshot, 1 bounded repair turn, and rollback."""
        d_evg_turns_used = 0
        before = await self.gate_bridge.inspect_d_evg(
            self.session, input_snapshot, final
        )
        if before.get("gate_error"):
            error_type = str(before["gate_error"]).split(":", 1)[0]
            await self.session.log(f"d_evg: gate_error={error_type} rollback=false")
            return final
        if before.get("skipped"):
            await self.session.log(
                f"d_evg: skipped={before['skipped']} rollback=false"
            )
            return final

        findings = list(before.get("findings") or [])
        checked_files = list(before.get("checked_files") or [])
        workspace_files = list(before.get("workspace_files") or [])
        codes = sorted(
            {str(f).split(":", 1)[0].strip() for f in findings if str(f).strip()}
        )
        await self.session.log(
            f"d_evg: ok={not findings} checked={len(checked_files)} "
            f"findings={len(findings)} codes={','.join(codes) or 'none'}"
        )
        if (
            not findings
            or d_evg_turns_used >= d_evg.MAX_D_EVG_TURNS
            or self.session.cancelled.is_set()
            or self._in_wrap_up()
        ):
            return final

        roots = list(_roots_for(getattr(self.session, "workdir", None)))
        snap = await snapshot_via_session(
            self.session,
            checked_files,
            allowed_roots=roots,
            pre_repair_inventory=workspace_files,
        )
        if not snap.get("ok"):
            await self.session.log(
                f"d_evg: snapshot_failed={snap.get('error')} "
                "repair_skipped=true rollback=false"
            )
            return final

        pre_repair_final = final
        pre_repair_last_text = self.last_text
        pre_repair_session_final = self.session.final_message
        d_evg_turns_used += 1

        repair_prompt = d_evg.build_d_evg_repair_prompt(findings)
        messages.append({"role": "user", "content": repair_prompt})

        repair_error: Exception | None = None
        repaired_final = ""
        try:
            repaired_final = await self._work(messages)
        except (taskbridge.Cancelled, asyncio.CancelledError):
            raise
        except Exception as exc:  # pylint: disable=broad-exception-caught
            repair_error = exc

        after = await self.gate_bridge.inspect_d_evg(
            self.session, input_snapshot, repaired_final or pre_repair_final
        )
        if repair_error is not None:
            verdict = {
                "accepted": False,
                "should_rollback": True,
                "reason": f"repair_error:{type(repair_error).__name__}",
                "before_findings_count": int(
                    before.get("total_findings", len(findings))
                ),
                "after_findings_count": int(
                    after.get("total_findings", len(after.get("findings") or []))
                ),
            }
        else:
            verdict = d_evg.compare_repair_outcome(before, after)

        if verdict["should_rollback"]:
            post_paths = sorted(
                set(after.get("workspace_files") or [])
                | set(after.get("checked_files") or [])
            )
            if not post_paths and after.get("gate_error"):
                try:
                    post_paths = await self.gate_bridge.list_workspace_files(
                        self.session
                    )
                except (taskbridge.Cancelled, asyncio.CancelledError):
                    raise
                except Exception:  # pylint: disable=broad-exception-caught
                    post_paths = []
            rb = await rollback_via_session(
                self.session, snap, post_paths, allowed_roots=roots
            )
            self.last_text = pre_repair_last_text
            self.session.final_message = pre_repair_session_final
            await self.session.log(
                f"d_evg: accepted=false reason={verdict['reason']} "
                f"before={verdict['before_findings_count']} "
                f"after={verdict['after_findings_count']} "
                f"rollback=true rollback_complete={rb['rollback_complete']} "
                f"restored={len(rb['restored_files'])} "
                f"deleted_new={len(rb['deleted_new_files'])} "
                f"failures={len(rb['failures'])}"
            )
            return pre_repair_final

        await self.session.log(
            f"d_evg: accepted=true reason={verdict['reason']} "
            f"before={verdict['before_findings_count']} "
            f"after={verdict['after_findings_count']} "
            "rollback=false"
        )
        return repaired_final or pre_repair_final

    async def _work(self, messages: list[dict[str, Any]]) -> str:
        wrap_up_prompted = False
        forced_wrap_up = False
        while True:
            if self.session.cancelled.is_set():
                raise taskbridge.Cancelled()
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

            expected_finish = "tool_calls" if reply.tool_calls else "stop"
            if reply.finish_reason != expected_finish:
                raise ModelError(
                    None,
                    "incomplete model output "
                    f"(finish_reason={reply.finish_reason!r})",
                )

            messages.append(reply.raw_message)
            if self._elision is not None:
                self._last_turn_input_tokens = reply.usage.input_tokens
                self._last_turn_output_tokens = reply.usage.output_tokens
                self._chars_at_last_reply = message_char_length(messages)

            if not reply.tool_calls or wrap_up:
                final_text = reply.content or ""
                if not final_text.strip():
                    raise ModelError(None, "empty final model output")
                self.last_text = final_text
                self.session.final_message = final_text
                return final_text

            if reply.content and reply.content.strip():
                self.last_text = reply.content
                self.session.final_message = reply.content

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
        self, messages: list[dict[str, Any]], *, wrap_up: bool
    ) -> ModelReply:
        waits = iter(RETRY_WAITS)
        applied_stage = 0
        first_attempt = True
        elision = self._elision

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
            try:
                return await self._call_cancelable(request, wrap_up=wrap_up)
            except ModelError as exc:
                status = exc.status
                if status == 400:
                    detail = f"{exc} {exc.body}"
                    if CONTEXT_FULL_RE.search(detail):
                        if elision is None:
                            raise ModelError(
                                400,
                                "model context overflow; stopping without rewriting history",
                            ) from exc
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
                            continue
                        raise ModelError(
                            400,
                            "model context overflow; unrecoverable after stage 3 elision",
                        ) from exc
                    await self.session.log(
                        f"non-retryable model error (status=400): {str(exc)[:200]}"
                    )
                    raise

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
                    raise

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
