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
# for prompt-prefix stability, Wave 11 output limits, MCP tools, and tool time
# limits based on the wrap-up reserve.

"""Container tool definitions and execution over `taskbridge.Session`."""

from __future__ import annotations

import copy
import json
import posixpath
import re
from typing import Any, Callable

from harness import VENDOR_DIR  # noqa: F401
import taskbridge

MAX_BASH_CHARS = 30_000
MAX_READ_CHARS = 60_000
READ_LIMIT_GUIDANCE = "Use bash with sed, head, or tail for files over the 10 MB bridge limit."
MCP_CATALOG_CHARS = 30_000
MCP_LIST_DEFAULT_LIMIT = 50
MCP_LIST_MAX_LIMIT = 100
NOT_RUN = "not run, time is up"
MCP_CALL_UNCERTAIN = (
    "the change may have been applied; check before repeating this call"
)
# The evaluator reports an http timeout as text only: from `timeout`, from
# urllib inside the container, or from a stalled docker exec.
_HTTP_TIMEOUT_RE = re.compile(r"timed out|did not return within", re.IGNORECASE)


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

SURGICAL_BASE_TOOLS: tuple[dict[str, Any], ...] = (
    BASE_TOOLS[0],
    _tool(
        "read_file",
        "Read a text file, optionally specifying an inclusive 1-indexed line"
        " range (start_line, end_line). The bridge transfers the whole file first. "
        + READ_LIMIT_GUIDANCE,
        {
            "path": {"type": "string"},
            "start_line": {
                "type": "integer",
                "description": "Optional 1-indexed inclusive start line.",
            },
            "end_line": {
                "type": "integer",
                "description": "Optional 1-indexed inclusive end line.",
            },
        },
        ["path"],
    ),
    BASE_TOOLS[2],
    _tool(
        "edit_file",
        "Apply an exact-match text replacement to an existing UTF-8 file."
        " Fails without modifying the file if the"
        " actual match count does not satisfy expected_count.",
        {
            "path": {"type": "string"},
            "old_str": {
                "type": "string",
                "description": "Non-empty exact substring to replace.",
            },
            "new_str": {
                "type": "string",
                "description": "Replacement text.",
            },
            "expected_count": {
                "type": "integer",
                "description": (
                    "Exact expected match count (default 1; 0 replaces all"
                    " occurrences and requires at least 1 match)."
                ),
            },
        },
        ["path", "old_str", "new_str"],
    ),
)

