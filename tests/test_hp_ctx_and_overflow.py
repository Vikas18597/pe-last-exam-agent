"""Unit and end-to-end WebSocket fault-injection tests for Wave 20 PR-2.

Covers:
1. Default Settings (all flags False) preserves 100% baseline behavior.
2. Reactive 400 context-overflow recovery via staged deterministic elision.
3. Unrecoverable overflow fails closed with ModelError(400) without looping.
4. Proactive staged elision at 70% / 85% / 95% (and byte-identical prefix < 70%).
5. Surgical edit_file exact-match replacement and refusal invariants.
6. Ranged read_file(start_line, end_line) and explicit truncation notices (no spill files).
7. 80% wall-time pacing notice firing at most once before WRAP_UP_NOTE.
8. Combined fault-injection smoke (cancel, zero-file pre_exit_gate, 144-tool MCP pagination)
   over real taskbridge WebSockets with all PR-2 flags enabled.
"""

from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path
import tempfile
import time
import unittest
from typing import Any
from unittest.mock import AsyncMock, patch

from harness import VENDOR_DIR  # noqa: F401
from harness import gate_bridge
from harness.agent import Agent, TIME_PACING_NOTE, WRAP_UP_NOTE, make_handler
from harness.config import DEFAULT_CONTEXT_BUDGET_TOKENS, Settings
from harness.context_elision import (
    ELIDED_MARKER,
    KNOWN_FILES_MARKER,
    elide_messages,
    is_error_tool_output,
    proactive_stage_for,
)
from harness.gate_bridge import PreExitGateBridge
from harness.model_client import ModelError, Usage
from harness.model_rules import cache_prefix_digest
from harness.tools import MAX_BASH_CHARS, MAX_READ_CHARS, ToolRunner
import taskbridge
import websockets

from tests.fakes import ScriptedModelClient, make_text_reply, make_tool_reply
from tests.mock_evaluator import MockEvaluator
from tests.test_mcp_pagination import _synthetic_catalog
from tests.test_pre_exit_gate_integration import _run_gate_command_locally


async def _run_server(handler):
    async def on_connect(ws):
        await taskbridge._session(ws, handler)

    server = await websockets.serve(on_connect, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    return server, f"ws://127.0.0.1:{port}"


class _ClockSession:
    """Stub session with controllable remaining wall-time for pacing tests."""

    def __init__(
        self,
        instruction: str = "Complete the task",
        *,
        remaining_sec: float | None = 1000.0,
        mcp_servers: list[dict[str, Any]] | None = None,
    ):
        self.instruction = instruction
        self.workdir = "/app"
        self.mcp_servers = list(mcp_servers or [])
        self.final_message = ""
        self.cancelled = asyncio.Event()
        self.logs: list[str] = []
        self.usage_calls: list[tuple[str, int, int, int]] = []
        self.files: dict[str, bytes] = {}
        self.remaining_sec = remaining_sec
        self.read_calls: list[str] = []
        self.write_calls: list[str] = []

    def time_left(self) -> float | None:
        return self.remaining_sec

    async def exec(self, command: str, timeout_sec: int = 120) -> dict[str, Any]:
        return {
            "exit_code": 0,
            "output": f"ran: {command}\n",
            "truncated": False,
            "timed_out": False,
        }

    async def read_file(self, path: str) -> bytes:
        self.read_calls.append(path)
        if path not in self.files:
            raise taskbridge.TaskError(f"file not found: {path}")
        return self.files[path]

    async def write_file(
        self, path: str, data: bytes | str, append: bool = False
    ) -> int:
        self.write_calls.append(path)
        raw = data.encode("utf-8") if isinstance(data, str) else bytes(data)
        if append:
            self.files[path] = self.files.get(path, b"") + raw
        else:
            self.files[path] = raw
        return len(self.files[path])

    async def log(self, text: str) -> None:
        self.logs.append(text)

    async def usage(
        self,
        model: str,
        input_tokens: int = 0,
        output_tokens: int = 0,
        cache_read_tokens: int = 0,
    ) -> None:
        self.usage_calls.append(
            (model, input_tokens, output_tokens, cache_read_tokens)
        )


def _assert_elision_invariants(
    test_case: unittest.TestCase,
    original_messages: list[dict[str, Any]],
    elided_messages: list[dict[str, Any]],
) -> None:
    """Asserts every non-negotiable invariant across any elision stage."""
    test_case.assertEqual(len(elided_messages), len(original_messages))
    # System prompt and original task instruction stay 100% verbatim.
    test_case.assertEqual(elided_messages[0], original_messages[0])
    test_case.assertEqual(elided_messages[1], original_messages[1])

    seen_call_ids: set[str] = set()
    for orig, curr in zip(original_messages, elided_messages):
        test_case.assertEqual(curr.get("role"), orig.get("role"))
        role = orig.get("role")
        if role == "assistant":
            # Assistant turns (incl. Gemini extra_content / Claude thinking) stay 100% verbatim.
            test_case.assertEqual(curr, orig)
            for call in curr.get("tool_calls") or []:
                seen_call_ids.add(str(call.get("id") or ""))
        elif role == "tool":
            # Exact tool_call_id preserved and paired with a prior assistant tool_call.
            test_case.assertEqual(curr.get("tool_call_id"), orig.get("tool_call_id"))
            test_case.assertIn(str(curr.get("tool_call_id") or ""), seen_call_ids)
        else:
            test_case.assertEqual(curr, orig)


def _build_multi_turn_history(
    *,
    num_turns: int = 6,
    error_turns: set[int] | None = None,
    short_turns: set[int] | None = None,
) -> list[dict[str, Any]]:
    """Constructs a realistic multi-turn history with thought signatures and tool outputs."""
    error_turns = error_turns or set()
    short_turns = short_turns or set()
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": "FROZEN_SYSTEM_PROMPT"},
        {"role": "user", "content": "Solve engineering problem and produce /app/result.json"},
    ]
    for turn in range(num_turns):
        call_id = f"call_{turn}"
        if turn == 1:
            tool_name = "write_file"
            args = {"path": "/app/model.py", "content": "x = 1\n"}
            output = "wrote 6 bytes to /app/model.py\n" + ("W" * 1200)
        elif turn == 3:
            tool_name = "edit_file"
            args = {"path": "/app/result.json", "old_str": "0", "new_str": "42"}
            output = '{"path":"/app/result.json","replacements":1}\n' + ("E" * 1200)
        elif turn % 2 == 0:
            tool_name = "read_file"
            args = {"path": f"/app/data_{turn}.csv"}
            output = (
                f"error: failed reading /app/data_{turn}.csv " + ("X" * 1200)
                if turn in error_turns
                else f"data-{turn}:" + ("D" * (120 if turn in short_turns else 1600))
            )
        else:
            tool_name = "bash"
            args = {"command": f"python check_{turn}.py --strict"}
            output = (
                f"exit code 1\nAssertionError on turn {turn}\n" + ("T" * 1200)
                if turn in error_turns
                else f"exit code 0\nok-{turn} " + ("B" * (120 if turn in short_turns else 1600))
            )

        assistant_msg: dict[str, Any] = {
            "role": "assistant",
            "content": None,
            "extra_content": {"google": {"thought_signature": f"sig-turn-{turn}"}},
            "thinking_blocks": [
                {"type": "thinking", "thinking": f"step {turn}", "signature": f"csig-{turn}"}
            ],
            "tool_calls": [
                {
                    "id": call_id,
                    "type": "function",
                    "function": {"name": tool_name, "arguments": json.dumps(args)},
                }
            ],
        }
        messages.append(assistant_msg)
        messages.append(
            {
                "role": "tool",
                "tool_call_id": call_id,
                "content": output,
            }
        )
    return messages


