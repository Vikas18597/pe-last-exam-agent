"""End-to-end WebSocket protocol, MCP, cancellation, concurrency, and error tests."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import time
import unittest
from typing import Any, Callable
from unittest.mock import AsyncMock, patch

from harness import VENDOR_DIR  # noqa: F401
from harness.agent import WRAP_UP_NOTE, make_handler
from harness.config import Settings
from harness.context_elision import is_error_tool_output
from harness.gate_bridge import PreExitGateBridge
from harness.model_client import ModelError, ModelReply, OpenAIModelClient, Usage
from harness.model_rules import build_request
from harness.tools import ToolRunner
import taskbridge
import websockets

from tests.fakes import ScriptedModelClient, make_text_reply, make_tool_reply
from tests.mock_evaluator import MockEvaluator


async def _run_server(handler):
    async def on_connect(ws):
        await taskbridge._session(ws, handler)

    server = await websockets.serve(on_connect, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    return server, f"ws://127.0.0.1:{port}"


class ProtocolAndErrorTests(unittest.TestCase):
    def test_full_handshake_tools_and_parallel_reads(self) -> None:
        async def scenario() -> None:
            client = ScriptedModelClient(
                [
                    make_tool_reply(
                        [("c1", "write_file", {"path": "out.txt", "content": "HELLO"})],
                        usage=Usage(1000, 40, 0),
                    ),
                    make_tool_reply(
                        [
                            ("c2", "read_file", {"path": "out.txt"}),
                            ("c3", "read_file", {"path": "/app/input.txt"}),
                        ],
                        usage=Usage(1300, 30, 950),
                    ),
                    make_text_reply(
                        "Wrote /app/out.txt with HELLO.",
                        usage=Usage(1500, 25, 1250),
                    ),
                ]
            )
            settings = Settings()
            server, url = await _run_server(make_handler(client, settings))
            try:
                ev = MockEvaluator(files={"/app/input.txt": b"INPUT"})
                result = await ev.run_task(url, "Write HELLO to /app/out.txt")
                self.assertEqual(result["type"], "done")
                self.assertIn("HELLO", result["final_message"])
                self.assertEqual(ev.files["/app/out.txt"], b"HELLO")
                read_results = {
                    message["tool_call_id"]: message["content"]
                    for message in client.requests[2]["messages"]
                    if message["role"] == "tool"
                    and message["tool_call_id"] in ("c2", "c3")
                }
                self.assertEqual(read_results, {"c2": "HELLO", "c3": "INPUT"})
                self.assertEqual(
                    [frame["path"] for frame in ev.frames if frame["type"] == "read_file"],
                    ["/app/out.txt", "/app/input.txt"],
                )
                self.assertEqual(len(ev.usage_frames), 3)
                self.assertEqual(ev.usage_frames[1]["cache_read_tokens"], 950)
            finally:
                server.close()
                await server.wait_closed()

        asyncio.run(scenario())

    def test_visible_text_of_each_turn_is_logged_without_changing_the_run(self) -> None:
        async def scenario() -> None:
            final = "Done. " + "x" * 25_000
            steps = [
                make_tool_reply([("c1", "write_file", {"path": "a.txt", "content": "A"})], content="First I write A.\nThen B."),
                make_tool_reply([("c2", "write_file", {"path": "b.txt", "content": "B"})]),
                make_text_reply(final),
            ]
            client = ScriptedModelClient(steps)
            server, url = await _run_server(make_handler(client, Settings()))
            try:
                ev = MockEvaluator()
                result = await ev.run_task(url, "Write A and B")
            finally:
                server.close()
                await server.wait_closed()
            self.assertEqual((result["type"], result["final_message"]), ("done", final))
            self.assertEqual(ev.files, {"/app/a.txt": b"A", "/app/b.txt": b"B"})
            texts = [line for line in ev.logs if line.startswith("text of turn ")]
            self.assertEqual(texts[0], "text of turn 1: First I write A.\nThen B.")
            self.assertTrue(texts[1].startswith("text of turn 3: Done. x"))
            self.assertEqual(len(texts), 2)
            sent = client.requests[-1]["messages"]
            self.assertEqual([m["role"] for m in sent], ["system", "user", "assistant", "tool", "assistant", "tool"])
            self.assertEqual([sent[2], sent[4]], [steps[0].raw_message, steps[1].raw_message])

        asyncio.run(scenario())

    def test_mcp_list_and_call_via_http_frame(self) -> None:
        async def scenario() -> None:
            rpc_requests: list[dict[str, Any]] = []

            def http_handler(msg: dict[str, Any]) -> dict[str, Any]:
                body = json.loads(msg["body"].decode("utf-8"))
                rpc_requests.append(body)
                method = body.get("method")
                rid = body.get("id")
                if method == "initialize":
                    resp = {
                        "jsonrpc": "2.0",
                        "id": rid,
                        "result": {
                            "protocolVersion": "2025-03-26",
                            "capabilities": {},
                            "serverInfo": {"name": "apps", "version": "1.0"},
                        },
                    }
                    headers = {"Mcp-Session-Id": "sess-1", "Content-Type": "application/json"}
                elif method == "notifications/initialized":
                    return {"ok": True, "status": 202, "headers": {}, "body_b64": "", "truncated": False}
                elif method == "tools/list":
                    resp = {
                        "jsonrpc": "2.0",
                        "id": rid,
                        "result": {
                            "tools": [
                                {
                                    "name": "secret_word",
                                    "description": "Return secret word",
                                    "inputSchema": {"type": "object", "properties": {}},
                                }
                            ]
                        },
                    }
                    headers = {"Content-Type": "application/json"}
                elif method == "tools/call":
                    resp = {
                        "jsonrpc": "2.0",
                        "id": rid,
                        "result": {
                            "content": [{"type": "text", "text": "QUARTZ-42"}],
                            "isError": False,
                        },
                    }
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

            client = ScriptedModelClient(
                [
                    make_tool_reply([("m1", "mcp_list_tools", {"server": "apps"})]),
                    make_tool_reply(
                        [
                            ("m2", "mcp_call_tool", {"server": "apps", "tool": "secret_word"}),
                            ("m3", "mcp_call_tool", {"server": "apps", "tool": "secret_word", "arguments": {}}),
                        ]
                    ),
                    make_text_reply("MCP lookup complete."),
                ]
            )
            settings = Settings()
            server, url = await _run_server(make_handler(client, settings))
            try:
                ev = MockEvaluator(
                    mcp_servers=[{"name": "apps", "url": "http://127.0.0.1:8123/mcp"}],
                    http_handler=http_handler,
                )
                result = await ev.run_task(url, "Call secret_word")
                self.assertEqual(result["type"], "done")
                self.assertEqual(
                    [request["method"] for request in rpc_requests],
                    ["initialize", "notifications/initialized", "tools/list", "tools/call", "tools/call"],
                )
                self.assertTrue(all(request["jsonrpc"] == "2.0" for request in rpc_requests))
                self.assertEqual(rpc_requests[2]["params"], {})
                self.assertEqual(
                    rpc_requests[3]["params"],
                    {"name": "secret_word", "arguments": {}},
                )
                self.assertEqual(
                    rpc_requests[4]["params"],
                    {"name": "secret_word", "arguments": {}},
                )
                self.assertEqual(
                    json.loads(client.requests[1]["messages"][-1]["content"]),
                    {
                        "server": "apps",
                        "total_tools": 1,
                        "filtered_tools": 1,
                        "offset": 0,
                        "limit": 50,
                        "returned": 1,
                        "has_more": False,
                        "next_offset": None,
                        "tools": [
                            {
                                "name": "secret_word",
                                "description": "Return secret word",
                                "inputSchema": {"type": "object", "properties": {}},
                            }
                        ],
                    },
                )
                self.assertEqual(
                    client.requests[2]["messages"][-2],
                    {"role": "tool", "tool_call_id": "m2", "content": "QUARTZ-42"},
                )
                self.assertEqual(
                    client.requests[2]["messages"][-1],
                    {"role": "tool", "tool_call_id": "m3", "content": "QUARTZ-42"},
                )
            finally:
                server.close()
                await server.wait_closed()

        asyncio.run(scenario())

    def test_cancel_returns_done_not_error_quickly(self) -> None:
        async def scenario() -> None:
            async def slow_model(_req: dict[str, Any]):
                await asyncio.sleep(30.0)
                return make_text_reply("too late")

            client = ScriptedModelClient([slow_model])
            settings = Settings()
            server, url = await _run_server(make_handler(client, settings))
            try:
                ev = MockEvaluator()
                t0 = time.monotonic()
                result = await ev.run_task(url, "Long task", cancel_after=0.15)
                elapsed = time.monotonic() - t0
                self.assertEqual(result["type"], "done")
                self.assertLess(elapsed, 3.0)
            finally:
                server.close()
                await server.wait_closed()

        asyncio.run(scenario())

    def test_context_overflow_fails_without_mutating_main_or_repair_history(self) -> None:
        async def scenario(in_repair: bool) -> None:
            big_output = "A" * 5000
            steps = [
                ModelError(429, "rate limited"),
                make_tool_reply(
                    [("c1", "bash", {"command": "echo big"})],
                    content="Working on the deliverable.",
                ),
            ]
            if in_repair:
                steps.append(make_text_reply("Original summary."))
            steps.append(
                ModelError(400, "maximum context length exceeded", body="too many tokens")
            )
            client = ScriptedModelClient(steps)
            gate = PreExitGateBridge()
            gate.snapshot = AsyncMock(return_value={})
            gate.inspect = AsyncMock(
                return_value=(False, ["INVALID_JSON: /app/result.json"], "Repair JSON.", {})
            )
            server, url = await _run_server(make_handler(client, Settings(), gate_bridge=gate))
            try:
                ev = MockEvaluator(
                    exec_handler=lambda _cmd, _t: {
                        "ok": True,
                        "exit_code": 0,
                        "output": big_output,
                        "truncated": False,
                        "timed_out": False,
                    }
                )
                with (
                    patch("harness.agent.RETRY_WAITS", (0.0,)),
                    patch("harness.agent.build_request", wraps=build_request) as request_builder,
                ):
                    result = await ev.run_task(url, "Run noisy command")
                    history = request_builder.call_args.args[1]
                self.assertEqual(result["type"], "error")
                self.assertIn("context overflow", result["message"])
                self.assertEqual(len(client.requests), 4 if in_repair else 3)
                self.assertEqual(
                    json.dumps(history, sort_keys=True).encode("utf-8"),
                    json.dumps(client.requests[-1]["messages"], sort_keys=True).encode("utf-8"),
                )
                for previous, current in zip(client.requests, client.requests[1:]):
                    self.assertEqual(
                        current["messages"][:len(previous["messages"])],
                        previous["messages"],
                    )
                tool_result = next(
                    message
                    for message in client.requests[-1]["messages"]
                    if message["role"] == "tool"
                )
                self.assertEqual(tool_result["content"], f"exit code 0\n{big_output}")
                self.assertEqual(gate.inspect.await_count, 1 if in_repair else 0)
            finally:
                server.close()
                await server.wait_closed()

        for in_repair in (False, True):
            with self.subTest(in_repair=in_repair):
                asyncio.run(scenario(in_repair))

    def test_non_context_400_is_not_retried(self) -> None:
        async def scenario_400_stop() -> None:
            client = ScriptedModelClient([ModelError(400, "invalid request schema")])
            settings = Settings()
            server, url = await _run_server(make_handler(client, settings))
            try:
                ev = MockEvaluator()
                result = await ev.run_task(url, "Bad request test")
                self.assertEqual(result["type"], "error")
                self.assertIn("invalid request schema", result["message"])
                self.assertEqual(len(client.requests), 1)
            finally:
                server.close()
                await server.wait_closed()

        asyncio.run(scenario_400_stop())

    def test_terminal_errors_do_not_publish_stale_main_repair_or_wrap_up_summaries(self) -> None:
        async def scenario(phase: str, status: int | None, message: str) -> None:
            stale = (
                make_text_reply("Original defective summary.")
                if phase == "repair"
                else make_tool_reply([("c1", "bash", {"command": "true"})], content="Working summary.")
            )
            failures = [ModelError(status, message)]
            if status is None or status == 503:
                failures.append(ModelError(status, message))
            steps = failures if phase == "wrap_up" else [stale, *failures]
            client = ScriptedModelClient(steps)
            gate = PreExitGateBridge()
            gate.snapshot = AsyncMock(return_value={})
            gate.inspect = AsyncMock(return_value=(False, ["INVALID_JSON: /app/result.json"], "Repair JSON.", {}))
            server, url = await _run_server(make_handler(client, Settings(), gate_bridge=gate))
            try:
                limits = {"agent_timeout_sec": 60} if phase == "wrap_up" else None
                with patch("harness.agent.RETRY_WAITS", (0.0,)):
                    result = await MockEvaluator().run_task(url, "Complete deliverables", limits=limits)
                self.assertEqual(result["type"], "error")
                transient_wrap_up = phase == "wrap_up" and (status is None or status == 503)
                self.assertIn(
                    "no final model output after wrap-up retry limit" if transient_wrap_up else message,
                    result["message"],
                )
                self.assertNotIn("final_message", result)
                self.assertEqual(len(client.requests), len(steps))
                self.assertEqual(gate.inspect.await_count, 1 if phase == "repair" else 0)
            finally:
                server.close()
                await server.wait_closed()

        for phase in ("main", "repair", "wrap_up"):
            for status, message in (
                (400, "invalid request schema"),
                (401, "unauthorized"),
                (503, "service unavailable"),
                (None, "model returned empty choices"),
            ):
                with self.subTest(phase=phase, status=status):
                    asyncio.run(scenario(phase, status, message))

    def test_incomplete_replies_never_publish_or_execute_in_any_loop(self) -> None:
        async def scenario(phase: str, has_tools: bool, reason: str) -> None:
            reply = (
                make_tool_reply(
                    [
                        ("first", "write_file", {"path": "bad.txt", "content": "BAD"}),
                        ("bad", "write_file", {"path": "truncated.txt", "content": "BAD"}),
                    ],
                    content="Partial tool output must not become a summary.",
                )
                if has_tools
                else make_text_reply(
                    "" if reason == "length" else "Partial output must not become a summary."
                )
            )
            reply.finish_reason = reason
            if has_tools:
                reply.tool_calls[-1]["function"]["arguments"] = '{"path":'
            attempts = 1
            if reason == "length":
                attempts = 2 if phase == "wrap_up" else 4
            steps = [reply] * attempts
            if phase == "repair":
                steps.insert(0, make_text_reply("Original summary."))
            client = ScriptedModelClient(steps)
            gate = PreExitGateBridge()
            gate.snapshot = AsyncMock(return_value={})
            gate.inspect = AsyncMock(
                return_value=(False, ["INVALID_JSON: /app/result.json"], "Repair JSON.", {})
            )
            server, url = await _run_server(make_handler(client, Settings(), gate_bridge=gate))
            try:
                ev = MockEvaluator()
                limits = {"agent_timeout_sec": 60} if phase == "wrap_up" else None
                with patch("harness.agent.build_request", wraps=build_request) as request_builder:
                    result = await ev.run_task(url, "Complete the deliverable", limits=limits)
                    history = request_builder.call_args.args[1]
                self.assertEqual(result["type"], "error")
                self.assertIn("incomplete model output", result["message"])
                self.assertIn(repr(reason), result["message"])
                self.assertNotIn("final_message", result)
                self.assertEqual(len(client.requests), len(steps))
                self.assertEqual(
                    sum(line.startswith("output_limit_cut:") for line in ev.logs),
                    attempts if reason == "length" else 0,
                )
                self.assertEqual(history, client.requests[-1]["messages"])
                self.assertEqual(ev.files, {})
                self.assertFalse(any(frame["type"] == "write_file" for frame in ev.frames))
                self.assertEqual(gate.inspect.await_count, 1 if phase == "repair" else 0)
                self.assertEqual(len(ev.usage_frames), len(client.requests))
            finally:
                server.close()
                await server.wait_closed()

        for phase in ("main", "repair", "wrap_up"):
            for has_tools in (False, True):
                for reason in ("length", "content_filter", ""):
                    with self.subTest(phase=phase, has_tools=has_tools, reason=reason):
                        asyncio.run(scenario(phase, has_tools, reason))

    def test_blank_final_replies_raise_error_without_publishing_stale_text(self) -> None:
        async def scenario(phase: str, blank_content: str | None) -> None:
            blank = make_text_reply("")
            blank.content = blank_content
            blank.finish_reason = "stop"
            if phase == "repair":
                steps = [make_text_reply("Original defective summary."), blank]
            elif phase == "wrap_up":
                steps = [blank]
            else:
                steps = [
                    make_tool_reply(
                        [("c1", "bash", {"command": "true"})],
                        content="Earlier working progress text.",
                    ),
                    blank,
                ]
            client = ScriptedModelClient(steps)
            gate = PreExitGateBridge()
            gate.snapshot = AsyncMock(return_value={})
            gate.inspect = AsyncMock(
                return_value=(False, ["INVALID_JSON: /app/result.json"], "Repair JSON.", {})
            )
            server, url = await _run_server(make_handler(client, Settings(), gate_bridge=gate))
            try:
                limits = {"agent_timeout_sec": 60} if phase == "wrap_up" else None
                result = await MockEvaluator().run_task(url, "Complete deliverable", limits=limits)
                self.assertEqual(result["type"], "error")
                self.assertIn("empty final model output", result["message"])
                self.assertNotIn("final_message", result)
                self.assertEqual(gate.inspect.await_count, 1 if phase == "repair" else 0)
            finally:
                server.close()
                await server.wait_closed()

        for phase in ("main", "repair", "wrap_up"):
            for blank_content in ("", "   \n\t  ", None):
                with self.subTest(phase=phase, blank_content=blank_content):
                    asyncio.run(scenario(phase, blank_content))

    def test_concurrent_sessions_are_isolated(self) -> None:
        async def scenario() -> None:
            async def echo_model(req: dict[str, Any]):
                user_text = req["messages"][1]["content"]
                await asyncio.sleep(0.05)
                return make_text_reply(f"ANS:{user_text}")

            client = ScriptedModelClient([echo_model, echo_model])
            settings = Settings()
            server, url = await _run_server(make_handler(client, settings))
            try:
                ev1, ev2 = MockEvaluator(), MockEvaluator()
                r1, r2 = await asyncio.gather(
                    ev1.run_task(url, "TASK-ONE"),
                    ev2.run_task(url, "TASK-TWO"),
                )
                self.assertEqual(r1["final_message"], "ANS:TASK-ONE")
                self.assertEqual(r2["final_message"], "ANS:TASK-TWO")
            finally:
                server.close()
                await server.wait_closed()

        asyncio.run(scenario())

    def test_scripted_model_client_raises_when_exhausted(self) -> None:
        async def scenario() -> None:
            empty = ScriptedModelClient([])
            with self.assertRaisesRegex(
                AssertionError, r"ScriptedModelClient exhausted after 1 request\(s\)"
            ):
                await empty.complete({"messages": []})
            self.assertEqual(len(empty.requests), 1)

            single = ScriptedModelClient([make_text_reply("ok")])
            reply = await single.complete({"messages": [{"role": "user", "content": "hi"}]})
            self.assertEqual(reply.content, "ok")
            with self.assertRaisesRegex(
                AssertionError, r"ScriptedModelClient exhausted after 2 request\(s\)"
            ):
                await single.complete({"messages": []})
            self.assertEqual(len(single.requests), 2)

        asyncio.run(scenario())


def _cut(reply: ModelReply, *, broken: bool = False) -> ModelReply:
    reply.finish_reason = "length"
    if broken:
        reply.tool_calls[-1]["function"]["arguments"] = '{"path":'
    return reply


def _cut_calls(*, broken: bool = False) -> ModelReply:
    return _cut(
        make_tool_reply(
            [
                ("cut1", "write_file", {"path": "one.txt", "content": "CUTBODY"}),
                ("cut2", "write_file", {"path": "two.txt", "content": "CUTBODY"}),
            ],
            content="CUTTEXT",
        ),
        broken=broken,
    )


class OutputLimitRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def _run(
        self,
        steps: list[Any],
        *,
        repair: bool = False,
        limits: dict[str, Any] | None = None,
        cancel_after: float | None = None,
    ) -> tuple[dict[str, Any], ScriptedModelClient, MockEvaluator]:
        client = ScriptedModelClient(steps)
        gate = PreExitGateBridge()
        gate.snapshot = AsyncMock(return_value={})
        gate.inspect = AsyncMock(
            return_value=(False, ["INVALID_JSON: /app/result.json"], "Repair JSON.", {})
            if repair
            else (True, [], "", {})
        )
        server, url = await _run_server(make_handler(client, Settings(), gate_bridge=gate))
        ev = MockEvaluator()
        try:
            result = await ev.run_task(
                url, "Complete the deliverable", limits=limits, cancel_after=cancel_after
            )
        finally:
            server.close()
            await server.wait_closed()
        # Every reply is reported, and no request rewrites earlier history.
        for previous, current in zip(client.requests, client.requests[1:]):
            self.assertEqual(
                current["messages"][: len(previous["messages"])], previous["messages"]
            )
        # Only the step-text line may show what the model wrote.
        other = [line for line in ev.logs if not line.startswith("text of turn ")]
        self.assertFalse(any("CUT" in line for line in other), other)
        return result, client, ev

    @staticmethod
    def _cut_logs(ev: MockEvaluator) -> list[str]:
        return [line for line in ev.logs if line.startswith("output_limit_cut:")]

    @staticmethod
    def _added(client: ScriptedModelClient, index: int) -> list[dict[str, Any]]:
        """Messages that request `index` adds to the one before it."""
        before = len(client.requests[index - 1]["messages"])
        return client.requests[index]["messages"][before:]

    async def test_cut_tool_batch_runs_nothing_and_leaves_no_trace(self) -> None:
        for broken in (True, False):
            with self.subTest(broken=broken):
                cut = _cut_calls(broken=broken)
                cut.usage = Usage(1000, 32000, 0)
                result, client, ev = await self._run([cut, make_text_reply("All done.")])
                self.assertEqual(result["type"], "done")
                self.assertEqual(result["final_message"], "All done.")
                self.assertEqual(ev.files, {})
                self.assertFalse(any(frame["type"] == "write_file" for frame in ev.frames))
                self.assertEqual(len(client.requests), 2)
                (note,) = self._added(client, 1)
                self.assertEqual(note["role"], "user")
                self.assertIn("No tool ran", note["content"])
                self.assertIn("smaller parts", note["content"])
                self.assertNotIn("CUT", json.dumps(client.requests[1]["messages"]))
                self.assertEqual(
                    self._cut_logs(ev), ["output_limit_cut: case=tool_calls consecutive=1"]
                )
                self.assertEqual(
                    [frame["output_tokens"] for frame in ev.usage_frames], [32000, 80]
                )

    async def test_cut_text_is_replayed_unchanged_and_joined_when_completed(self) -> None:
        first = _cut(make_text_reply(
            "CUT one, ", extra={"extra_content": {"google": {"thought_signature": "sig-1"}}}
        ))
        second = _cut(make_text_reply("CUT two, "))
        result, client, ev = await self._run([first, second, make_text_reply("three.")])
        self.assertEqual(result["type"], "done")
        self.assertEqual(result["final_message"], "CUT one, CUT two, three.")
        for index, reply in ((1, first), (2, second)):
            replayed, note = self._added(client, index)
            self.assertEqual(replayed, reply.raw_message)
            self.assertEqual(note["role"], "user")
            self.assertIn("Continue exactly where it stopped", note["content"])
        self.assertEqual(
            self._added(client, 1)[0]["extra_content"]["google"]["thought_signature"], "sig-1"
        )
        self.assertEqual(
            self._cut_logs(ev),
            [
                "output_limit_cut: case=text consecutive=1",
                "output_limit_cut: case=text consecutive=2",
            ],
        )
        self.assertEqual(len(ev.usage_frames), 3)

    async def test_cut_text_that_turns_into_tool_calls_is_not_joined_later(self) -> None:
        for continuation in (
            [make_tool_reply([("c1", "bash", {"command": "true"})], content="tail.")],
            [_cut_calls(), make_tool_reply([("c1", "bash", {"command": "true"})])],
        ):
            with self.subTest(steps=len(continuation)):
                result, _, _ = await self._run(
                    [
                        _cut(make_text_reply("CUT plan ")),
                        *continuation,
                        make_text_reply("Final answer."),
                    ]
                )
                self.assertEqual(result["type"], "done")
                self.assertEqual(result["final_message"], "Final answer.")

    async def test_cancel_after_a_cut_never_publishes_a_fragment(self) -> None:
        async def slow(_request: dict[str, Any]) -> ModelReply:
            await asyncio.sleep(30.0)
            return make_text_reply("too late")

        progress = make_tool_reply(
            [("c1", "bash", {"command": "true"})], content="Accepted progress."
        )
        tail = make_tool_reply([("c2", "bash", {"command": "true"})], content="only a tail.")
        for steps in (
            [progress, _cut(make_text_reply("CUT start ")), slow],
            [progress, _cut(make_text_reply("CUT start ")), tail, slow],
        ):
            with self.subTest(steps=len(steps)):
                result, client, _ = await self._run(steps, cancel_after=1.0)
                self.assertEqual(result["type"], "done")
                self.assertEqual(result["final_message"], "Accepted progress.")
                self.assertEqual(len(client.requests), len(steps))

    async def test_hidden_only_cut_is_dropped_and_asked_again(self) -> None:
        for content in ("", " \n\t"):
            with self.subTest(content=content):
                cut = _cut(make_text_reply(content, extra={"extra_content": {"sig": "CUTSIG"}}))
                result, client, ev = await self._run([cut, make_text_reply("Short answer.")])
                self.assertEqual(result["type"], "done")
                self.assertEqual(result["final_message"], "Short answer.")
                (note,) = self._added(client, 1)
                self.assertEqual(note["role"], "user")
                self.assertIn("concise, complete answer", note["content"])
                self.assertEqual(
                    self._cut_logs(ev),
                    ["output_limit_cut: case=hidden_reasoning consecutive=1"],
                )

    async def test_third_cut_in_a_row_forces_one_wrap_up(self) -> None:
        for third in (_cut_calls(), _cut(make_text_reply("CUT text ")), _cut(make_text_reply(""))):
            with self.subTest(third=third.content):
                result, client, ev = await self._run(
                    [
                        _cut_calls(broken=True),
                        _cut(make_text_reply("CUT text ")),
                        third,
                        make_text_reply("Forced summary."),
                    ]
                )
                self.assertEqual(result["type"], "done")
                self.assertEqual(result["final_message"], "Forced summary.")
                self.assertEqual(len(client.requests), 4)
                self.assertEqual(
                    [request["tool_choice"] for request in client.requests],
                    ["auto", "auto", "auto", "none"],
                )
                self.assertEqual(
                    client.requests[3]["messages"][-1],
                    {"role": "user", "content": WRAP_UP_NOTE},
                )
                if third.tool_calls:
                    self.assertEqual(
                        self._added(client, 3),
                        [
                            {
                                "role": "user",
                                "content": "Your last reply hit the output limit and was "
                                "discarded. No tool ran.",
                            },
                            {"role": "user", "content": WRAP_UP_NOTE},
                        ],
                    )
                self.assertEqual(ev.files, {})
                self.assertTrue(self._cut_logs(ev)[-1].endswith("consecutive=3"))
                self.assertEqual(len(ev.usage_frames), 4)

    async def test_accepted_reply_resets_the_cut_count(self) -> None:
        result, client, ev = await self._run(
            [
                _cut_calls(),
                _cut_calls(),
                make_tool_reply([("c1", "write_file", {"path": "ok.txt", "content": "OK"})]),
                _cut_calls(),
                _cut(make_text_reply("")),
                make_text_reply("Finished."),
            ]
        )
        self.assertEqual(result["type"], "done")
        self.assertEqual(result["final_message"], "Finished.")
        self.assertEqual({request["tool_choice"] for request in client.requests}, {"auto"})
        self.assertEqual(ev.files, {"/app/ok.txt": b"OK"})
        self.assertEqual(
            [line.rsplit("=", 1)[1] for line in self._cut_logs(ev)], ["1", "2", "1", "2"]
        )

    async def test_cut_in_a_timed_wrap_up_gets_one_concise_retry(self) -> None:
        for cut, final in (
            (_cut_calls(), "Summary."),
            (_cut(make_text_reply("CUT start, ")), "CUT start, Summary."),
            (_cut(make_text_reply("")), "Summary."),
        ):
            with self.subTest(content=cut.content, calls=len(cut.tool_calls)):
                result, client, ev = await self._run(
                    [cut, make_text_reply("Summary.")], limits={"agent_timeout_sec": 60}
                )
                self.assertEqual(result["type"], "done")
                self.assertEqual(result["final_message"], final)
                self.assertEqual(
                    [request["tool_choice"] for request in client.requests], ["none", "none"]
                )
                self.assertEqual(self._added(client, 1)[-1]["role"], "user")
                self.assertEqual(ev.files, {})

    async def test_cut_in_a_timed_wrap_up_is_not_retried_once_time_is_gone(self) -> None:
        left = 60.0

        def cut_at_deadline(_request: dict[str, Any]) -> ModelReply:
            nonlocal left
            left = 0.0
            return _cut(make_text_reply("CUT start "))

        with patch.object(taskbridge.Session, "time_left", lambda _: left):
            result, client, ev = await self._run([cut_at_deadline])
        self.assertEqual(result["type"], "error")
        self.assertIn("incomplete model output (finish_reason='length')", result["message"])
        self.assertEqual(len(client.requests), 1)
        self.assertEqual(len(self._cut_logs(ev)), 1)

    async def test_cut_after_api_errors_force_wrap_up_has_no_retry(self) -> None:
        for repair in (False, True):
            with self.subTest(repair=repair):
                left = 600.0

                def exhaust_solver_budget(_request: dict[str, Any]) -> ModelReply:
                    nonlocal left
                    left = 245.0
                    raise ModelError(503, "outage")

                with patch.object(taskbridge.Session, "time_left", lambda _: left):
                    result, client, ev = await self._run(
                        [
                            *([make_text_reply("Original summary.")] if repair else []),
                            exhaust_solver_budget,
                            _cut(make_text_reply("CUT short")),
                            make_text_reply("Unexpected extra retry."),
                        ],
                        repair=repair,
                    )
                self.assertEqual(result["type"], "error")
                self.assertIn("incomplete model output (finish_reason='length')", result["message"])
                self.assertEqual(
                    [request["tool_choice"] for request in client.requests],
                    ["auto"] * (1 + repair) + ["none"],
                )
                self.assertEqual(len(self._cut_logs(ev)), 1)

    async def test_timed_wrap_up_shares_api_retry_budget_across_cut(self) -> None:
        for repair in (False, True):
            with self.subTest(repair=repair):
                left = 600.0 if repair else 200.0

                def enter_timed_wrap_up(_request: dict[str, Any]) -> ModelReply:
                    nonlocal left
                    left = 200.0
                    return make_tool_reply([("c1", "bash", {"command": "true"})])

                setup = [make_text_reply("Original summary."), enter_timed_wrap_up] if repair else []
                with (
                    patch.object(taskbridge.Session, "time_left", lambda _: left),
                    patch("harness.agent._sleep_cancelable", new_callable=AsyncMock) as sleep,
                ):
                    result, client, ev = await self._run(
                        [
                            *setup,
                            ModelError(503, "outage"),
                            _cut(make_text_reply("CUT short")),
                            *[ModelError(503, "outage") for _ in range(6)],
                            make_text_reply("Unexpected extra retry."),
                        ],
                        repair=repair,
                    )
                self.assertEqual(len(client.requests), len(setup) + 8)
                self.assertEqual([call.args[1] for call in sleep.await_args_list], [2, 4, 8, 16, 32, 60])
                self.assertIn("wrap_up_exhausted: reason=count", ev.logs)
                self.assertEqual(result["type"], "error")
                self.assertIn("no final model output after wrap-up retry limit", result["message"])

    async def test_timed_wrap_up_rejects_tool_call_tail_only_with_pending_text(self) -> None:
        for pending in (False, True):
            with self.subTest(pending=pending):
                cut = [_cut(make_text_reply("CUT start "))] if pending else []
                tail = make_tool_reply(
                    [("c1", "write_file", {"path": "no.txt", "content": "tail"})],
                    content="Summary tail.",
                )
                result, client, ev = await self._run(
                    [*cut, tail], limits={"agent_timeout_sec": 60}
                )
                if pending:
                    self.assertEqual(result["type"], "error")
                    self.assertIn(
                        "incomplete model output (finish_reason='tool_calls')", result["message"]
                    )
                else:
                    self.assertEqual(result["type"], "done")
                    self.assertEqual(result["final_message"], "Summary tail.")
                self.assertEqual(len(client.requests), 1 + pending)
                self.assertEqual(ev.files, {})

    async def test_wrap_up_reached_after_cut_text_starts_a_fresh_summary(self) -> None:
        left = 1000.0

        def cut_near_the_end(_request: dict[str, Any]) -> ModelReply:
            nonlocal left
            left = 100.0
            return _cut(make_text_reply("CUT start "))

        with patch.object(taskbridge.Session, "time_left", lambda _: left):
            result, client, _ = await self._run(
                [
                    _cut_calls(),
                    cut_near_the_end,
                    _cut(make_text_reply("")),
                    make_text_reply("Whole summary."),
                ]
            )
        self.assertEqual(result["type"], "done")
        self.assertEqual(result["final_message"], "Whole summary.")
        self.assertEqual(
            [request["tool_choice"] for request in client.requests],
            ["auto", "auto", "none", "none"],
        )

    async def test_repair_loop_recovers_from_cuts(self) -> None:
        result, client, ev = await self._run(
            [
                make_text_reply("Original summary."),
                _cut_calls(broken=True),
                _cut(make_text_reply("CUT repaired, ")),
                make_text_reply("and checked."),
            ],
            repair=True,
        )
        self.assertEqual(result["type"], "done")
        self.assertEqual(result["final_message"], "CUT repaired, and checked.")
        self.assertEqual(len(client.requests), 4)
        self.assertEqual(ev.files, {})
        self.assertEqual(len(ev.usage_frames), 4)


def _ok_completion_payload(
    content: str = "Done.",
    *,
    tool_calls: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    message: dict[str, Any] = {"role": "assistant", "content": content}
    finish_reason = "stop"
    if tool_calls:
        message["tool_calls"] = tool_calls
        finish_reason = "tool_calls"
    return {
        "id": "offline-resp",
        "object": "chat.completion",
        "created": 0,
        "model": "gemini-4-neon",
        "choices": [
            {
                "index": 0,
                "message": message,
                "finish_reason": finish_reason,
            }
        ],
        "usage": {
            "prompt_tokens": 100,
            "completion_tokens": 10,
            "total_tokens": 110,
        },
    }


def _offline_openai_env(base_url: str) -> dict[str, str]:
    env = {"OPENAI_BASE_URL": base_url, "OPENAI_API_KEY": "offline-test"}
    if "SYSTEMROOT" in os.environ:
        env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
    return env


class _FakeHTTPUpstream:
    """Localhost HTTP/1.1 mock OpenAI upstream counting exact HTTP attempts."""

    def __init__(self, responder: Callable[[int, dict[str, Any]], Any]):
        self._responder = responder
        self.attempts = 0
        self._server: asyncio.AbstractServer | None = None
        self._handlers: set[asyncio.Task[Any]] = set()
        self.base_url = ""

    async def __aenter__(self) -> _FakeHTTPUpstream:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        port = self._server.sockets[0].getsockname()[1]
        self.base_url = f"http://127.0.0.1:{port}/v1"
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        if self._server is not None:
            self._server.close()
            for task in list(self._handlers):
                task.cancel()
            if self._handlers:
                await asyncio.gather(*self._handlers, return_exceptions=True)
            await self._server.wait_closed()

    async def _handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        current = asyncio.current_task()
        if current is not None:
            self._handlers.add(current)
        try:
            raw_head = await reader.readuntil(b"\r\n\r\n")
            header_lines = raw_head.decode("latin1").split("\r\n")
            content_length = 0
            for line in header_lines[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    if k.strip().lower() == "content-length":
                        content_length = int(v.strip())
            raw_body = await reader.readexactly(content_length) if content_length else b"{}"
            body = json.loads(raw_body.decode("utf-8"))

            self.attempts += 1
            attempt_no = self.attempts

            outcome = self._responder(attempt_no, body)
            if asyncio.iscoroutine(outcome):
                outcome = await outcome

            if outcome == "drop":
                return

            status, payload, extra_headers = outcome
            resp_bytes = (
                payload.encode("utf-8")
                if isinstance(payload, str)
                else json.dumps(payload).encode("utf-8")
            )
            headers = {
                "Content-Type": "application/json",
                "Content-Length": str(len(resp_bytes)),
                "Connection": "close",
            }
            headers.update(extra_headers or {})
            head = (
                f"HTTP/1.1 {status} MOCK\r\n"
                + "".join(f"{k}: {v}\r\n" for k, v in headers.items())
                + "\r\n"
            ).encode("latin1")
            writer.write(head + resp_bytes)
            await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionResetError, BrokenPipeError, asyncio.CancelledError):
            pass
        finally:
            if current is not None:
                self._handlers.discard(current)
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass


class MockUpstreamRetryAndDeadlineTests(unittest.IsolatedAsyncioTestCase):
    async def _run_with_upstream(
        self,
        responder: Callable[[int, dict[str, Any]], Any],
        *,
        settings: Settings | None = None,
        limits: dict[str, Any] | None = None,
        client_kwargs: dict[str, Any] | None = None,
        gate: PreExitGateBridge | None = None,
    ) -> tuple[dict[str, Any], _FakeHTTPUpstream, MockEvaluator]:
        async with _FakeHTTPUpstream(responder) as upstream:
            env = _offline_openai_env(upstream.base_url)
            with patch.dict(os.environ, env, clear=True):
                client = OpenAIModelClient(**(client_kwargs or {}))
                if gate is None:
                    gate = PreExitGateBridge()
                    gate.snapshot = AsyncMock(return_value={})
                    gate.inspect = AsyncMock(return_value=(True, [], "", {}))
                server, ws_url = await _run_server(
                    make_handler(client, settings or Settings(), gate_bridge=gate)
                )
                ev = MockEvaluator()
                try:
                    result = await ev.run_task(ws_url, "Complete task", limits=limits)
                finally:
                    server.close()
                    await server.wait_closed()
                    if client._client is not None:
                        await client._client.close()
                return result, upstream, ev

    async def test_openai_model_client_defaults_to_zero_sdk_retries(self) -> None:
        async with _FakeHTTPUpstream(
            lambda _n, _body: (503, {"error": {"message": "high demand"}}, {})
        ) as upstream:
            env = _offline_openai_env(upstream.base_url)
            with patch.dict(os.environ, env, clear=True):
                client = OpenAIModelClient()
                try:
                    sdk = client._get_client()
                    self.assertEqual(sdk.max_retries, 0)
                    req = build_request(
                        "gemini-4-neon",
                        [{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}],
                        [],
                        effort="high",
                    )
                    with self.assertRaises(ModelError) as ctx:
                        await client.complete(req)
                    self.assertEqual(ctx.exception.status, 503)
                    self.assertEqual(upstream.attempts, 1)
                finally:
                    if client._client is not None:
                        await client._client.close()

    async def test_503_then_200_makes_exactly_two_http_attempts_and_logs_retry(self) -> None:
        sleeps: list[float] = []

        async def fake_sleep(_session: Any, seconds: float) -> None:
            sleeps.append(seconds)

        def responder(n: int, _body: dict[str, Any]):
            if n == 1:
                return (503, {"error": {"message": "overloaded"}}, {})
            return (200, _ok_completion_payload("Recovered cleanly."), {})

        with patch("harness.agent._sleep_cancelable", side_effect=fake_sleep):
            result, upstream, ev = await self._run_with_upstream(responder)

        self.assertEqual(result["type"], "done")
        self.assertEqual(result["final_message"], "Recovered cleanly.")
        self.assertEqual(upstream.attempts, 2)
        self.assertEqual(sleeps, [2.0])
        retry_logs = [line for line in ev.logs if "transient model error" in line]
        self.assertEqual(len(retry_logs), 1)
        self.assertIn("status=503", retry_logs[0])
        self.assertIn("retrying in 2.0s", retry_logs[0])
        self.assertIn("attempt=1", retry_logs[0])

    async def test_persistent_503_exhausts_solver_budget_then_one_bounded_wrap_up(self) -> None:
        # Spec: solver retries only while time_left > wrap_up_sec + 5 s; then one
        # wrap-up phase of at most 1 + 6 scheduled retries = 7 HTTP attempts.
        settings = Settings()
        reserve_threshold = settings.wrap_up_sec + 5.0
        clock = {"remaining": reserve_threshold + 555.0}
        sleeps: list[float] = []
        phases: list[str] = []

        async def fake_sleep(_session: Any, seconds: float) -> None:
            sleeps.append(seconds)
            clock["remaining"] -= seconds

        def responder(n: int, body: dict[str, Any]):
            if n == 1:
                return (
                    200,
                    _ok_completion_payload(
                        "Progress before the outage.",
                        tool_calls=[{
                            "id": "t1",
                            "type": "function",
                            "function": {"name": "bash", "arguments": '{"command":"true"}'},
                        }],
                    ),
                    {},
                )
            phases.append("wrap_up" if "Time is almost up" in json.dumps(body) else "solver")
            return (503, {"error": {"message": "outage"}}, {})

        with (
            patch.object(taskbridge.Session, "time_left", lambda _: clock["remaining"]),
            patch("harness.agent._sleep_cancelable", side_effect=fake_sleep),
        ):
            result, upstream, ev = await self._run_with_upstream(responder, settings=settings)

        self.assertEqual(result["type"], "done")
        self.assertEqual(result["final_message"], "Progress before the outage.")
        self.assertEqual(
            sleeps,
            [2.0, 4.0, 8.0, 16.0, 32.0] + [60.0] * 8 + [13.0]
            + [2.0, 4.0, 8.0, 16.0, 32.0, 60.0],
        )
        # The post-sleep dispatch at exactly wrap_up_sec + 5 s is refused, so the
        # 14th solver retry never reaches the upstream.
        self.assertEqual(phases, ["solver"] * 14 + ["wrap_up"] * 7)
        self.assertEqual(upstream.attempts, 22)
        self.assertEqual(phases.count("wrap_up"), 7)
        self.assertAlmostEqual(clock["remaining"], reserve_threshold - 122.0, places=6)
        self.assertGreater(clock["remaining"], 0.0)
        retry_logs = [line for line in ev.logs if "transient model error" in line]
        self.assertEqual(len(retry_logs), 20)
        self.assertIn("retrying in 13.0s (attempt=1)", retry_logs[13])
        self.assertEqual(
            [line for line in ev.logs if "retry budget exhausted" in line],
            ["model error (status=503): retry budget exhausted"],
        )
        self.assertEqual(
            [line for line in ev.logs if line.startswith("wrap_up_exhausted:")],
            ["wrap_up_exhausted: reason=count"],
        )
        self.assertEqual(sum(line.startswith("turn ") for line in ev.logs), 1)

    async def test_persistent_503_in_wrap_up_keeps_min_window_and_fails_without_final(self) -> None:
        # Spec: a wrap-up retry is dispatched only if live time_left >= 15 s.
        clock = {"remaining": 22.0}
        sleeps: list[float] = []

        async def fake_sleep(_session: Any, seconds: float) -> None:
            sleeps.append(seconds)
            clock["remaining"] -= seconds

        with (
            patch.object(taskbridge.Session, "time_left", lambda _: clock["remaining"]),
            patch("harness.agent._sleep_cancelable", side_effect=fake_sleep),
        ):
            result, upstream, ev = await self._run_with_upstream(
                lambda _n, _body: (503, {"error": {"message": "wrap-up outage"}}, {}),
            )

        # No prior assistant text exists, so the empty fallback is a failure.
        self.assertEqual(result["type"], "error")
        self.assertIn("ModelError: no final model output", result["message"])
        self.assertEqual(
            [line for line in ev.logs if line.startswith("wrap_up_exhausted:")],
            ["wrap_up_exhausted: reason=deadline"],
        )
        self.assertEqual(sleeps, [2.0, 4.0, 1.0])
        self.assertEqual(upstream.attempts, 4)
        self.assertAlmostEqual(clock["remaining"], 15.0, places=6)
        retry_logs = [line for line in ev.logs if "transient model error" in line]
        self.assertEqual(len(retry_logs), 3)
        self.assertFalse(any(line.startswith("turn ") for line in ev.logs), ev.logs)

    async def test_solver_and_wrap_up_retries_dispatch_before_delayed_log(self) -> None:
        settings = Settings()
        solver_floor = settings.wrap_up_sec + 5.0
        real_complete = OpenAIModelClient.complete
        real_log = taskbridge.Session.log
        for wrap_up, floor, start, delay in (
            (False, solver_floor, solver_floor + 3.0, 3.0),
            (True, 15.0, 18.0, 2.0),
        ):
            with self.subTest(wrap_up=wrap_up):
                remaining = start
                dispatches: list[tuple[bool, float]] = []

                async def fake_sleep(_session: Any, seconds: float) -> None:
                    nonlocal remaining
                    remaining -= seconds

                async def slow_log(session: Any, text: str) -> None:
                    nonlocal remaining
                    if text.startswith("transient model error"):
                        remaining -= delay
                    await real_log(session, text)

                async def complete(client: OpenAIModelClient, request: dict[str, Any]):
                    dispatches.append(("Time is almost up" in json.dumps(request), remaining))
                    return await real_complete(client, request)

                def responder(n: int, _body: dict[str, Any]):
                    if n == 1:
                        return (503, {"error": {"message": "busy"}}, {})
                    return (200, _ok_completion_payload("Recovered."), {})

                with (
                    patch.object(taskbridge.Session, "time_left", lambda _: remaining),
                    patch.object(taskbridge.Session, "log", slow_log),
                    patch.object(OpenAIModelClient, "complete", complete),
                    patch("harness.agent._sleep_cancelable", side_effect=fake_sleep),
                ):
                    result, upstream, ev = await self._run_with_upstream(
                        responder, settings=settings
                    )

                self.assertEqual(result["type"], "done")
                self.assertEqual(result["final_message"], "Recovered.")
                self.assertEqual(upstream.attempts, 2)
                self.assertEqual(dispatches, [(wrap_up, start), (wrap_up, start - 2.0)])
                self.assertGreater(dispatches[1][1], floor)
                self.assertLess(remaining, floor)
                self.assertEqual(
                    sum("transient model error" in line for line in ev.logs), 1
                )

    async def test_connection_error_and_timeout_retry_via_agent_loop(self) -> None:
        for mode in ("connection_drop", "read_timeout"):
            with self.subTest(mode=mode):
                sleeps: list[float] = []

                async def fake_sleep(_session: Any, seconds: float) -> None:
                    sleeps.append(seconds)

                async def responder(n: int, _body: dict[str, Any]):
                    if n == 1:
                        if mode == "connection_drop":
                            return "drop"
                        await asyncio.sleep(0.5)
                    return (200, _ok_completion_payload(f"Recovered from {mode}."), {})

                client_kwargs = {"timeout": 0.12} if mode == "read_timeout" else {}
                with patch("harness.agent._sleep_cancelable", side_effect=fake_sleep):
                    result, upstream, ev = await self._run_with_upstream(
                        responder, client_kwargs=client_kwargs
                    )

                self.assertEqual(result["type"], "done")
                self.assertEqual(result["final_message"], f"Recovered from {mode}.")
                self.assertEqual(upstream.attempts, 2)
                self.assertEqual(sleeps, [2.0])
                retry_logs = [line for line in ev.logs if "transient model error" in line]
                self.assertEqual(len(retry_logs), 1)
                self.assertIn("status=None", retry_logs[0])
                self.assertIn("attempt=1", retry_logs[0])

    async def test_400_and_402_are_terminal_with_single_http_attempt(self) -> None:
        for status, msg in ((400, "invalid request"), (402, "cap_reached")):
            with self.subTest(status=status):
                result, upstream, ev = await self._run_with_upstream(
                    lambda _n, _body, s=status, m=msg: (s, {"error": {"message": m}}, {})
                )
                self.assertEqual(result["type"], "error")
                self.assertEqual(upstream.attempts, 1)
                self.assertFalse(any("transient model error" in line for line in ev.logs))

    async def test_429_honors_retry_after_within_cap_and_remaining_time(self) -> None:
        # Spec: numeric Retry-After honored up to a 60 s cap; a solver retry
        # dispatches only while time_left > wrap_up_sec + 5 s, and a pending
        # Retry-After carries into the first wrap-up wait.
        solver_floor = Settings().wrap_up_sec + 5.0
        cases = [
            ("within_cap", "17", None, [17.0], 17.0, ["solver", "solver"]),
            ("above_cap", "120", None, [60.0], 60.0, ["solver", "solver"]),
            ("not_finite", "nan", None, [2.0], 2.0, ["solver", "solver"]),
            ("negative", "-10", None, [2.0], 2.0, ["solver", "solver"]),
            ("not_numeric", "later", None, [2.0], 2.0, ["solver", "solver"]),
            (
                "clamped_by_deadline",
                "45",
                solver_floor + 12.0,
                [12.0, 33.0],
                45.0,
                ["solver", "wrap_up"],
            ),
        ]
        for label, header_val, remaining, expected_sleeps, logged_wait, expected_phases in cases:
            with self.subTest(case=label):
                clock = {"remaining": remaining}
                sleeps: list[float] = []
                phases: list[str] = []
                attempt_clock: list[float | None] = []

                async def fake_sleep(_session: Any, seconds: float) -> None:
                    sleeps.append(seconds)
                    if clock["remaining"] is not None:
                        clock["remaining"] -= seconds

                def responder(n: int, body: dict[str, Any], hdr: str = header_val):
                    phases.append(
                        "wrap_up" if "Time is almost up" in json.dumps(body) else "solver"
                    )
                    attempt_clock.append(clock["remaining"])
                    if n == 1:
                        return (
                            429,
                            {"error": {"message": "rate limited"}},
                            {"Retry-After": hdr},
                        )
                    return (200, _ok_completion_payload("After 429."), {})

                with (
                    patch.object(taskbridge.Session, "time_left", lambda _: clock["remaining"]),
                    patch("harness.agent._sleep_cancelable", side_effect=fake_sleep),
                ):
                    result, upstream, ev = await self._run_with_upstream(responder)

                self.assertEqual(result["type"], "done")
                self.assertEqual(result["final_message"], "After 429.")
                self.assertEqual(upstream.attempts, 2)
                self.assertEqual(sleeps, expected_sleeps)
                self.assertEqual(phases, expected_phases)
                if remaining is not None:
                    # The second request waits the full Retry-After (45 s).
                    self.assertAlmostEqual(attempt_clock[0] - attempt_clock[1], 45.0, places=6)
                retry_logs = [line for line in ev.logs if "transient model error" in line]
                self.assertEqual(len(retry_logs), 1)
                self.assertIn("status=429", retry_logs[0])
                self.assertIn(f"retrying in {logged_wait:.1f}s", retry_logs[0])
                self.assertIn("attempt=1", retry_logs[0])

    async def test_carried_retry_after_rechecks_wrap_up_floor_after_sleep(self) -> None:
        for overshoot in (0.0, 0.25):
            with self.subTest(overshoot=overshoot):
                settings = Settings(wrap_up_sec=20.0)
                remaining = settings.wrap_up_sec + 5.0
                sleeps = []
                real_log = taskbridge.Session.log

                async def delayed_log(session: Any, text: str) -> None:
                    nonlocal remaining
                    if "retry budget exhausted" in text and "status=429" in text:
                        remaining = 20.0
                    await real_log(session, text)

                async def fake_sleep(_session: Any, seconds: float) -> None:
                    nonlocal remaining
                    sleeps.append(seconds)
                    remaining -= seconds + overshoot

                def responder(n: int, _body: dict[str, Any]):
                    if n == 1:
                        return (429, {"error": {"message": "rate limited"}}, {"Retry-After": "60"})
                    return (200, _ok_completion_payload("Wrapped up."), {})

                with (
                    patch.object(taskbridge.Session, "time_left", lambda _: remaining),
                    patch.object(taskbridge.Session, "log", delayed_log),
                    patch("harness.agent._sleep_cancelable", side_effect=fake_sleep),
                ):
                    result, upstream, ev = await self._run_with_upstream(responder, settings=settings)

                self.assertEqual(sleeps, [5.0])
                self.assertEqual(upstream.attempts, 1 if overshoot else 2)
                self.assertEqual(result["type"], "error" if overshoot else "done")
                self.assertEqual(
                    sum("transient model error" in line for line in ev.logs),
                    0 if overshoot else 1,
                )

    async def test_default_repair_requires_fresh_final_after_retry_exhaustion(self) -> None:
        settings = Settings()
        remaining = 600.0
        gate = PreExitGateBridge()
        gate.snapshot = AsyncMock(return_value={})
        gate.inspect = AsyncMock(return_value=(False, ["INVALID_JSON"], "Repair JSON.", {}))

        def responder(n: int, _body: dict[str, Any]):
            nonlocal remaining
            if n == 1:
                return (200, _ok_completion_payload("Rejected final."), {})
            remaining = settings.wrap_up_sec + 5.0 if n == 2 else 14.0
            return (503, {"error": {"message": "outage"}}, {})

        with patch.object(taskbridge.Session, "time_left", lambda _: remaining):
            result, upstream, ev = await self._run_with_upstream(
                responder, settings=settings, gate=gate
            )

        self.assertEqual(upstream.attempts, 3)
        self.assertEqual(result["type"], "error")
        self.assertIn("ModelError: no final model output", result["message"])
        self.assertEqual(sum("transient model error" in line for line in ev.logs), 1)

    async def test_wrap_up_call_is_bounded_by_remaining_episode_time(self) -> None:
        async def slow_wrap_up(n: int, _body: dict[str, Any]):
            if n == 1:
                return (
                    200,
                    _ok_completion_payload(
                        "Progress summary before wrap-up.",
                        tool_calls=[
                            {
                                "id": "t1",
                                "type": "function",
                                "function": {
                                    "name": "bash",
                                    "arguments": '{"command":"true"}',
                                },
                            }
                        ],
                    ),
                    {},
                )
            await asyncio.sleep(5.0)
            return (200, _ok_completion_payload("Too late"), {})

        turn_deadline = {"wrap_up_deadline": None}

        def dynamic_time_left(_session: Any) -> float:
            if turn_deadline["wrap_up_deadline"] is None:
                return 600.0
            return turn_deadline["wrap_up_deadline"] - time.monotonic()

        real_exec = MockEvaluator._handle_exec

        def exec_then_enter_wrap_up(ev_self: MockEvaluator, msg: dict[str, Any]) -> dict[str, Any]:
            turn_deadline["wrap_up_deadline"] = time.monotonic() + 0.35
            return real_exec(ev_self, msg)

        real_log = taskbridge.Session.log
        summary_at: list[float] = []

        async def timed_log(session: Any, text: str) -> None:
            if text.startswith("harness summary"):
                summary_at.append(time.monotonic())
            await real_log(session, text)

        with (
            patch.object(taskbridge.Session, "time_left", dynamic_time_left),
            patch.object(taskbridge.Session, "log", timed_log),
            patch.object(MockEvaluator, "_handle_exec", exec_then_enter_wrap_up),
        ):
            result, upstream, ev = await self._run_with_upstream(slow_wrap_up)

        self.assertEqual(result["type"], "done")
        self.assertEqual(result["final_message"], "Progress summary before wrap-up.")
        self.assertEqual(upstream.attempts, 2)
        self.assertEqual(
            [line for line in ev.logs if line.startswith("wrap_up_exhausted:")],
            ["wrap_up_exhausted: reason=deadline"],
        )
        # The wrap-up call stops at the deadline set on wrap-up entry; 0.2 s covers
        # event-loop scheduling, not a minimum per-call timeout.
        self.assertEqual(len(summary_at), 1)
        self.assertLessEqual(summary_at[0], turn_deadline["wrap_up_deadline"] + 0.2)

    async def test_wrap_up_retry_log_does_not_block_or_outlive_attempt(self) -> None:
        loop = asyncio.get_running_loop()
        real_time = loop.time
        real_log = taskbridge.Session.log
        for log_behavior in ("sent", "stalled", "failed"):
            with self.subTest(log_behavior=log_behavior):
                offset = 0.0
                log_started = False
                log_cancelled = False
                log_started_at_dispatch: list[bool] = []
                log_cancelled_at_turn: list[bool] = []

                def clock() -> float:
                    return real_time() + offset

                deadline = clock() + 32.0

                async def fake_sleep(_session: Any, seconds: float) -> None:
                    nonlocal offset
                    offset += seconds

                async def log(session: Any, text: str) -> None:
                    nonlocal offset, log_started, log_cancelled
                    if text.startswith("transient model error"):
                        log_started = True
                        if log_behavior == "stalled":
                            async with session._lock:
                                try:
                                    await asyncio.sleep(0.5)
                                except asyncio.CancelledError:
                                    await asyncio.sleep(0)
                                    log_cancelled = True
                                    raise
                            return
                        if log_behavior == "failed":
                            raise OSError("retry log send failed")
                        await real_log(session, text)
                        offset += 31.0
                        return
                    if text.startswith("turn "):
                        log_cancelled_at_turn.append(log_cancelled)
                    await real_log(session, text)

                async def retry(_request: dict[str, Any]):
                    log_started_at_dispatch.append(log_started)
                    if log_behavior == "sent":
                        await asyncio.Event().wait()
                    return make_text_reply("Recovered despite log send failure.")

                client = ScriptedModelClient([ModelError(503, "outage"), retry])
                server, url = await _run_server(make_handler(client, Settings()))
                ev = MockEvaluator()
                with (
                    patch.object(loop, "time", clock),
                    patch.object(loop, "slow_callback_duration", 60.0),
                    patch.object(taskbridge.Session, "time_left", lambda _: deadline - clock()),
                    patch.object(taskbridge.Session, "log", log),
                    patch("harness.agent._sleep_cancelable", side_effect=fake_sleep),
                ):
                    try:
                        result = await ev.run_task(url, "Complete task")
                    finally:
                        server.close()
                        await server.wait_closed()

                self.assertEqual(len(client.requests), 2)
                self.assertEqual(log_started_at_dispatch, [False])
                if log_behavior == "sent":
                    self.assertEqual(result["type"], "error")
                    self.assertIn("ModelError: no final model output", result["message"])
                    self.assertEqual(
                        [line for line in ev.logs if line.startswith("wrap_up_exhausted:")],
                        ["wrap_up_exhausted: reason=deadline"],
                    )
                    self.assertEqual(
                        sum(line.startswith("transient model error") for line in ev.logs), 1
                    )
                else:
                    self.assertEqual(result["type"], "done")
                    self.assertEqual(
                        result["final_message"], "Recovered despite log send failure."
                    )
                    self.assertEqual(log_cancelled_at_turn, [log_behavior == "stalled"])


NOT_RUN = "error: not run, time is up"


class _TimedSession:
    """Records what a tool sends, on a clock that each request can move."""

    def __init__(self, left: float | None):
        self.left = left
        self.workdir = "/app"
        self.mcp_servers = [{"name": "apps", "url": "http://127.0.0.1:8123/mcp"}]
        self.sent: list[tuple[str, int]] = []
        self.costs: dict[str, float] = {}
        self.failures: dict[str, str] = {}
        self.exec_result: dict[str, Any] = {"exit_code": 0, "output": "done\n"}

    def time_left(self) -> float | None:
        return self.left

    def _spend(self, kind: str, timeout_sec: int) -> None:
        self.sent.append((kind, timeout_sec))
        if self.left is not None:
            self.left -= self.costs.get(kind, 0.0)
        if kind in self.failures:
            raise taskbridge.TaskError(self.failures[kind])

    async def exec(self, command: str, timeout_sec: int = 120) -> dict[str, Any]:
        self._spend("bash", timeout_sec)
        return self.exec_result

    async def http(
        self, _url: str, _method: str, _headers: dict[str, str], body: bytes,
        timeout_sec: int = 120,
    ) -> dict[str, Any]:
        request = json.loads(body)
        method = request["method"]
        self._spend(method, timeout_sec)
        result: dict[str, Any] = {}
        if method == "tools/list":
            first = "cursor" not in request["params"]
            result = {"tools": [{"name": "a" if first else "b"}]}
            if first:
                result["nextCursor"] = "page-2"
        elif method == "tools/call":
            result = {"content": [{"type": "text", "text": "QUARTZ-42"}]}
        answer = {"jsonrpc": "2.0", "id": request.get("id"), "result": result}
        return {
            "status": 200,
            "headers": {},
            "body": json.dumps(answer).encode(),
            "truncated": False,
        }


class ToolReserveTests(unittest.IsolatedAsyncioTestCase):
    HANDSHAKE = ("initialize", "notifications/initialized")
    MCP_CALLS = (
        ("mcp_list_tools", {"server": "apps"}),
        ("mcp_call_tool", {"server": "apps", "tool": "secret_word"}),
    )

    @staticmethod
    async def _run(session: _TimedSession, name: str, args: dict[str, Any]) -> str:
        runner = ToolRunner(session, wrap_up_sec=240)
        return await runner.run({"function": {"name": name, "arguments": args}})

    async def test_bash_timeout_is_cut_to_the_time_before_the_reserve(self) -> None:
        for args, requested in (({"timeout_sec": 600}, 600), ({}, 120)):
            for timed_out in (False, True):
                with self.subTest(requested=requested, timed_out=timed_out):
                    session = _TimedSession(300.0)
                    session.exec_result = {
                        "exit_code": 124 if timed_out else 0,
                        "output": "",
                        "timed_out": timed_out,
                    }
                    out = await self._run(session, "bash", {"command": "make", **args})
                    self.assertEqual(session.sent, [("bash", 60)])
                    header = out.splitlines()[0]
                    self.assertIn(f"cut from {requested} s to 60 s", header)
                    self.assertEqual("timed out after 60 s" in header, timed_out)
                    self.assertEqual(is_error_tool_output(out), timed_out)

    async def test_cut_bash_timeout_is_reported_on_evaluator_rejection(self) -> None:
        session = _TimedSession(300.0)
        error = "staging the request in /tmp: no space left on device\ncopy failed"
        session.failures = {"bash": error}
        out = await self._run(
            session, "bash", {"command": "make", "timeout_sec": 600}
        )
        self.assertEqual(session.sent, [("bash", 60)])
        header = out.splitlines()[0]
        self.assertTrue(header.startswith("error: "), out)
        self.assertIn(
            "time limit cut from 600 s to 60 s to keep time for the final answer",
            header,
        )
        self.assertIn(error, out)
        self.assertNotIn("timed out after", header)

    async def test_uncut_bash_rejection_preserves_the_error(self) -> None:
        for left, timeout in ((300.0, 30), (None, 600)):
            with self.subTest(left=left, timeout=timeout):
                session = _TimedSession(left)
                session.failures = {"bash": "evaluator refused the command"}
                out = await self._run(
                    session, "bash", {"command": "make", "timeout_sec": timeout}
                )
                self.assertEqual(session.sent, [("bash", timeout)])
                self.assertEqual(out, "error: evaluator refused the command")

    async def test_bash_timeout_that_fits_or_has_no_deadline_is_unchanged(self) -> None:
        for left, timeout in ((300.0, 60), (300.0, 30), (None, 600)):
            with self.subTest(left=left, timeout=timeout):
                session = _TimedSession(left)
                out = await self._run(
                    session, "bash", {"command": "make", "timeout_sec": timeout}
                )
                self.assertEqual(session.sent, [("bash", timeout)])
                self.assertEqual(out, "exit code 0\ndone\n")

    async def test_nothing_is_sent_with_less_than_one_second_before_the_reserve(self) -> None:
        for left in (240.0, 240.9, 5.0, -3.0):
            for name, args in (("bash", {"command": "make"}), *self.MCP_CALLS):
                with self.subTest(left=left, tool=name):
                    session = _TimedSession(left)
                    self.assertEqual(await self._run(session, name, args), NOT_RUN)
                    self.assertEqual(session.sent, [])

    async def test_mcp_limit_is_recomputed_for_every_request(self) -> None:
        costs = {
            "initialize": 100.0,
            "notifications/initialized": 10.0,
            "tools/list": 20.0,
        }
        for name, args, expected in (
            (*self.MCP_CALLS[0], [("tools/list", 250), ("tools/list", 230)]),
            (*self.MCP_CALLS[1], [("tools/call", 250)]),
        ):
            with self.subTest(tool=name):
                session = _TimedSession(600.0)
                session.costs = costs
                out = await self._run(session, name, args)
                self.assertFalse(is_error_tool_output(out), out)
                self.assertEqual(
                    session.sent,
                    [("initialize", 300), ("notifications/initialized", 260), *expected],
                )

    async def test_mcp_stops_when_an_earlier_request_uses_up_the_time(self) -> None:
        list_tools, call_tool = self.MCP_CALLS
        for (name, args), slow, sent in (
            (list_tools, "initialize", ["initialize"]),
            (call_tool, "initialize", ["initialize"]),
            (call_tool, "notifications/initialized", [*self.HANDSHAKE]),
            (list_tools, "tools/list", [*self.HANDSHAKE, "tools/list"]),
        ):
            with self.subTest(tool=name, slow=slow):
                session = _TimedSession(300.0)
                session.costs = {slow: 59.5}
                self.assertEqual(await self._run(session, name, args), NOT_RUN)
                self.assertEqual([kind for kind, _ in session.sent], sent)

    async def test_mcp_without_a_deadline_is_unchanged(self) -> None:
        session = _TimedSession(None)
        session.failures = {"tools/call": "http: timed out after 300 s"}
        out = await self._run(session, *self.MCP_CALLS[1])
        self.assertEqual(out, "error: http: timed out after 300 s")
        self.assertEqual(
            session.sent, [(kind, 300) for kind in (*self.HANDSHAKE, "tools/call")]
        )

    async def test_only_a_timed_out_mcp_call_warns_that_it_may_have_applied(self) -> None:
        for method, error, warned in (
            ("tools/call", "http: timed out after 60 s", True),
            ("tools/call", "http: TimeoutError: timed out", True),
            ("tools/call", "(exec: docker exec did not return within 75 s)", True),
            ("tools/call", "http: URLError: Connection refused", False),
            ("initialize", "http: timed out after 60 s", False),
        ):
            with self.subTest(method=method, error=error):
                session = _TimedSession(300.0)
                session.failures = {method: error}
                out = await self._run(session, *self.MCP_CALLS[1])
                self.assertTrue(out.startswith(f"error: {error}"), out)
                self.assertEqual("may have been applied" in out, warned)
                self.assertEqual([kind for kind, _ in session.sent].count(method), 1)

    async def test_slow_first_call_skips_bash_keeps_write_and_enters_wrap_up(self) -> None:
        # Not the default 240, so a hardcoded reserve fails here.
        settings = Settings(wrap_up_sec=100)
        left = 160.0
        commands: list[tuple[str, int]] = []

        def slow_exec(command: str, timeout_sec: int) -> dict[str, Any]:
            nonlocal left
            commands.append((command, timeout_sec))
            left -= timeout_sec + 5
            return {
                "ok": True,
                "exit_code": 124,
                "output": "",
                "truncated": False,
                "timed_out": True,
            }

        client = ScriptedModelClient(
            [
                make_tool_reply(
                    [
                        ("c1", "bash", {"command": "slow", "timeout_sec": 600}),
                        ("c2", "bash", {"command": "second"}),
                        ("c3", "write_file", {"path": "out.txt", "content": "SAVED"}),
                    ]
                ),
                make_text_reply("Wrote /app/out.txt."),
            ]
        )
        gate = PreExitGateBridge()
        gate.snapshot = AsyncMock(return_value={})
        server, url = await _run_server(make_handler(client, settings, gate_bridge=gate))
        ev = MockEvaluator(exec_handler=slow_exec)
        try:
            with patch.object(taskbridge.Session, "time_left", lambda _: left):
                result = await ev.run_task(url, "Write the file")
        finally:
            server.close()
            await server.wait_closed()

        self.assertEqual(result["type"], "done")
        self.assertEqual(commands, [("slow", 60)])
        self.assertEqual(ev.files["/app/out.txt"], b"SAVED")
        self.assertEqual(len(client.requests), 2)
        *_, first, second, third, note = client.requests[1]["messages"]
        self.assertEqual(
            [message["tool_call_id"] for message in (first, second, third)],
            ["c1", "c2", "c3"],
        )
        self.assertIn("timed out after 60 s", first["content"])
        self.assertEqual(second["content"], NOT_RUN)
        self.assertEqual(third["content"], "wrote 5 bytes to /app/out.txt")
        self.assertEqual(note, {"role": "user", "content": WRAP_UP_NOTE})
        self.assertEqual(client.requests[1]["tool_choice"], "none")


if __name__ == "__main__":
    unittest.main()
