"""Integration tests executing the frozen Wave 11 `pre_exit_gate.py` via PreExitGateBridge."""

from __future__ import annotations

import asyncio
import io
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import time
import unittest
from typing import Any
from unittest.mock import AsyncMock, Mock, patch
import zipfile

from harness import VENDOR_DIR  # noqa: F401
from harness.agent import Agent
from harness.config import Settings
from harness.gate_bridge import PreExitGateBridge
from harness.model_rules import cache_prefix_digest
import protocol
import taskbridge

from tests.fakes import ScriptedModelClient, make_text_reply, make_tool_reply


def _run_gate_command_locally(cmd: str, cwd: Path) -> dict[str, Any]:
    """Executes probe/chunk argv with a POSIX namespace mapped to a local workspace."""
    argv = shlex.split(cmd.split(" && ", 1)[1])
    request = json.loads(argv[-1])
    resolved_cwd = cwd.resolve()

    def local(path: str) -> str:
        if path == "/app":
            return str(resolved_cwd)
        if path.startswith("/app/"):
            return str(resolved_cwd / path[len("/app/"):])
        raise AssertionError(f"Unexpected container path: {path}")

    is_metadata = "roots" in request
    if is_metadata:
        request["roots"] = [local(path) for path in request["roots"]]
        request["cited"] = [local(path) for path in request["cited"]]
    else:
        request["path"] = local(request["path"])

    runner = """
import os, sys
def audit(event, args):
    if event == "open":
        path, mode, flags = args
        if (mode and any(c in mode for c in "wax+")) or flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND):
            raise RuntimeError("gate attempted a filesystem write")
    if event in ("os.mkdir", "os.remove", "os.rename", "os.rmdir", "os.system", "subprocess.Popen"):
        raise RuntimeError("gate attempted a mutating operation")
sys.addaudithook(audit)
program = sys.argv.pop(1)
exec(compile(program, "<container-probe>", "exec"))
"""
    proc = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            "-c",
            runner,
            argv[-2],
            json.dumps(request),
        ],
        capture_output=True,
        cwd=str(resolved_cwd),
        timeout=15,
        check=False,
    )
    output = proc.stdout.decode("utf-8", "replace")
    if proc.returncode == 0 and is_metadata:
        view = json.loads(output)

        def remote(path: str) -> str:
            relative = Path(path).relative_to(resolved_cwd)
            return "/app" if not relative.parts else f"/app/{relative.as_posix()}"

        mapped_entries = []
        for kind, fp, info in view["entries"]:
            mapped_info = (
                [info[0], info[1], remote(info[2]), info[3]]
                if info is not None
                else None
            )
            mapped_entries.append([kind, remote(fp), mapped_info])
        view["entries"] = mapped_entries
        output = json.dumps(view)

    combined = output + proc.stderr.decode("utf-8", "replace")
    raw_bytes = combined.encode("utf-8")
    truncated = len(raw_bytes) > protocol.MAX_OUTPUT_BYTES
    if truncated:
        combined = raw_bytes[: protocol.MAX_OUTPUT_BYTES].decode("utf-8", "replace")
    return {
        "exit_code": proc.returncode,
        "output": combined,
        "truncated": truncated,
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
        self.read_calls: list[str] = []
        self._upload = AsyncMock(side_effect=AssertionError("relay attempted to stage a command"))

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
        if len(command.encode("utf-8")) >= 100_000:
            await self._upload(command)
        if command.startswith("PY="):
            return _run_gate_command_locally(command, self.workspace)
        return {"exit_code": 0, "output": "ok\n", "truncated": False, "timed_out": False}

    async def read_file(self, path: str) -> bytes:
        self.read_calls.append(path)
        raw = self._map_path(path).read_bytes()
        if len(raw) > protocol.MAX_READ_BYTES:
            raise RuntimeError(
                f"file exceeds protocol.MAX_READ_BYTES ({len(raw)} > {protocol.MAX_READ_BYTES})"
            )
        return raw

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
    def _patch_roots(self):
        """Maps the container root to the subprocess workspace."""
        from harness import gate_bridge

        orig = gate_bridge._roots_for
        gate_bridge._roots_for = lambda _wd: ("/app",)
        return orig

    def test_valid_deliverable_passes_without_extra_repair_turn(self) -> None:
        from harness import gate_bridge

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            orig = self._patch_roots()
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
            orig = self._patch_roots()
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
            {"exit_code": 0, "output": "{}"},
            {"exit_code": 0, "output": '{"entries":[["w","/app/result.json",[1]]],"done":true,"next_offset":1}'},
            {"exit_code": 0, "output": '{"entries":[],"done":false,"next_offset":0}'},
        )
        for stage in ("snapshot", "inspect"):
            for failed_result in failures:
                with self.subTest(stage=stage, result=failed_result), tempfile.TemporaryDirectory() as tmp:
                    ws = Path(tmp)
                    orig = self._patch_roots()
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

    def test_large_snapshot_and_reply_never_stage_or_write_in_task_container(self) -> None:
        """PLE relay's pinned 100,000-byte staging boundary is never reached."""
        from harness import gate_bridge

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "template.json").write_text(json.dumps({f"key_{i:04d}": i for i in range(3800)}))
            session = _WorkspaceSession(ws, "Check deliverables")
            bridge = PreExitGateBridge()
            with patch.object(gate_bridge, "_roots_for", return_value=("/app",)):
                snapshot = asyncio.run(bridge.snapshot(session))
                self.assertIsNotNone(snapshot)
                self.assertGreater(len(json.dumps(snapshot).encode("utf-8")), 90_000)
                self.assertLess(len(json.dumps(snapshot).encode("utf-8")), 100_000)
                (ws / "result.json").write_bytes(b'{"load_kn":"TBD"}')
                before = {path.name: path.read_bytes() for path in ws.iterdir()}
                reply = "SERVER_ONLY_REPLY " * 10_000 + "/app/result.json"
                ok, findings, repair, meta = asyncio.run(
                    bridge.inspect(session, snapshot, reply, gate_turns_used=0)
                )
            self.assertFalse(ok)
            self.assertEqual(findings, ["NULL_OR_NAN: /app/result.json:$.load_kn (placeholder 'TBD')"])
            self.assertIsNotNone(repair)
            self.assertIsNone(meta["gate_error"])
            self.assertEqual(len(session.exec_calls), 2)
            self.assertTrue(all(len(command.encode("utf-8")) < 100_000 for command in session.exec_calls))
            self.assertTrue(all("SERVER_ONLY_REPLY" not in command and "key_0000" not in command for command in session.exec_calls))
            session._upload.assert_not_awaited()
            self.assertEqual(session.read_calls, ["/app/template.json", "/app/result.json"])
            self.assertEqual({path.name: path.read_bytes() for path in ws.iterdir()}, before)

    def test_probe_argument_limit_rejects_before_dispatch(self) -> None:
        async def scenario() -> None:
            session = _WorkspaceSession(Path("."), "Check deliverables")
            bridge = PreExitGateBridge()
            for payload in (
                {"action": "snapshot", "roots": ["/app/" + "x" * 100_000]},
                {"action": "snapshot", "roots": ["/app/" + "'" * 3000]},
                {"action": "inspect", "roots": ["/app"], "input_snapshot": {}, "final_reply": "/app/" + "x" * 100_000 + ".json"},
            ):
                with self.subTest(action=payload["action"]):
                    with self.assertRaisesRegex(RuntimeError, "relay argument limit"):
                        await bridge.exec_readonly(session, payload)
            self.assertEqual(session.exec_calls, [])
            session._upload.assert_not_awaited()
            capped = await bridge.inspect(session, {}, "Done", gate_turns_used=1)
            self.assertEqual(capped, (True, [], None, {"skipped": "max_gate_turns_reached"}))
            self.assertEqual(session.exec_calls, [])

        asyncio.run(scenario())

    def test_server_memory_view_preserves_templates_archives_and_cited_files(self) -> None:
        from harness import gate_bridge

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "example.json").write_bytes(b'{"load":1,"units":"kN","note":"baseline"}')
            (ws / "example.csv").write_bytes(b"item,load,units\nA,1,kN\n")
            session = _WorkspaceSession(ws, "Check deliverables")
            bridge = PreExitGateBridge()
            with patch.object(gate_bridge, "_roots_for", return_value=("/app",)):
                snapshot = asyncio.run(bridge.snapshot(session))
                self.assertIsNotNone(snapshot)
                (ws / "report.json").write_bytes(b'{"load":"TBD","units":"kN"}')
                (ws / "report.csv").write_bytes(b"item,load\nA,NaN\n")
                (ws / ".hidden").mkdir()
                (ws / ".hidden" / "report.json").write_bytes(b"{")
                archive = io.BytesIO()
                with zipfile.ZipFile(archive, "w") as bundle:
                    bundle.writestr("empty.txt", b"")
                    bundle.writestr("table.tsv", "x\ty\n1\tTBD\n")
                (ws / "bundle.zip").write_bytes(archive.getvalue())
                session.read_calls.clear()
                ok, findings, repair, meta = asyncio.run(
                    bridge.inspect(
                        session, snapshot,
                        "Done /app/.hidden/report.json and /app/missing.txt",
                        gate_turns_used=0,
                    )
                )
            self.assertFalse(ok)
            self.assertIsNotNone(repair)
            self.assertIsNone(meta["gate_error"])
            invalid_json = [finding for finding in findings if finding.startswith("INVALID_JSON: /app/.hidden/report.json ")]
            self.assertEqual(len(invalid_json), 1)
            self.assertEqual(set(findings) - set(invalid_json), {
                "MISSING_OR_EMPTY: /app/bundle.zip::empty.txt",
                "CSV_DEFECT: /app/bundle.zip::table.tsv (placeholder/NaN at row 2 col y)",
                "CSV_DEFECT: /app/report.csv (placeholder/NaN at row 2 col load)",
                "MISSING_KEY: /app/report.csv:units (vs example.csv)",
                "NULL_OR_NAN: /app/report.json:$.load (placeholder 'TBD')",
                "MISSING_KEY: /app/report.json:note (vs example.json)",
                "MISSING_OR_EMPTY: /app/missing.txt",
            })
            self.assertEqual(len(findings), 8)
            self.assertEqual(set(session.read_calls), {
                "/app/bundle.zip", "/app/report.csv", "/app/report.json", "/app/.hidden/report.json",
            })

    def test_zip_bomb_hits_decompressed_limit_and_fails_open_cleanly(self) -> None:
        from harness import gate_bridge

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            session = _WorkspaceSession(ws, "Build archive")
            bridge = PreExitGateBridge()
            with (
                patch.object(gate_bridge, "_roots_for", return_value=("/app",)),
                patch.object(gate_bridge, "MAX_DECOMPRESSED_BYTES", 512 * 1024),
            ):
                snapshot = asyncio.run(bridge.snapshot(session))
                self.assertIsNotNone(snapshot)
                bomb = io.BytesIO()
                with zipfile.ZipFile(bomb, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                    zf.writestr("huge.csv", b"a,b\n" + b"1,2\n" * 300_000)
                bomb_bytes = bomb.getvalue()
                self.assertLess(len(bomb_bytes), 50_000)
                (ws / "bomb.zip").write_bytes(bomb_bytes)
                ok, findings, repair, meta = asyncio.run(
                    bridge.inspect(session, snapshot, "Done /app/bomb.zip", gate_turns_used=0)
                )
            self.assertTrue(ok)
            self.assertEqual(findings, [])
            self.assertIsNone(repair)
            self.assertIsNotNone(meta["gate_error"])
            self.assertIn("RESOURCE_LIMIT", meta["gate_error"])

    def test_worker_memory_exhaustion_never_becomes_a_defect_or_partial_baseline(self) -> None:
        """Intent criterion 5: exhausted checks cannot justify repairs or templates."""
        from harness import gate_bridge

        bootstrap = """
import base64, csv, io, json, sys, zipfile
fault = sys.argv[2]

def exhausted(*args, **kwargs):
    raise MemoryError("injected worker memory exhaustion")

if fault in ("json", "json_items"):
    loads = json.loads
    class ExhaustedObject(dict):
        items = exhausted
    def load_with_exhaustion(value, *args, **kwargs):
        result = loads(value, *args, **kwargs)
        if value == '{"load":42,"units":"kN"}':
            if fault == "json":
                exhausted()
            return ExhaustedObject(result)
        return result
    json.loads = load_with_exhaustion
elif fault in ("csv", "csv_cell"):
    reader = csv.reader
    class ExhaustedCell(str):
        strip = exhausted
    def rows_with_exhaustion(*args, **kwargs):
        rows = reader(*args, **kwargs)
        first = next(rows)
        if fault == "csv_cell":
            first = [ExhaustedCell(cell) for cell in first]
        yield first
        exhausted()
    csv.reader = rows_with_exhaustion
elif fault == "decode":
    decode = base64.b64decode
    class ExhaustedBytes(bytes):
        decode = exhausted
    def bytes_with_exhaustion(*args, **kwargs):
        return ExhaustedBytes(decode(*args, **kwargs))
    base64.b64decode = bytes_with_exhaustion
elif fault == "load_bytes":
    base64.b64decode = exhausted
elif fault == "serialize":
    json.dumps = exhausted
elif fault == "stringio":
    io.StringIO = exhausted
elif fault == "zip_init":
    zipfile.ZipFile = exhausted
elif fault in ("zip_check", "zip_read"):
    open_member = zipfile.ZipFile.open
    opened = 0
    def open_with_exhaustion(*args, **kwargs):
        global opened
        opened += 1
        if fault == "zip_check" or opened > 1:
            exhausted()
        return open_member(*args, **kwargs)
    zipfile.ZipFile.open = open_with_exhaustion

exec(compile(sys.argv[1], "<gate-worker>", "exec"))
"""
        json_bytes = b'{"load":42,"units":"kN"}'
        csv_bytes = b"load,units\n42,kN\n"
        cases = [
            (action, suffix, raw, fault)
            for action in ("snapshot", "inspect")
            for suffix, raw, fault in (
                ("json", json_bytes, "json"),
                ("json", json_bytes, "json_items"),
                ("json", json_bytes, "decode"),
                ("json", json_bytes, "load_bytes"),
                ("json", json_bytes, "serialize"),
                ("csv", csv_bytes, "csv"),
                ("csv", csv_bytes, "stringio"),
                ("tsv", csv_bytes.replace(b",", b"\t"), "csv"),
                ("tsv", csv_bytes.replace(b",", b"\t"), "csv_cell"),
                ("tsv", csv_bytes.replace(b",", b"\t"), "decode"),
            )
        ]
        for suffix, raw, faults in (
            ("json", json_bytes, ("zip_init", "zip_check", "zip_read", "json")),
            ("csv", csv_bytes, ("csv",)),
        ):
            archive = io.BytesIO()
            with zipfile.ZipFile(archive, "w") as bundle:
                bundle.writestr(f"result.{suffix}", raw)
            cases.extend(
                ("inspect", "zip", archive.getvalue(), fault) for fault in faults
            )

        async def scenario(ws: Path, action: str, suffix: str, raw: bytes, fault: str) -> None:
            (ws / f"result.{suffix}").write_bytes(raw)
            session = _WorkspaceSession(ws, "Check valid deliverables")
            bridge = PreExitGateBridge()
            create = asyncio.create_subprocess_exec
            run_worker = bridge._run_worker
            errors: list[str] = []

            async def inject_fault(executable, *args, **kwargs):
                return await create(
                    executable, *args[:-1], bootstrap, args[-1], fault, **kwargs
                )

            async def record_worker_error(*args, **kwargs):
                try:
                    return await run_worker(*args, **kwargs)
                except RuntimeError as exc:
                    errors.append(str(exc))
                    raise

            with (
                patch.object(gate_bridge, "_roots_for", return_value=("/app",)),
                patch.object(asyncio, "create_subprocess_exec", side_effect=inject_fault),
                patch.object(bridge, "_run_worker", side_effect=record_worker_error),
            ):
                if action == "snapshot":
                    snapshot = await bridge.snapshot(session)
                    self.assertIsNone(snapshot, "exhaustion must discard the entire baseline")
                    result = await bridge.inspect(session, snapshot, "Done", gate_turns_used=0)
                    self.assertEqual(result, (True, [], None, {"skipped": "snapshot_unavailable"}))
                    self.assertEqual(session.logs, ["pre_exit_gate snapshot failed open (RuntimeError)"])
                else:
                    ok, findings, repair, meta = await bridge.inspect(
                        session, {}, f"Done /app/result.{suffix}", gate_turns_used=0
                    )
                    self.assertTrue(ok)
                    self.assertEqual(findings, [])
                    self.assertIsNone(repair)
                    self.assertIn("RESOURCE_LIMIT", meta["gate_error"])
                self.assertEqual(len(errors), 1)
                self.assertIn("RESOURCE_LIMIT", errors[0])

        for action, suffix, raw, fault in cases:
            with self.subTest(action=action, suffix=suffix, fault=fault), tempfile.TemporaryDirectory() as tmp:
                asyncio.run(scenario(Path(tmp), action, suffix, raw, fault))

    @unittest.skipUnless(sys.platform == "linux", "requires Linux RLIMIT_AS")
    def test_real_csv_memory_limit_fails_open_instead_of_requesting_repairs(self) -> None:
        """A valid 9.9 MB CSV below the read limit can exceed the parser's 512 MiB."""
        from harness import gate_bridge

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            payload = b"load\n" + b"42\n" * 3_300_000
            self.assertLess(len(payload), protocol.MAX_READ_BYTES)
            (ws / "result.csv").write_bytes(payload)
            session = _WorkspaceSession(ws, "Check valid CSV")
            with patch.object(gate_bridge, "_roots_for", return_value=("/app",)):
                ok, findings, repair, meta = asyncio.run(
                    PreExitGateBridge().inspect(
                        session, {}, "Done /app/result.csv", gate_turns_used=0
                    )
                )
            self.assertTrue(ok)
            self.assertEqual(findings, [])
            self.assertIsNone(repair)
            self.assertIn("RESOURCE_LIMIT", meta["gate_error"])

    def test_worker_timeout_and_cancel_kill_and_reap_without_blocking_loop(self) -> None:
        from harness import gate_bridge

        sleep_worker = "import sys, time; sys.stdin.read(); time.sleep(30)"

        async def scenario(mode: str) -> None:
            session = _WorkspaceSession(Path("."), "Slow worker")
            bridge = PreExitGateBridge()
            spawned: list[asyncio.subprocess.Process] = []
            real_create = asyncio.create_subprocess_exec

            async def capture_proc(*args, **kwargs):
                proc = await real_create(*args, **kwargs)
                spawned.append(proc)
                return proc

            ticks = 0

            async def heartbeat() -> None:
                nonlocal ticks
                while True:
                    ticks += 1
                    await asyncio.sleep(0.02)

            hb = asyncio.create_task(heartbeat())
            try:
                with (
                    patch.object(gate_bridge, "_WORKER", sleep_worker),
                    patch.object(asyncio, "create_subprocess_exec", side_effect=capture_proc),
                ):
                    t0 = time.monotonic()
                    deadline = asyncio.get_running_loop().time() + (0.25 if mode == "timeout" else 10.0)
                    if mode == "cancel":
                        asyncio.get_running_loop().call_later(0.15, session.cancelled.set)
                        with self.assertRaises(taskbridge.Cancelled):
                            await bridge._run_worker(session, {}, deadline, 10.0)
                    else:
                        with self.assertRaises(TimeoutError):
                            await bridge._run_worker(session, {}, deadline, 0.25)
                    elapsed = time.monotonic() - t0
            finally:
                hb.cancel()
                try:
                    await hb
                except asyncio.CancelledError:
                    pass

            self.assertLess(elapsed, 3.0)
            self.assertGreaterEqual(ticks, 3)
            self.assertEqual(len(spawned), 1)
            self.assertIsNotNone(spawned[0].returncode)

        for mode in ("timeout", "cancel"):
            with self.subTest(mode=mode):
                asyncio.run(scenario(mode))

    def test_buffered_worker_output_is_drained_or_closed_during_bounded_cleanup(self) -> None:
        """Intent criterion 5: pipe backpressure must not defeat worker deadlines."""
        from harness import gate_bridge

        async def scenario(mode: str, stream: str, resume_drain: bool) -> None:
            session = _WorkspaceSession(Path("."), "Buffered worker")
            bridge = PreExitGateBridge()
            spawned: list[asyncio.subprocess.Process] = []
            release = asyncio.Event()
            drained = asyncio.Event()
            real_create = asyncio.create_subprocess_exec
            worker = (
                "import sys, time; "
                f"sys.{stream}.buffer.write(b'x' * (3 * 1024 * 1024)); "
                f"sys.{stream}.buffer.flush(); time.sleep(30)"
            )

            async def capture_proc(*args, **kwargs):
                proc = await real_create(*args, **kwargs)
                spawned.append(proc)
                communicate = proc.communicate
                kill = proc.kill
                emitted = await asyncio.wait_for(
                    getattr(proc, stream).readexactly(1024 * 1024 + 1), timeout=2.0
                )
                self.assertGreater(len(emitted), 1024 * 1024)
                await asyncio.sleep(0.05)

                async def delayed_communicate(data):
                    nonlocal timer
                    loop = asyncio.get_running_loop()
                    if mode == "session_cancel":
                        timer = loop.call_later(0.05, session.cancelled.set)
                    elif mode == "task_cancel":
                        timer = loop.call_later(0.05, runner.cancel)
                    await release.wait()
                    result = await communicate(data)
                    drained.set()
                    return result

                def kill_and_release():
                    kill()
                    if resume_drain:
                        release.set()

                proc.communicate = delayed_communicate
                proc.kill = kill_and_release
                return proc

            runner = None
            timer = None
            try:
                with (
                    patch.object(gate_bridge, "_WORKER", worker),
                    patch.object(asyncio, "create_subprocess_exec", side_effect=capture_proc),
                ):
                    loop = asyncio.get_running_loop()
                    timeout = 0.5 if mode == "timeout" else 10.0
                    runner = asyncio.create_task(
                        bridge._run_worker(
                            session, {}, loop.time() + timeout, timeout
                        )
                    )
                    expected_error = TimeoutError
                    if mode == "session_cancel":
                        expected_error = taskbridge.Cancelled
                    elif mode == "task_cancel":
                        expected_error = asyncio.CancelledError
                    done, _ = await asyncio.wait({runner}, timeout=3.0)
                    self.assertIn(runner, done, "worker pipe cleanup exceeded its bound")
                    with self.assertRaises(expected_error):
                        await runner
                self.assertEqual(len(spawned), 1)
                self.assertIsNotNone(spawned[0].returncode)
                self.assertEqual(drained.is_set(), resume_drain)
                stdout, stderr = await asyncio.wait_for(
                    asyncio.gather(
                        spawned[0].stdout.read(), spawned[0].stderr.read()
                    ),
                    timeout=1.0,
                )
                if resume_drain:
                    self.assertEqual((stdout, stderr), (b"", b""))
            finally:
                if timer is not None:
                    timer.cancel()
                release.set()
                for proc in spawned:
                    if proc.returncode is None:
                        proc.kill()
                    proc._transport.close()
                if runner is not None:
                    if not runner.done():
                        runner.cancel()
                    await asyncio.wait_for(
                        asyncio.gather(runner, return_exceptions=True), timeout=2.0
                    )

        for mode in ("timeout", "session_cancel", "task_cancel"):
            for stream in ("stdout", "stderr"):
                with self.subTest(mode=mode, stream=stream):
                    asyncio.run(scenario(mode, stream, True))
        with self.subTest(mode="timeout", stream="stdout", stalled_drain=True):
            asyncio.run(scenario("timeout", "stdout", False))

    def test_metadata_pagination_handles_workspace_exceeding_100kb(self) -> None:
        from harness import gate_bridge

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            # Create enough paths so full metadata JSON exceeds protocol.MAX_OUTPUT_BYTES (100 KB).
            for i in range(600):
                sub = ws / f"subdir_{i // 100:02d}"
                sub.mkdir(exist_ok=True)
                (sub / f"engineering_artifact_record_item_{i:04d}.txt").write_bytes(b"x")
            session = _WorkspaceSession(ws, "Large workspace")
            bridge = PreExitGateBridge()
            with patch.object(gate_bridge, "_roots_for", return_value=("/app",)):
                snapshot = asyncio.run(bridge.snapshot(session))
                self.assertIsNotNone(snapshot)
                self.assertGreaterEqual(len(session.exec_calls), 2)
                self.assertGreaterEqual(len(snapshot["files"]), 600)
                (ws / "deliverable.json").write_bytes(b'{"stress_mpa": "TBD"}')
                session.exec_calls.clear()
                ok, findings, repair, meta = asyncio.run(
                    bridge.inspect(session, snapshot, "Wrote /app/deliverable.json", gate_turns_used=0)
                )
            self.assertFalse(ok)
            self.assertEqual(findings, ["NULL_OR_NAN: /app/deliverable.json:$.stress_mpa (placeholder 'TBD')"])
            self.assertIsNotNone(repair)
            self.assertIsNone(meta["gate_error"])
            self.assertGreaterEqual(len(session.exec_calls), 2)

    def test_chunked_read_inspects_deliverable_larger_than_10mb(self) -> None:
        from harness import gate_bridge

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            session = _WorkspaceSession(ws, "Large CSV")
            bridge = PreExitGateBridge()
            with patch.object(gate_bridge, "_roots_for", return_value=("/app",)):
                snapshot = asyncio.run(bridge.snapshot(session))
                self.assertIsNotNone(snapshot)
                row = b"1234567890,9876543210,1234567890,9876543210\n"
                repeats = (protocol.MAX_READ_BYTES // len(row)) + 200
                payload = b"a,b,c,d\n" + (row * repeats) + b"1,2,3,NaN\n"
                self.assertGreater(len(payload), protocol.MAX_READ_BYTES)
                (ws / "big.csv").write_bytes(payload)
                session.read_calls.clear()
                session.exec_calls.clear()
                ok, findings, repair, meta = asyncio.run(
                    bridge.inspect(session, snapshot, "Wrote /app/big.csv", gate_turns_used=0)
                )
            self.assertFalse(ok)
            self.assertEqual(len(findings), 1)
            self.assertIn("CSV_DEFECT: /app/big.csv", findings[0])
            self.assertIn("col d", findings[0])
            self.assertIsNotNone(repair)
            self.assertIsNone(meta["gate_error"])
            self.assertNotIn("/app/big.csv", session.read_calls)
            self.assertGreaterEqual(len(session.exec_calls), 6)

    def test_chunked_read_raw_fallback_for_incompressible_archive(self) -> None:
        from harness import gate_bridge

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            session = _WorkspaceSession(ws, "Incompressible zip")
            bridge = PreExitGateBridge()
            with (
                patch.object(gate_bridge, "_roots_for", return_value=("/app",)),
                patch.object(protocol, "MAX_READ_BYTES", 256),
                patch.object(gate_bridge, "CHUNK_RAW_BYTES", 128),
                patch.object(gate_bridge, "CHUNK_SOURCE_BYTES", 512),
            ):
                snapshot = asyncio.run(bridge.snapshot(session))
                self.assertIsNotNone(snapshot)
                buf = io.BytesIO()
                with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_STORED) as zf:
                    zf.writestr("noise.bin", os.urandom(600))
                    zf.writestr("bad.json", b'{"load_kn": "TBD"}')
                (ws / "bundle.zip").write_bytes(buf.getvalue())
                session.read_calls.clear()
                session.exec_calls.clear()
                ok, findings, repair, meta = asyncio.run(
                    bridge.inspect(session, snapshot, "Wrote /app/bundle.zip", gate_turns_used=0)
                )
            self.assertFalse(ok)
            self.assertEqual(
                findings,
                ["NULL_OR_NAN: /app/bundle.zip::bad.json:$.load_kn (placeholder 'TBD')"],
            )
            self.assertIsNotNone(repair)
            self.assertIsNone(meta["gate_error"])
            self.assertNotIn("/app/bundle.zip", session.read_calls)
            self.assertGreaterEqual(len(session.exec_calls), 5)

    def test_dangling_symlinks_do_not_abort_snapshot_or_inspection(self) -> None:
        from harness import gate_bridge

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "valid.json").write_bytes(b'{"ok": 1}')
            symlink_created = False
            try:
                os.symlink(str(ws / "does_not_exist.json"), str(ws / "broken_uncited.json"))
                os.symlink(str(ws / "missing_cited.json"), str(ws / "broken_cited.json"))
                symlink_created = True
            except OSError:
                symlink_created = False

            session = _WorkspaceSession(ws, "Dangling symlinks")
            bridge = PreExitGateBridge()
            if symlink_created:
                with patch.object(gate_bridge, "_roots_for", return_value=("/app",)):
                    snapshot = asyncio.run(bridge.snapshot(session))
                    self.assertIsNotNone(snapshot)
                    (ws / "result.json").write_bytes(b'{"load_kn": 42.0}')
                    ok, findings, repair, meta = asyncio.run(
                        bridge.inspect(
                            session,
                            snapshot,
                            "Done /app/result.json and /app/broken_cited.json",
                            gate_turns_used=0,
                        )
                    )
                self.assertFalse(ok)
                self.assertEqual(findings, ["MISSING_OR_EMPTY: /app/broken_cited.json"])
                self.assertIsNotNone(repair)
                self.assertIsNone(meta["gate_error"])
            else:
                # Windows without symlink privilege: simulate exact probe output where
                # stat_entry returns None for both uncited and cited dangling symlinks.
                (ws / "result.json").write_bytes(b'{"load_kn": 42.0}')
                st = (ws / "result.json").stat()
                snap_page = {
                    "entries": [
                        ["w", "/app/broken_uncited.json", None],
                    ],
                    "done": True,
                    "next_offset": 1,
                }
                insp_page = {
                    "entries": [
                        ["w", "/app/broken_uncited.json", None],
                        ["w", "/app/result.json", [st.st_size, st.st_mtime_ns, "/app/result.json", True]],
                        ["c", "/app/broken_cited.json", None],
                    ],
                    "done": True,
                    "next_offset": 3,
                }
                with (
                    patch.object(gate_bridge, "_roots_for", return_value=("/app",)),
                    patch.object(
                        bridge,
                        "_run_container_json",
                        new=AsyncMock(side_effect=[snap_page, insp_page]),
                    ),
                ):
                    snapshot = asyncio.run(bridge.snapshot(session))
                    self.assertIsNotNone(snapshot)
                    ok, findings, repair, meta = asyncio.run(
                        bridge.inspect(
                            session,
                            snapshot,
                            "Done /app/result.json and /app/broken_cited.json",
                            gate_turns_used=0,
                        )
                    )
                self.assertFalse(ok)
                self.assertEqual(findings, ["MISSING_OR_EMPTY: /app/broken_cited.json"])
                self.assertIsNotNone(repair)
                self.assertIsNone(meta["gate_error"])

    def test_worker_guard_detachment_and_settrace_fallback_fail_open(self) -> None:
        from harness import gate_bridge

        bootstrap = """
import csv, sys

mode = sys.argv[2]
real_reader = csv.reader

if mode in ("detach_settrace", "settrace_oom") and hasattr(sys, "monitoring"):
    delattr(sys, "monitoring")

def wrapped_reader(*args, **kwargs):
    if mode == "detach_monitoring":
        mon = sys.monitoring
        for tid in range(6):
            if mon.get_tool(tid) == "pre_exit_gate_guard":
                mon.set_events(tid, 0)
    elif mode == "detach_settrace":
        sys.settrace(None)
    elif mode == "settrace_oom":
        raise MemoryError()
    return real_reader(*args, **kwargs)

csv.reader = wrapped_reader
exec(compile(sys.argv[1], "<gate-worker>", "exec"))
"""
        modes = ["detach_settrace", "settrace_oom"]
        if hasattr(sys, "monitoring"):
            modes.insert(0, "detach_monitoring")

        async def scenario(ws: Path, mode: str) -> None:
            (ws / "result.csv").write_bytes(b"load,units\n42,kN\n")
            session = _WorkspaceSession(ws, "Guard check")
            bridge = PreExitGateBridge()
            create = asyncio.create_subprocess_exec

            async def inject(executable, *args, **kwargs):
                return await create(
                    executable, *args[:-1], bootstrap, args[-1], mode, **kwargs
                )

            with (
                patch.object(gate_bridge, "_roots_for", return_value=("/app",)),
                patch.object(asyncio, "create_subprocess_exec", side_effect=inject),
            ):
                ok, findings, repair, meta = await bridge.inspect(
                    session, {}, "Done /app/result.csv", gate_turns_used=0
                )
            self.assertTrue(ok)
            self.assertEqual(findings, [])
            self.assertIsNone(repair)
            if mode == "settrace_oom":
                self.assertIn("RESOURCE_LIMIT", meta["gate_error"])
            else:
                self.assertIn("GUARD_LOST", meta["gate_error"])
                self.assertNotIn("RESOURCE_LIMIT", meta["gate_error"])

        for mode in modes:
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                asyncio.run(scenario(Path(tmp), mode))

    def test_archive_member_citation_is_not_reported_missing(self) -> None:
        from harness import gate_bridge

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            session = _WorkspaceSession(ws, "Archive citation")
            bridge = PreExitGateBridge()
            with patch.object(gate_bridge, "_roots_for", return_value=("/app",)):
                snapshot = asyncio.run(bridge.snapshot(session))
                with zipfile.ZipFile(ws / "Bundle.zip", "w") as archive:
                    archive.writestr("existing.json", b'{"load_kn": 1}')
                ok, findings, _, _ = asyncio.run(
                    bridge.inspect(
                        session, snapshot, "Included `/app/Bundle.zip::missing.json`.",
                        gate_turns_used=0,
                    )
                )
            self.assertTrue(ok)
            self.assertEqual(findings, [])

    def test_worker_deadline_covers_serialization_and_startup(self) -> None:
        async def scenario() -> None:
            bridge, session = PreExitGateBridge(), Mock(cancelled=None)
            loop = asyncio.get_running_loop()
            clock = loop.time()

            def serialize_after_deadline(_request):
                nonlocal clock
                clock += 2
                return "{}"

            with (
                patch.object(loop, "time", side_effect=lambda: clock),
                patch.object(json, "dumps", side_effect=serialize_after_deadline),
                patch.object(asyncio, "create_subprocess_exec") as spawn,
            ):
                with self.assertRaises(TimeoutError):
                    await bridge._run_worker(session, {}, clock + 1, 1)
            spawn.assert_not_called()

            async def slow_start(*args, **kwargs):
                await asyncio.sleep(0.25)
                self.fail("worker startup ran past the inspection deadline")

            with patch.object(
                asyncio, "create_subprocess_exec", side_effect=slow_start
            ) as spawn:
                with self.assertRaises(TimeoutError):
                    await bridge._run_worker(session, {}, loop.time() + 0.1, 0.1)
            spawn.assert_awaited_once()

        asyncio.run(scenario())


if __name__ == "__main__":
    unittest.main()
