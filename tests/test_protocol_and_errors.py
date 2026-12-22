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
from harness import cc_evg
from harness.agent import make_handler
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


def _offline_openai_env(base_url: str) -> dict[str, str]:
    env = {"OPENAI_BASE_URL": base_url, "OPENAI_API_KEY": "offline-test"}
    if "SYSTEMROOT" in os.environ:
        env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
    return env


DROP = object()
STALL = object()
STALL_BEFORE_HEADERS = object()


class _FakeHTTPUpstream:
    """Localhost HTTP/1.1 mock OpenAI upstream counting exact HTTP attempts."""

    def __init__(self, responder: Callable[[int, dict[str, Any]], Any]):
        self._responder = responder
        self.attempts = 0
        self.client_closed = 0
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

            if isinstance(outcome, list):
                await self._stream(outcome, reader, writer)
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


    async def _stream(
        self,
        steps: list[Any],
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        """Sends SSE steps: dict = event, str = raw data, or STALL / DROP."""
        if steps != [STALL_BEFORE_HEADERS]:
            writer.write(
                b"HTTP/1.1 200 MOCK\r\nContent-Type: text/event-stream\r\n"
                b"Transfer-Encoding: chunked\r\nConnection: close\r\n\r\n"
            )
        for step in steps:
            if step is DROP:
                await writer.drain()
                return
            if step in (STALL, STALL_BEFORE_HEADERS):
                await writer.drain()
                # Returns only when the client closes its side.
                await reader.read()
                self.client_closed += 1
                return
            data = step if isinstance(step, str) else json.dumps(step)
            event = f"data: {data}\n\n".encode()
            writer.write(f"{len(event):x}\r\n".encode() + event + b"\r\n")
        writer.write(b"0\r\n\r\n")
        await writer.drain()


class _UpstreamTestCase(unittest.IsolatedAsyncioTestCase):
    async def _run_with_upstream(
        self,
        responder: Callable[[int, dict[str, Any]], Any],
        *,
        settings: Settings | None = None,
        limits: dict[str, Any] | None = None,
        client_kwargs: dict[str, Any] | None = None,
        gate: PreExitGateBridge | None = None,
        cancel_after: float | None = None,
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
                    result = await ev.run_task(
                        ws_url, "Complete task", limits=limits, cancel_after=cancel_after
                    )
                    await self._before_teardown(upstream)
                finally:
                    server.close()
                    await server.wait_closed()
                    if client._client is not None:
                        await client._client.close()
                return result, upstream, ev

    async def _before_teardown(self, upstream: _FakeHTTPUpstream) -> None:
        pass


class MockUpstreamRetryAndDeadlineTests(_UpstreamTestCase):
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



def _delta(delta: dict[str, Any] | None = None, finish: str | None = None, **extra: Any):
    return {
        "id": "offline-resp",
        "object": "chat.completion.chunk",
        "created": 0,
        "model": "gemini-4-neon",
        "choices": [{"index": 0, "delta": delta or {}, "finish_reason": finish}],
        **extra,
    }


def _usage_chunk(**usage: Any) -> dict[str, Any]:
    chunk = _delta(usage=usage or {"prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 110})
    chunk["choices"] = []
    return chunk


def _call(call_id: str | None, args: str | None, *, index: int | None = None, **extra: Any):
    fragment: dict[str, Any] = dict(extra)
    if index is not None:
        fragment["index"] = index
    if call_id is not None:
        fragment.update(id=call_id, type="function")
    if args is not None:
        fragment["function"] = {"arguments": args}
        if call_id is not None:
            fragment["function"]["name"] = "bash"
    return fragment


def _calls(*fragments: dict[str, Any], finish: str | None = None) -> dict[str, Any]:
    return _delta({"tool_calls": list(fragments)}, finish)


def _sig(value: str) -> dict[str, Any]:
    return {"extra_content": {"google": {"thought_signature": value}}}


def _text_stream(text: str) -> list[Any]:
    return [_delta({"role": "assistant", "content": text}), _delta(finish="stop"), _usage_chunk(), "[DONE]"]


TOOL_TURN = [
    _delta({"role": "assistant", "content": "Working."}),
    _calls(_call("t1", '{"command":', index=0)),
    _calls(_call(None, '"echo partial-marker"}', index=0)),
]
UNKNOWN_USAGE = "model stream warning: usage unknown for this reply (not a verified zero)"


class StreamedModelReplyTests(_UpstreamTestCase):
    settings = Settings.from_env({"HARNESS_STREAM_MODEL": "true"})

    async def _run_with_upstream(self, *args: Any, **kwargs: Any):
        # A lost deadline must fail the test, not hang the suite.
        async with asyncio.timeout(20):
            return await super()._run_with_upstream(*args, **kwargs)

    async def _complete(self, outcome: Any, **kwargs: Any):
        async with asyncio.timeout(20), _FakeHTTPUpstream(lambda _n, _body: outcome) as upstream:
            with patch.dict(os.environ, _offline_openai_env(upstream.base_url), clear=True):
                client = OpenAIModelClient()
                request = {"model": "gemini-4-neon", "messages": [{"role": "user", "content": "hi"}]}
                try:
                    if isinstance(outcome, list):
                        return await client.complete_streamed(request, **kwargs)
                    return await client.complete(request)
                finally:
                    await client._client.close()

    def _assert_no_model_task_left(self) -> None:
        self.assertEqual(self.model_tasks_before_teardown, [])

    async def _before_teardown(self, upstream: _FakeHTTPUpstream) -> None:
        # Teardown closes every connection itself, so read both oracles first.
        if upstream._handlers:
            await asyncio.wait(list(upstream._handlers), timeout=2.0)
        upstream.closed_before_teardown = upstream.client_closed
        self.model_tasks_before_teardown = [
            t for t in asyncio.all_tasks() if "complete_streamed" in repr(t.get_coro())
        ]

    def _episode_clock(self, seconds: float):
        end = time.monotonic() + seconds
        return patch.object(taskbridge.Session, "time_left", lambda _: end - time.monotonic())

    async def test_streamed_reply_equals_non_streamed_reply(self) -> None:
        def call(call_id: str, args: str, **extra: Any) -> dict[str, Any]:
            return {
                "id": call_id, "type": "function",
                "function": {"name": "bash", "arguments": args}, **extra,
            }

        hidden = {
            "prompt_tokens": 740, "completion_tokens": 21, "total_tokens": 785,
            "prompt_tokens_details": {"cached_tokens": 512},
        }
        explicit = {
            "prompt_tokens": 740, "completion_tokens": 45, "total_tokens": 785,
            "completion_tokens_details": {"reasoning_tokens": 24},
        }
        cases = {
            "text": (
                {"role": "assistant", "content": "Hello world"}, "stop", hidden,
                [_delta({"role": "assistant", "content": ""}), _delta({"content": "Hello "}),
                 _delta({"content": "world"}), _delta(finish="stop")],
            ),
            "length": (
                {"role": "assistant", "content": "Cut"}, "length", explicit,
                [_delta({"role": "assistant", "content": "Cut"}, "length")],
            ),
            "parallel_split_arguments": (
                {"role": "assistant", "content": None,
                 "tool_calls": [call("a", '{"command":"one"}'), call("b", '{"command":"two"}')]},
                "tool_calls", explicit,
                [_delta({"role": "assistant", "content": None}),
                 _calls(_call("a", "", index=0)), _calls(_call(None, '{"command":', index=0)),
                 _calls(_call(None, '"one"}', index=0)), _calls(_call("b", '{"comm', index=1)),
                 _calls(_call(None, 'and":"two"}', index=1)), _delta(finish="tool_calls")],
            ),
            "signatures_and_unknown_fields": (
                {"role": "assistant", "thought_signature": "sig-flat", "vendor": {"a": [1], "b": None},
                 "reasoning_content": "think hard", **_sig("sig-message"),
                 "tool_calls": [call("a", "{}", vendor_flag=True, **_sig("sig-call"))]},
                "tool_calls", hidden,
                [_delta({"role": "assistant", "reasoning_content": "think ", "vendor": {"a": [1], "b": None}}),
                 _delta({"reasoning_content": "hard", "thought_signature": "sig-flat"}),
                 _calls(_call("a", "{}", index=0, vendor_flag=True, **_sig("sig-call"))),
                 _delta({"content": "", **_sig("sig-message")}, "tool_calls")],
            ),
        }
        for name, (message, finish, usage, chunks) in cases.items():
            with self.subTest(case=name):
                payload = _ok_completion_payload()
                payload["choices"][0].update(message=message, finish_reason=finish)
                payload["usage"] = usage
                plain = await self._complete((200, payload, {}))
                streamed = await self._complete([*chunks, _usage_chunk(**usage), "[DONE]"])
                self.assertEqual(streamed, plain)
                self.assertEqual(streamed.usage.output_tokens, 45)

    async def test_only_the_flag_adds_stream_fields_to_the_request(self) -> None:
        bodies: list[dict[str, Any]] = []

        def responder(_n: int, body: dict[str, Any]):
            bodies.append(body)
            return _text_stream("Done.") if body.get("stream") else (200, _ok_completion_payload(), {})

        for settings in (Settings.from_env({}), self.settings):
            result, upstream, _ = await self._run_with_upstream(responder, settings=settings)
            self.assertEqual((result["type"], result["final_message"]), ("done", "Done."))
            self.assertEqual(upstream.attempts, 1)
        plain, streamed = bodies
        self.assertNotIn("stream", plain)
        self.assertNotIn("stream_options", plain)
        self.assertEqual(
            streamed, {**plain, "stream": True, "stream_options": {"include_usage": True}}
        )

    async def test_tool_call_fragments_are_routed_by_index_and_id(self) -> None:
        one, two = '{"command":"one"}', '{"command":"two"}'
        streams = {
            "interleaved": [
                _calls(_call("a", one[:5], index=0), _call("b", two[:5], index=1)),
                _calls(_call(None, two[5:9], index=1)), _calls(_call(None, one[5:], index=0)),
                _calls(_call(None, two[9:], index=1)),
            ],
            "higher_index_first": [
                _calls(_call("b", two, index=1)), _calls(_call("a", one, index=0)),
            ],
            "reused_index": [
                _calls(_call("a", one[:5], index=0)), _calls(_call(None, one[5:], index=0)),
                _calls(_call("b", two[:5], index=0)), _calls(_call(None, two[5:], index=0)),
            ],
            "reused_index_interleaved_by_id": [
                _calls(_call("a", one[:5], index=0)), _calls(_call("b", two[:5], index=0)),
                _calls(_call("a", one[5:], index=0)), _calls(_call("b", two[5:], index=0)),
            ],
            "missing_index": [
                _calls(_call("a", one[:5])), _calls(_call(None, one[5:])),
                _calls(_call("b", two[:5])), _calls(_call(None, two[5:])),
            ],
            "missing_index_resumed_by_id": [
                _calls(_call("a", one[:5])), _calls(_call("b", two[:5])),
                _calls(_call("a", one[5:9])), _calls(_call(None, one[9:])),
                _calls(_call("b", two[5:])),
            ],
        }
        for name, chunks in streams.items():
            with self.subTest(case=name):
                reply = await self._complete([*chunks, _delta(finish="tool_calls"), _usage_chunk(), "[DONE]"])
                self.assertEqual(
                    reply.raw_message["tool_calls"],
                    [
                        {"id": i, "type": "function", "function": {"name": "bash", "arguments": a}}
                        for i, a in (("a", one), ("b", two))
                    ],
                )
                self.assertEqual(reply.warnings, ())

    async def test_id_less_tool_calls_split_like_the_organizer(self) -> None:
        def named(name: str, args: str, index: int | None = 0) -> dict[str, Any]:
            fragment = {"type": "function", "function": {"name": name, "arguments": args}}
            return fragment if index is None else {"index": index, **fragment}

        def args(text: str, index: int | None = 0) -> dict[str, Any]:
            fragment: dict[str, Any] = {"function": {"arguments": text}}
            return fragment if index is None else {"index": index, **fragment}

        one, two, path = '{"command":"one"}', '{"command":"two"}', '{"path":"x"}'
        cases = {
            "same_index": (
                [named("bash", one), named("read_file", path)],
                [("bash", one), ("read_file", path)],
            ),
            "no_index": (
                [named("bash", one, None), named("read_file", path, None)],
                [("bash", one), ("read_file", path)],
            ),
            "same_name_twice": ([named("bash", one), named("bash", two)], [("bash", one), ("bash", two)]),
            "repeated_name_blank_arguments": ([named("bash", one), named("bash", "")], [("bash", one)]),
            "repeated_name_unfinished_arguments": (
                [named("bash", one[:5]), named("bash", one[5:])], [("bash", one)]
            ),
            "many_argument_fragments": (
                [named("bash", ""), *[args(one[i:i + 3]) for i in range(0, len(one), 3)]],
                [("bash", one)],
            ),
            "many_argument_fragments_no_index": (
                [named("bash", "", None), *[args(one[i:i + 3], None) for i in range(0, len(one), 3)]],
                [("bash", one)],
            ),
        }
        for name, (fragments, expected) in cases.items():
            with self.subTest(case=name):
                calls = [{"type": "function", "function": {"name": n, "arguments": a}} for n, a in expected]
                payload = _ok_completion_payload()
                payload["choices"][0].update(
                    message={"role": "assistant", "content": None, "tool_calls": calls},
                    finish_reason="tool_calls",
                )
                plain = await self._complete((200, payload, {}))
                streamed = await self._complete([
                    *[_calls(fragment) for fragment in fragments],
                    _delta(finish="tool_calls"), _usage_chunk(), "[DONE]",
                ])
                self.assertEqual(streamed.tool_calls, calls)
                self.assertEqual(streamed.raw_message, plain.raw_message)
                self.assertEqual(streamed.warnings, ())

        late = await self._complete([
            _calls(named("bash", one)), _delta(finish="tool_calls"),
            _calls(named("read_file", path)), _usage_chunk(), "[DONE]",
        ])
        self.assertEqual([c["function"]["name"] for c in late.tool_calls], ["bash"])
        self.assertEqual(late.warnings, ("ignored output sent after the finish reason",))

    async def test_vendor_objects_keep_their_last_strings(self) -> None:
        reply = await self._complete([
            _delta({"role": "assistant", "content": "a", "vendor": {"content": "a", "items": [1], "note": "x"}}),
            _delta({"content": "b", "vendor": {"content": "ab", "items": [2], "note": "y"}}),
            _calls(_call("t1", "{}", index=0, vendor={"arguments": "x"})),
            _calls(_call(None, "", index=0, vendor={"arguments": "y"})),
            _delta(finish="tool_calls"), _usage_chunk(), "[DONE]",
        ])
        self.assertEqual(
            reply.raw_message,
            {
                "role": "assistant", "content": "ab",
                "vendor": {"content": "ab", "items": [1, 2], "note": "y"},
                "tool_calls": [{
                    "id": "t1", "type": "function", "vendor": {"arguments": "y"},
                    "function": {"name": "bash", "arguments": "{}"},
                }],
            },
        )

    async def test_later_usage_never_replaces_a_better_report(self) -> None:
        good = {
            "prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 110,
            "completion_tokens_details": {"reasoning_tokens": 4},
        }
        rejected = ("ignored a later usage report that was incomplete or malformed",)
        unknown = ("usage unknown for this reply (not a verified zero)",)
        for name, reports, expected_in, warnings in (
            ("bad_count", [good, {"prompt_tokens": "bad", "completion_tokens": 10}], 100, rejected),
            ("bad_details", [good, {**good, "prompt_tokens_details": "bad"}], 100, rejected),
            ("negative_count", [good, {**good, "prompt_tokens": -1}], 100, rejected),
            ("output_missing", [good, {"prompt_tokens": 7}], 100, rejected),
            ("total_dropped", [good, {**good, "prompt_tokens": 7, "total_tokens": None}], 100, rejected),
            ("reasoning_dropped", [good, {**good, "prompt_tokens": 7, "completion_tokens_details": None}], 100, rejected),
            ("complete_update", [good, {**good, "prompt_tokens": 120}], 120, ()),
            ("aliases", [{"input_tokens": 3, "output_tokens": 2}, {"input_tokens": 120, "output_tokens": 9}], 120, ()),
            ("partial_then_complete", [{"completion_tokens": 10}, good], 100, ()),
            ("partial_only", [{"completion_tokens": 10}], 0, ()),
            ("malformed_only", [{"prompt_tokens": "bad", "completion_tokens": 10}], 0, unknown),
        ):
            with self.subTest(case=name):
                reply = await self._complete([
                    _delta({"content": "Final."}, "stop"),
                    *[_usage_chunk(**report) for report in reports], "[DONE]",
                ])
                self.assertEqual((reply.usage.input_tokens, reply.warnings), (expected_in, warnings))

    async def test_in_stream_errors_keep_status_but_not_upstream_text(self) -> None:
        overflow, other = "model stream reported a context overflow", "model stream reported an error"
        for error, status, message in (
            ({"code": 400, "message": "maximum context length exceeded secret-marker"}, 400, overflow),
            ({"code": "context_length_exceeded", "message": "secret-marker"}, 400, overflow),
            ({"type": "invalid_request_error", "message": "secret-marker"}, 400, other),
            ({"code": 503, "type": "invalid_request_error", "message": "secret-marker"}, 503, other),
            ({"code": "server_error", "message": "secret-marker"}, None, other),
        ):
            with self.subTest(error=error):
                with self.assertRaises(ModelError) as ctx:
                    await self._complete([*TOOL_TURN, {"error": error}])
                self.assertEqual(
                    (ctx.exception.status, str(ctx.exception), ctx.exception.body),
                    (status, message, ""),
                )
                self.assertIsNone(ctx.exception.__cause__)

    async def test_next_request_replays_the_last_signature_exactly(self) -> None:
        for name, message_sigs, expected_warnings in (
            ("late_empty_chunk", ["message-sig"], []),
            ("sent_twice_unchanged", ["message-sig", "message-sig"], []),
            ("real_then_empty", ["message-sig", ""], []),
            ("empty_then_real", ["", "message-sig"], []),
            (
                "sent_twice_different",
                ["old-secret", "message-sig"],
                ["model stream warning: thought_signature changed; kept the last value "
                 "(count=1 lengths=10->11)"],
            ),
        ):
            with self.subTest(case=name):
                bodies: list[dict[str, Any]] = []

                def responder(n: int, body: dict[str, Any]):
                    bodies.append(body)
                    if n > 1:
                        return _text_stream("Done.")
                    return [
                        *TOOL_TURN,
                        *[_delta({"content": "", **_sig(value)}) for value in message_sigs[:-1]],
                        _delta(finish="tool_calls"),
                        _delta({"content": "", **_sig(message_sigs[-1])}),
                        _calls(_call(None, "", index=0, **_sig("call-sig"))),
                        _usage_chunk(), "[DONE]",
                    ]

                result, upstream, ev = await self._run_with_upstream(responder, settings=self.settings)
                self.assertEqual(result["final_message"], "Done.")
                self.assertEqual(upstream.attempts, 2)
                self.assertEqual(
                    [m for m in bodies[1]["messages"] if m["role"] == "assistant"],
                    [{
                        "role": "assistant", "content": "Working.", **_sig("message-sig"),
                        "tool_calls": [{
                            "id": "t1", "type": "function", **_sig("call-sig"),
                            "function": {"name": "bash", "arguments": '{"command":"echo partial-marker"}'},
                        }],
                    }],
                )
                self.assertEqual(
                    [line for line in ev.logs if "stream warning" in line], expected_warnings
                )

    async def test_stalled_stream_ends_at_existing_deadline_and_closes(self) -> None:
        settings = Settings(stream_model=True, wrap_up_sec=0.6)
        for name, steps in (
            ("before_headers", [STALL_BEFORE_HEADERS]),
            ("before_first_chunk", [STALL]),
            ("mid_stream", [*TOOL_TURN, STALL]),
            ("empty_event_then_silent", [{}, {**_delta(), "choices": None}, STALL]),
        ):
            with self.subTest(case=name):
                bodies: list[dict[str, Any]] = []
                started_at: list[float] = []

                def responder(n: int, body: dict[str, Any]):
                    bodies.append(body)
                    started_at.append(time.monotonic())
                    return steps if n == 1 else _text_stream("Wrapped up.")

                with self._episode_clock(1.2):
                    result, upstream, ev = await self._run_with_upstream(responder, settings=settings)

                self.assertEqual((result["type"], result["final_message"]), ("done", "Wrapped up."))
                self.assertEqual(upstream.attempts, 2)
                self.assertEqual(upstream.closed_before_teardown, 1)
                self.assertLess(started_at[1] - started_at[0], 1.0)
                self.assertNotIn("partial-marker", json.dumps(bodies[1]) + json.dumps(ev.frames))
                self.assertEqual(len(ev.usage_frames), 1)
                self._assert_no_model_task_left()

    async def test_cancel_closes_stream_promptly(self) -> None:
        for name, steps in (
            ("mid_stream", [*TOOL_TURN, STALL]),
            ("waiting_for_usage", [*TOOL_TURN, _delta(finish="tool_calls"), STALL]),
        ):
            with self.subTest(case=name):
                started = time.monotonic()
                result, upstream, ev = await self._run_with_upstream(
                    lambda _n, _body: steps, settings=self.settings, cancel_after=0.3
                )
                self.assertLess(time.monotonic() - started, 2.0)
                self.assertEqual((result["type"], result["final_message"]), ("done", "(stopped: time is up)"))
                self.assertEqual((upstream.attempts, upstream.closed_before_teardown), (1, 1))
                self.assertFalse(any(f["type"] in ("exec", "usage") for f in ev.frames))
                self._assert_no_model_task_left()

    async def test_unfinished_reply_is_discarded_and_retried_once(self) -> None:
        usage = {"prompt_tokens": 9, "completion_tokens": 9, "total_tokens": 18}
        for name, ending, status in (
            ("disconnect", [DROP], None),
            ("missing_finish_reason", ["[DONE]"], None),
            ("early_end", [], None),
            ("malformed_json", ['{"choices": [partial-marker'], None),
            ("malformed_shape", [{**_delta(), "choices": "partial-marker"}], None),
            ("malformed_then_silent", [{**_delta(), "choices": "partial-marker"}, STALL], None),
            ("empty_event_then_end", [{}], None),
            ("null_choices_then_end", [{**_delta(), "choices": None}], None),
            ("in_stream_503", [{"error": {"code": 503, "message": "overloaded"}}], 503),
        ):
            with self.subTest(case=name):
                bodies: list[dict[str, Any]] = []
                sleeps: list[float] = []

                async def fake_sleep(_session: Any, seconds: float) -> None:
                    sleeps.append(seconds)

                def responder(n: int, body: dict[str, Any]):
                    bodies.append(body)
                    if n == 1:
                        return [*TOOL_TURN, _delta(usage=usage), *ending]
                    return _text_stream("Recovered.")

                with patch("harness.agent._sleep_cancelable", side_effect=fake_sleep):
                    result, upstream, ev = await self._run_with_upstream(responder, settings=self.settings)

                self.assertEqual((result["type"], result["final_message"]), ("done", "Recovered."))
                self.assertEqual((upstream.attempts, sleeps), (2, [2.0]))
                self.assertEqual(upstream.closed_before_teardown, int(STALL in ending))
                self.assertEqual(
                    [line for line in ev.logs if "transient model error" in line],
                    [f"transient model error (status={status}); retrying in 2.0s (attempt=1)"],
                )
                self.assertEqual(bodies[1], bodies[0])
                self.assertFalse(any(f["type"] == "exec" for f in ev.frames))
                self.assertEqual([f["input_tokens"] for f in ev.usage_frames], [100])
                self.assertNotIn("partial-marker", json.dumps(ev.frames))

    async def test_in_stream_400_is_terminal_and_keeps_overflow_detail(self) -> None:
        for error, overflow in (
            ({"code": 400, "message": "maximum context length exceeded secret-marker"}, True),
            ({"code": "400", "message": "maximum context length exceeded secret-marker"}, True),
            ({"code": "context_length_exceeded", "message": "secret-marker"}, True),
            ({"type": "invalid_request_error", "message": "secret-marker"}, False),
        ):
            with self.subTest(error=error):
                result, upstream, ev = await self._run_with_upstream(
                    lambda _n, _body, e=error: [*TOOL_TURN, {"error": e}],
                    settings=self.settings,
                )
                self.assertEqual(result["type"], "error")
                self.assertEqual("model context overflow" in result["message"], overflow)
                self.assertEqual(upstream.attempts, 1)
                self.assertFalse(any("transient model error" in line for line in ev.logs))
                self.assertNotIn("secret-marker", json.dumps([ev.frames, ev.logs, result]))

    async def test_unknown_finish_reason_is_terminal_on_both_paths(self) -> None:
        outcomes = []
        for settings in (Settings(), self.settings):
            def responder(_n: int, body: dict[str, Any]):
                if body.get("stream"):
                    return [_delta({"role": "assistant", "content": "Odd."}, "bogus"), _usage_chunk(), "[DONE]"]
                payload = _ok_completion_payload("Odd.")
                payload["choices"][0]["finish_reason"] = "bogus"
                return (200, payload, {})

            result, upstream, ev = await self._run_with_upstream(responder, settings=settings)
            self.assertFalse(any("transient model error" in line for line in ev.logs))
            outcomes.append((result, upstream.attempts))
        self.assertEqual(outcomes[1], outcomes[0])
        self.assertEqual((outcomes[0][0]["type"], outcomes[0][1]), ("error", 1))

    async def test_finished_reply_survives_a_broken_or_silent_tail(self) -> None:
        finish = _delta(finish="tool_calls")
        for name, ending, usage_in in (
            ("disconnect", [finish, DROP], 0),
            ("no_usage_chunk", [finish, "[DONE]"], 0),
            ("null_usage", [finish, _delta(usage=None), "[DONE]"], 0),
            ("stalled_usage", [finish, STALL], 0),
            ("error_event", [finish, {"error": {"code": 503, "message": "late"}}], 0),
            ("malformed_chunk", [finish, "{broken"], 0),
            ("usage_then_disconnect", [finish, _usage_chunk(), DROP], 100),
            ("usage_then_stall", [finish, _usage_chunk(), STALL], 100),
            ("usage_then_malformed_usage", [finish, _usage_chunk(), _delta(usage="bad")], 100),
        ):
            with self.subTest(case=name):
                bodies: list[dict[str, Any]] = []

                def responder(n: int, body: dict[str, Any]):
                    bodies.append(body)
                    return [*TOOL_TURN, *ending] if n == 1 else _text_stream("Done.")

                with patch("harness.model_client.STREAM_TAIL_SEC", 0.2):
                    result, upstream, ev = await self._run_with_upstream(responder, settings=self.settings)

                self.assertEqual((result["type"], result["final_message"]), ("done", "Done."))
                self.assertEqual(upstream.attempts, 2)
                self.assertEqual(upstream.closed_before_teardown, int(STALL in ending))
                self.assertEqual(
                    [f["command"] for f in ev.frames if f["type"] == "exec"], ["echo partial-marker"]
                )
                self.assertEqual([m["role"] for m in bodies[1]["messages"][2:]], ["assistant", "tool"])
                self.assertEqual([f["input_tokens"] for f in ev.usage_frames], [usage_in, 100])
                self.assertEqual(ev.logs.count(UNKNOWN_USAGE), int(usage_in == 0))
                self.assertFalse(any("transient model error" in line for line in ev.logs))
                self._assert_no_model_task_left()

    async def test_output_after_finish_reason_cannot_change_the_reply(self) -> None:
        reply = await self._complete([
            *TOOL_TURN, _delta(finish="tool_calls"), _delta({"content": " more"}),
            _calls(_call(None, "junk", index=0)), _calls(_call("t2", "{}", index=1)),
            _delta(finish="stop"), _usage_chunk(), "[DONE]",
        ])
        self.assertEqual((reply.content, reply.finish_reason), ("Working.", "tool_calls"))
        self.assertEqual(
            [c["function"]["arguments"] for c in reply.tool_calls],
            ['{"command":"echo partial-marker"}'],
        )
        self.assertEqual(reply.usage.input_tokens, 100)
        self.assertEqual(reply.warnings, ("ignored output sent after the finish reason",))

    async def test_finished_reply_is_returned_before_a_near_deadline(self) -> None:
        # Under 5 s of call budget: 2.0 s episode - 0.5 s wrap-up reserve.
        settings = Settings(stream_model=True, wrap_up_sec=0.5)
        for name, tail, usage_in in (("usage_received", [_usage_chunk()], 100), ("usage_missing", [], 0)):
            with self.subTest(case=name):
                replied_at: list[float] = []
                real_log = taskbridge.Session.log

                async def log(session: Any, text: str) -> None:
                    if text.startswith("turn 1:"):
                        replied_at.append(session.time_left())
                    await real_log(session, text)

                steps = [_delta({"role": "assistant", "content": "Final."}), _delta(finish="stop"), *tail, STALL]
                with self._episode_clock(2.0), patch.object(taskbridge.Session, "log", log):
                    result, upstream, ev = await self._run_with_upstream(
                        lambda _n, _body: steps, settings=settings
                    )

                self.assertEqual((result["type"], result["final_message"]), ("done", "Final."))
                self.assertEqual((upstream.attempts, upstream.closed_before_teardown), (1, 1))
                self.assertGreater(replied_at[0], settings.wrap_up_sec)
                self.assertEqual([f["input_tokens"] for f in ev.usage_frames], [usage_in])
                self.assertEqual(ev.logs.count(UNKNOWN_USAGE), int(usage_in == 0))

    async def test_buffered_usage_is_kept_when_the_deadline_already_passed(self) -> None:
        reply = await self._complete(
            [_delta({"content": "Final."}, "stop"), _usage_chunk(), STALL], deadline=0.0
        )
        self.assertEqual((reply.content, reply.usage.input_tokens), ("Final.", 100))

    async def test_cold_verifier_reply_survives_its_own_earlier_deadline(self) -> None:
        gate = PreExitGateBridge()
        gate.snapshot = AsyncMock(return_value={})
        gate.inspect = AsyncMock(return_value=(True, [], "", {}))
        gate.collect_cold_context = AsyncMock(
            return_value={"ok": True, "inventory": [], "excerpts": {}, "roots": ["/app"]}
        )
        settings = Settings(stream_model=True, enable_cc_evg=True, wrap_up_sec=1.0)

        def responder(n: int, _body: dict[str, Any]):
            if n == 1:
                return _text_stream("Final deliverable ready.")
            return [_delta({"content": "not a verifier reply"}), _delta(finish="stop"), STALL]

        with self._episode_clock(1.0 + cc_evg.SCRIPT_EXEC_RESERVE_S + 2.0):
            result, upstream, ev = await self._run_with_upstream(responder, settings=settings, gate=gate)

        self.assertEqual((result["type"], result["final_message"]), ("done", "Final deliverable ready."))
        self.assertEqual((upstream.attempts, upstream.closed_before_teardown), (2, 1))
        self.assertEqual(len(ev.usage_frames), 2)
        self.assertEqual(ev.logs.count(UNKNOWN_USAGE), 1)
        self.assertFalse(any("verifier_timeout" in line for line in ev.logs), ev.logs)

    async def test_http_errors_match_the_non_streamed_path(self) -> None:
        for status, headers, expected in (
            (503, {"Retry-After": "17"}, (2, [17.0], "done")),
            (400, {}, (1, [], "error")),
        ):
            with self.subTest(status=status):
                logs = []
                for settings in (Settings(), self.settings):
                    sleeps: list[float] = []

                    async def fake_sleep(_session: Any, seconds: float) -> None:
                        sleeps.append(seconds)

                    def responder(n: int, body: dict[str, Any]):
                        if n == 1:
                            return (status, {"error": {"message": "synthetic"}}, headers)
                        if body.get("stream"):
                            return _text_stream("Recovered.")
                        return (200, _ok_completion_payload("Recovered."), {})

                    with patch("harness.agent._sleep_cancelable", side_effect=fake_sleep):
                        result, upstream, ev = await self._run_with_upstream(responder, settings=settings)
                    self.assertEqual((upstream.attempts, sleeps, result["type"]), expected)
                    logs.append(ev.logs)
                self.assertEqual(logs[1], logs[0])


if __name__ == "__main__":
    unittest.main()
