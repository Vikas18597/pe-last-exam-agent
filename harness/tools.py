# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
#
# Modified by the pe-last-exam-agent authors: deterministic tool schema caching
# for prompt-prefix stability, Wave 11 output limits, MCP tools, and parallel
# read-only batches.

"""Container tool definitions and execution over `taskbridge.Session`."""

from __future__ import annotations

import asyncio
import copy
import json
import posixpath
from typing import Any

from harness import VENDOR_DIR  # noqa: F401
import taskbridge

MAX_BASH_CHARS = 30_000
MAX_READ_CHARS = 60_000
MCP_CATALOG_CHARS = 30_000
PARALLEL_SAFE = frozenset({"read_file", "mcp_list_tools"})


def clip(text: str, limit: int = MAX_BASH_CHARS) -> str:
    """Cuts the middle of `text` when it exceeds `limit` characters."""
    if len(text) <= limit:
        return text
    half = limit // 2
    return (
        f"{text[:half]}\n[... {len(text) - limit} characters cut ...]\n"
        f"{text[-half:]}"
    )


def _tool(
    name: str,
    description: str,
    params: dict[str, Any],
    required: list[str],
) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": params,
                "required": list(required),
            },
        },
    }


BASE_TOOLS: tuple[dict[str, Any], ...] = (
    _tool(
        "bash",
        "Run a bash command in the task container and return its exit code"
        " and output. timeout_sec defaults to 120 (at most 600).",
        {"command": {"type": "string"}, "timeout_sec": {"type": "integer"}},
        ["command"],
    ),
    _tool(
        "read_file",
        "Read a text file.",
        {"path": {"type": "string"}},
        ["path"],
    ),
    _tool(
        "write_file",
        "Create or overwrite a file; parent folders are created.",
        {"path": {"type": "string"}, "content": {"type": "string"}},
        ["path", "content"],
    ),
)

MCP_TOOLS: tuple[dict[str, Any], ...] = (
    _tool(
        "mcp_list_tools",
        "List the tools of one of the task's MCP servers.",
        {"server": {"type": "string"}},
        ["server"],
    ),
    _tool(
        "mcp_call_tool",
        "Call a tool on one of the task's MCP servers.",
        {
            "server": {"type": "string"},
            "tool": {"type": "string"},
            "arguments": {"type": "object"},
        },
        ["server", "tool"],
    ),
)


