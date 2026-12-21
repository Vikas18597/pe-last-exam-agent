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
from harness.agent import (
    MAX_RETRY_WAIT_SEC,
    RETRY_SAFETY_MARGIN_SEC,
    make_handler,
)
from harness.config import Settings
from harness.gate_bridge import PreExitGateBridge
from harness.model_client import ModelError, OpenAIModelClient, Usage
from harness.model_rules import build_request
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
                self.assertIn(message, result["message"])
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
            steps = [make_text_reply("Original summary."), reply] if phase == "repair" else [reply]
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
                self.assertEqual(len(client.requests), 2 if phase == "repair" else 1)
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
                for reason in ("length", "content_filter"):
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


class _FakeHTTPUpstream:
    """Localhost HTTP/1.1 mock OpenAI upstream counting exact HTTP attempts."""

    def __init__(self, responder: Callable[[int, dict[str, Any]], Any]):
        self._responder = responder
        self.attempts = 0
        self.requests: list[dict[str, Any]] = []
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
            self.requests.append(body)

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
            env = {
                "OPENAI_BASE_URL": upstream.base_url,
                "OPENAI_API_KEY": "offline-test",
            }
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
            env = {
                "OPENAI_BASE_URL": upstream.base_url,
                "OPENAI_API_KEY": "offline-test",
            }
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

    async def test_persistent_503_retries_until_deadline_reserve_without_overrun(self) -> None:
        settings = Settings()
        reserve_threshold = settings.wrap_up_sec + RETRY_SAFETY_MARGIN_SEC
        clock = {"remaining": reserve_threshold + 555.0}
        sleeps: list[float] = []

        async def fake_sleep(_session: Any, seconds: float) -> None:
            sleeps.append(seconds)
            clock["remaining"] -= seconds

        with (
            patch.object(taskbridge.Session, "time_left", lambda _: clock["remaining"]),
            patch("harness.agent._sleep_cancelable", side_effect=fake_sleep),
        ):
            result, upstream, ev = await self._run_with_upstream(
                lambda _n, _body: (503, {"error": {"message": "outage"}}, {}),
                settings=settings,
            )

        self.assertEqual(result["type"], "error")
        self.assertEqual(
            sleeps,
            [2.0, 4.0, 8.0, 16.0, 32.0, 60.0, 60.0, 60.0, 60.0, 60.0, 60.0, 60.0, 60.0, 13.0],
        )
        # 14 retries -> 15 exact HTTP attempts (past the old fixed 7-attempt cap).
        self.assertEqual(upstream.attempts, 15)
        self.assertAlmostEqual(clock["remaining"], reserve_threshold, places=6)
        self.assertGreaterEqual(clock["remaining"], reserve_threshold)
        retry_logs = [line for line in ev.logs if "transient model error" in line]
        self.assertEqual(len(retry_logs), 14)
        self.assertIn("attempt=14", retry_logs[-1])
        self.assertIn("retrying in 13.0s", retry_logs[-1])

    async def test_persistent_503_in_wrap_up_clamps_sleeps_and_stops_within_deadline(self) -> None:
        clock = {"remaining": RETRY_SAFETY_MARGIN_SEC + 7.0}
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

        self.assertEqual(result["type"], "error")
        self.assertEqual(sleeps, [2.0, 4.0, 1.0])
        self.assertEqual(upstream.attempts, 4)
        self.assertAlmostEqual(clock["remaining"], RETRY_SAFETY_MARGIN_SEC, places=6)
        retry_logs = [line for line in ev.logs if "transient model error" in line]
        self.assertEqual(len(retry_logs), 3)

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
        cases = [
            ("within_cap", "17", None, 17.0),
            ("above_cap", "120", None, MAX_RETRY_WAIT_SEC),
            (
                "clamped_by_deadline",
                "45",
                Settings().wrap_up_sec + RETRY_SAFETY_MARGIN_SEC + 12.0,
                12.0,
            ),
        ]
        for label, header_val, remaining, expected_wait in cases:
            with self.subTest(case=label):
                sleeps: list[float] = []

                async def fake_sleep(_session: Any, seconds: float) -> None:
                    sleeps.append(seconds)

                def responder(n: int, _body: dict[str, Any], hdr: str = header_val):
                    if n == 1:
                        return (
                            429,
                            {"error": {"message": "rate limited"}},
                            {"Retry-After": hdr},
                        )
                    return (200, _ok_completion_payload("After 429."), {})

                time_patch = (
                    patch.object(taskbridge.Session, "time_left", lambda _, r=remaining: r)
                    if remaining is not None
                    else patch.object(taskbridge.Session, "time_left", lambda _: None)
                )
                with (
                    time_patch,
                    patch("harness.agent._sleep_cancelable", side_effect=fake_sleep),
                ):
                    result, upstream, ev = await self._run_with_upstream(responder)

                self.assertEqual(result["type"], "done")
                self.assertEqual(upstream.attempts, 2)
                self.assertEqual(sleeps, [expected_wait])
                retry_logs = [line for line in ev.logs if "transient model error" in line]
                self.assertEqual(len(retry_logs), 1)
                self.assertIn("status=429", retry_logs[0])
                self.assertIn(f"retrying in {expected_wait:.1f}s", retry_logs[0])
                self.assertIn("attempt=1", retry_logs[0])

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

        t0 = time.monotonic()
        with (
            patch.object(taskbridge.Session, "time_left", dynamic_time_left),
            patch.object(MockEvaluator, "_handle_exec", exec_then_enter_wrap_up),
        ):
            result, upstream, _ev = await self._run_with_upstream(slow_wrap_up)
        elapsed = time.monotonic() - t0

        self.assertEqual(result["type"], "done")
        self.assertEqual(result["final_message"], "Progress summary before wrap-up.")
        self.assertEqual(upstream.attempts, 2)
        self.assertLess(elapsed, 2.0)

    async def test_optional_cold_verification_stays_single_attempt_and_fails_open(self) -> None:
        def responder(n: int, _body: dict[str, Any]):
            if n == 1:
                return (200, _ok_completion_payload("Final deliverable ready."), {})
            return (503, {"error": {"message": "cold verifier 503"}}, {})

        gate = PreExitGateBridge()
        gate.snapshot = AsyncMock(return_value={})
        gate.inspect = AsyncMock(return_value=(True, [], "", {}))
        gate.collect_cold_context = AsyncMock(
            return_value={
                "ok": True,
                "inventory": ["/app/out.txt"],
                "excerpts": {"/app/out.txt": "ok"},
                "roots": ["/app"],
            }
        )
        settings = Settings(enable_cc_evg=True)
        result, upstream, ev = await self._run_with_upstream(
            responder, settings=settings, gate=gate
        )

        self.assertEqual(result["type"], "done")
        self.assertEqual(result["final_message"], "Final deliverable ready.")
        # 1 solver attempt + exactly 1 cold verifier attempt (no retries).
        self.assertEqual(upstream.attempts, 2)
        self.assertFalse(any("transient model error" in line for line in ev.logs))
        self.assertTrue(
            any(
                "cc_evg:" in line
                and "status=INCONCLUSIVE" in line
                and "reason=verifier_model_error" in line
                for line in ev.logs
            ),
            ev.logs,
        )


if __name__ == "__main__":
    unittest.main()