MCP_TOOLS: tuple[dict[str, Any], ...] = (
    _tool(
        "mcp_list_tools",
        "List the tools of one of the task's MCP servers, with optional"
        " pagination (offset, limit) and case-insensitive substring filtering"
        " (query).",
        {
            "server": {"type": "string"},
            "offset": {
                "type": "integer",
                "description": "0-based start index (default 0).",
            },
            "limit": {
                "type": "integer",
                "description": (
                    "Maximum tools per page (default 50, clamped to 1..100)."
                ),
            },
            "query": {
                "type": "string",
                "description": (
                    "Optional case-insensitive substring filter on tool name"
                    " and description."
                ),
            },
        },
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


class _ReserveMCPClient(taskbridge.MCPClient):
    """MCP client that recomputes its time limit before every HTTP request."""

    def __init__(self, session: Any, url: str, limit: Callable[[int], int]):
        super().__init__(session, url)
        self._limit = limit
        self._max_timeout_sec = self.timeout_sec

    async def rpc(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        notify: bool = False,
    ) -> dict[str, Any] | None:
        self.timeout_sec = self._limit(self._max_timeout_sec)
        return await super().rpc(method, params, notify)


class ToolRunner:
    """Executes tool calls against a `taskbridge.Session` with stable schemas.

    `bash` and MCP execution timeouts are capped at the time before the last
    `wrap_up_sec` seconds of the episode. File tools always run.
    """

    def __init__(
        self,
        session: Any,
        exec_timeout_sec: int = 120,
        enable_surgical_tools: bool = False,
        written_paths: set[str] | None = None,
        wrap_up_sec: float = 0,
    ):
        self.session = session
        self.wrap_up_sec = wrap_up_sec
        self.exec_timeout_sec = exec_timeout_sec
        self.enable_surgical_tools = bool(enable_surgical_tools)
        self.written_paths = written_paths
        self._mcp: dict[str, taskbridge.MCPClient] = {}
        self._schemas = self._build_schemas()

    def _build_schemas(self) -> list[dict[str, Any]]:
        servers = getattr(self.session, "mcp_servers", None) or []
        base = SURGICAL_BASE_TOOLS if self.enable_surgical_tools else BASE_TOOLS
        tools = [copy.deepcopy(t) for t in base]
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
        """Executes one assistant turn's tool calls sequentially in order."""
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

    def _limit_timeout(self, timeout: int) -> int:
        """Cuts `timeout` to the time before the reserve; raises if none is left."""
        left = self.session.time_left()
        if left is None:
            return timeout
        available = int(left - self.wrap_up_sec)
        if available < 1:
            raise taskbridge.TaskError(NOT_RUN)
        return min(timeout, available)

    async def _dispatch(self, name: Any, args: dict[str, Any]) -> str:
        if name == "bash":
            requested = taskbridge.positive_int(
                args.get("timeout_sec"), self.exec_timeout_sec, 600
            )
            command = self._text(args, "command")
            timeout = self._limit_timeout(requested)
            cut_notice = (
                f" (time limit cut from {requested} s to {timeout} s to keep"
                " time for the final answer)"
                if timeout < requested
                else ""
            )
            try:
                result = await self.session.exec(command, timeout)
            except taskbridge.TaskError as exc:
                if not cut_notice:
                    raise
                return f"error:{cut_notice} {exc}"
            head = f"exit code {result.get('exit_code')}"
            if result.get("timed_out"):
                head += f" (timed out after {timeout} s)"
            head += cut_notice
            evaluator_truncated = result.get("truncated")
            if evaluator_truncated:
                head += " (output truncated by the evaluator)"
            body = result.get("output", "")
            full = f"{head}\n{body}"
            if not self.enable_surgical_tools:
                return clip(full, MAX_BASH_CHARS)
            size_label = "captured_chars" if evaluator_truncated else "total_chars"
            if evaluator_truncated:
                notice = f"[bash truncated=true by=evaluator captured_chars={len(body)}]"
                full = f"{head}\n{notice}\n{body}"
            if len(full) > MAX_BASH_CHARS:
                notice = (
                    f"[bash truncated=true by=harness {size_label}={len(body)} "
                    f"limit_chars={MAX_BASH_CHARS}]"
                )
                prefix = f"{head}\n{notice}\n"
                body_limit = max(1000, MAX_BASH_CHARS - len(prefix) - 128)
                return prefix + clip(body, body_limit)
            return full
        if name == "read_file":
            resolved = self.resolve(self._text(args, "path"))
            if not self.enable_surgical_tools:
                data = await self.session.read_file(resolved)
                return clip(data.decode("utf-8", "replace"), MAX_READ_CHARS)
            start_line, end_line = _parse_read_range_args(args)
            try:
                data = await self.session.read_file(resolved)
            except taskbridge.TaskError as exc:
                detail = str(exc)
                if not detail.endswith("bytes, over the 10 MB a read returns; read it in parts"):
                    raise
                return (
                    f"error: {detail.removesuffix('; read it in parts')}. "
                    + READ_LIMIT_GUIDANCE
                )
            return _format_read_file_surgical(
                resolved,
                data.decode("utf-8", "replace"),
                start_line=start_line,
                end_line=end_line,
            )
        if name == "edit_file" and self.enable_surgical_tools:
            resolved = self.resolve(self._text(args, "path"))
            old_str = self._text(args, "old_str")
            if not old_str:
                raise ValueError("old_str must be non-empty")
            new_str = self._text(args, "new_str")
            expected_count = _parse_expected_count(args.get("expected_count", 1))
            data = await self.session.read_file(resolved)
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError:
                return f"error: edit_file requires UTF-8 text in {resolved} (file unchanged)"
            actual = text.count(old_str)
            if expected_count == 0:
                if actual == 0:
                    return (
                        f"error: edit_file found 0 occurrences of old_str in"
                        f" {resolved} (file unchanged)"
                    )
            elif actual != expected_count:
                return (
                    f"error: edit_file found {actual} occurrences of old_str in"
                    f" {resolved}, expected {expected_count} (file unchanged)"
                )
            updated = text.replace(old_str, new_str)
            old_lines = len(text.splitlines())
            new_lines = len(updated.splitlines())
            size = await self._write_file(resolved, updated)
            return json.dumps(
                {
                    "path": resolved,
                    "replacements": actual,
                    "old_lines": old_lines,
                    "new_lines": new_lines,
                    "bytes": size,
                }
            )
        if name == "write_file":
            path = self.resolve(self._text(args, "path"))
            content = self._text(args, "content")
            size = await self._write_file(path, content)
            return f"wrote {size} bytes to {path}"
        if name == "mcp_list_tools":
            server, offset, limit, query = _parse_mcp_list_args(args)
            client = await self._client(server)
            tools = await client.list_tools()
            return _format_mcp_tool_page(
                server=server,
                tools=tools,
                offset=offset,
                limit=limit,
                query=query,
            )
        if name == "mcp_call_tool":
            arguments = args.get("arguments", {})
            if not isinstance(arguments, dict):
                raise TypeError("arguments must be an object")
            server = self._text(args, "server")
            tool = self._text(args, "tool")
            client = await self._client(server)
            try:
                result = await client.call_tool(tool, arguments)
            except taskbridge.TaskError as exc:
                if self.session.time_left() is None or not _HTTP_TIMEOUT_RE.search(
                    str(exc)
                ):
                    raise
                return f"error: {exc}; {MCP_CALL_UNCERTAIN}"
            return clip(_mcp_text(result), MAX_BASH_CHARS)
        return f"error: there is no tool named {name!r}"

    async def _write_file(self, path: str, content: str) -> int:
        size = await self.session.write_file(path, content)
        if self.written_paths is not None:
            self.written_paths.add(path)
        return size

    async def _client(self, server: str) -> taskbridge.MCPClient:
        if server in self._mcp:
            return self._mcp[server]
        for s in getattr(self.session, "mcp_servers", None) or []:
            if s.get("name") == server and isinstance(s.get("url"), str):
                client = _ReserveMCPClient(
                    self.session, s["url"], self._limit_timeout
                )
                await client.initialize()
                self._mcp[server] = client
                return client
        raise ValueError(f"no MCP server named {server!r}")


def _parse_line_num(raw: Any, key: str) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise TypeError(f"{key} must be an integer")
    if raw < 1:
        raise ValueError(f"{key} must be >= 1")
    return raw


def _parse_read_range_args(
    args: dict[str, Any],
) -> tuple[int | None, int | None]:
    start_line = (
        _parse_line_num(args["start_line"], "start_line") if "start_line" in args else None
    )
    end_line = (
        _parse_line_num(args["end_line"], "end_line") if "end_line" in args else None
    )
    if start_line is not None and end_line is not None and end_line < start_line:
        raise ValueError("end_line must be >= start_line")
    return start_line, end_line


def _parse_expected_count(raw: Any) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise TypeError("expected_count must be an integer")
    if raw < 0:
        raise ValueError("expected_count must be >= 0")
    return raw


def _format_read_file_surgical(
    path: str,
    text: str,
    *,
    start_line: int | None,
    end_line: int | None,
) -> str:
    lines = text.splitlines(keepends=True)
    total_lines = len(lines)

    if start_line is not None or end_line is not None:
        if total_lines == 0:
            return f"[read_file path={path} lines 0-0 of 0 truncated=false]\n"
        start = 1 if start_line is None else start_line
        end = total_lines if end_line is None else min(end_line, total_lines)
        if start > total_lines:
            return (
                f"[read_file path={path} lines {start}-{start - 1} of"
                f" {total_lines} truncated=false (start_line beyond EOF)]\n"
            )
        lines = lines[start - 1 : end]
        text = "".join(lines)
        header = f"[read_file path={path} lines {start}-{end} of {total_lines}"
        if len(text) <= MAX_READ_CHARS:
            return f"{header} truncated=false]\n{text}"
        notice = f"{header} total_chars={len(text)} truncated=true;"
    else:
        if len(text) <= MAX_READ_CHARS:
            return text
        notice = (
            f"[read_file truncated=true path={path} total_lines={total_lines}"
            f" total_chars={len(text)};"
        )

    if any(len(line) > MAX_READ_CHARS for line in lines):
        notice += (
            " inspect omitted sections with bash using byte offsets (dd)"
            " or character offsets (Python)]\n"
        )
    else:
        notice += (
            f" inspect omitted sections with"
            f" read_file(path={path!r}, start_line=..., end_line=...)]\n"
        )
    body_limit = max(1000, MAX_READ_CHARS - len(notice) - 128)
    return notice + clip(text, body_limit)


def _parse_mcp_list_args(
    args: dict[str, Any],
) -> tuple[str, int, int, str | None]:
    server = ToolRunner._text(args, "server")

    raw_offset = args.get("offset")
    if raw_offset is None:
        offset = 0
    elif isinstance(raw_offset, bool) or not isinstance(raw_offset, int):
        raise TypeError("offset must be an integer")
    else:
        offset = max(0, raw_offset)

    raw_limit = args.get("limit")
    if raw_limit is None:
        limit = MCP_LIST_DEFAULT_LIMIT
    elif isinstance(raw_limit, bool) or not isinstance(raw_limit, int):
        raise TypeError("limit must be an integer")
    else:
        limit = max(1, min(raw_limit, MCP_LIST_MAX_LIMIT))

    raw_query = args.get("query")
    if raw_query is None:
        query: str | None = None
    elif not isinstance(raw_query, str):
        raise TypeError("query must be a string")
    else:
        query = raw_query

    return server, offset, limit, query


def _format_mcp_tool_page(
    *,
    server: str,
    tools: list[dict[str, Any]],
    offset: int,
    limit: int,
    query: str | None,
) -> str:
    # Sort deterministically by tool name so multi-turn prompt prefixes stay
    # stable regardless of server enumeration order.
    ordered = sorted(
        tools,
        key=lambda t: (str(t.get("name", "")), str(t.get("description", ""))),
    )
    total_tools = len(ordered)

    if query:
        needle = query.casefold()
        filtered = [
            t
            for t in ordered
            if needle in str(t.get("name", "")).casefold()
            or needle in str(t.get("description", "")).casefold()
        ]
    else:
        filtered = ordered
    filtered_tools = len(filtered)

    brief_page = [
        {
            "name": str(t.get("name", "")),
            "description": str(t.get("description", ""))[:500],
            "inputSchema": t.get("inputSchema", {}),
        }
        for t in filtered[offset : offset + limit]
    ]

    def _serialize(items: list[dict[str, Any]]) -> str:
        returned = len(items)
        has_more = (offset + returned) < filtered_tools
        payload = {
            "server": server,
            "total_tools": total_tools,
            "filtered_tools": filtered_tools,
            "offset": offset,
            "limit": limit,
            "returned": returned,
            "has_more": has_more,
            "next_offset": (offset + returned) if has_more else None,
            "tools": items,
        }
        return json.dumps(payload)

    serialized = _serialize(brief_page)
    if len(serialized) <= MCP_CATALOG_CHARS:
        return serialized

    lo, hi = 1, len(brief_page) - 1
    best = None
    while lo <= hi:
        mid = (lo + hi) // 2
        candidate = _serialize(brief_page[:mid])
        if len(candidate) <= MCP_CATALOG_CHARS:
            best = candidate
            lo = mid + 1
        else:
            hi = mid - 1
    if best is None:
        raise taskbridge.MCPError(
            f"MCP catalog page cannot fit at offset {offset} within"
            f" {MCP_CATALOG_CHARS} characters"
        )
    return best


def _mcp_text(result: dict[str, Any]) -> str:
    parts = []
    for item in result.get("content") or []:
        if isinstance(item, dict) and item.get("type") == "text":
            parts.append(str(item.get("text", "")))
        else:
            parts.append(json.dumps(item))
    text = "\n".join(parts) if parts else json.dumps(result)
    return ("error: " if result.get("isError") else "") + text