class ToolRunner:
    """Executes tool calls against a `taskbridge.Session` with stable schemas."""

    def __init__(self, session: Any, exec_timeout_sec: int = 120):
        self.session = session
        self.exec_timeout_sec = exec_timeout_sec
        self.written: list[str] = []
        self._mcp: dict[str, taskbridge.MCPClient] = {}
        self._schemas = self._build_schemas()

    def _build_schemas(self) -> list[dict[str, Any]]:
        servers = getattr(self.session, "mcp_servers", None) or []
        tools = [copy.deepcopy(t) for t in BASE_TOOLS]
        if servers:
            # Sort server names deterministically so tool definitions stay
            # byte-identical across turns for prompt-prefix caching.
            names = ", ".join(
                sorted(
                    str(s.get("name"))
                    for s in servers
                    if isinstance(s, dict) and s.get("name")
                )
            )
            for t in MCP_TOOLS:
                entry = copy.deepcopy(t)
                if names:
                    entry["function"]["description"] += f" Servers: {names}."
                tools.append(entry)
        tools.sort(key=lambda tool: tool["function"]["name"])
        return tools

    def schemas(self) -> list[dict[str, Any]]:
        return self._schemas

    def resolve(self, path: str) -> str:
        """Resolves a container path relative to `session.workdir`."""
        workdir = getattr(self.session, "workdir", "/") or "/"
        return posixpath.normpath(posixpath.join(workdir, path))

    async def run_turn(self, calls: list[dict[str, Any]]) -> list[str]:
        """Executes one assistant turn's tool calls and returns results in order."""
        names = {
            c.get("function", {}).get("name")
            for c in calls
            if isinstance(c, dict)
        }
        if len(calls) > 1 and names <= PARALLEL_SAFE:
            return list(await asyncio.gather(*(self.run(c) for c in calls)))
        return [await self.run(c) for c in calls]

    async def run(self, call: dict[str, Any]) -> str:
        """Runs one tool call without mutating `call`. Never catches `Cancelled`."""
        fn = call.get("function") if isinstance(call, dict) else None
        if not isinstance(fn, dict):
            return "error: malformed tool call (missing function)"
        name = fn.get("name")
        raw = fn.get("arguments")
        try:
            if isinstance(raw, dict):
                args = copy.deepcopy(raw)
            elif isinstance(raw, str):
                args = json.loads(raw or "{}")
            elif raw is None:
                args = {}
            else:
                raise TypeError("not a JSON object")
            if not isinstance(args, dict):
                raise TypeError("not a JSON object")
            json.dumps(args, allow_nan=False)
        except (TypeError, ValueError) as exc:
            return (
                f"error: the arguments are not a JSON object ({exc}); send the"
                " call again"
            )
        try:
            return await self._dispatch(name, args)
        except (taskbridge.TaskError, taskbridge.MCPError) as exc:
            return f"error: {exc}"
        except (KeyError, TypeError, ValueError) as exc:
            return f"error: bad arguments for {name}: {type(exc).__name__}: {exc}"

    @staticmethod
    def _text(args: dict[str, Any], key: str) -> str:
        value = args[key]
        if not isinstance(value, str):
            raise TypeError(f"{key} must be a string")
        return value

    async def _dispatch(self, name: Any, args: dict[str, Any]) -> str:
        if name == "bash":
            timeout = taskbridge.positive_int(
                args.get("timeout_sec"), self.exec_timeout_sec, 600
            )
            result = await self.session.exec(self._text(args, "command"), timeout)
            head = f"exit code {result.get('exit_code')}"
            if result.get("timed_out"):
                head += f" (timed out after {timeout} s)"
            if result.get("truncated"):
                head += " (output truncated by the evaluator)"
            return clip(f"{head}\n{result.get('output', '')}", MAX_BASH_CHARS)
        if name == "read_file":
            data = await self.session.read_file(
                self.resolve(self._text(args, "path"))
            )
            return clip(data.decode("utf-8", "replace"), MAX_READ_CHARS)
        if name == "write_file":
            path = self.resolve(self._text(args, "path"))
            content = self._text(args, "content")
            size = await self.session.write_file(path, content)
            if path not in self.written:
                self.written.append(path)
            return f"wrote {size} bytes to {path}"
        if name == "mcp_list_tools":
            client = await self._client(self._text(args, "server"))
            tools = await client.list_tools()
            brief = [
                {
                    "name": t["name"],
                    "description": t["description"][:500],
                    "inputSchema": t["inputSchema"],
                }
                for t in tools
            ]
            return clip(json.dumps(brief), MCP_CATALOG_CHARS)
        if name == "mcp_call_tool":
            arguments = args.get("arguments", {})
            if not isinstance(arguments, dict):
                raise TypeError("arguments must be an object")
            server = self._text(args, "server")
            tool = self._text(args, "tool")
            client = await self._client(server)
            result = await client.call_tool(tool, arguments)
            return clip(_mcp_text(result), MAX_BASH_CHARS)
        return f"error: there is no tool named {name!r}"

    async def _client(self, server: str) -> taskbridge.MCPClient:
        if server in self._mcp:
            return self._mcp[server]
        for s in getattr(self.session, "mcp_servers", None) or []:
            if s.get("name") == server and isinstance(s.get("url"), str):
                client = taskbridge.MCPClient(self.session, s["url"])
                await client.initialize()
                self._mcp[server] = client
                return client
        raise ValueError(f"no MCP server named {server!r}")


def _mcp_text(result: dict[str, Any]) -> str:
    parts = []
    for item in result.get("content") or []:
        if isinstance(item, dict) and item.get("type") == "text":
            parts.append(str(item.get("text", "")))
        else:
            parts.append(json.dumps(item))
    text = "\n".join(parts) if parts else json.dumps(result)
    return ("error: " if result.get("isError") else "") + text