class FeatureFlagAndBaselineTests(unittest.TestCase):
    def test_settings_defaults_and_from_env_parsing(self) -> None:
        defaults = Settings()
        self.assertFalse(defaults.enable_overflow_elision)
        self.assertFalse(defaults.enable_surgical_tools)
        self.assertFalse(defaults.enable_time_pacing)
        self.assertEqual(defaults.context_budget_tokens, DEFAULT_CONTEXT_BUDGET_TOKENS)
        self.assertEqual(defaults.context_budget_tokens, 1_000_000)

        from_empty = Settings.from_env({})
        self.assertEqual(from_empty, defaults)

        for raw in ("1", "true", "TRUE", "True", "yes", "YES", "on", "ON", " true "):
            with self.subTest(truthy=raw):
                s = Settings.from_env(
                    {
                        "HARNESS_OVERFLOW_ELISION": raw,
                        "HARNESS_SURGICAL_TOOLS": raw,
                        "HARNESS_TIME_PACING": raw,
                    }
                )
                self.assertTrue(s.enable_overflow_elision)
                self.assertTrue(s.enable_surgical_tools)
                self.assertTrue(s.enable_time_pacing)

        for raw in ("0", "false", "FALSE", "no", "off", "", "   ", "2", "enabled"):
            with self.subTest(falsy=raw):
                s = Settings.from_env(
                    {
                        "HARNESS_OVERFLOW_ELISION": raw,
                        "HARNESS_SURGICAL_TOOLS": raw,
                        "HARNESS_TIME_PACING": raw,
                    }
                )
                self.assertFalse(s.enable_overflow_elision)
                self.assertFalse(s.enable_surgical_tools)
                self.assertFalse(s.enable_time_pacing)

        tuned = Settings.from_env(
            {
                "HARNESS_CONTEXT_BUDGET_TOKENS": "250000",
                "MAX_OUTPUT_TOKENS": "not-an-int",
                "WRAP_UP_SEC": "not-a-float",
                "EXEC_TIMEOUT_SEC": "99999",
            }
        )
        self.assertEqual(tuned.context_budget_tokens, 250_000)
        self.assertEqual(tuned.max_output_tokens, defaults.max_output_tokens)
        self.assertEqual(tuned.wrap_up_sec, defaults.wrap_up_sec)
        self.assertEqual(tuned.exec_timeout_sec, defaults.exec_timeout_sec)

        for bad_budget in ("0", "-100", "abc"):
            with self.subTest(bad_budget=bad_budget):
                with self.assertRaises(ValueError):
                    Settings.from_env({"HARNESS_CONTEXT_BUDGET_TOKENS": bad_budget})

    def test_default_settings_preserve_baseline_tools_prefix_fatal_400_and_no_pacing(self) -> None:
        async def scenario() -> None:
            # 1) Multi-turn baseline run with MCP server: exact 5 tools and byte-identical prefix.
            client = ScriptedModelClient(
                [
                    make_tool_reply(
                        [("c1", "write_file", {"path": "/app/out.txt", "content": "baseline\n"})],
                        usage=Usage(input_tokens=2000, output_tokens=80, cache_read_tokens=0),
                    ),
                    make_tool_reply(
                        [("c2", "read_file", {"path": "/app/out.txt"})],
                        usage=Usage(input_tokens=2300, output_tokens=60, cache_read_tokens=1900),
                    ),
                    make_text_reply(
                        "Wrote /app/out.txt.",
                        usage=Usage(input_tokens=2500, output_tokens=40, cache_read_tokens=2200),
                    ),
                ]
            )
            gate = PreExitGateBridge()
            gate.snapshot = AsyncMock(return_value={})
            gate.inspect = AsyncMock(return_value=(True, [], None, {}))
            server, url = await _run_server(make_handler(client, Settings(), gate_bridge=gate))
            try:
                ev = MockEvaluator(
                    mcp_servers=[{"name": "cad", "url": "http://127.0.0.1:8123/mcp"}]
                )
                res = await ev.run_task(url, "Write baseline deliverable")
                self.assertEqual(res["type"], "done")
                self.assertEqual(
                    [t["function"]["name"] for t in client.requests[0]["tools"]],
                    ["bash", "mcp_call_tool", "mcp_list_tools", "read_file", "write_file"],
                )
                read_schema = next(
                    t["function"]["parameters"]["properties"]
                    for t in client.requests[0]["tools"]
                    if t["function"]["name"] == "read_file"
                )
                self.assertEqual(list(read_schema.keys()), ["path"])
                for idx in range(1, len(client.requests)):
                    prev_req = client.requests[idx - 1]
                    curr_req = client.requests[idx]
                    self.assertEqual(
                        cache_prefix_digest(curr_req, message_count=len(prev_req["messages"])),
                        cache_prefix_digest(prev_req),
                    )
                for req in client.requests:
                    for msg in req["messages"]:
                        self.assertNotEqual(msg.get("content"), TIME_PACING_NOTE)
            finally:
                server.close()
                await server.wait_closed()

            # 2) Default Settings() keeps HTTP 400 context overflow strictly fatal.
            overflow_client = ScriptedModelClient(
                [
                    make_tool_reply([("t1", "bash", {"command": "echo hi"})]),
                    ModelError(400, "maximum context length exceeded", body="token limit"),
                ]
            )
            server2, url2 = await _run_server(make_handler(overflow_client, Settings()))
            try:
                ev2 = MockEvaluator()
                res2 = await ev2.run_task(url2, "Trigger fatal 400")
                self.assertEqual(res2["type"], "error")
                self.assertIn("context overflow", res2["message"])
                self.assertEqual(len(overflow_client.requests), 2)
                self.assertFalse(
                    any("context_elision:" in log for log in ev2.logs)
                )
            finally:
                server2.close()
                await server2.wait_closed()

        asyncio.run(scenario())


