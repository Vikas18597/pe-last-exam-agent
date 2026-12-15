"""Integration tests executing the frozen Wave 11 `pre_exit_gate.py` via PreExitGateBridge."""

from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from typing import Any
from unittest.mock import AsyncMock, patch

from harness import VENDOR_DIR  # noqa: F401
from harness.agent import Agent
from harness.config import Settings
from harness.gate_bridge import PreExitGateBridge
from harness.model_rules import cache_prefix_digest
import taskbridge

from tests.fakes import ScriptedModelClient, make_text_reply, make_tool_reply


def _run_gate_command_locally(cmd: str, cwd: Path) -> dict[str, Any]:
    """Executes the exact base64 script + heredoc stdin command with local Python.

    Works identically on Windows and Linux without needing bash, while proving
    the exact frozen `pre_exit_gate.py` bytes and JSON CLI execute cleanly.
    """
    b64_match = re.search(r"'([A-Za-z0-9+/=]+)'\s*<<'__PLE_GATE_REQ__'\n([A-Za-z0-9+/=\s]+)\n__PLE_GATE_REQ__", cmd)
    if not b64_match:
        raise AssertionError(f"Unexpected gate command format: {cmd[:200]}")
    script_bytes = base64.b64decode(b64_match.group(1))
    req_bytes = base64.b64decode(b64_match.group(2).strip())
    proc = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            "import sys; exec(compile(sys.argv[1],'pre_exit_gate.py','exec'))",
            script_bytes.decode("utf-8"),
        ],
        input=req_bytes,
        capture_output=True,
        cwd=str(cwd),
        timeout=15,
        check=False,
    )
    return {
        "exit_code": proc.returncode,
        "output": proc.stdout.decode("utf-8", "replace")
        + proc.stderr.decode("utf-8", "replace"),
        "truncated": False,
        "timed_out": False,
    }


class _WorkspaceSession:
    """In-process session backed by a real temporary directory mapped to `/app`."""

    def __init__(self, workspace: Path, instruction: str):
        self.workspace = workspace
        self.workdir = "/app"
        self.instruction = instruction
        self.mcp_servers: list[dict[str, Any]] = []
        self.final_message = ""
        self.cancelled = asyncio.Event()
        self.logs: list[str] = []
        self.usage_calls: list[tuple[str, int, int, int]] = []
        self.exec_calls: list[str] = []

    def _map_path(self, path: str) -> Path:
        if path.startswith("/app/"):
            return self.workspace / path[len("/app/") :]
        if path == "/app":
            return self.workspace
        return self.workspace / path.lstrip("/")

    def time_left(self) -> float | None:
        return 3600.0

    async def exec(self, command: str, timeout_sec: int = 120) -> dict[str, Any]:
        if self.cancelled.is_set():
            raise taskbridge.Cancelled()
        self.exec_calls.append(command)
        if "__PLE_GATE_REQ__" in command:
            return _run_gate_command_locally(command, self.workspace)
        return {"exit_code": 0, "output": "ok\n", "truncated": False, "timed_out": False}

    async def read_file(self, path: str) -> bytes:
        return self._map_path(path).read_bytes()

    async def write_file(self, path: str, data: bytes | str, append: bool = False) -> int:
        target = self._map_path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        raw = data.encode("utf-8") if isinstance(data, str) else bytes(data)
        target.write_bytes(raw)
        return len(raw)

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


