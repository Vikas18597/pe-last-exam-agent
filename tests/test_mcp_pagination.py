"""Regression tests for paginated, filterable mcp_list_tools on large MCP catalogs."""

from __future__ import annotations

import asyncio
import base64
import json
import unittest
from typing import Any
from unittest.mock import AsyncMock

from harness import VENDOR_DIR  # noqa: F401
from harness.agent import make_handler
from harness.config import Settings
from harness.tools import (
    MCP_CATALOG_CHARS,
    MCP_LIST_DEFAULT_LIMIT,
    MCP_LIST_MAX_LIMIT,
    ToolRunner,
)
import taskbridge
import websockets

from tests.fakes import ScriptedModelClient, make_text_reply, make_tool_reply
from tests.mock_evaluator import MockEvaluator


def _synthetic_catalog(count: int, *, verbose: bool = False) -> list[dict[str, Any]]:
    """Builds a scrambled synthetic MCP tool catalog of `count` tools."""
    domains = ("cad", "fea", "thermal", "electrical")
    tools: list[dict[str, Any]] = []
    for idx in range(count):
        domain = domains[idx % len(domains)]
        desc = f"Execute {domain} calculation #{idx:03d}"
        if verbose:
            desc = f"{desc} — " + ("engineering-spec " * 25)
        schema: dict[str, Any] = {
            "type": "object",
            "properties": {
                "target": {"type": "string", "description": f"Target node {idx:03d}"},
                "tolerance": {"type": "number", "default": 1e-4},
            },
            "required": ["target"],
        }
        if verbose:
            schema["properties"]["metadata"] = {
                "type": "object",
                "properties": {
                    f"field_{j}": {"type": "string", "description": f"Attr {j} for tool {idx:03d}"}
                    for j in range(6)
                },
            }
        tools.append(
            {
                "name": f"{domain}_tool_{idx:03d}",
                "description": desc,
                "inputSchema": schema,
            }
        )
    # Scramble order to prove deterministic name sorting before filtering/slicing.
    return list(reversed(tools))


class _FakeMCPClient:
    def __init__(self, tools: list[dict[str, Any]]):
        self._tools = tools

    async def list_tools(self) -> list[dict[str, Any]]:
        return list(self._tools)


class _StubSession:
    def __init__(self, mcp_servers: list[dict[str, Any]]):
        self.workdir = "/app"
        self.mcp_servers = mcp_servers
        self.http = AsyncMock(side_effect=AssertionError("unexpected MCP HTTP call"))