class ContextElisionTests(unittest.TestCase):
    def test_proactive_stage_thresholds_and_error_detection(self) -> None:
        self.assertEqual(proactive_stage_for(0, 100_000), 0)
        self.assertEqual(proactive_stage_for(69_999, 100_000), 0)
        self.assertEqual(proactive_stage_for(70_000, 100_000), 1)
        self.assertEqual(proactive_stage_for(84_999, 100_000), 1)
        self.assertEqual(proactive_stage_for(85_000, 100_000), 2)
        self.assertEqual(proactive_stage_for(94_999, 100_000), 2)
        self.assertEqual(proactive_stage_for(95_000, 100_000), 3)
        self.assertEqual(proactive_stage_for(120_000, 100_000), 3)
        self.assertEqual(proactive_stage_for(50_000, 0), 0)

        self.assertTrue(is_error_tool_output("error: file not found"))
        self.assertTrue(is_error_tool_output("  ERROR: invalid json"))
        self.assertTrue(is_error_tool_output("exit code 1\nboom"))
        self.assertTrue(is_error_tool_output("exit code -9\nkilled"))
        self.assertTrue(is_error_tool_output("exit code 0 (timed out after 120 s)\n..."))
        self.assertFalse(is_error_tool_output("exit code 0\nall good"))
        self.assertFalse(is_error_tool_output("normal file contents"))

    def test_deterministic_stages_preserve_invariants_recent_turns_errors_and_known_files(self) -> None:
        # 7 turns: turn 0 is an error (kept by Stage 1 & Stage 2 as newest error),
        # turn 1 is write_file (> 500 chars -> elided by Stage 1),
        # turn 2 is short (< 500 chars -> kept by Stage 1),
        # turn 3 is edit_file, turns 3..6 are the last 4 turns (kept by Stage 1).
        history = _build_multi_turn_history(
            num_turns=7,
            error_turns={0},
            short_turns={2},
        )
        stage1_msgs, res1 = elide_messages(history, stage=1)
        _assert_elision_invariants(self, history, stage1_msgs)
        self.assertEqual(res1.stage, 1)
        self.assertGreater(res1.freed_chars, 0)
        tool_contents_1 = [m["content"] for m in stage1_msgs if m["role"] == "tool"]
        # Turn 0 (newest error) preserved
        self.assertNotIn(ELIDED_MARKER, tool_contents_1[0])
        # Turn 1 (write_file > 500 chars, older than last 4) elided with tool name, path hint, orig_chars, and marker
        self.assertIn(ELIDED_MARKER, tool_contents_1[1])
        self.assertIn("tool=write_file", tool_contents_1[1])
        self.assertIn("path=/app/model.py", tool_contents_1[1])
        self.assertIn("orig_chars=", tool_contents_1[1])
        # Turn 2 (short < 500 chars) preserved at Stage 1
        self.assertNotIn(ELIDED_MARKER, tool_contents_1[2])
        # Turns 3..6 (last 4 turns) preserved verbatim
        for idx in (3, 4, 5, 6):
            self.assertEqual(
                tool_contents_1[idx],
                [m["content"] for m in history if m["role"] == "tool"][idx],
            )
        # Idempotency check
        stage1_again, res1_again = elide_messages(stage1_msgs, stage=1)
        self.assertEqual(res1_again.freed_chars, 0)
        self.assertEqual(res1_again.elided_count, 0)
        self.assertEqual(stage1_again, stage1_msgs)

        # Stage 2 keeps last 2 turns (5, 6) + newest error (turn 0), elides turns 1, 2, 3, 4
        stage2_msgs, res2 = elide_messages(stage1_msgs, stage=2)
        _assert_elision_invariants(self, history, stage2_msgs)
        self.assertGreater(res2.freed_chars, 0)
        tool_contents_2 = [m["content"] for m in stage2_msgs if m["role"] == "tool"]
        self.assertNotIn(ELIDED_MARKER, tool_contents_2[0])  # newest error preserved
        self.assertIn(ELIDED_MARKER, tool_contents_2[1])
        self.assertIn(ELIDED_MARKER, tool_contents_2[3])
        self.assertIn("tool=edit_file", tool_contents_2[3])
        self.assertIn("path=/app/result.json", tool_contents_2[3])
        self.assertIn(ELIDED_MARKER, tool_contents_2[4])
        self.assertNotIn(ELIDED_MARKER, tool_contents_2[5])
        self.assertNotIn(ELIDED_MARKER, tool_contents_2[6])

        # Stage 3 keeps ONLY newest turn (6) and attaches deterministic sorted known_files list
        stage3_msgs, res3 = elide_messages(stage2_msgs, stage=3)
        _assert_elision_invariants(self, history, stage3_msgs)
        self.assertGreater(res3.freed_chars, 0)
        self.assertEqual(res3.known_files, ("/app/model.py", "/app/result.json"))
        tool_contents_3 = [m["content"] for m in stage3_msgs if m["role"] == "tool"]
        for idx in (0, 1, 3, 4, 5):
            self.assertIn(ELIDED_MARKER, tool_contents_3[idx])
        self.assertIn(KNOWN_FILES_MARKER, tool_contents_3[5])
        self.assertIn("/app/model.py, /app/result.json", tool_contents_3[5])
        self.assertEqual(
            tool_contents_3[6],
            [m["content"] for m in history if m["role"] == "tool"][6],
        )

    def test_reactive_400_context_overflow_recovers_across_stages_over_websocket(self) -> None:
        async def scenario() -> None:
            big_blob = "DATA-" + ("Z" * 2000)
            steps: list[Any] = [
                make_tool_reply(
                    [("c0", "write_file", {"path": "/app/deliverable.txt", "content": "ok\n"})],
                    extra={"extra_content": {"google": {"thought_signature": "sig-0"}}},
                ),
                make_tool_reply(
                    [("c1", "bash", {"command": "echo step1"})],
                    extra={"extra_content": {"google": {"thought_signature": "sig-1"}}},
                ),
                make_tool_reply(
                    [("c2", "bash", {"command": "echo step2"})],
                    extra={"extra_content": {"google": {"thought_signature": "sig-2"}}},
                ),
                make_tool_reply(
                    [("c3", "bash", {"command": "echo step3"})],
                    extra={"extra_content": {"google": {"thought_signature": "sig-3"}}},
                ),
                make_tool_reply(
                    [("c4", "bash", {"command": "echo step4"})],
                    extra={"extra_content": {"google": {"thought_signature": "sig-4"}}},
                ),
                make_tool_reply(
                    [("c5", "bash", {"command": "echo step5"})],
                    extra={"extra_content": {"google": {"thought_signature": "sig-5"}}},
                ),
                # 3 consecutive reactive 400 overflows force Stage 1 -> Stage 2 -> Stage 3
                ModelError(400, "maximum context length exceeded", body="too many tokens"),
                ModelError(400, "prompt is too long", body="context window overflow"),
                ModelError(400, "token limit exceeded", body="too many tokens"),
                make_text_reply("Recovered cleanly after staged elision. Deliverable: /app/deliverable.txt"),
            ]
            client = ScriptedModelClient(steps)
            gate = PreExitGateBridge()
            gate.snapshot = AsyncMock(return_value={})
            gate.inspect = AsyncMock(return_value=(True, [], None, {}))
            settings = Settings(enable_overflow_elision=True)
            server, url = await _run_server(make_handler(client, settings, gate_bridge=gate))
            try:
                ev = MockEvaluator(
                    exec_handler=lambda cmd, _t: {
                        "ok": True,
                        "exit_code": 0,
                        "output": f"{cmd}\n{big_blob}\n",
                        "truncated": False,
                        "timed_out": False,
                    }
                )
                result = await ev.run_task(url, "Run 6 steps and survive overflow")
                self.assertEqual(result["type"], "done")
                self.assertIn("Recovered cleanly", result["final_message"])
                # 6 tool turns + 3 failed 400 attempts + 1 recovered final turn = 10 requests
                self.assertEqual(len(client.requests), 10)

                # Logs record stages 1, 2, 3 with freed_chars > 0
                elision_logs = [l for l in ev.logs if l.startswith("context_elision:")]
                self.assertEqual(len(elision_logs), 3)
                self.assertRegex(elision_logs[0], r"context_elision: stage=1 freed_chars=[1-9]\d*")
                self.assertRegex(elision_logs[1], r"context_elision: stage=2 freed_chars=[1-9]\d*")
                self.assertRegex(elision_logs[2], r"context_elision: stage=3 freed_chars=[1-9]\d*")

                # Check invariants between pre-overflow request (idx 6) and every post-elision retry (idx 7, 8, 9)
                pre_overflow = client.requests[6]["messages"]
                for retry_idx in (7, 8, 9):
                    _assert_elision_invariants(
                        self, pre_overflow, client.requests[retry_idx]["messages"]
                    )

                # Final Stage 3 request keeps newest tool output (c5) verbatim and lists known created file
                final_tools = {
                    m["tool_call_id"]: m["content"]
                    for m in client.requests[9]["messages"]
                    if m["role"] == "tool"
                }
                self.assertIn(ELIDED_MARKER, final_tools["c1"])
                self.assertIn(ELIDED_MARKER, final_tools["c4"])
                self.assertIn(KNOWN_FILES_MARKER, final_tools["c4"])
                self.assertIn("/app/deliverable.txt", final_tools["c4"])
                self.assertIn("echo step5", final_tools["c5"])
                self.assertNotIn(ELIDED_MARKER, final_tools["c5"])
            finally:
                server.close()
                await server.wait_closed()

        asyncio.run(scenario())

    def test_unrecoverable_overflow_fails_closed_without_looping(self) -> None:
        async def scenario() -> None:
            # Case A: 6 turns, 4 consecutive 400s -> exhausts stages 1, 2, 3 then fails closed.
            big_blob = "Y" * 1800
            steps_a: list[Any] = [
                make_tool_reply([(f"k{i}", "bash", {"command": f"echo {i}"})])
                for i in range(6)
            ] + [
                ModelError(400, "maximum context length exceeded")
                for _ in range(4)
            ]
            client_a = ScriptedModelClient(steps_a)
            server_a, url_a = await _run_server(
                make_handler(client_a, Settings(enable_overflow_elision=True))
            )
            try:
                ev_a = MockEvaluator(
                    exec_handler=lambda _cmd, _t: {
                        "ok": True,
                        "exit_code": 0,
                        "output": big_blob,
                        "truncated": False,
                        "timed_out": False,
                    }
                )
                res_a = await ev_a.run_task(url_a, "Always overflow")
                self.assertEqual(res_a["type"], "error")
                self.assertIn("context overflow", res_a["message"])
                self.assertEqual(len(client_a.requests), 10)
            finally:
                server_a.close()
                await server_a.wait_closed()

            # Case B: Single turn -> Stage 3 keeps newest turn and frees 0 chars -> fails immediately.
            client_b = ScriptedModelClient(
                [
                    make_tool_reply([("only", "bash", {"command": "echo huge"})]),
                    ModelError(400, "maximum context length exceeded"),
                ]
            )
            server_b, url_b = await _run_server(
                make_handler(client_b, Settings(enable_overflow_elision=True))
            )
            try:
                ev_b = MockEvaluator(
                    exec_handler=lambda _cmd, _t: {
                        "ok": True,
                        "exit_code": 0,
                        "output": big_blob,
                        "truncated": False,
                        "timed_out": False,
                    }
                )
                res_b = await ev_b.run_task(url_b, "Single huge turn")
                self.assertEqual(res_b["type"], "error")
                self.assertIn("context overflow", res_b["message"])
                # Zero wasted retries when Stage 3 frees 0 chars
                self.assertEqual(len(client_b.requests), 2)
            finally:
                server_b.close()
                await server_b.wait_closed()

        asyncio.run(scenario())

    def test_proactive_elision_at_70_85_95_and_immutable_prefix_below_70(self) -> None:
        async def scenario() -> None:
            big_blob = "P" * 1600
            # Budget = 100_000 tokens.
            # Turns 1..5 stay below 70% -> byte-identical prefix across turns 1..5.
            # Turn 5 reply reports 72_000 input_tokens -> triggers proactive Stage 1 before turn 6.
            # Turn 6 reply reports 87_000 input_tokens -> triggers proactive Stage 2 before turn 7.
            # Turn 7 reply reports 96_000 input_tokens -> triggers proactive Stage 3 before turn 8.
            steps: list[Any] = [
                make_tool_reply(
                    [("p0", "write_file", {"path": "/app/out.py", "content": "print(1)\n"})],
                    usage=Usage(10_000, 100, 0),
                ),
                make_tool_reply(
                    [("p_old", "bash", {"command": "echo old_big_output"})],
                    usage=Usage(15_000, 100, 9_000),
                ),
                make_tool_reply(
                    [("p1", "bash", {"command": "echo fail_cmd"})],
                    usage=Usage(20_000, 100, 14_000),
                ),
                make_tool_reply(
                    [("p2", "bash", {"command": "echo ok_2"})],
                    usage=Usage(30_000, 100, 19_000),
                ),
                make_tool_reply(
                    [("p3", "bash", {"command": "echo ok_3"})],
                    usage=Usage(40_000, 100, 29_000),
                ),
                make_tool_reply(
                    [("p4", "bash", {"command": "echo ok_4"})],
                    usage=Usage(50_000, 100, 39_000),
                ),
                make_tool_reply(
                    [("p5", "bash", {"command": "echo ok_5"})],
                    usage=Usage(72_000, 100, 49_000),
                ),
                make_tool_reply(
                    [("p6", "bash", {"command": "echo ok_6"})],
                    usage=Usage(87_000, 100, 50_000),
                ),
                make_tool_reply(
                    [("p7", "bash", {"command": "echo ok_7"})],
                    usage=Usage(96_000, 100, 50_000),
                ),
                make_text_reply("All proactive stages verified.", usage=Usage(40_000, 50, 30_000)),
            ]
            client = ScriptedModelClient(steps)
            gate = PreExitGateBridge()
            gate.snapshot = AsyncMock(return_value={})
            gate.inspect = AsyncMock(return_value=(True, [], None, {}))
            settings = Settings(
                enable_overflow_elision=True,
                context_budget_tokens=100_000,
            )

            def exec_handler(cmd: str, _t: int) -> dict[str, Any]:
                if "fail_cmd" in cmd:
                    return {
                        "ok": True,
                        "exit_code": 2,
                        "output": "KeyError: missing\n" + big_blob,
                        "truncated": False,
                        "timed_out": False,
                    }
                return {
                    "ok": True,
                    "exit_code": 0,
                    "output": f"{cmd}\n{big_blob}",
                    "truncated": False,
                    "timed_out": False,
                }

            server, url = await _run_server(make_handler(client, settings, gate_bridge=gate))
            try:
                ev = MockEvaluator(exec_handler=exec_handler)
                result = await ev.run_task(url, "Test proactive elision")
                self.assertEqual(result["type"], "done")
                self.assertEqual(len(client.requests), 10)

                # Below 70% (requests 0..6): prefix MUST remain 100% byte-identical!
                for idx in range(1, 7):
                    prev_req = client.requests[idx - 1]
                    curr_req = client.requests[idx]
                    self.assertEqual(
                        cache_prefix_digest(curr_req, message_count=len(prev_req["messages"])),
                        cache_prefix_digest(prev_req),
                        f"Prefix mutated below 70% between turn {idx} and {idx + 1}",
                    )

                # Request 7 (>= 70% -> Stage 1): p_old elided, p1 (error) & p2..p5 (last 4) preserved
                req7_tools = {
                    m["tool_call_id"]: m["content"]
                    for m in client.requests[7]["messages"]
                    if m["role"] == "tool"
                }
                self.assertIn(ELIDED_MARKER, req7_tools["p_old"])
                self.assertNotIn(ELIDED_MARKER, req7_tools["p1"])  # error preserved!
                self.assertNotIn(ELIDED_MARKER, req7_tools["p5"])

                # Request 8 (>= 85% -> Stage 2): older normal outputs (p2, p3, p4) elided, p1 (newest error) & p5, p6 preserved
                req8_tools = {
                    m["tool_call_id"]: m["content"]
                    for m in client.requests[8]["messages"]
                    if m["role"] == "tool"
                }
                self.assertNotIn(ELIDED_MARKER, req8_tools["p1"])
                self.assertIn(ELIDED_MARKER, req8_tools["p2"])
                self.assertIn(ELIDED_MARKER, req8_tools["p3"])
                self.assertIn(ELIDED_MARKER, req8_tools["p4"])
                self.assertNotIn(ELIDED_MARKER, req8_tools["p5"])
                self.assertNotIn(ELIDED_MARKER, req8_tools["p6"])

                # Request 9 (>= 95% -> Stage 3): all except newest (p7) elided, known_files present
                req9_tools = {
                    m["tool_call_id"]: m["content"]
                    for m in client.requests[9]["messages"]
                    if m["role"] == "tool"
                }
                self.assertIn(ELIDED_MARKER, req9_tools["p1"])
                self.assertIn(ELIDED_MARKER, req9_tools["p5"])
                self.assertIn(ELIDED_MARKER, req9_tools["p6"])
                self.assertIn(KNOWN_FILES_MARKER, req9_tools["p6"])
                self.assertIn("/app/out.py", req9_tools["p6"])
                self.assertNotIn(ELIDED_MARKER, req9_tools["p7"])

                elision_logs = [l for l in ev.logs if l.startswith("context_elision:")]
                self.assertTrue(any("stage=1" in l for l in elision_logs))
                self.assertTrue(any("stage=2" in l for l in elision_logs))
                self.assertTrue(any("stage=3" in l for l in elision_logs))
            finally:
                server.close()
                await server.wait_closed()

        asyncio.run(scenario())


