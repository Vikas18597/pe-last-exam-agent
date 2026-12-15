"""Offline WebSocket mock evaluator validating every frame against PLE protocol."""

from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path
from typing import Any, Callable
import sys

ROOT = Path(__file__).resolve().parent.parent
VENDOR = ROOT / "third_party" / "ple"
if str(VENDOR) not in sys.path:
    sys.path.insert(0, str(VENDOR))

import protocol  # noqa: E402
import websockets  # noqa: E402


class MockEvaluator:
    """In-process mock of the PLE evaluator WebSocket peer.

    Validates every harness frame with `third_party/ple/protocol.py` so any
    protocol violation fails the test immediately.
    """

    def __init__(
        self,
        *,
        workdir: str = "/app",
        files: dict[str, bytes] | None = None,
        mcp_servers: list[dict[str, Any]] | None = None,
        exec_handler: Callable[[str, int], dict[str, Any]] | None = None,
        http_handler: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    ):
        self.workdir = workdir
        self.files: dict[str, bytes] = dict(files or {})
        self.mcp_servers = list(mcp_servers or [])
        self.exec_handler = exec_handler
        self.http_handler = http_handler
        self.frames: list[dict[str, Any]] = []
        self.logs: list[str] = []
        self.usage_frames: list[dict[str, Any]] = []

    async def run_task(
        self,
        url: str,
        instruction: str,
        *,
        limits: dict[str, Any] | None = None,
        cancel_after: float | None = None,
    ) -> dict[str, Any]:
        async with websockets.connect(url) as ws:
            task_msg: dict[str, Any] = {
                "type": "task",
                "instruction": instruction,
                "workdir": self.workdir,
            }
            if limits is not None:
                task_msg["limits"] = limits
            if self.mcp_servers:
                task_msg["mcp_servers"] = self.mcp_servers
            await ws.send(json.dumps(task_msg))

            cancel_task: asyncio.Task[None] | None = None
            if cancel_after is not None:

                async def _send_cancel() -> None:
                    await asyncio.sleep(cancel_after)
                    await ws.send(json.dumps({"type": "cancel"}))

                cancel_task = asyncio.create_task(_send_cancel())

            try:
                async for raw in ws:
                    msg = protocol.parse_frame(raw)
                    self.frames.append(msg)
                    kind = msg["type"]
                    if kind == "log":
                        self.logs.append(str(msg.get("text", "")))
                    elif kind == "usage":
                        checked = protocol.check_usage(msg)
                        self.usage_frames.append(checked)
                    elif kind in ("done", "error"):
                        return msg
                    elif kind in protocol.REQUESTS:
                        req = protocol.check_request(msg)
                        if kind == "exec":
                            res = self._handle_exec(req)
                        elif kind == "read_file":
                            res = self._handle_read(req)
                        elif kind == "write_file":
                            res = self._handle_write(req)
                        elif kind == "http":
                            if not protocol.mcp_allows(req["url"], self.mcp_servers):
                                raise AssertionError(f"Disallowed MCP URL: {req['url']}")
                            res = self._handle_http(req)
                        else:
                            raise AssertionError(f"Unexpected request kind: {kind}")
                        await ws.send(json.dumps({"type": "result", "id": req["id"], **res}))
                raise AssertionError("WebSocket closed before done/error frame")
            finally:
                if cancel_task is not None and not cancel_task.done():
                    cancel_task.cancel()

    def _handle_exec(self, msg: dict[str, Any]) -> dict[str, Any]:
        if self.exec_handler is not None:
            return self.exec_handler(msg["command"], int(msg.get("timeout_sec", 120)))
        return {
            "ok": True,
            "exit_code": 0,
            "output": f"ran: {msg['command']}\n",
            "truncated": False,
            "timed_out": False,
        }

    def _handle_read(self, msg: dict[str, Any]) -> dict[str, Any]:
        path = msg["path"]
        if path not in self.files:
            return {"ok": False, "error": f"file not found: {path}"}
        data = self.files[path]
        return {
            "ok": True,
            "content_b64": base64.b64encode(data).decode("ascii"),
            "size": len(data),
            "truncated": False,
        }

    def _handle_write(self, msg: dict[str, Any]) -> dict[str, Any]:
        path = msg["path"]
        chunk = msg["content"]
        if msg.get("append"):
            self.files[path] = self.files.get(path, b"") + chunk
        else:
            self.files[path] = chunk
        return {"ok": True, "size": len(self.files[path])}

    def _handle_http(self, msg: dict[str, Any]) -> dict[str, Any]:
        if self.http_handler is not None:
            return self.http_handler(msg)
        return {
            "ok": True,
            "status": 404,
            "headers": {},
            "body_b64": "",
            "truncated": False,
        }