async def _run_server(handler):
    async def on_connect(ws):
        await taskbridge._session(ws, handler)

    server = await websockets.serve(on_connect, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    return server, f"ws://127.0.0.1:{port}"


class MCPPaginationTests(unittest.TestCase):
    def _runner_with_catalog(
        self, count: int, *, server_name: str = "cad", verbose: bool = False
    ) -> tuple[ToolRunner, list[dict[str, Any]]]:
        catalog = _synthetic_catalog(count, verbose=verbose)
        session = _StubSession([{"name": server_name, "url": "http://127.0.0.1:8123/mcp"}])
        runner = ToolRunner(session)
        runner._mcp[server_name] = _FakeMCPClient(catalog)  # type: ignore[assignment]
        return runner, catalog

    def test_outbound_schemas_stay_bounded_below_128_for_144_and_256_tool_servers(self) -> None:
        for count in (144, 256):
            with self.subTest(count=count):
                runner, _ = self._runner_with_catalog(count)
                schemas = runner.schemas()
                self.assertLessEqual(len(schemas), 128)
                self.assertEqual(
                    [t["function"]["name"] for t in schemas],
                    ["bash", "mcp_call_tool", "mcp_list_tools", "read_file", "write_file"],
                )

    def test_backward_compatible_default_call_and_full_recovery_for_144_and_256_tools(self) -> None:
        async def scenario() -> None:
            for count, verbose in ((144, False), (256, False), (144, True), (256, True)):
                with self.subTest(count=count, verbose=verbose):
                    runner, catalog = self._runner_with_catalog(count, verbose=verbose)
                    expected_names = sorted(t["name"] for t in catalog)

                    # Backward-compatible call with only {"server": "cad"}.
                    first_raw = await runner.run(
                        {
                            "function": {
                                "name": "mcp_list_tools",
                                "arguments": json.dumps({"server": "cad"}),
                            }
                        }
                    )
                    self.assertLessEqual(len(first_raw), MCP_CATALOG_CHARS)
                    first = json.loads(first_raw)
                    self.assertEqual(first["server"], "cad")
                    self.assertEqual(first["total_tools"], count)
                    self.assertEqual(first["filtered_tools"], count)
                    self.assertEqual(first["offset"], 0)
                    self.assertEqual(first["limit"], MCP_LIST_DEFAULT_LIMIT)
                    self.assertGreater(first["returned"], 0)
                    self.assertLessEqual(first["returned"], MCP_LIST_DEFAULT_LIMIT)
                    self.assertTrue(first["has_more"])
                    self.assertEqual(first["next_offset"], first["returned"])

                    # Iterate until has_more is False and recover every tool without loss.
                    collected = [t["name"] for t in first["tools"]]
                    next_offset = first["next_offset"]
                    pages = 1
                    while next_offset is not None:
                        page_raw = await runner.run(
                            {
                                "function": {
                                    "name": "mcp_list_tools",
                                    "arguments": json.dumps(
                                        {"server": "cad", "offset": next_offset, "limit": 60}
                                    ),
                                }
                            }
                        )
                        self.assertLessEqual(len(page_raw), MCP_CATALOG_CHARS)
                        page = json.loads(page_raw)
                        self.assertEqual(page["offset"], next_offset)
                        self.assertEqual(page["limit"], 60)
                        self.assertEqual(page["returned"], len(page["tools"]))
                        self.assertGreater(page["returned"], 0)
                        collected.extend(t["name"] for t in page["tools"])
                        pages += 1
                        if page["has_more"]:
                            self.assertEqual(page["next_offset"], next_offset + page["returned"])
                            next_offset = page["next_offset"]
                        else:
                            self.assertIsNone(page["next_offset"])
                            next_offset = None
                        self.assertLessEqual(pages, count)

                    self.assertEqual(collected, expected_names)

        asyncio.run(scenario())

    def test_query_filtering_and_parameter_clamping(self) -> None:
        async def scenario() -> None:
            runner, catalog = self._runner_with_catalog(144)

            # Case-insensitive substring match against tool name.
            raw = await runner.run(
                {
                    "function": {
                        "name": "mcp_list_tools",
                        "arguments": json.dumps({"server": "cad", "query": "THERMAL_TOOL_0"}),
                    }
                }
            )
            data = json.loads(raw)
            expected = sorted(
                t["name"] for t in catalog if "thermal_tool_0" in t["name"].lower()
            )
            self.assertEqual(data["total_tools"], 144)
            self.assertEqual(data["filtered_tools"], len(expected))
            self.assertEqual([t["name"] for t in data["tools"]], expected)
            self.assertFalse(data["has_more"])
            self.assertIsNone(data["next_offset"])

            # Case-insensitive substring match against tool description.
            raw_desc = await runner.run(
                {
                    "function": {
                        "name": "mcp_list_tools",
                        "arguments": json.dumps(
                            {"server": "cad", "query": "CALCULATION #143"}
                        ),
                    }
                }
            )
            desc_data = json.loads(raw_desc)
            self.assertEqual(desc_data["filtered_tools"], 1)
            self.assertEqual(desc_data["returned"], 1)
            self.assertEqual(desc_data["tools"][0]["name"], "electrical_tool_143")

            # Parameter clamping: offset < 0 -> 0, limit <= 0 -> 1, limit > 100 -> 100.
            clamped_low = json.loads(
                await runner.run(
                    {
                        "function": {
                            "name": "mcp_list_tools",
                            "arguments": json.dumps(
                                {"server": "cad", "offset": -5, "limit": 0}
                            ),
                        }
                    }
                )
            )
            self.assertEqual(clamped_low["offset"], 0)
            self.assertEqual(clamped_low["limit"], 1)
            self.assertEqual(clamped_low["returned"], 1)
            self.assertTrue(clamped_low["has_more"])
            self.assertEqual(clamped_low["next_offset"], 1)

            clamped_high = json.loads(
                await runner.run(
                    {
                        "function": {
                            "name": "mcp_list_tools",
                            "arguments": json.dumps(
                                {"server": "cad", "offset": 0, "limit": 500}
                            ),
                        }
                    }
                )
            )
            self.assertEqual(clamped_high["limit"], MCP_LIST_MAX_LIMIT)
            self.assertEqual(clamped_high["returned"], MCP_LIST_MAX_LIMIT)
            self.assertTrue(clamped_high["has_more"])
            self.assertEqual(clamped_high["next_offset"], MCP_LIST_MAX_LIMIT)

            # Offset past end returns empty page cleanly.
            past_end = json.loads(
                await runner.run(
                    {
                        "function": {
                            "name": "mcp_list_tools",
                            "arguments": json.dumps({"server": "cad", "offset": 999}),
                        }
                    }
                )
            )
            self.assertEqual(past_end["returned"], 0)
            self.assertEqual(past_end["tools"], [])
            self.assertFalse(past_end["has_more"])
            self.assertIsNone(past_end["next_offset"])

        asyncio.run(scenario())

    def test_invalid_mcp_list_args_rejected_before_initialization(self) -> None:
        async def scenario() -> None:
            session = _StubSession([{"name": "cad", "url": "http://127.0.0.1:8123/mcp"}])
            runner = ToolRunner(session)
            bad_cases = (
                {"server": "cad", "offset": True},
                {"server": "cad", "offset": "10"},
                {"server": "cad", "limit": False},
                {"server": "cad", "limit": 1.5},
                {"server": "cad", "query": 42},
            )
            for payload in bad_cases:
                with self.subTest(payload=payload):
                    out = await runner.run(
                        {
                            "function": {
                                "name": "mcp_list_tools",
                                "arguments": json.dumps(payload),
                            }
                        }
                    )
                    self.assertIn("error: bad arguments for mcp_list_tools", out)
                    session.http.assert_not_awaited()

        asyncio.run(scenario())

    def test_end_to_end_144_tool_server_via_mock_evaluator(self) -> None:
        async def scenario() -> None:
            catalog = _synthetic_catalog(144)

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
                    headers = {"Mcp-Session-Id": "sess-144", "Content-Type": "application/json"}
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

            client = ScriptedModelClient(
                [
                    make_tool_reply([("p1", "mcp_list_tools", {"server": "cad", "offset": 0, "limit": 50})]),
                    make_tool_reply([("p2", "mcp_list_tools", {"server": "cad", "offset": 50, "limit": 50})]),
                    make_tool_reply([("p3", "mcp_list_tools", {"server": "cad", "offset": 100, "limit": 50})]),
                    make_text_reply("Enumerated all 144 MCP tools."),
                ]
            )
            server, url = await _run_server(make_handler(client, Settings()))
            try:
                ev = MockEvaluator(
                    mcp_servers=[{"name": "cad", "url": "http://127.0.0.1:8123/mcp"}],
                    http_handler=http_handler,
                )
                result = await ev.run_task(url, "List all CAD tools")
                self.assertEqual(result["type"], "done")
                # Outbound model request exposes only the 5 bounded wrapper tools.
                self.assertEqual(len(client.requests[0]["tools"]), 5)
                self.assertLessEqual(len(client.requests[0]["tools"]), 128)
                self.assertEqual(client.requests[0]["model"], "gemini-4-neon")
                self.assertEqual(client.requests[0]["reasoning_effort"], "high")

                # Reconstruct all 144 tools from the 3 tool result messages.
                tool_msgs = [
                    json.loads(m["content"])
                    for m in client.requests[-1]["messages"]
                    if m["role"] == "tool"
                ]
                self.assertEqual([m["returned"] for m in tool_msgs], [50, 50, 44])
                self.assertEqual([m["has_more"] for m in tool_msgs], [True, True, False])
                self.assertEqual([m["next_offset"] for m in tool_msgs], [50, 100, None])
                recovered = [t["name"] for m in tool_msgs for t in m["tools"]]
                self.assertEqual(recovered, sorted(t["name"] for t in catalog))
            finally:
                server.close()
                await server.wait_closed()

        asyncio.run(scenario())


if __name__ == "__main__":
    unittest.main()