class SurgicalToolsTests(unittest.TestCase):
    def test_edit_file_schemas_replacements_and_refusals(self) -> None:
        async def scenario() -> None:
            session = _ClockSession(
                mcp_servers=[{"name": "cad", "url": "http://127.0.0.1:8123/mcp"}]
            )
            session.files["/app/code.py"] = (
                b"alpha = 1\nbeta = 2\nalpha = 1\ngamma = 3\nalpha = 1\n"
            )

            # Disabled by default: 5 schemas, edit_file rejected cleanly.
            off_runner = ToolRunner(session)
            self.assertEqual(
                [t["function"]["name"] for t in off_runner.schemas()],
                ["bash", "mcp_call_tool", "mcp_list_tools", "read_file", "write_file"],
            )
            disabled_out = await off_runner.run(
                {
                    "function": {
                        "name": "edit_file",
                        "arguments": {
                            "path": "/app/code.py",
                            "old_str": "beta = 2",
                            "new_str": "beta = 20",
                        },
                    }
                }
            )
            self.assertIn("error: there is no tool named 'edit_file'", disabled_out)
            self.assertEqual(session.write_calls, [])

            # Enabled: 6 schemas (<= 128), edit_file present.
            runner = ToolRunner(session, enable_surgical_tools=True)
            schema_names = [t["function"]["name"] for t in runner.schemas()]
            self.assertEqual(
                schema_names,
                [
                    "bash",
                    "edit_file",
                    "mcp_call_tool",
                    "mcp_list_tools",
                    "read_file",
                    "write_file",
                ],
            )
            self.assertLessEqual(len(runner.schemas()), 128)

            # 1) Exact single replace (default expected_count=1).
            out_single = await runner.run(
                {
                    "function": {
                        "name": "edit_file",
                        "arguments": {
                            "path": "code.py",
                            "old_str": "beta = 2",
                            "new_str": "beta = 20\ndelta = 4",
                        },
                    }
                }
            )
            parsed = json.loads(out_single)
            self.assertEqual(parsed["path"], "/app/code.py")
            self.assertEqual(parsed["replacements"], 1)
            self.assertEqual(parsed["old_lines"], 5)
            self.assertEqual(parsed["new_lines"], 6)
            self.assertEqual(parsed["bytes"], len(session.files["/app/code.py"]))
            self.assertIn(b"beta = 20\ndelta = 4\n", session.files["/app/code.py"])

            # 2) Ambiguous match refusal (3 occurrences vs expected_count=1): file untouched!
            before_ambig = session.files["/app/code.py"]
            writes_before = len(session.write_calls)
            out_ambig = await runner.run(
                {
                    "function": {
                        "name": "edit_file",
                        "arguments": {
                            "path": "/app/code.py",
                            "old_str": "alpha = 1",
                            "new_str": "alpha = 9",
                        },
                    }
                }
            )
            self.assertTrue(out_ambig.startswith("error:"))
            self.assertIn("found 3", out_ambig)
            self.assertIn("expected 1", out_ambig)
            self.assertEqual(session.files["/app/code.py"], before_ambig)
            self.assertEqual(len(session.write_calls), writes_before)

            # 3) Zero-match refusal (expected_count=1 and expected_count=0): file untouched!
            for exp in (1, 0):
                out_zero = await runner.run(
                    {
                        "function": {
                            "name": "edit_file",
                            "arguments": {
                                "path": "/app/code.py",
                                "old_str": "nonexistent = 999",
                                "new_str": "x = 0",
                                "expected_count": exp,
                            },
                        }
                    }
                )
                self.assertTrue(out_zero.startswith("error:"))
                self.assertIn("found 0", out_zero)
                self.assertEqual(session.files["/app/code.py"], before_ambig)
                self.assertEqual(len(session.write_calls), writes_before)

            # 4) Empty old_str and bad expected_count refusals: file untouched!
            for bad_args in (
                {"path": "/app/code.py", "old_str": "", "new_str": "x"},
                {"path": "/app/code.py", "old_str": "gamma = 3", "new_str": "x", "expected_count": -1},
                {"path": "/app/code.py", "old_str": "gamma = 3", "new_str": "x", "expected_count": True},
                {"path": "/app/code.py", "old_str": "gamma = 3", "new_str": "x", "expected_count": "1"},
            ):
                with self.subTest(bad_args=bad_args):
                    out_bad = await runner.run(
                        {"function": {"name": "edit_file", "arguments": bad_args}}
                    )
                    self.assertIn("error: bad arguments for edit_file", out_bad)
                    self.assertEqual(session.files["/app/code.py"], before_ambig)

            # 5) Multi-replace with expected_count=0 (all 3 occurrences).
            out_all = json.loads(
                await runner.run(
                    {
                        "function": {
                            "name": "edit_file",
                            "arguments": {
                                "path": "/app/code.py",
                                "old_str": "alpha = 1",
                                "new_str": "alpha = 7",
                                "expected_count": 0,
                            },
                        }
                    }
                )
            )
            self.assertEqual(out_all["replacements"], 3)
            self.assertEqual(session.files["/app/code.py"].count(b"alpha = 7"), 3)

            # 6) Multi-replace with explicit expected_count=2.
            session.files["/app/pair.txt"] = b"foo\nbar\nfoo\n"
            out_two = json.loads(
                await runner.run(
                    {
                        "function": {
                            "name": "edit_file",
                            "arguments": {
                                "path": "/app/pair.txt",
                                "old_str": "foo",
                                "new_str": "baz",
                                "expected_count": 2,
                            },
                        }
                    }
                )
            )
            self.assertEqual(out_two["replacements"], 2)
            self.assertEqual(session.files["/app/pair.txt"], b"baz\nbar\nbaz\n")

        asyncio.run(scenario())

    def test_ranged_read_file_and_explicit_truncation_notices_without_spill(self) -> None:
        async def scenario() -> None:
            session = _ClockSession()
            # Build a 1000-line, >70,000-char file (> MAX_READ_CHARS = 60,000).
            lines = [f"LINE_{idx:04d}:" + ("x" * 60) + "\n" for idx in range(1, 1001)]
            full_text = "".join(lines)
            self.assertGreater(len(full_text), MAX_READ_CHARS)
            session.files["/app/big.txt"] = full_text.encode("utf-8")
            session.files["/app/small.txt"] = b"hello\nworld\n"

            runner = ToolRunner(session, enable_surgical_tools=True)

            # Small file full read returns clean verbatim text.
            small_out = await runner.run(
                {"function": {"name": "read_file", "arguments": {"path": "/app/small.txt"}}}
            )
            self.assertEqual(small_out, "hello\nworld\n")

            # Large file full read emits explicit truncation notice with total_lines, total_chars, and range hint.
            big_full = await runner.run(
                {"function": {"name": "read_file", "arguments": {"path": "/app/big.txt"}}}
            )
            self.assertLessEqual(len(big_full), MAX_READ_CHARS)
            self.assertIn("truncated=true", big_full)
            self.assertIn("total_lines=1000", big_full)
            self.assertIn(f"total_chars={len(full_text)}", big_full)
            self.assertIn("start_line=", big_full)
            self.assertIn("end_line=", big_full)

            # Ranged slices recover every single line of the >60k file byte-identically!
            recovered_parts: list[str] = []
            for start, end in ((1, 350), (351, 700), (701, 1000)):
                chunk = await runner.run(
                    {
                        "function": {
                            "name": "read_file",
                            "arguments": {
                                "path": "/app/big.txt",
                                "start_line": start,
                                "end_line": end,
                            },
                        }
                    }
                )
                header, body = chunk.split("\n", 1)
                self.assertIn(f"lines {start}-{end} of 1000", header)
                self.assertIn("truncated=false", header)
                recovered_parts.append(body)
            self.assertEqual("".join(recovered_parts), full_text)

            # Invalid ranges rejected cleanly before reading file.
            reads_before = len(session.read_calls)
            for bad in (
                {"path": "/app/big.txt", "start_line": 0},
                {"path": "/app/big.txt", "start_line": -5},
                {"path": "/app/big.txt", "end_line": 0},
                {"path": "/app/big.txt", "start_line": 20, "end_line": 10},
                {"path": "/app/big.txt", "start_line": True},
                {"path": "/app/big.txt", "end_line": "10"},
            ):
                with self.subTest(bad=bad):
                    err = await runner.run(
                        {"function": {"name": "read_file", "arguments": bad}}
                    )
                    self.assertIn("error: bad arguments for read_file", err)
            self.assertEqual(len(session.read_calls), reads_before)

            # Oversized bash output includes explicit truncation notice without creating any spill files.
            huge_bash = "B" * (MAX_BASH_CHARS + 5000)

            async def noisy_exec(_cmd: str, _timeout: int = 120) -> dict[str, Any]:
                return {
                    "exit_code": 0,
                    "output": huge_bash,
                    "truncated": False,
                    "timed_out": False,
                }

            session.exec = noisy_exec  # type: ignore[assignment]
            bash_out = await runner.run(
                {"function": {"name": "bash", "arguments": {"command": "cat huge.log"}}}
            )
            self.assertLessEqual(len(bash_out), MAX_BASH_CHARS)
            self.assertTrue(bash_out.startswith("exit code 0\n"))
            self.assertIn("truncated=true", bash_out)
            self.assertIn("total_chars=", bash_out)
            self.assertEqual(session.write_calls, [])

        asyncio.run(scenario())