class PreExitGateIntegrationTests(unittest.TestCase):
    def _patch_roots(self, workspace: Path):
        """Returns a context-like pair to point gate roots at `workspace`."""
        from harness import gate_bridge

        orig = gate_bridge._roots_for
        gate_bridge._roots_for = lambda _wd: (str(workspace),)
        return orig

    def test_valid_deliverable_passes_without_extra_repair_turn(self) -> None:
        from harness import gate_bridge

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            orig = self._patch_roots(ws)
            try:
                out_file = "/app/result.json"
                session = _WorkspaceSession(ws, f"Write {out_file}")
                client = ScriptedModelClient(
                    [
                        make_tool_reply(
                            [("c1", "write_file", {"path": out_file, "content": json.dumps({"load_kn": 125.4})})]
                        ),
                        make_text_reply(f"Completed deliverable at {out_file}."),
                    ]
                )
                settings = Settings()
                answer = asyncio.run(Agent(session, client, settings).run())
                self.assertIn("Completed deliverable", answer)
                # Exactly 2 model turns (write + summary), 0 repair turns!
                self.assertEqual(len(client.requests), 2)
                self.assertTrue(
                    any("pre_exit_gate: ok=True" in l for l in session.logs)
                )
            finally:
                gate_bridge._roots_for = orig

    def test_defective_deliverable_triggers_one_repair_turn_and_preserves_cache_prefix(self) -> None:
        from harness import gate_bridge

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            orig = self._patch_roots(ws)
            try:
                out_file = "/app/report.json"
                local_file = ws / "report.json"
                session = _WorkspaceSession(ws, f"Write {out_file}")
                client = ScriptedModelClient(
                    [
                        make_tool_reply(
                            [("c1", "write_file", {"path": out_file, "content": json.dumps({"load_kn": "TBD"})})]
                        ),
                        make_text_reply(f"Done: {out_file}"),
                        # After pre_exit_gate flags NULL_OR_NAN, solver repairs in 1 pass:
                        make_tool_reply(
                            [("c2", "write_file", {"path": out_file, "content": json.dumps({"load_kn": 88.2})})]
                        ),
                        make_text_reply(f"Repaired and verified {out_file}."),
                    ]
                )
                settings = Settings.from_env(
                    {"PRE_EXIT_GATE": "off", "PRE_EXIT_GATE_MODE": "shadow", "MAX_TURNS": "1"}
                )
                answer = asyncio.run(Agent(session, client, settings).run())
                self.assertIn("Repaired", answer)
                self.assertEqual(len(client.requests), 4)
                self.assertEqual(json.loads(local_file.read_text())["load_kn"], 88.2)
                self.assertTrue(
                    any("pre_exit_gate: ok=False" in l and "NULL_OR_NAN" in l for l in session.logs)
                )

                # Repair prompt is strictly appended -> entire pre-gate prefix stays byte-identical!
                pre_gate_req = client.requests[1]
                repair_req = client.requests[2]
                self.assertEqual(
                    cache_prefix_digest(repair_req, message_count=len(pre_gate_req["messages"])),
                    cache_prefix_digest(pre_gate_req),
                )
                self.assertIn(
                    "Automated read-only pre-submission check",
                    repair_req["messages"][-1]["content"],
                )
            finally:
                gate_bridge._roots_for = orig

    def test_snapshot_and_inspection_failures_are_reported_without_repair(self) -> None:
        from harness import gate_bridge

        failures = (
            {"exit_code": 1, "output": "boom"},
            {"exit_code": 0, "output": '{"files":', "truncated": True},
            {"exit_code": 0, "output": "{}", "truncated": True},
            {"exit_code": 0, "output": "not JSON"},
            {"exit_code": 0, "output": "", "timed_out": True},
        )
        for stage in ("snapshot", "inspect"):
            for failed_result in failures:
                with self.subTest(stage=stage, result=failed_result), tempfile.TemporaryDirectory() as tmp:
                    ws = Path(tmp)
                    orig = self._patch_roots(ws)
                    try:
                        (ws / "untouched.json").write_bytes(b"")
                        session = _WorkspaceSession(ws, "Write a valid deliverable")
                        real_exec = session.exec
                        failed_at = 1 if stage == "snapshot" else 2

                        async def exec_with_failure(command, timeout_sec=120):
                            if gate_exec.await_count == failed_at:
                                return failed_result
                            return await real_exec(command, timeout_sec)

                        client = ScriptedModelClient(
                            [
                                make_tool_reply([
                                    ("c1", "write_file", {"path": "result.json", "content": '{"load_kn":125.4}'})
                                ]),
                                make_text_reply("Completed /app/result.json."),
                            ]
                        )
                        with patch.object(session, "exec", new=AsyncMock(side_effect=exec_with_failure)) as gate_exec:
                            answer = asyncio.run(Agent(session, client, Settings()).run())
                        self.assertEqual(answer, "Completed /app/result.json.")
                        self.assertEqual(len(client.requests), 2)
                        self.assertEqual(gate_exec.await_count, failed_at)
                        self.assertEqual((ws / "untouched.json").read_bytes(), b"")
                        self.assertEqual(json.loads((ws / "result.json").read_bytes()), {"load_kn": 125.4})
                        status = (
                            "pre_exit_gate: skipped=snapshot_unavailable"
                            if stage == "snapshot"
                            else "pre_exit_gate: gate_error="
                        )
                        self.assertTrue(any(line.startswith(status) for line in session.logs))
                        self.assertFalse(any("pre_exit_gate: ok=True" in line for line in session.logs))
                    finally:
                        gate_bridge._roots_for = orig

    def test_empty_snapshot_still_enforces_the_gate(self) -> None:
        async def scenario() -> None:
            bridge = PreExitGateBridge()
            session = _WorkspaceSession(Path("."), "Check deliverables")
            with patch.object(
                bridge,
                "exec_readonly",
                new=AsyncMock(side_effect=[
                    {},
                    {"findings": ["INVALID_JSON: /app/result.json"], "checked_files": ["/app/result.json"]},
                ]),
            ) as execute:
                snapshot = await bridge.snapshot(session)
                self.assertEqual(snapshot, {})
                ok, findings, repair, meta = await bridge.inspect(
                    session, snapshot, "Done", gate_turns_used=0
                )
                self.assertFalse(ok)
                self.assertEqual(findings, ["INVALID_JSON: /app/result.json"])
                self.assertIsNotNone(repair)
                self.assertIsNone(meta["gate_error"])
                self.assertEqual(execute.await_count, 2)

        asyncio.run(scenario())

    def test_cancellation_propagates_out_of_gate_bridge(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            session = _WorkspaceSession(ws, "Cancel")
            session.cancelled.set()
            bridge = PreExitGateBridge()
            with self.assertRaises(taskbridge.Cancelled):
                asyncio.run(bridge.snapshot(session))
            with self.assertRaises(taskbridge.Cancelled):
                asyncio.run(bridge.inspect(session, {}, "Done", gate_turns_used=0))


if __name__ == "__main__":
    unittest.main()
