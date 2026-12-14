"""End-to-end WebSocket protocol, MCP, cancellation, concurrency, and error tests."""

from __future__ import annotations

import asyncio
import base64
import json
import time
import unittest
from typing import Any

from harness import VENDOR_DIR  # noqa: F401
from harness.agent import make_handler
from harness.config import Settings
from harness.model_client import ModelError, Usage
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
            settings = Settings(pre_exit_gate=False)
            server, url = await _run_server(make_handler(client, settings))
            try:
                ev = MockEvaluator(files={"/app/input.txt": b"INPUT"})
                result = await ev.run_task(url, "Write HELLO to /app/out.txt")
                self.assertEqual(result["type"], "done")
                self.assertIn("HELLO", result["final_message"])
                self.assertEqual(ev.files["/app/out.txt"], b"HELLO")
                self.assertEqual(len(ev.usage_frames), 3)
                self.assertEqual(ev.usage_frames[1]["cache_read_tokens"], 950)
            finally:
                server.close()
                await server.wait_closed()

        asyncio.run(scenario())

    def test_mcp_list_and_call_via_http_frame(self) -> None:
        async def scenario() -> None:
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
                        [("m2", "mcp_call_tool", {"server": "apps", "tool": "secret_word", "arguments": {}})]
                    ),
                    make_tool_reply(
                        [("m3", "write_file", {"path": "/app/mcp.txt", "content": "QUARTZ-42"})]
                    ),
                    make_text_reply("Wrote QUARTZ-42 to /app/mcp.txt."),
                ]
            )
            settings = Settings(pre_exit_gate=False)
            server, url = await _run_server(make_handler(client, settings))
            try:
                ev = MockEvaluator(
                    mcp_servers=[{"name": "apps", "url": "http://127.0.0.1:8123/mcp"}],
                    http_handler=http_handler,
                )
                result = await ev.run_task(url, "Call secret_word and save to /app/mcp.txt")
                self.assertEqual(result["type"], "done")
                self.assertEqual(ev.files["/app/mcp.txt"], b"QUARTZ-42")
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
            settings = Settings(pre_exit_gate=False)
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

    def test_transient_retry_and_400_context_full_recovery_and_non_retry_guard(self) -> None:
        async def scenario() -> None:
            big_output = "A" * 5000
            client = ScriptedModelClient(
                [
                    ModelError(429, "rate limited", retry_after=0.05),
                    make_tool_reply([("c1", "bash", {"command": "echo big"})]),
                    ModelError(400, "maximum context length exceeded", body="too many tokens"),
                    make_text_reply("Recovered after shortening tool output."),
                ]
            )
            settings = Settings(pre_exit_gate=False)
            server, url = await _run_server(make_handler(client, settings))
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
                result = await ev.run_task(url, "Run noisy command")
                self.assertEqual(result["type"], "done")
                self.assertIn("Recovered", result["final_message"])
                # Verify tool output was truncated only after 400 context-full.
                last_tool_msg = client.requests[-1]["messages"][-1]
                self.assertIn("cut to fit context", last_tool_msg["content"])
            finally:
                server.close()
                await server.wait_closed()

        asyncio.run(scenario())

        # Non-context-full 400 is never retried identically.
        async def scenario_400_stop() -> None:
            client = ScriptedModelClient([ModelError(400, "invalid request schema")])
            settings = Settings(pre_exit_gate=False)
            server, url = await _run_server(make_handler(client, settings))
            try:
                ev = MockEvaluator()
                result = await ev.run_task(url, "Bad request test")
                self.assertEqual(result["type"], "done")
                self.assertEqual(len(client.requests), 1)
            finally:
                server.close()
                await server.wait_closed()

        asyncio.run(scenario_400_stop())

    def test_concurrent_sessions_are_isolated(self) -> None:
        async def scenario() -> None:
            async def echo_model(req: dict[str, Any]):
                user_text = req["messages"][1]["content"]
                await asyncio.sleep(0.05)
                return make_text_reply(f"ANS:{user_text}")

            client = ScriptedModelClient([echo_model, echo_model])
            settings = Settings(pre_exit_gate=False)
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


if __name__ == "__main__":
    unittest.main()