class TimePacingTests(unittest.TestCase):
    def test_80_percent_pacing_fires_once_before_wrap_up_when_enabled_and_never_when_disabled(self) -> None:
        async def run_timeline(*, enable_time_pacing: bool) -> tuple[list[dict[str, Any]], list[str]]:
            # Budget = 1000s, wrap_up_sec = 100s -> 20% threshold = 200s.
            session = _ClockSession(remaining_sec=1000.0)

            def step_turn(next_remaining: float, reply: Any):
                def _fn(_req: dict[str, Any]):
                    session.remaining_sec = next_remaining
                    return reply

                return _fn

            client = ScriptedModelClient(
                [
                    # Turn 1: t=1000s (100% left) -> after reply, t=250s (25% left)
                    step_turn(250.0, make_tool_reply([("t1", "bash", {"command": "echo 1"})])),
                    # Turn 2: t=250s (>20% left) -> after reply, t=190s (19% left -> triggers pacing!)
                    step_turn(190.0, make_tool_reply([("t2", "bash", {"command": "echo 2"})])),
                    # Turn 3: t=190s (pacing note present!) -> after reply, t=150s
                    step_turn(150.0, make_tool_reply([("t3", "bash", {"command": "echo 3"})])),
                    # Turn 4: t=150s (no duplicate pacing note) -> finishes main pass, t=130s
                    step_turn(130.0, make_text_reply("Initial summary.")),
                    # Repair pass Turn 5: t=130s (still no duplicate pacing note) -> after reply, t=80s (wrap-up!)
                    step_turn(80.0, make_tool_reply([("t4", "bash", {"command": "echo repair"})])),
                    # Repair pass Turn 6: t=80s (<= wrap_up_sec -> WRAP_UP_NOTE + tool_choice="none")
                    make_text_reply("Final verified summary."),
                ]
            )
            gate = PreExitGateBridge()
            gate.snapshot = AsyncMock(return_value={})
            gate.inspect = AsyncMock(
                return_value=(False, ["ZERO_DELIVERABLES: none"], "Please create deliverable.", {})
            )
            settings = Settings(
                wrap_up_sec=100.0,
                enable_time_pacing=enable_time_pacing,
            )
            answer = await Agent(session, client, settings, gate_bridge=gate).run()
            self.assertEqual(answer, "Final verified summary.")
            return client.requests, session.logs

        async def scenario() -> None:
            # Enabled: fires ONCE on Turn 3 (request index 2), before WRAP_UP_NOTE on Turn 6 (request index 5).
            reqs_on, logs_on = await run_timeline(enable_time_pacing=True)
            self.assertEqual(len(reqs_on), 6)

            def pacing_count(req: dict[str, Any]) -> int:
                return sum(
                    1
                    for m in req["messages"]
                    if m.get("role") == "user" and m.get("content") == TIME_PACING_NOTE
                )

            def wrap_count(req: dict[str, Any]) -> int:
                return sum(
                    1
                    for m in req["messages"]
                    if m.get("role") == "user" and m.get("content") == WRAP_UP_NOTE
                )

            self.assertEqual(pacing_count(reqs_on[0]), 0)
            self.assertEqual(pacing_count(reqs_on[1]), 0)
            self.assertEqual(pacing_count(reqs_on[2]), 1)
            self.assertEqual(wrap_count(reqs_on[2]), 0)
            self.assertEqual(pacing_count(reqs_on[3]), 1)
            self.assertEqual(pacing_count(reqs_on[4]), 1)
            self.assertEqual(pacing_count(reqs_on[5]), 1)
            self.assertEqual(wrap_count(reqs_on[5]), 1)
            self.assertEqual(reqs_on[5]["tool_choice"], "none")

            pacing_logs = [l for l in logs_on if l.startswith("time_pacing: noticed")]
            self.assertEqual(len(pacing_logs), 1)
            self.assertIn("remaining_sec=190.0", pacing_logs[0])

            # Disabled: never fires!
            reqs_off, logs_off = await run_timeline(enable_time_pacing=False)
            self.assertEqual(len(reqs_off), 6)
            for req in reqs_off:
                self.assertEqual(pacing_count(req), 0)
            self.assertEqual(
                [l for l in logs_off if "time_pacing:" in l],
                [],
            )

        asyncio.run(scenario())


