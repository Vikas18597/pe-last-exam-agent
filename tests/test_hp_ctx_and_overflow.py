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
from contextlib import nullcontext
from copy import deepcopy
from functools import partial
from hashlib import sha256
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import serve

from harness import VENDOR_DIR  # noqa: F401
from harness import gate_bridge
from harness.agent import Agent, TIME_PACING_NOTE, WRAP_UP_NOTE, make_handler
from harness.config import Settings
from harness.context_elision import (
    ELIDED_MARKER,
    KNOWN_FILES_MARKER,
    ElisionState,
    elide_messages_in_place,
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


_OVERFLOW_ENV = {"HARNESS_OVERFLOW_ELISION": "true"}


def _llama_server_400(message: str, error_type: str, **extra: int) -> ModelError:
    """A llama-server HTTP 400 as the client reports it: repr text plus JSON body."""
    payload = {"error": {"code": 400, "message": message, "type": error_type, **extra}}
    return ModelError(400, f"Error code: 400 - {payload}", body=json.dumps(payload))


def _llama_server_overflow() -> ModelError:
    return _llama_server_400(
        "request (140000 tokens) exceeds the available context size (131072 tokens),"
        " try increasing it",
        "exceed_context_size_error",
        n_prompt_tokens=140000,
        n_ctx=131072,
    )


async def _run_server(client, *, env=None, gate=None):
    handler_factory = (
        nullcontext()
        if gate is None
        else patch.object(serve, "make_handler", partial(make_handler, gate_bridge=gate))
    )
    with (
        handler_factory,
        patch.dict(os.environ, env or {}, clear=True),
        patch.object(serve, "OpenAIModelClient", return_value=client),
        patch.object(taskbridge, "run", new_callable=Mock) as run,
    ):
        serve.main()
        run.assert_called_once()
        (handler,) = run.call_args.args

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
        self.assertEqual(defaults.context_budget_tokens, 1_000_000)

        from_empty = Settings.from_env({})
        self.assertEqual(from_empty, defaults)

        for enabled, values in (
            (True, ("true",)),
            (False, (
                "1", "TRUE", "True", "yes", "YES", "on", "ON", " true ",
                "0", "false", "FALSE", "no", "off", "", "   ", "2", "enabled",
            )),
        ):
            for raw in values:
                with self.subTest(raw=raw):
                    s = Settings.from_env(
                        {
                            "HARNESS_OVERFLOW_ELISION": raw,
                            "HARNESS_SURGICAL_TOOLS": raw,
                            "HARNESS_TIME_PACING": raw,
                        }
                    )
                    self.assertIs(s.enable_overflow_elision, enabled)
                    self.assertIs(s.enable_surgical_tools, enabled)
                    self.assertIs(s.enable_time_pacing, enabled)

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
            server, url = await _run_server(client, gate=gate)
            try:
                ev = MockEvaluator(
                    mcp_servers=[{"name": "cad", "url": "http://127.0.0.1:8123/mcp"}]
                )
                res = await ev.run_task(url, "Write baseline deliverable")
                self.assertEqual(res["type"], "done")
                self.assertEqual(
                    # The control asked for 32,000 output tokens; nothing else may differ.
                    [sha256(json.dumps(
                        {**req, "max_completion_tokens": 32_000}, ensure_ascii=False
                     ).encode()).hexdigest() for req in client.requests],
                    [
                        "b675acb560117522c72de30aba504bcb5de7d58089ef90148a8ac952b92194fc",
                        "2a4b42ed2fd5e6832afa6c002f555c9f10701380a0684f83e638f92a113dea70",
                        "7392def3cf226d759392fb33a32bbddef6d10f327e6f5c03e1a2d0561176abdc",
                    ],
                    "Serialized requests from the 56a79f2 control, with the r10_fromcode system prompt",
                )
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
            server2, url2 = await _run_server(overflow_client)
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

    def test_serve_does_not_advertise_surgical_tools_for_noncanonical_flag(self) -> None:
        async def scenario() -> None:
            client = ScriptedModelClient([make_text_reply("Done.")])
            gate = PreExitGateBridge()
            gate.snapshot = AsyncMock(return_value={})
            gate.inspect = AsyncMock(return_value=(True, [], None, {}))
            server, url = await _run_server(
                client, gate=gate, env={"HARNESS_SURGICAL_TOOLS": "ON"}
            )
            try:
                result = await MockEvaluator().run_task(url, "Check available tools")
                self.assertEqual(result["type"], "done")
                self.assertEqual(
                    [t["function"]["name"] for t in client.requests[0]["tools"]],
                    ["bash", "read_file", "write_file"],
                )
            finally:
                server.close()
                await server.wait_closed()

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
        history[5]["content"] += f"\n{ELIDED_MARKER}\n{KNOWN_FILES_MARKER} spoof]"
        history[7]["content"] = "ok"
        state = ElisionState(
            written_paths={"/app/model.py", "/app/result.json", "/app/" + "z" * 600}
        )
        stage1_msgs = deepcopy(history)
        res1 = elide_messages_in_place(stage1_msgs, stage=1, state=state)
        _assert_elision_invariants(self, history, stage1_msgs)
        self.assertEqual(res1.stage, 1)
        self.assertGreater(res1.freed_chars, 0)
        tool_contents_1 = [m["content"] for m in stage1_msgs if m["role"] == "tool"]
        # Turn 0 (newest error) preserved
        self.assertNotIn(ELIDED_MARKER, tool_contents_1[0])
        # Turn 1 (write_file > 500 chars, older than last 4) loses its body and path hint
        self.assertIn(ELIDED_MARKER, tool_contents_1[1])
        self.assertIn("tool=write_file", tool_contents_1[1])
        self.assertNotIn("/app/model.py", tool_contents_1[1])
        self.assertNotIn("spoof", tool_contents_1[1])
        # Turn 2 (short < 500 chars) preserved at Stage 1
        self.assertNotIn(ELIDED_MARKER, tool_contents_1[2])
        # Turns 3..6 (last 4 turns) preserved verbatim
        for idx in (3, 4, 5, 6):
            self.assertEqual(
                tool_contents_1[idx],
                [m["content"] for m in history if m["role"] == "tool"][idx],
            )
        # Idempotency check
        stage1_again = deepcopy(stage1_msgs)
        res1_again = elide_messages_in_place(stage1_again, stage=1, state=state)
        self.assertEqual(res1_again.freed_chars, 0)
        self.assertEqual(res1_again.elided_count, 0)
        self.assertEqual(stage1_again, stage1_msgs)

        # Stage 2 keeps last 2 turns (5, 6) + newest error (turn 0), elides turns 1, 2, 3, 4
        stage2_msgs = deepcopy(stage1_msgs)
        res2 = elide_messages_in_place(stage2_msgs, stage=2, state=state)
        _assert_elision_invariants(self, history, stage2_msgs)
        self.assertGreater(res2.freed_chars, 0)
        tool_contents_2 = [m["content"] for m in stage2_msgs if m["role"] == "tool"]
        self.assertNotIn(ELIDED_MARKER, tool_contents_2[0])  # newest error preserved
        self.assertIn(ELIDED_MARKER, tool_contents_2[1])
        self.assertIn(ELIDED_MARKER, tool_contents_2[3])
        self.assertIn("tool=edit_file", tool_contents_2[3])
        self.assertNotIn("/app/result.json", tool_contents_2[3])
        self.assertIn(ELIDED_MARKER, tool_contents_2[4])
        self.assertNotIn(ELIDED_MARKER, tool_contents_2[5])
        self.assertNotIn(ELIDED_MARKER, tool_contents_2[6])
        original_outputs = [m["content"] for m in history if m["role"] == "tool"]
        self.assertEqual(
            [i for i, (old, new) in enumerate(zip(original_outputs, tool_contents_2)) if old != new],
            [1, 2, 3, 4],
        )
        self.assertEqual(tool_contents_2[2], "")

        # Stage 3 keeps ONLY newest turn (6) and attaches deterministic sorted known_files list
        stage3_msgs = deepcopy(stage2_msgs)
        res3 = elide_messages_in_place(stage3_msgs, stage=3, state=state)
        _assert_elision_invariants(self, history, stage3_msgs)
        self.assertGreater(res3.freed_chars, 0)
        tool_contents_3 = [m["content"] for m in stage3_msgs if m["role"] == "tool"]
        for idx in (0, 1, 3, 4, 5):
            self.assertIn(ELIDED_MARKER, tool_contents_3[idx])
        self.assertIn(f"{KNOWN_FILES_MARKER} /app/model.py, /app/result.json]", tool_contents_3[0])
        self.assertEqual(
            [i for i, (old, new) in enumerate(zip(original_outputs, tool_contents_3)) if old != new],
            [0, 1, 2, 3, 4, 5],
        )
        self.assertEqual(
            tool_contents_3[6],
            [m["content"] for m in history if m["role"] == "tool"][6],
        )

    def test_stage_three_known_files_note_fits_the_utf8_byte_budget(self) -> None:
        long_paths = [f"/app/u{i}-" + "\u754c" * 74 + ".txt" for i in range(3)]
        messages = _build_multi_turn_history(num_turns=2)
        state = ElisionState(written_paths={*long_paths, "/app/z.txt"})

        elide_messages_in_place(messages, stage=3, state=state)

        annotations = [
            line
            for msg in messages if msg["role"] == "tool"
            for line in msg["content"].splitlines()
            if line.startswith("[known_files:")
        ]
        self.assertEqual(
            annotations,
            [f"[known_files: {long_paths[0]}, {long_paths[1]}, /app/z.txt]"],
        )
        self.assertLessEqual(len(("\n" + annotations[0]).encode("utf-8")), 512)

    def test_elision_ignores_unmatched_tool_results_at_every_stage(self) -> None:
        history = _build_multi_turn_history(num_turns=6, error_turns={0})
        history[2:2] = [
            {"role": "tool", "tool_call_id": "unmatched", "content": "X" * 1600}
        ]
        history[5:5] = [{"role": "tool", "content": "error: " + "Y" * 1600}]
        history.extend([
            {"role": "user", "content": "Continue"},
            {"role": "tool", "tool_call_id": "unmatched-error", "content": "error: " + "Z" * 1600},
        ])

        for stage, expected in (
            (1, {"call_1"}),
            (2, {"call_1", "call_2", "call_3"}),
            (3, {"call_0", "call_1", "call_2", "call_3", "call_4"}),
        ):
            with self.subTest(stage=stage):
                messages = deepcopy(history)
                elide_messages_in_place(messages, stage=stage, state=ElisionState())
                changed = {
                    old.get("tool_call_id")
                    for old, new in zip(history, messages, strict=True)
                    if old != new
                }
                self.assertEqual(changed, expected)

    def test_reactive_400_context_overflow_recovers_across_stages_over_websocket(self) -> None:
        async def scenario(outcome: str) -> None:
            big_blob = "DATA-" + ("Z" * 2000)
            remaining = 1500.0
            echoed = "synthetic-echoed-prompt-marker"

            def overflow(_request):
                nonlocal remaining
                remaining = 290.0
                raise ModelError(400, f"maximum context length exceeded: {echoed}")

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
                overflow,
                (
                    asyncio.TimeoutError()
                    if outcome == "timed_out"
                    else ModelError(400, "prompt is too long", body="context window overflow")
                ),
                ModelError(400, "token limit exceeded", body="too many tokens"),
                make_tool_reply([
                    ("new", "write_file", {"path": "new.txt", "content": "new"}),
                    ("duplicate", "write_file", {"path": "/app/new.txt", "content": "new"}),
                    ("edited", "edit_file", {"path": "existing.txt", "old_str": "before", "new_str": "after"}),
                    ("refused", "edit_file", {"path": "missing.txt", "old_str": "a", "new_str": "b"}),
                ]),
                make_text_reply("Recovered cleanly after staged elision. Deliverable: /app/deliverable.txt"),
            ]
            client = ScriptedModelClient(steps)
            gate = PreExitGateBridge()
            gate.snapshot = AsyncMock(return_value={})
            gate.inspect = AsyncMock(return_value=(True, [], None, {}))
            server, url = await _run_server(
                client, gate=gate,
                env={**_OVERFLOW_ENV, "HARNESS_SURGICAL_TOOLS": "true", "HARNESS_TIME_PACING": "true"},
            )
            try:
                ev = MockEvaluator(
                    files={"/app/existing.txt": b"before"},
                    exec_handler=lambda cmd, _t: {
                        "ok": True,
                        "exit_code": 0,
                        "output": f"{cmd}\n{big_blob}\n",
                        "truncated": False,
                        "timed_out": False,
                    }
                )
                real_log = taskbridge.Session.log

                async def log(session, text):
                    nonlocal remaining
                    if outcome == "refused" and text.startswith("context_elision:"):
                        remaining = 245.0
                    await real_log(session, text)

                with (
                    patch.object(taskbridge.Session, "time_left", lambda _: remaining),
                    patch.object(taskbridge.Session, "log", log),
                ):
                    result = await ev.run_task(url, "Run 6 steps and survive overflow")
                self.assertEqual([line for line in ev.logs if "model error" in line], [])
                elision_logs = [l for l in ev.logs if l.startswith("context_elision:")]
                if outcome != "recovered":
                    self.assertEqual(result["type"], "error")
                    self.assertEqual(
                        result["message"], "ModelError: model context overflow; replay stopped at deadline"
                    )
                    self.assertNotIn(echoed, str(ev.frames))
                    started = int(outcome == "timed_out")
                    self.assertEqual(len(client.requests), 7 + started)
                    self.assertEqual(len(elision_logs), 1)
                    return

                self.assertEqual(result["type"], "done")
                self.assertIn("Recovered cleanly", result["final_message"])
                self.assertEqual(len(client.requests), 11)

                # Logs record stages 1, 2, 3 with freed_chars > 0
                self.assertEqual(len(elision_logs), 3)
                self.assertRegex(elision_logs[0], r"context_elision: stage=1 freed_chars=[1-9]\d*")
                self.assertRegex(elision_logs[1], r"context_elision: stage=2 freed_chars=[1-9]\d*")
                self.assertRegex(elision_logs[2], r"context_elision: stage=3 freed_chars=[1-9]\d*")

                # Check invariants between pre-overflow request (idx 6) and every post-elision retry (idx 7, 8, 9)
                pre_overflow = client.requests[6]["messages"]
                self.assertNotIn({"role": "user", "content": TIME_PACING_NOTE}, pre_overflow)
                with_pacing = [*pre_overflow, {"role": "user", "content": TIME_PACING_NOTE}]
                for retry_idx in (7, 8, 9):
                    _assert_elision_invariants(
                        self, with_pacing, client.requests[retry_idx]["messages"]
                    )

                # Final Stage 3 request keeps newest tool output (c5) verbatim and lists known created file
                final_tools = {
                    m["tool_call_id"]: m["content"]
                    for m in client.requests[9]["messages"]
                    if m["role"] == "tool"
                }
                self.assertIn(ELIDED_MARKER, final_tools["c1"])
                self.assertIn(ELIDED_MARKER, final_tools["c4"])
                self.assertIn("[known_files: /app/deliverable.txt]", final_tools["c0"])
                self.assertIn("echo step5", final_tools["c5"])
                self.assertNotIn(ELIDED_MARKER, final_tools["c5"])
                final_messages = client.requests[10]["messages"]
                self.assertEqual(final_messages.count({"role": "user", "content": TIME_PACING_NOTE}), 1)
                known_files = [
                    line for m in final_messages if m["role"] == "tool"
                    for line in m["content"].splitlines() if line.startswith(KNOWN_FILES_MARKER)
                ]
                self.assertEqual(
                    known_files,
                    ["[known_files: /app/deliverable.txt, /app/existing.txt, /app/new.txt]"],
                )
                self.assertEqual(ev.files["/app/existing.txt"], b"after")
            finally:
                server.close()
                await server.wait_closed()

        for outcome in ("recovered", "refused", "timed_out"):
            with self.subTest(outcome=outcome):
                asyncio.run(scenario(outcome))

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
            server_a, url_a = await _run_server(client_a, env=_OVERFLOW_ENV)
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
                self.assertEqual(
                    res_a["message"],
                    "ModelError: model context overflow; unrecoverable after stage 3 elision",
                )
                self.assertEqual(len(client_a.requests), 10)
                self.assertEqual(sum(l.startswith("context_elision:") for l in ev_a.logs), 3)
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
            server_b, url_b = await _run_server(client_b, env=_OVERFLOW_ENV)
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

    def test_llama_server_400_is_an_overflow_only_for_its_context_error(self) -> None:
        blob = "Y" * 1800
        unrelated = _llama_server_400(
            "request exceeds the available tool count (3 tools)", "invalid_request_error"
        )

        async def scenario(error: ModelError, env: dict[str, str]):
            client = ScriptedModelClient(
                [make_tool_reply([(f"k{i}", "bash", {"command": f"echo {i}"})]) for i in range(6)]
                + [error, make_text_reply("Finished after the 400.")]
            )
            gate = PreExitGateBridge()
            gate.snapshot = AsyncMock(return_value={})
            gate.inspect = AsyncMock(return_value=(True, [], None, {}))
            server, url = await _run_server(client, gate=gate, env=env)
            histories = []
            call_with_recovery = Agent._call_with_recovery

            async def observe_history(agent, messages, **kwargs):
                if len(client.requests) == 6:
                    histories.append((deepcopy(messages), messages))
                return await call_with_recovery(agent, messages, **kwargs)

            try:
                ev = MockEvaluator(
                    exec_handler=lambda _cmd, _t: {
                        "ok": True,
                        "exit_code": 0,
                        "output": blob,
                        "truncated": False,
                        "timed_out": False,
                    }
                )
                with patch.object(Agent, "_call_with_recovery", observe_history):
                    result = await ev.run_task(url, "Run six steps")
            finally:
                server.close()
                await server.wait_closed()
            elisions = [line for line in ev.logs if line.startswith("context_elision:")]
            ((before_400, live_history),) = histories
            return result, client.requests, elisions, before_400, live_history

        with self.subTest("trimming on"):
            result, requests, elisions, _, _ = asyncio.run(
                scenario(_llama_server_overflow(), _OVERFLOW_ENV)
            )
            self.assertEqual(result["type"], "done", result)
            self.assertEqual(result["final_message"], "Finished after the 400.")
            self.assertEqual(len(requests), 8)
            self.assertEqual(len(elisions), 1)
            self.assertRegex(elisions[0], r"^context_elision: stage=1 freed_chars=[1-9]\d*$")
            before, after = requests[6]["messages"], requests[7]["messages"]
            _assert_elision_invariants(self, before, after)
            original_tools = [m for m in before if m["role"] == "tool"]
            retried_tools = [m for m in after if m["role"] == "tool"]
            self.assertEqual(len(original_tools), 6)
            self.assertTrue(all(blob in m["content"] for m in original_tools))
            for original, trimmed in zip(original_tools[:2], retried_tools[:2]):
                self.assertIn(ELIDED_MARKER, trimmed["content"])
                self.assertLess(len(trimmed["content"]), len(original["content"]))
            self.assertEqual(retried_tools[2:], original_tools[2:])

        for name, error, env, message in (
            (
                "trimming off",
                _llama_server_overflow(),
                {},
                "ModelError: model context overflow; stopping without rewriting history",
            ),
            ("unrelated 400", unrelated, _OVERFLOW_ENV, f"ModelError: {unrelated}"),
        ):
            with self.subTest(name):
                result, requests, elisions, before_400, live_history = asyncio.run(
                    scenario(error, env)
                )
                self.assertEqual(result["type"], "error")
                self.assertEqual(result["message"], message)
                self.assertEqual(len(requests), 7)
                self.assertEqual(elisions, [])
                self.assertEqual(live_history, before_400)
                outputs = [m["content"] for m in before_400 if m["role"] == "tool"]
                self.assertEqual(len(outputs), 6)
                self.assertTrue(all(blob in output for output in outputs))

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

            server, url = await _run_server(
                client, gate=gate,
                env={**_OVERFLOW_ENV, "HARNESS_CONTEXT_BUDGET_TOKENS": "100000"},
            )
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
                compacted = req7_tools["p_old"]
                original = next(
                    m["content"]
                    for m in client.requests[6]["messages"]
                    if m.get("tool_call_id") == "p_old"
                )
                self.assertIn(ELIDED_MARKER, compacted)
                self.assertNotIn("echo old_big_output", compacted)
                self.assertNotIn(str(len(original)), compacted)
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
                self.assertIn("[known_files: /app/out.py]", req9_tools["p0"])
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
                {"path": "/app/code.py", "old_str": "gamma = 3", "new_str": "x", "expected_count": None},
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
            session.files["/app/pair.txt"] = b"foo\r\nbar\nfoo\r\n"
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
            self.assertEqual(session.files["/app/pair.txt"], b"baz\r\nbar\nbaz\r\n")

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
                {"path": "/app/big.txt", "start_line": None},
                {"path": "/app/big.txt", "end_line": None},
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

    def test_truncated_read_guidance_accounts_for_lines_in_the_selection(self) -> None:
        async def scenario() -> None:
            session = _ClockSession()
            session.files["/app/mixed.txt"] = (
                b"first\n" + b"x" * 60_000 + b"\r\n" + b"ordinary\n" * 7_000
            )
            runner = ToolRunner(session, enable_surgical_tools=True)

            for bounds, has_long_line in (
                ({}, True),
                ({"start_line": 2, "end_line": 2}, True),
                ({"start_line": 2}, True),
                ({"end_line": 2}, True),
                ({"start_line": 3}, False),
            ):
                with self.subTest(bounds=bounds):
                    output = await runner.run({
                        "function": {
                            "name": "read_file",
                            "arguments": {"path": "mixed.txt", **bounds},
                        },
                    })
                    notice = output.split("\n", 1)[0]
                    self.assertIn("truncated=true", notice)
                    self.assertLessEqual(len(output), 60_000)
                    if has_long_line:
                        self.assertIn("bash using byte offsets", notice)
                        self.assertNotIn("start_line=", notice)
                    else:
                        self.assertIn("read_file(path=", notice)
                        self.assertIn("start_line=", notice)
                        self.assertIn("end_line=", notice)
            self.assertEqual(session.write_calls, [])

        asyncio.run(scenario())

    def test_serve_surgical_contract_and_pacing_on_transient_retry(self) -> None:
        async def scenario() -> None:
            remaining = 1500.0
            original = b"one\r\ntwo\r\ntwo\r\n"
            non_utf8 = b"\xff beta\n"

            def transient(_request):
                nonlocal remaining
                remaining = 299.0
                raise ModelError(429, "rate limited")

            client = ScriptedModelClient([
                make_tool_reply([
                    ("range", "read_file", {"path": "small.txt", "start_line": 2, "end_line": 2}),
                    ("large", "read_file", {"path": "large.txt"}),
                    ("bridge", "read_file", {"path": "oversize.txt", "start_line": 1, "end_line": 2}),
                    ("eval", "bash", {"command": "evaluator-only"}),
                    ("both", "bash", {"command": "both"}),
                    ("mismatch", "edit_file", {"path": "small.txt", "old_str": "two", "new_str": "bad"}),
                    ("invalid-utf8", "edit_file", {"path": "legacy.txt", "old_str": "beta", "new_str": "new"}),
                ]),
                transient,
                make_text_reply("Checked tool results."),
            ])
            gate = PreExitGateBridge()
            gate.snapshot = AsyncMock(return_value={})
            gate.inspect = AsyncMock(return_value=(True, [], None, {}))
            server, url = await _run_server(
                client, gate=gate,
                env={"HARNESS_SURGICAL_TOOLS": "true", "HARNESS_TIME_PACING": "true"},
            )
            try:
                ev = MockEvaluator(
                    files={"/app/small.txt": original, "/app/legacy.txt": non_utf8,
                           "/app/large.txt": b"long line\n" * 7000},
                    exec_handler=lambda cmd, _: {
                        "ok": True, "exit_code": 0, "truncated": True,
                        "output": "x" * (17 if cmd == "evaluator-only" else 35_000),
                    },
                )
                read = ev._handle_read

                def capped_read(msg):
                    if msg["path"] == "/app/oversize.txt":
                        return {"ok": True, "size": 11_000_000, "truncated": True, "content_b64": ""}
                    return read(msg)

                with (
                    patch.object(ev, "_handle_read", side_effect=capped_read),
                    patch.object(taskbridge.Session, "time_left", lambda _: remaining),
                    patch("harness.agent.RETRY_WAITS", (0.0,)),
                ):
                    result = await ev.run_task(url, "Exercise surgical tools")
                self.assertEqual(result["type"], "done")
                self.assertEqual(len(client.requests), 3)
                outputs = {
                    m["tool_call_id"]: m["content"]
                    for m in client.requests[-1]["messages"] if m["role"] == "tool"
                }
                self.assertEqual(
                    outputs["range"],
                    "[read_file path=/app/small.txt lines 2-2 of 3 truncated=false]\ntwo\r\n",
                )
                self.assertIn("total_chars=70000", outputs["large"])
                self.assertIn("truncated=true", outputs["large"])
                self.assertIn("Use bash with sed, head, or tail", outputs["bridge"])
                self.assertNotIn("read it in parts", outputs["bridge"])
                self.assertIn("by=evaluator captured_chars=17", outputs["eval"])
                self.assertIn("output truncated by the evaluator", outputs["both"])
                self.assertIn("by=harness captured_chars=35000", outputs["both"])
                self.assertLessEqual(len(outputs["both"]), 30_000)
                self.assertIn("found 2", outputs["mismatch"])
                self.assertIn("requires UTF-8 text", outputs["invalid-utf8"])
                self.assertEqual(ev.files["/app/small.txt"], original)
                self.assertEqual(ev.files["/app/legacy.txt"], non_utf8)
                self.assertFalse(any(frame["type"] == "write_file" for frame in ev.frames))
                pacing = {"role": "user", "content": TIME_PACING_NOTE}
                self.assertNotIn(pacing, client.requests[1]["messages"])
                self.assertEqual(client.requests[2]["messages"].count(pacing), 1)
                self.assertEqual([log for log in ev.logs if log.startswith("time_pacing:")],
                                 ["time_pacing: noticed remaining_sec=299.0"])
            finally:
                server.close()
                await server.wait_closed()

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
    def test_cancel_zero_file_pre_exit_gate_and_144_mcp_tools_with_all_flags_enabled(self) -> None:
        async def scenario() -> None:
            env = {**_OVERFLOW_ENV, "HARNESS_SURGICAL_TOOLS": "true", "HARNESS_TIME_PACING": "true"}

            # 1) Cancellation smoke over real WebSocket.
            async def slow_model(_req: dict[str, Any]):
                await asyncio.sleep(30.0)
                return make_text_reply("too late")

            cancel_client = ScriptedModelClient([slow_model])
            server1, url1 = await _run_server(cancel_client, env=env)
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
                server2, url2 = await _run_server(gate_client, env=env)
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
            sorted_catalog = sorted(catalog, key=lambda t: t["name"])
            offset = 0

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

            def list_page():
                return make_tool_reply([
                    (f"m{offset}", "mcp_list_tools", {"server": "cad", "offset": offset}),
                ])

            def next_page(request):
                nonlocal offset
                page = json.loads(request["messages"][-1]["content"])
                expected_end = min(offset + 50, len(catalog))
                self.assertEqual(page["tools"], sorted_catalog[offset:expected_end])
                self.assertIs(page["has_more"], expected_end < len(catalog))
                if not page["has_more"]:
                    self.assertIsNone(page["next_offset"])
                    return make_text_reply("Enumerated all 144 tools with all PR-2 flags enabled.")
                self.assertEqual(page["next_offset"], expected_end)
                self.assertGreater(page["next_offset"], offset)
                offset = page["next_offset"]
                return list_page()

            mcp_client = ScriptedModelClient([list_page(), next_page, next_page, next_page])
            gate3 = PreExitGateBridge()
            gate3.snapshot = AsyncMock(return_value={})
            gate3.inspect = AsyncMock(return_value=(True, [], None, {}))
            server3, url3 = await _run_server(mcp_client, env=env, gate=gate3)
            try:
                ev3 = MockEvaluator(
                    mcp_servers=[{"name": "cad", "url": "http://127.0.0.1:8123/mcp"}],
                    http_handler=http_handler,
                )
                res3 = await ev3.run_task(url3, "Enumerate all 144 MCP tools")
                self.assertEqual(res3["type"], "done")
                self.assertEqual(len(mcp_client.requests), 4)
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
                self.assertEqual(recovered, sorted_catalog)
            finally:
                server3.close()
                await server3.wait_closed()

        asyncio.run(scenario())


if __name__ == "__main__":
    unittest.main()