class CombinedFaultInjectionSmokeTests(unittest.TestCase):
    def _all_flags_settings(self) -> Settings:
        return Settings(
            enable_overflow_elision=True,
            enable_surgical_tools=True,
            enable_time_pacing=True,
        )

    def test_cancel_zero_file_pre_exit_gate_and_144_mcp_tools_with_all_flags_enabled(self) -> None:
        async def scenario() -> None:
            settings = self._all_flags_settings()

            # 1) Cancellation smoke over real WebSocket.
            async def slow_model(_req: dict[str, Any]):
                await asyncio.sleep(30.0)
                return make_text_reply("too late")

            cancel_client = ScriptedModelClient([slow_model])
            server1, url1 = await _run_server(make_handler(cancel_client, settings))
            try:
                ev1 = MockEvaluator()
                t0 = time.monotonic()
                res1 = await ev1.run_task(url1, "Cancel test", cancel_after=0.15)
                elapsed = time.monotonic() - t0
                self.assertEqual(res1["type"], "done")
                self.assertLess(elapsed, 3.0)
            finally:
                server1.close()
                await server1.wait_closed()

            # 2) Real frozen pre_exit_gate zero-file enforcement + surgical edit_file repair over real WebSocket.
            with tempfile.TemporaryDirectory() as tmp:
                workspace = Path(tmp)
                (workspace / "input.txt").write_text("seed=1\n", encoding="utf-8")

                def ws_exec(cmd: str, _timeout: int) -> dict[str, Any]:
                    return _run_gate_command_locally(cmd, workspace)

                gate_client = ScriptedModelClient(
                    [
                        # Main pass exits without creating any deliverable -> frozen pre_exit_gate flags it!
                        make_text_reply("Done without writing any file."),
                        # Repair pass writes deliverable then refines it with edit_file.
                        make_tool_reply(
                            [("r1", "write_file", {"path": "/app/result.json", "content": '{"ans": 0}\n'})]
                        ),
                        make_tool_reply(
                            [("r2", "edit_file", {"path": "/app/result.json", "old_str": "0", "new_str": "42"})]
                        ),
                        make_text_reply("Deliverable written and verified at /app/result.json (ans=42)."),
                    ]
                )
                server2, url2 = await _run_server(make_handler(gate_client, settings))
                try:
                    ev2 = MockEvaluator(
                        files={"/app/input.txt": b"seed=1\n"},
                        exec_handler=ws_exec,
                    )
                    # Mirror MockEvaluator writes into workspace so real pre_exit_gate sees them if re-probed.
                    orig_write = ev2._handle_write

                    def mirrored_write(msg: dict[str, Any]) -> dict[str, Any]:
                        res = orig_write(msg)
                        rel = msg["path"].lstrip("/")
                        if rel.startswith("app/"):
                            rel = rel[len("app/"):]
                        target = workspace / rel
                        target.parent.mkdir(parents=True, exist_ok=True)
                        target.write_bytes(ev2.files[msg["path"]])
                        return res

                    ev2._handle_write = mirrored_write  # type: ignore[assignment]
                    with patch.object(gate_bridge, "_roots_for", return_value=("/app",)):
                        res2 = await ev2.run_task(
                            url2,
                            "Write /app/result.json with the computed answer.",
                        )
                    self.assertEqual(res2["type"], "done")
                    self.assertEqual(json.loads(ev2.files["/app/result.json"]), {"ans": 42})
                    gate_logs = [l for l in ev2.logs if l.startswith("pre_exit_gate:")]
                    self.assertEqual(len(gate_logs), 1)
                    self.assertIn("ok=False", gate_logs[0])
                    self.assertIn("checked=0", gate_logs[0])
                    self.assertIn("MISSING_OR_EMPTY", gate_logs[0])
                finally:
                    server2.close()
                    await server2.wait_closed()

            # 3) 144-tool MCP pagination over real WebSocket with all 6 tools (<= 128).
            catalog = _synthetic_catalog(144)
            offsets = list(range(0, 144, 50))

            def http_handler(msg: dict[str, Any]) -> dict[str, Any]:
                body = json.loads(msg["body"].decode("utf-8"))
                method = body.get("method")
                rid = body.get("id")
                if method == "initialize":
                    resp = {
                        "jsonrpc": "2.0",
                        "id": rid,
                        "result": {
                            "protocolVersion": "2025-03-26",
                            "capabilities": {},
                            "serverInfo": {"name": "cad", "version": "1.0"},
                        },
                    }
                    headers = {"Mcp-Session-Id": "w20-sess", "Content-Type": "application/json"}
                elif method == "notifications/initialized":
                    return {"ok": True, "status": 202, "headers": {}, "body_b64": "", "truncated": False}
                elif method == "tools/list":
                    resp = {"jsonrpc": "2.0", "id": rid, "result": {"tools": catalog}}
                    headers = {"Content-Type": "application/json"}
                else:
                    resp = {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "unknown"}}
                    headers = {"Content-Type": "application/json"}
                return {
                    "ok": True,
                    "status": 200,
                    "headers": headers,
                    "body_b64": base64.b64encode(json.dumps(resp).encode("utf-8")).decode("ascii"),
                    "truncated": False,
                }

            mcp_client = ScriptedModelClient(
                [
                    make_tool_reply(
                        [(f"m{off}", "mcp_list_tools", {"server": "cad", "offset": off})]
                    )
                    for off in offsets
                ]
                + [make_text_reply("Enumerated all 144 tools with all PR-2 flags enabled.")]
            )
            gate3 = PreExitGateBridge()
            gate3.snapshot = AsyncMock(return_value={})
            gate3.inspect = AsyncMock(return_value=(True, [], None, {}))
            server3, url3 = await _run_server(make_handler(mcp_client, settings, gate_bridge=gate3))
            try:
                ev3 = MockEvaluator(
                    mcp_servers=[{"name": "cad", "url": "http://127.0.0.1:8123/mcp"}],
                    http_handler=http_handler,
                )
                res3 = await ev3.run_task(url3, "Enumerate all 144 MCP tools")
                self.assertEqual(res3["type"], "done")
                self.assertEqual(len(mcp_client.requests), len(offsets) + 1)
                for req in mcp_client.requests:
                    self.assertEqual(len(req["tools"]), 6)
                    self.assertLessEqual(len(req["tools"]), 128)
                    self.assertEqual(
                        [t["function"]["name"] for t in req["tools"]],
                        [
                            "bash",
                            "edit_file",
                            "mcp_call_tool",
                            "mcp_list_tools",
                            "read_file",
                            "write_file",
                        ],
                    )
                tool_pages = [
                    json.loads(m["content"])
                    for m in mcp_client.requests[-1]["messages"]
                    if m["role"] == "tool"
                ]
                recovered = [t for page in tool_pages for t in page["tools"]]
                self.assertEqual(recovered, sorted(catalog, key=lambda t: t["name"]))
            finally:
                server3.close()
                await server3.wait_closed()

        asyncio.run(scenario())


if __name__ == "__main__":
    unittest.main()
