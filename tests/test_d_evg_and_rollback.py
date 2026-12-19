"""Unit and end-to-end tests for Wave 20 PR-3 (D-EVG + Byte-Exact Snapshot/Rollback).

Covers:
1. Default-OFF HARNESS_D_EVG config flag (exact PR-2 lowercase "true" convention).
2. harness/snapshot.py filesystem API & Stage-2 Session API (byte-exact restore,
   SHA-256 verification, deletion of newly created files, symlink/traversal guards,
   failure reporting).
3. harness/d_evg.py pure-stdlib .xlsx integrity & formula-error checks (valid,
   corrupt, empty, #DIV/0!/#REF!/#N/A/placeholders in cached cells & sharedStrings,
   .xlsx inside .zip, bounded XML reads, strict monotonic compare_repair_outcome).
4. Real end-to-end serve.py WebSocket tests (baseline OFF, fix #DIV/0!, rollback
   corrupted deliverable + delete newly created junk file while keeping inputs,
   wrap-up time guard, max-1 repair turn, fail-safe snapshot skip).
5. ACP driver --mode d_evg wiring, helper resolution/injection, trigger gating,
   and post-Turn-2 validation + rollback.
"""

from __future__ import annotations

import asyncio
import base64
from contextlib import nullcontext
from functools import partial
import hashlib
import io
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest
from typing import Any
from unittest.mock import Mock, patch
import zipfile

import serve

from harness import VENDOR_DIR  # noqa: F401
from harness import d_evg
from harness import pre_exit_gate
from harness.agent import make_handler
from harness.config import Settings
from harness.gate_bridge import PRE_EXIT_GATE_SHA256, PreExitGateBridge
from harness.snapshot import (
    capture_snapshot,
    restore_snapshot,
    rollback_via_session,
    snapshot_via_session,
)
import taskbridge
from tools.acp import acp_single_session_driver as acp_driver
import websockets

from tests.fakes import ScriptedModelClient, make_text_reply, make_tool_reply
from tests.mock_evaluator import MockEvaluator
import protocol


def _xml_escape(text: str) -> str:
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _build_xlsx_bytes(
    sheets: list[tuple[str, list[list[dict[str, str]]]]],
    *,
    shared_strings: list[str] | None = None,
    rich_shared_strings: list[list[str]] | None = None,
    include_workbook_xml: bool = True,
    workbook_xml_override: str | None = None,
    rel_target_prefix: str = "worksheets/",
) -> bytes:
    """Builds a minimal pure-stdlib .xlsx archive with explicit cell XML specs.

    Each cell dict supports:
      - ref: e.g. "A1" (optional; auto-assigned if omitted)
      - t: cell type ("", "n", "e", "s", "str", "inlineStr")
      - v: <v> text
      - f: <f> formula text
      - is: inlineStr <is><t> text
    """
    wb_sheets: list[str] = []
    wb_rels: list[str] = []
    sheet_xmls: dict[str, str] = {}

    for idx, (sname, rows) in enumerate(sheets, start=1):
        wb_sheets.append(
            f'<sheet name="{_xml_escape(sname)}" sheetId="{idx}" r:id="rId{idx}"/>'
        )
        wb_rels.append(
            f'<Relationship Id="rId{idx}" '
            f'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
            f'Target="{rel_target_prefix}sheet{idx}.xml"/>'
        )
        row_xmls: list[str] = []
        for r_idx, row in enumerate(rows, start=1):
            cell_xmls: list[str] = []
            for c_idx, spec in enumerate(row, start=1):
                ref = spec.get("ref") or f"{chr(ord('A') + c_idx - 1)}{r_idx}"
                ctype = spec.get("t", "")
                t_attr = f' t="{ctype}"' if ctype else ""
                inner = []
                if "f" in spec:
                    inner.append(f"<f>{_xml_escape(spec['f'])}</f>")
                if "v" in spec:
                    inner.append(f"<v>{_xml_escape(spec['v'])}</v>")
                if "is" in spec:
                    inner.append(f"<is><t>{_xml_escape(spec['is'])}</t></is>")
                if inner:
                    cell_xmls.append(f'<c r="{ref}"{t_attr}>{"".join(inner)}</c>')
                else:
                    cell_xmls.append(f'<c r="{ref}"{t_attr}/>')
            row_xmls.append(f'<row r="{r_idx}">{"".join(cell_xmls)}</row>')
        sheet_xmls[f"xl/worksheets/sheet{idx}.xml"] = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            f'<sheetData>{"".join(row_xmls)}</sheetData></worksheet>'
        )

    workbook_xml = (
        workbook_xml_override
        if workbook_xml_override is not None
        else (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            f'<sheets>{"".join(wb_sheets)}</sheets></workbook>'
        )
    )
    workbook_rels = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        + "".join(wb_rels)
        + "</Relationships>"
    )

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        if include_workbook_xml:
            zf.writestr("xl/workbook.xml", workbook_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", workbook_rels)
        for member, body in sheet_xmls.items():
            zf.writestr(member, body)
        if shared_strings is not None or rich_shared_strings is not None:
            si_items: list[str] = []
            for text in shared_strings or []:
                si_items.append(f"<si><t>{_xml_escape(text)}</t></si>")
            for runs in rich_shared_strings or []:
                run_xml = "".join(
                    f"<r><t>{_xml_escape(part)}</t></r>" for part in runs
                )
                si_items.append(f"<si>{run_xml}</si>")
            ss_xml = (
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                f'{"".join(si_items)}</sst>'
            )
            zf.writestr("xl/sharedStrings.xml", ss_xml)
    return buf.getvalue()


def _valid_xlsx_bytes() -> bytes:
    return _build_xlsx_bytes(
        [
            (
                "Summary",
                [
                    [
                        {"ref": "A1", "t": "s", "v": "0"},
                        {"ref": "B1", "t": "inlineStr", "is": "Value"},
                    ],
                    [
                        {"ref": "A2", "t": "s", "v": "1"},
                        {"ref": "B2", "f": "10/2", "v": "5"},
                    ],
                ],
            )
        ],
        shared_strings=["Metric", "Efficiency"],
    )


def _div0_xlsx_bytes() -> bytes:
    return _build_xlsx_bytes(
        [
            (
                "Sheet1",
                [
                    [
                        {"ref": "A1", "t": "inlineStr", "is": "Ratio"},
                        {"ref": "B1", "v": "100"},
                    ],
                    [
                        {"ref": "A2", "t": "inlineStr", "is": "Result"},
                        {"ref": "B2", "t": "e", "f": "B1/0", "v": "#DIV/0!"},
                    ],
                ],
            )
        ]
    )


def _run_gate_command_in_workspace(cmd: str, cwd: Path) -> dict[str, Any]:
    """Execute read-only gate probe/chunk command mapping `/app` -> `cwd` and `/workspace` -> absent dir."""
    argv = shlex.split(cmd.split(" && ", 1)[1])
    request = json.loads(argv[-1])
    resolved_cwd = cwd.resolve()
    absent_roots = {
        root: resolved_cwd.parent / f"__absent_{root.strip('/')}__"
        for root in pre_exit_gate.DEFAULT_ROOTS
        if root != "/app"
    }

    def local(path: str) -> str:
        if path == "/app":
            return str(resolved_cwd)
        if path.startswith("/app/"):
            return str(resolved_cwd / path[len("/app/"):])
        for root, mapped in absent_roots.items():
            if path == root:
                return str(mapped)
            if path.startswith(root + "/"):
                return str(mapped / path[len(root) + 1:])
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
        [sys.executable, "-I", "-B", "-c", runner, argv[-2], json.dumps(request)],
        capture_output=True,
        cwd=str(resolved_cwd),
        timeout=15,
        check=False,
    )
    output = proc.stdout.decode("utf-8", "replace")
    if proc.returncode == 0 and is_metadata:
        view = json.loads(output)

        def remote(path: str) -> str:
            p = Path(path)
            try:
                relative = p.relative_to(resolved_cwd)
                return "/app" if not relative.parts else f"/app/{relative.as_posix()}"
            except ValueError:
                pass
            for root, mapped in absent_roots.items():
                try:
                    relative = p.relative_to(mapped)
                    return root if not relative.parts else f"{root}/{relative.as_posix()}"
                except ValueError:
                    continue
            raise AssertionError(f"Unexpected local path: {path}")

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


class _WorkspaceMockEvaluator(MockEvaluator):
    """MockEvaluator backed by a real temporary directory mapped to /app."""

    def __init__(self, workspace: Path):
        super().__init__(workdir="/app")
        self.workspace = workspace.resolve()

    def _map_path(self, path: str) -> Path:
        if path == "/app":
            return self.workspace
        if path.startswith("/app/"):
            return self.workspace / path[len("/app/") :]
        raise AssertionError(f"Unexpected container path: {path}")

    def _handle_read(self, msg: dict[str, Any]) -> dict[str, Any]:
        target = self._map_path(msg["path"])
        if not target.is_file():
            return {"ok": False, "error": f"file not found: {msg['path']}"}
        data = target.read_bytes()
        return {
            "ok": True,
            "content_b64": base64.b64encode(data).decode("ascii"),
            "size": len(data),
            "truncated": False,
        }

    def _handle_write(self, msg: dict[str, Any]) -> dict[str, Any]:
        target = self._map_path(msg["path"])
        target.parent.mkdir(parents=True, exist_ok=True)
        chunk = msg["content"]
        if msg.get("append") and target.exists():
            data = target.read_bytes() + chunk
        else:
            data = chunk
        target.write_bytes(data)
        return {"ok": True, "size": len(data)}

    def _handle_exec(self, msg: dict[str, Any]) -> dict[str, Any]:
        cmd = msg["command"]
        if cmd.startswith("PY="):
            argv = shlex.split(cmd.split(" && ", 1)[1])
            payload = json.loads(argv[-1])
            if isinstance(payload, list):
                # Rollback unlink script: translate /app/... paths -> local workspace.
                local_paths = [str(self._map_path(p)) for p in payload]
                proc = subprocess.run(
                    [
                        sys.executable,
                        "-I",
                        "-B",
                        "-c",
                        argv[-2],
                        json.dumps(local_paths),
                    ],
                    capture_output=True,
                    cwd=str(self.workspace),
                    timeout=15,
                    check=False,
                )
                out = proc.stdout.decode("utf-8", "replace")
                if proc.returncode == 0 and out.strip():
                    parsed = json.loads(out.strip().splitlines()[-1])

                    def _remote(p: str) -> str:
                        rel = Path(p).resolve().relative_to(self.workspace)
                        return f"/app/{rel.as_posix()}"

                    mapped = {
                        "deleted": [_remote(p) for p in parsed.get("deleted") or []],
                        "failed": [_remote(p) for p in parsed.get("failed") or []],
                    }
                    out = json.dumps(mapped)
                return {
                    "ok": True,
                    "exit_code": proc.returncode,
                    "output": out + proc.stderr.decode("utf-8", "replace"),
                    "truncated": False,
                    "timed_out": False,
                }
            res = _run_gate_command_in_workspace(cmd, self.workspace)
            return {"ok": True, **res}

        if cmd.startswith("WRITE_B64 "):
            _, path_str, b64_data = cmd.split(" ", 2)
            target = self._map_path(path_str)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(base64.b64decode(b64_data))
            return {
                "ok": True,
                "exit_code": 0,
                "output": f"wrote {path_str}\n",
                "truncated": False,
                "timed_out": False,
            }

        return {
            "ok": True,
            "exit_code": 0,
            "output": "ok\n",
            "truncated": False,
            "timed_out": False,
        }


async def _start_serve_ws(client, *, env=None, gate=None):
    handler_factory = (
        nullcontext()
        if gate is None
        else patch.object(serve, "make_handler", partial(make_handler, gate_bridge=gate))
    )
    with (
        handler_factory,
        patch.dict(os.environ, env or {}, clear=True),
        patch.object(serve, "OpenAIModelClient", return_value=client),
        patch.object(taskbridge, "run", new_callable=Mock) as run,
    ):
        serve.main()
        run.assert_called_once()
        (handler,) = run.call_args.args

    async def on_connect(ws):
        await taskbridge._session(ws, handler)

    server = await websockets.serve(on_connect, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    return server, f"ws://127.0.0.1:{port}"


class ConfigDEvgFlagTests(unittest.TestCase):
    def test_enable_d_evg_defaults_false_and_requires_exact_true(self) -> None:
        self.assertFalse(Settings().enable_d_evg)
        self.assertFalse(Settings.from_env({}).enable_d_evg)
        for falsy in ("", "false", "0", "1", "TRUE", "True", "yes", "on"):
            self.assertFalse(
                Settings.from_env({"HARNESS_D_EVG": falsy}).enable_d_evg,
                msg=f"Expected False for HARNESS_D_EVG={falsy!r}",
            )
        self.assertTrue(
            Settings.from_env({"HARNESS_D_EVG": "true"}).enable_d_evg
        )


class SnapshotFilesystemTests(unittest.TestCase):
    def test_capture_and_restore_byte_exact_and_deletes_new_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "work"
            snap_dir = Path(tmp) / "snap"
            root.mkdir()

            input_file = root / "input.csv"
            input_bytes = b"x,y\n1,2\n"
            input_file.write_bytes(input_bytes)

            summary_file = root / "summary.json"
            summary_bytes = b'{"status":"ok","score":42}\n'
            summary_file.write_bytes(summary_bytes)

            calc_file = root / "sub" / "calc.xlsx"
            calc_file.parent.mkdir()
            calc_bytes = _div0_xlsx_bytes()
            calc_file.write_bytes(calc_bytes)

            manifest = capture_snapshot(
                [root], [summary_file, calc_file], snapshot_dir=snap_dir
            )
            # Manifest must be strictly JSON-serializable.
            roundtrip = json.loads(json.dumps(manifest))
            self.assertEqual(len(roundtrip["files"]), 2)

            # Simulate destructive repair: overwrite summary, delete calc, drop junk.
            summary_file.write_bytes(b"{corrupt")
            calc_file.unlink()
            junk_file = root / "bad_extra.csv"
            junk_file.write_bytes(b"junk\n")
            nested_junk = root / "extra_dir" / "temp.txt"
            nested_junk.parent.mkdir()
            nested_junk.write_bytes(b"tmp")

            receipt = restore_snapshot(
                roundtrip, [root], current_paths=[junk_file, nested_junk]
            )
            self.assertTrue(receipt["rollback_complete"])
            self.assertTrue(receipt["all_hashes_verified"])
            self.assertEqual(receipt["failures"], [])
            self.assertEqual(summary_file.read_bytes(), summary_bytes)
            self.assertEqual(calc_file.read_bytes(), calc_bytes)
            self.assertEqual(input_file.read_bytes(), input_bytes)
            self.assertFalse(junk_file.exists())
            self.assertFalse(nested_junk.exists())
            self.assertEqual(
                hashlib.sha256(summary_file.read_bytes()).hexdigest(),
                hashlib.sha256(summary_bytes).hexdigest(),
            )
            self.assertEqual(
                hashlib.sha256(calc_file.read_bytes()).hexdigest(),
                hashlib.sha256(calc_bytes).hexdigest(),
            )

    def test_capture_rejects_traversal_escape_and_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "work"
            outside = Path(tmp) / "outside.txt"
            snap_dir = Path(tmp) / "snap"
            root.mkdir()
            outside.write_bytes(b"secret")

            with self.assertRaises(ValueError):
                capture_snapshot([root], [outside], snapshot_dir=snap_dir)
            with self.assertRaises(ValueError):
                capture_snapshot(
                    [root], [str(root / ".." / "outside.txt")], snapshot_dir=snap_dir
                )
            with self.assertRaises(ValueError):
                capture_snapshot([root], [], snapshot_dir=root / "inside_snap")

            link_path = root / "link.txt"
            try:
                os.symlink(outside, link_path)
            except OSError:
                # On Windows without SeCreateSymbolicLinkPrivilege, verify the
                # symlink rejection branch directly via _entry_kind as well.
                link_path.write_bytes(b"placeholder")
                from harness import snapshot as snap_mod

                real_entry_kind = snap_mod._entry_kind

                def _fake_kind(p: Path) -> str:
                    if p == link_path:
                        return "link"
                    return real_entry_kind(p)

                with patch.object(snap_mod, "_entry_kind", side_effect=_fake_kind):
                    with self.assertRaises(ValueError):
                        capture_snapshot([root], [link_path], snapshot_dir=snap_dir)
            else:
                with self.assertRaises(ValueError):
                    capture_snapshot([root], [link_path], snapshot_dir=snap_dir)

    def test_capture_enforces_size_limits_and_restore_detects_tamper_and_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "work"
            snap_dir = Path(tmp) / "snap"
            root.mkdir()
            f1 = root / "a.bin"
            f2 = root / "b.bin"
            f1.write_bytes(b"A" * 100)
            f2.write_bytes(b"B" * 100)

            with self.assertRaises(ValueError):
                capture_snapshot([root], [f1], snapshot_dir=snap_dir, max_file_bytes=50)
            with self.assertRaises(ValueError):
                capture_snapshot(
                    [root], [f1, f2], snapshot_dir=snap_dir, max_total_bytes=150
                )

            manifest = capture_snapshot([root], [f1], snapshot_dir=snap_dir)
            # Tamper snapshot blob -> restore must fail closed before touching workspace.
            blob = snap_dir / "files" / manifest["files"][0]["blob_relpath"]
            orig_blob = blob.read_bytes()
            blob.write_bytes(b"X" * 100)
            f1.write_bytes(b"modified")
            with self.assertRaises(ValueError):
                restore_snapshot(manifest, [root])
            self.assertEqual(f1.read_bytes(), b"modified")

            # Restore blob, then block target parent with a regular file -> failure reported.
            blob.write_bytes(orig_blob)
            nested = root / "dir" / "out.json"
            nested.parent.mkdir()
            nested.write_bytes(b"{}")
            m2 = capture_snapshot([root], [nested], snapshot_dir=Path(tmp) / "snap2")
            nested.unlink()
            nested.parent.rmdir()
            (root / "dir").write_bytes(b"blocking_file")
            receipt = restore_snapshot(m2, [root])
            self.assertFalse(receipt["rollback_complete"])
            self.assertIn(str(nested), receipt["failures"])


class _StubSession:
    def __init__(self, files: dict[str, bytes]):
        self.files = dict(files)
        self.fail_read: set[str] = set()
        self.fail_write: set[str] = set()
        self.exec_fail = False

    async def read_file(self, path: str) -> bytes:
        if path in self.fail_read or path not in self.files:
            raise RuntimeError(f"cannot read {path}")
        return self.files[path]

    async def write_file(self, path: str, data: bytes | str, append: bool = False) -> int:
        if path in self.fail_write:
            raise RuntimeError(f"cannot write {path}")
        raw = data.encode("utf-8") if isinstance(data, str) else bytes(data)
        self.files[path] = self.files.get(path, b"") + raw if append else raw
        return len(self.files[path])

    async def exec(self, command: str, timeout_sec: int = 30) -> dict[str, Any]:
        if self.exec_fail:
            return {"exit_code": 1, "output": "boom", "timed_out": False}
        argv = shlex.split(command.split(" && ", 1)[1])
        paths = json.loads(argv[-1])
        deleted = []
        for fp in paths:
            if fp in self.files:
                del self.files[fp]
                deleted.append(fp)
        return {
            "exit_code": 0,
            "output": json.dumps({"deleted": deleted, "failed": []}),
            "timed_out": False,
        }


class SnapshotSessionTests(unittest.IsolatedAsyncioTestCase):
    async def test_snapshot_and_rollback_via_session_preserves_inputs_and_deletes_junk(self) -> None:
        session = _StubSession(
            {
                "/app/input.csv": b"in,1\n",
                "/app/summary.json": b'{"v":1}\n',
                "/app/calc.xlsx": _div0_xlsx_bytes(),
            }
        )
        orig_summary = session.files["/app/summary.json"]
        orig_calc = session.files["/app/calc.xlsx"]

        snap = await snapshot_via_session(
            session,
            ["/app/summary.json", "/app/calc.xlsx"],
            allowed_roots=["/app"],
            pre_repair_inventory=["/app/input.csv", "/app/summary.json", "/app/calc.xlsx"],
        )
        self.assertTrue(snap["ok"])

        # Corrupt existing deliverables and add junk file.
        session.files["/app/summary.json"] = b"{broken"
        session.files["/app/calc.xlsx"] = b"not-a-zip"
        session.files["/app/bad_extra.csv"] = b"junk\n"

        rb = await rollback_via_session(
            session,
            snap,
            ["/app/input.csv", "/app/summary.json", "/app/calc.xlsx", "/app/bad_extra.csv"],
            allowed_roots=["/app"],
        )
        self.assertTrue(rb["rollback_complete"])
        self.assertEqual(rb["deleted_new_files"], ["/app/bad_extra.csv"])
        self.assertNotIn("/app/bad_extra.csv", session.files)
        self.assertEqual(session.files["/app/input.csv"], b"in,1\n")
        self.assertEqual(session.files["/app/summary.json"], orig_summary)
        self.assertEqual(session.files["/app/calc.xlsx"], orig_calc)

    async def test_snapshot_via_session_fails_closed_on_read_or_limit_or_traversal(self) -> None:
        session = _StubSession({"/app/big.bin": b"X" * 200})
        bad_limit = await snapshot_via_session(
            session, ["/app/big.bin"], max_file_bytes=100, allowed_roots=["/app"]
        )
        self.assertFalse(bad_limit["ok"])

        bad_trav = await snapshot_via_session(
            session, ["/app/../etc/passwd"], allowed_roots=["/app"]
        )
        self.assertFalse(bad_trav["ok"])

        session.fail_read.add("/app/big.bin")
        bad_read = await snapshot_via_session(
            session, ["/app/big.bin"], allowed_roots=["/app"]
        )
        self.assertFalse(bad_read["ok"])

    async def test_rollback_via_session_reports_write_failure(self) -> None:
        session = _StubSession({"/app/a.json": b'{"ok":true}'})
        snap = await snapshot_via_session(session, ["/app/a.json"], allowed_roots=["/app"])
        self.assertTrue(snap["ok"])
        session.fail_write.add("/app/a.json")
        rb = await rollback_via_session(session, snap, ["/app/a.json"], allowed_roots=["/app"])
        self.assertFalse(rb["rollback_complete"])
        self.assertIn("/app/a.json", rb["failures"])


class DEvgUnitTests(unittest.TestCase):
    def test_valid_xlsx_passes_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            snap = pre_exit_gate.snapshot_workspace([str(root)])
            (root / "report.xlsx").write_bytes(_valid_xlsx_bytes())
            res = d_evg.inspect_deliverables_extended([str(root)], snap, "")
            self.assertEqual(res["findings"], [])
            self.assertEqual(res["total_findings"], 0)
            self.assertIn(str(root / "report.xlsx"), res["checked_files"])

    def test_corrupt_and_missing_workbook_xlsx(self) -> None:
        corrupt = d_evg.inspect_xlsx_bytes(b"not a zip at all", "/app/bad.xlsx")
        self.assertEqual(len(corrupt), 1)
        self.assertTrue(corrupt[0].startswith("INVALID_XLSX: /app/bad.xlsx"))

        missing_wb = _build_xlsx_bytes(
            [("Sheet1", [[{"v": "1"}]])], include_workbook_xml=False
        )
        res_missing = d_evg.inspect_xlsx_bytes(missing_wb, "/app/nowb.xlsx")
        self.assertTrue(res_missing[0].startswith("INVALID_XLSX: /app/nowb.xlsx"))

        malformed_wb = _build_xlsx_bytes(
            [("Sheet1", [[{"v": "1"}]])], workbook_xml_override="<workbook><broken"
        )
        res_malformed = d_evg.inspect_xlsx_bytes(malformed_wb, "/app/badwb.xlsx")
        self.assertTrue(res_malformed[0].startswith("INVALID_XLSX: /app/badwb.xlsx"))

    def test_empty_xlsx_zero_sheets_and_empty_cells(self) -> None:
        zero_sheets = _build_xlsx_bytes([])
        self.assertEqual(
            d_evg.inspect_xlsx_bytes(zero_sheets, "/app/empty0.xlsx"),
            ["EMPTY_XLSX: /app/empty0.xlsx"],
        )

        empty_cells = _build_xlsx_bytes([("Sheet1", [[{}, {"t": "inlineStr", "is": "   "}]])])
        self.assertEqual(
            d_evg.inspect_xlsx_bytes(empty_cells, "/app/empty1.xlsx"),
            ["EMPTY_XLSX: /app/empty1.xlsx"],
        )

    def test_xlsx_formula_errors_shared_strings_rich_text_and_placeholders(self) -> None:
        raw = _build_xlsx_bytes(
            [
                (
                    "Model",
                    [
                        [
                            {"ref": "A1", "t": "e", "f": "1/0", "v": "#DIV/0!"},
                            {"ref": "B1", "t": "str", "f": "BAD()", "v": "#NAME?"},
                            {"ref": "C1", "t": "s", "v": "0"},
                            {"ref": "D1", "t": "s", "v": "1"},
                            {"ref": "E1", "t": "inlineStr", "is": "TBD"},
                            {"ref": "F1", "v": "NaN"},
                            {"ref": "G1", "t": "s", "v": "3"},
                        ]
                    ],
                )
            ],
            shared_strings=["#REF!", "#N/A", "#VALUE!"],  # index 2 unreferenced!
            rich_shared_strings=[["#N", "UM!"]],  # index 3 -> "#NUM!"
        )
        findings = d_evg.inspect_xlsx_bytes(raw, "/app/calc.xlsx")
        joined = "\n".join(findings)
        for coord in ("A1", "B1", "C1", "D1", "E1", "F1", "G1"):
            self.assertIn(f"XLSX_DEFECT: /app/calc.xlsx!Model!{coord}", joined)
        # Unreferenced sharedString index 2 (#VALUE!) must NOT trigger a finding.
        self.assertNotIn("#VALUE!", joined)

    def test_xlsx_inside_zip_deliverable_inspected_and_bounded(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            snap = pre_exit_gate.snapshot_workspace([str(root)])
            bundle = root / "bundle.zip"
            with zipfile.ZipFile(bundle, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("nested/calc.xlsx", _div0_xlsx_bytes())
                zf.writestr("ok.json", '{"ok": true}')
            res = d_evg.inspect_deliverables_extended([str(root)], snap, "")
            self.assertTrue(
                any(
                    "XLSX_DEFECT:" in f and "bundle.zip::nested/calc.xlsx!Sheet1!B2" in f
                    for f in res["findings"]
                ),
                msg=f"Unexpected findings: {res['findings']}",
            )

    def test_bounded_findings_and_xml_size_guard(self) -> None:
        many_cells = [
            [{"ref": f"A{i}", "t": "e", "v": "#REF!"}] for i in range(1, 35)
        ]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            snap = pre_exit_gate.snapshot_workspace([str(root)])
            (root / "many.xlsx").write_bytes(_build_xlsx_bytes([("S1", many_cells)]))
            res = d_evg.inspect_deliverables_extended([str(root)], snap, "")
            self.assertEqual(len(res["findings"]), d_evg.MAX_FINDINGS)
            self.assertEqual(res["total_findings"], 34)
            self.assertEqual(res["findings"], sorted(res["findings"]))

        # Verify XML byte bound rejects oversized member cleanly.
        with patch.object(d_evg, "MAX_XLSX_MEMBER_XML_BYTES", 32):
            bounded = d_evg.inspect_xlsx_bytes(_valid_xlsx_bytes(), "/app/bigxml.xlsx")
            self.assertEqual(len(bounded), 1)
            self.assertTrue(bounded[0].startswith("INVALID_XLSX: /app/bigxml.xlsx"))

    def test_compare_repair_outcome_monotonic_rules(self) -> None:
        before = {
            "findings": [
                "XLSX_DEFECT: /app/calc.xlsx!Sheet1!B2 (formula error #DIV/0!)",
                "XLSX_DEFECT: /app/calc.xlsx!Sheet1!B3 (formula error #REF!)",
            ],
            "total_findings": 2,
            "checked_files": ["/app/calc.xlsx", "/app/summary.json"],
            "file_sizes": {"/app/calc.xlsx": 4000, "/app/summary.json": 120},
            "gate_error": None,
        }

        # 1. All defects resolved -> accept
        clean = {
            "findings": [],
            "total_findings": 0,
            "checked_files": ["/app/calc.xlsx", "/app/summary.json"],
            "file_sizes": {"/app/calc.xlsx": 4020, "/app/summary.json": 120},
            "gate_error": None,
        }
        v_clean = d_evg.compare_repair_outcome(before, clean)
        self.assertTrue(v_clean["accepted"])
        self.assertFalse(v_clean["should_rollback"])

        # 2. Strict improvement (2 -> 1) without regressing clean file -> accept
        partial_fix = {
            "findings": ["XLSX_DEFECT: /app/calc.xlsx!Sheet1!B3 (formula error #REF!)"],
            "total_findings": 1,
            "checked_files": ["/app/calc.xlsx", "/app/summary.json"],
            "file_sizes": {"/app/calc.xlsx": 4010, "/app/summary.json": 120},
            "gate_error": None,
        }
        v_partial = d_evg.compare_repair_outcome(before, partial_fix)
        self.assertTrue(v_partial["accepted"])
        self.assertFalse(v_partial["should_rollback"])

        # 3. Zero progress (2 -> 2) -> reject
        v_zero = d_evg.compare_repair_outcome(before, before)
        self.assertFalse(v_zero["accepted"])
        self.assertTrue(v_zero["should_rollback"])
        self.assertTrue(v_zero["reason"].startswith("zero_progress:"))

        # 4. Regression on previously clean /app/summary.json even though count dropped 2 -> 1 -> reject
        regressed = {
            "findings": ["INVALID_JSON: /app/summary.json (Expecting value)"],
            "total_findings": 1,
            "checked_files": ["/app/calc.xlsx", "/app/summary.json"],
            "file_sizes": {"/app/calc.xlsx": 4010, "/app/summary.json": 10},
            "gate_error": None,
        }
        v_reg = d_evg.compare_repair_outcome(before, regressed)
        self.assertFalse(v_reg["accepted"])
        self.assertTrue(v_reg["should_rollback"])
        self.assertEqual(v_reg["regressed_files"], ["/app/summary.json"])

        # 5. Previously valid deliverable vanished even when after findings == 0 -> reject
        vanished = {
            "findings": [],
            "total_findings": 0,
            "checked_files": ["/app/calc.xlsx"],
            "file_sizes": {"/app/calc.xlsx": 4010},
            "gate_error": None,
        }
        v_vanished = d_evg.compare_repair_outcome(before, vanished)
        self.assertFalse(v_vanished["accepted"])
        self.assertTrue(v_vanished["should_rollback"])
        self.assertEqual(v_vanished["missing_deliverables"], ["/app/summary.json"])

        # 6. Previously valid deliverable emptied to 0 bytes -> reject
        emptied = {
            "findings": ["MISSING_OR_EMPTY: /app/summary.json"],
            "total_findings": 1,
            "checked_files": ["/app/calc.xlsx", "/app/summary.json"],
            "file_sizes": {"/app/calc.xlsx": 4010, "/app/summary.json": 0},
            "gate_error": None,
        }
        v_empty = d_evg.compare_repair_outcome(before, emptied)
        self.assertFalse(v_empty["accepted"])
        self.assertTrue(v_empty["should_rollback"])
        self.assertEqual(v_empty["emptied_deliverables"], ["/app/summary.json"])

    def test_cli_entrypoint_inspect_and_prompt_builder(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            snap_proc = subprocess.run(
                [sys.executable, "-m", "harness.d_evg"],
                input=json.dumps({"action": "snapshot", "roots": [str(root)]}),
                capture_output=True,
                text=True,
                check=True,
            )
            snap = json.loads(snap_proc.stdout)
            (root / "calc.xlsx").write_bytes(_div0_xlsx_bytes())
            insp_proc = subprocess.run(
                [sys.executable, "-m", "harness.d_evg"],
                input=json.dumps(
                    {"action": "inspect", "roots": [str(root)], "input_snapshot": snap}
                ),
                capture_output=True,
                text=True,
                check=True,
            )
            res = json.loads(insp_proc.stdout)
            self.assertEqual(res["total_findings"], 1)
            self.assertIn("#DIV/0!", res["findings"][0])
            prompt = d_evg.build_d_evg_repair_prompt(res["findings"])
            self.assertIn("#DIV/0!", prompt)
            self.assertIn("Fix ONLY these listed defects", prompt)


class ServePyDEvgEndToEndTests(unittest.IsolatedAsyncioTestCase):
    async def test_default_off_preserves_exact_baseline_behavior(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "input.csv").write_text("a,b\n1,2\n", encoding="utf-8")
            div0_b64 = base64.b64encode(_div0_xlsx_bytes()).decode("ascii")

            client = ScriptedModelClient(
                [
                    make_tool_reply(
                        [("c1", "bash", {"command": f"WRITE_B64 /app/calc.xlsx {div0_b64}"})]
                    ),
                    make_text_reply("Wrote /app/calc.xlsx"),
                ]
            )
            server, url = await _start_serve_ws(client, env={}, gate=PreExitGateBridge())
            try:
                ev = _WorkspaceMockEvaluator(ws)
                done = await ev.run_task(url, "Build /app/calc.xlsx")
            finally:
                server.close()
                await server.wait_closed()

            self.assertEqual(done["type"], "done")
            self.assertEqual(len(client.requests), 2)
            self.assertTrue(any("pre_exit_gate:" in line for line in ev.logs))
            self.assertFalse(any("d_evg:" in line for line in ev.logs))

    async def test_d_evg_detects_div0_and_keeps_repaired_xlsx(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "input.csv").write_text("a,b\n1,2\n", encoding="utf-8")
            div0_b64 = base64.b64encode(_div0_xlsx_bytes()).decode("ascii")
            fixed_bytes = _valid_xlsx_bytes()
            fixed_b64 = base64.b64encode(fixed_bytes).decode("ascii")

            client = ScriptedModelClient(
                [
                    # Turn 1 creates /app/calc.xlsx with #DIV/0!
                    make_tool_reply(
                        [("c1", "bash", {"command": f"WRITE_B64 /app/calc.xlsx {div0_b64}"})]
                    ),
                    make_text_reply("Initial summary: /app/calc.xlsx created."),
                    # Repair turn fixes /app/calc.xlsx
                    make_tool_reply(
                        [("c2", "bash", {"command": f"WRITE_B64 /app/calc.xlsx {fixed_b64}"})]
                    ),
                    make_text_reply("Fixed #DIV/0! in /app/calc.xlsx."),
                ]
            )
            server, url = await _start_serve_ws(
                client,
                env={"HARNESS_D_EVG": "true"},
                gate=PreExitGateBridge(),
            )
            try:
                ev = _WorkspaceMockEvaluator(ws)
                done = await ev.run_task(url, "Build /app/calc.xlsx")
            finally:
                server.close()
                await server.wait_closed()

            self.assertEqual(done["type"], "done")
            self.assertEqual(done["final_message"], "Fixed #DIV/0! in /app/calc.xlsx.")
            self.assertEqual(len(client.requests), 4)
            # Confirm repair prompt cited the concrete XLSX_DEFECT.
            repair_user_msgs = [
                m["content"]
                for m in client.requests[2]["messages"]
                if m.get("role") == "user"
            ]
            self.assertTrue(any("#DIV/0!" in str(c) for c in repair_user_msgs))
            # Repaired bytes kept on disk.
            self.assertEqual((ws / "calc.xlsx").read_bytes(), fixed_bytes)
            self.assertTrue(
                any("d_evg: accepted=true" in line and "rollback=false" in line for line in ev.logs),
                msg=f"Logs: {ev.logs}",
            )

    async def test_d_evg_rolls_back_byte_exact_and_deletes_junk_on_regression(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            input_bytes = b"col1,col2\n10,20\n"
            (ws / "input.csv").write_bytes(input_bytes)
            div0_bytes = _div0_xlsx_bytes()
            div0_b64 = base64.b64encode(div0_bytes).decode("ascii")
            summary_bytes = b'{"status":"valid","value":123}\n'

            client = ScriptedModelClient(
                [
                    # Turn 1 writes valid /app/summary.json and defective /app/calc.xlsx
                    make_tool_reply(
                        [
                            (
                                "c1",
                                "write_file",
                                {
                                    "path": "/app/summary.json",
                                    "content": summary_bytes.decode("utf-8"),
                                },
                            ),
                            (
                                "c2",
                                "bash",
                                {"command": f"WRITE_B64 /app/calc.xlsx {div0_b64}"},
                            ),
                        ]
                    ),
                    make_text_reply("Turn-1 summary: /app/summary.json and /app/calc.xlsx."),
                    # Repair turn corrupts /app/summary.json and drops /app/bad_extra.csv
                    make_tool_reply(
                        [
                            (
                                "c3",
                                "write_file",
                                {
                                    "path": "/app/summary.json",
                                    "content": "{corrupted json!!!",
                                },
                            ),
                            (
                                "c4",
                                "write_file",
                                {"path": "/app/bad_extra.csv", "content": "junk,1\n"},
                            ),
                        ]
                    ),
                    make_text_reply("Broken repair reply"),
                ]
            )
            server, url = await _start_serve_ws(
                client,
                env={"HARNESS_D_EVG": "true"},
                gate=PreExitGateBridge(),
            )
            try:
                ev = _WorkspaceMockEvaluator(ws)
                done = await ev.run_task(url, "Build deliverables")
            finally:
                server.close()
                await server.wait_closed()

            self.assertEqual(done["type"], "done")
            # Pre-repair summary restored.
            self.assertEqual(
                done["final_message"],
                "Turn-1 summary: /app/summary.json and /app/calc.xlsx.",
            )
            # Byte-for-byte SHA-256 match on both pre-repair deliverables.
            self.assertEqual((ws / "summary.json").read_bytes(), summary_bytes)
            self.assertEqual(
                hashlib.sha256((ws / "summary.json").read_bytes()).hexdigest(),
                hashlib.sha256(summary_bytes).hexdigest(),
            )
            self.assertEqual((ws / "calc.xlsx").read_bytes(), div0_bytes)
            self.assertEqual(
                hashlib.sha256((ws / "calc.xlsx").read_bytes()).hexdigest(),
                hashlib.sha256(div0_bytes).hexdigest(),
            )
            # Newly created junk file deleted; pre-existing input file preserved.
            self.assertFalse((ws / "bad_extra.csv").exists())
            self.assertEqual((ws / "input.csv").read_bytes(), input_bytes)
            self.assertTrue(
                any(
                    "d_evg: accepted=false" in line
                    and "rollback=true" in line
                    and "rollback_complete=True" in line
                    for line in ev.logs
                ),
                msg=f"Logs: {ev.logs}",
            )

    async def test_d_evg_skips_repair_in_wrap_up_and_caps_at_one_repair_turn(self) -> None:
        # Part A: Turn 1 writes defective /app/calc.xlsx, then time_left drops
        # below wrap_up_sec before D-EVG -> skips repair cleanly.
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            div0_b64 = base64.b64encode(_div0_xlsx_bytes()).decode("ascii")
            remaining = {"sec": 500.0}

            def _final_reply(_req: dict[str, Any]):
                remaining["sec"] = 30.0
                return make_text_reply("Done near deadline")

            client = ScriptedModelClient(
                [
                    make_tool_reply(
                        [("c1", "bash", {"command": f"WRITE_B64 /app/calc.xlsx {div0_b64}"})]
                    ),
                    _final_reply,
                ]
            )
            server, url = await _start_serve_ws(
                client,
                env={"HARNESS_D_EVG": "true"},
                gate=PreExitGateBridge(),
            )
            try:
                with patch.object(
                    taskbridge.Session,
                    "time_left",
                    side_effect=lambda *args, **kwargs: remaining["sec"],
                ):
                    ev = _WorkspaceMockEvaluator(ws)
                    done = await ev.run_task(url, "Build calc")
            finally:
                server.close()
                await server.wait_closed()

            self.assertEqual(done["type"], "done")
            self.assertEqual(done["final_message"], "Done near deadline")
            # No repair turn executed when time_left <= wrap_up_sec.
            self.assertEqual(len(client.requests), 2)
            self.assertFalse(any("d_evg:" in line for line in ev.logs))

        # Part B: partial improvement (2 -> 1 defect) stops after exactly 1 repair turn.
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            two_err = _build_xlsx_bytes(
                [
                    (
                        "S1",
                        [
                            [{"ref": "A1", "t": "e", "v": "#DIV/0!"}],
                            [{"ref": "A2", "t": "e", "v": "#REF!"}],
                        ],
                    )
                ]
            )
            one_err = _build_xlsx_bytes(
                [
                    (
                        "S1",
                        [
                            [{"ref": "A1", "v": "5"}],
                            [{"ref": "A2", "t": "e", "v": "#REF!"}],
                        ],
                    )
                ]
            )
            client2 = ScriptedModelClient(
                [
                    make_tool_reply(
                        [
                            (
                                "c1",
                                "bash",
                                {
                                    "command": "WRITE_B64 /app/calc.xlsx "
                                    + base64.b64encode(two_err).decode("ascii")
                                },
                            )
                        ]
                    ),
                    make_text_reply("Turn 1 done"),
                    make_tool_reply(
                        [
                            (
                                "c2",
                                "bash",
                                {
                                    "command": "WRITE_B64 /app/calc.xlsx "
                                    + base64.b64encode(one_err).decode("ascii")
                                },
                            )
                        ]
                    ),
                    make_text_reply("Partial repair done"),
                ]
            )
            server2, url2 = await _start_serve_ws(
                client2,
                env={"HARNESS_D_EVG": "true"},
                gate=PreExitGateBridge(),
            )
            try:
                ev2 = _WorkspaceMockEvaluator(ws)
                done2 = await ev2.run_task(url2, "Build calc")
            finally:
                server2.close()
                await server2.wait_closed()

            self.assertEqual(done2["type"], "done")
            self.assertEqual(len(client2.requests), 4)
            self.assertEqual((ws / "calc.xlsx").read_bytes(), one_err)
            self.assertTrue(
                any("strict_improvement:2->1" in line for line in ev2.logs),
                msg=f"Logs: {ev2.logs}",
            )

    async def test_d_evg_skips_repair_safely_when_snapshot_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            div0_bytes = _div0_xlsx_bytes()
            div0_b64 = base64.b64encode(div0_bytes).decode("ascii")
            client = ScriptedModelClient(
                [
                    make_tool_reply(
                        [("c1", "bash", {"command": f"WRITE_B64 /app/calc.xlsx {div0_b64}"})]
                    ),
                    make_text_reply("Turn 1 summary"),
                ]
            )
            server, url = await _start_serve_ws(
                client,
                env={"HARNESS_D_EVG": "true"},
                gate=PreExitGateBridge(),
            )
            try:
                with patch(
                    "harness.agent.snapshot_via_session",
                    return_value={"ok": False, "error": "simulated_limit"},
                ):
                    ev = _WorkspaceMockEvaluator(ws)
                    done = await ev.run_task(url, "Build calc")
            finally:
                server.close()
                await server.wait_closed()

            self.assertEqual(done["type"], "done")
            self.assertEqual(len(client.requests), 2)
            self.assertEqual((ws / "calc.xlsx").read_bytes(), div0_bytes)
            self.assertTrue(
                any("repair_skipped=true" in line for line in ev.logs),
                msg=f"Logs: {ev.logs}",
            )


class AcpDriverDEvgTests(unittest.TestCase):
    def test_cli_mode_choices_and_helper_resolution_and_frozen_sha(self) -> None:
        self.assertEqual(acp_driver.DEFAULT_MODE, "control")
        self.assertIn("d_evg", acp_driver.VALID_MODES)
        self.assertEqual(acp_driver.FROZEN_PRE_EXIT_GATE_SHA256, PRE_EXIT_GATE_SHA256)

        args_default = acp_driver._parse_args(
            ["--task-container", "c1", "--prompt-file", "p.txt"]
        )
        self.assertEqual(args_default.mode, "control")

        args_devg = acp_driver._parse_args(
            ["--task-container", "c1", "--prompt-file", "p.txt", "--mode", "d_evg"]
        )
        self.assertEqual(args_devg.mode, "d_evg")

        resolved = acp_driver._resolve_helper_file("d_evg.py")
        self.assertEqual(
            resolved.resolve(), (Path(d_evg.__file__).resolve())
        )

    def test_should_trigger_d_evg_rules(self) -> None:
        manifest_ok = {"inventory_complete": True, "outputs": []}
        defective = {"findings": ["XLSX_DEFECT: /app/c.xlsx!S1!A1 (error)"], "gate_error": None}
        clean = {"findings": [], "gate_error": None}

        ok, reason = acp_driver.should_trigger_d_evg(defective, manifest_ok, 1000.0, 0)
        self.assertTrue(ok)
        self.assertEqual(reason, "d_evg_defects:1")

        self.assertEqual(
            acp_driver.should_trigger_d_evg(clean, manifest_ok, 1000.0, 0),
            (False, "no_d_evg_defects"),
        )
        self.assertEqual(
            acp_driver.should_trigger_d_evg(defective, manifest_ok, 1000.0, 1),
            (False, "gate_turn_cap_reached"),
        )
        ok_time, r_time = acp_driver.should_trigger_d_evg(defective, manifest_ok, 10.0, 0)
        self.assertFalse(ok_time)
        self.assertTrue(r_time.startswith("insufficient_time_left:"))
        self.assertEqual(
            acp_driver.should_trigger_d_evg(
                {"findings": ["X"], "gate_error": "boom"}, manifest_ok, 1000.0, 0
            ),
            (False, "d_evg_gate_error"),
        )

    def test_inject_container_helpers_include_d_evg_flag(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_rc = Path(tmp) / "readiness_check_v15a.py"
            fake_rc.write_text("# readiness\n", encoding="utf-8")

            captured_envelopes: list[dict[str, Any]] = []

            def fake_exec(_tb, _tc, _wd, _argv, *, stdin_text=None, timeout_s=45):
                env = json.loads(stdin_text or "{}")
                captured_envelopes.append(env)
                out = {
                    "ok": True,
                    "pre_exit_gate_sha256": PRE_EXIT_GATE_SHA256,
                    "readiness_sha256": "r",
                    "workspace_manifest_sha256": "w",
                    "initial_inventory_complete": True,
                    "initial_files_count": 0,
                    "boot_manifest_b64": base64.b64encode(b"{}").decode("ascii"),
                    "initial_snapshot_b64": base64.b64encode(b"{}").decode("ascii"),
                }
                if "d_evg.py" in env["helpers"]:
                    out["d_evg_sha256"] = "d"
                    out["d_evg_initial_snapshot_b64"] = base64.b64encode(b"{}").decode("ascii")
                return subprocess.CompletedProcess([], 0, stdout=json.dumps(out), stderr="")

            with patch.object(acp_driver, "_docker_exec_in_task", side_effect=fake_exec):
                info_default = acp_driver.inject_container_helpers(
                    "tb", "tc", "/app", readiness_path=fake_rc, started_epoch=1.0, budget_sec=600.0
                )
                self.assertEqual(
                    set(info_default["_host_backup"].keys()), acp_driver._BACKUP_NAMES
                )
                info_devg = acp_driver.inject_container_helpers(
                    "tb",
                    "tc",
                    "/app",
                    readiness_path=fake_rc,
                    started_epoch=1.0,
                    budget_sec=600.0,
                    include_d_evg=True,
                )
                self.assertEqual(
                    set(info_devg["_host_backup"].keys()), acp_driver._D_EVG_BACKUP_NAMES
                )
                self.assertIn("d_evg.py", captured_envelopes[1]["helpers"])

    def test_run_acp_episode_d_evg_accept_and_rollback(self) -> None:
        class _FakeACPClient:
            prompts_sent: list[str] = []

            def __init__(self, _cmd, *, cwd, env):
                self._cop_home = env["COPILOT_HOME"]
                self.stderr_lines: list[str] = []
                self.permission_requests: list[dict[str, Any]] = []
                self.last_cancel_reason: str | None = None
                self._turn = 0

            def request(self, method, _params, *, timeout_s):
                if method == "initialize":
                    return {"result": {"agentInfo": {"name": "fake"}}}
                if method == "session/new":
                    return {"result": {"sessionId": "sess-1"}}
                raise AssertionError(method)

            def send_prompt(self, session_id, text, *, timeout_s):
                self._turn += 1
                self.prompts_sent.append(text)
                ev_dir = Path(self._cop_home) / "session-state" / session_id
                ev_dir.mkdir(parents=True, exist_ok=True)
                ev_path = ev_dir / "events.jsonl"
                turn_id = f"t{self._turn}"
                rows = [
                    {"type": "assistant.turn_start", "data": {"turnId": turn_id, "model": "m1"}},
                    {
                        "type": "assistant.usage",
                        "data": {
                            "turnId": turn_id,
                            "model": "m1",
                            "inputTokens": 100 * self._turn,
                            "cachedReadTokens": 0,
                            "cachedWriteTokens": 0,
                            "outputTokens": 20 * self._turn,
                            "thoughtTokens": 0,
                            "totalTokens": 120 * self._turn,
                        },
                    },
                    {"type": "assistant.turn_end", "data": {"turnId": turn_id, "model": "m1"}},
                ]
                with ev_path.open("a", encoding="utf-8") as fh:
                    for row in rows:
                        fh.write(json.dumps(row) + "\n")
                return (
                    {
                        "result": {
                            "stopReason": "end_turn",
                            "usage": {
                                "inputTokens": 100 * self._turn,
                                "cachedReadTokens": 0,
                                "cachedWriteTokens": 0,
                                "outputTokens": 20 * self._turn,
                                "thoughtTokens": 0,
                                "totalTokens": 120 * self._turn,
                            },
                        }
                    },
                    "ok",
                    None,
                )

            def close(self):
                return 0

        d_evg_backup = {k: base64.b64encode(b"{}").decode("ascii") for k in acp_driver._D_EVG_BACKUP_NAMES}
        manifest_ok = {
            "inventory_complete": True,
            "elapsed_ms": 1.0,
            "budget_exceeded": False,
            "counts": {"inputs": 0, "outputs": 2},
            "outputs": [
                {"relpath": "calc.xlsx", "ext": ".xlsx", "size_bytes": 1000, "metadata": {}},
                {"relpath": "summary.json", "ext": ".json", "size_bytes": 100, "metadata": {}},
            ],
        }
        before_devg = {
            "findings": ["XLSX_DEFECT: /app/calc.xlsx!Sheet1!B2 (formula error #DIV/0!)"],
            "total_findings": 1,
            "checked_files": ["/app/calc.xlsx", "/app/summary.json"],
            "file_sizes": {"/app/calc.xlsx": 1000, "/app/summary.json": 100},
            "workspace_files": ["/app/calc.xlsx", "/app/summary.json"],
            "gate_error": None,
        }
        after_devg_clean = {
            "findings": [],
            "total_findings": 0,
            "checked_files": ["/app/calc.xlsx", "/app/summary.json"],
            "file_sizes": {"/app/calc.xlsx": 1010, "/app/summary.json": 100},
            "workspace_files": ["/app/calc.xlsx", "/app/summary.json"],
            "gate_error": None,
        }
        after_devg_regressed = {
            "findings": ["INVALID_JSON: /app/summary.json (bad)"],
            "total_findings": 1,
            "checked_files": ["/app/calc.xlsx", "/app/summary.json"],
            "file_sizes": {"/app/calc.xlsx": 1010, "/app/summary.json": 50},
            "workspace_files": ["/app/calc.xlsx", "/app/summary.json"],
            "gate_error": None,
        }
        snap_receipt = {
            "snapshot_identity": [1, 2],
            "snapshotted_outputs": [{"relpath": "calc.xlsx"}, {"relpath": "summary.json"}],
        }

        def _run_scenario(after_d_evg_payload: dict[str, Any]) -> tuple[dict[str, Any], Mock]:
            _FakeACPClient.prompts_sent = []
            rollback_mock = Mock(
                return_value={
                    "rollback_complete": True,
                    "restored_files": ["calc.xlsx", "summary.json"],
                    "deleted_new_files": ["bad_extra.csv"],
                    "failures": [],
                }
            )
            with (
                patch.object(acp_driver, "find_copilot_exe", return_value="copilot"),
                patch.object(acp_driver, "_resolve_helper_file", return_value=Path(__file__)),
                patch.object(acp_driver, "get_personal_token", return_value="tok"),
                patch.object(
                    acp_driver,
                    "inject_container_helpers",
                    return_value={"ok": True, "_host_backup": dict(d_evg_backup)},
                ),
                patch.object(acp_driver, "ACPClient", _FakeACPClient),
                patch.object(
                    acp_driver,
                    "run_container_readiness",
                    return_value={"passed": True, "telemetry": {"check_wall_ms": 1.0}},
                ),
                patch.object(acp_driver, "run_container_manifest", return_value=manifest_ok),
                patch.object(
                    acp_driver,
                    "run_container_d_evg",
                    side_effect=[before_devg, after_d_evg_payload],
                ),
                patch.object(acp_driver, "run_container_snapshot", return_value=snap_receipt),
                patch.object(acp_driver, "run_container_rollback", rollback_mock),
                patch.object(acp_driver, "cleanup_container_snapshot", return_value=True),
            ):
                receipt = acp_driver.run_acp_episode(
                    task_container="tc",
                    workdir="/app",
                    turn1_prompt="Solve task",
                    mode="d_evg",
                    model="m1",
                    wall_clock_cap_s=3600.0,
                )
            return receipt, rollback_mock

        # Scenario 1: Repair resolves #DIV/0! -> accepted, no rollback.
        r_ok, rb_ok = _run_scenario(after_devg_clean)
        self.assertTrue(r_ok["turn2"]["executed"])
        self.assertTrue(r_ok["post_turn2"]["validated"])
        self.assertFalse(r_ok["post_turn2"]["rollback_attempted"])
        rb_ok.assert_not_called()
        self.assertTrue(r_ok["d_evg"]["enabled"])
        self.assertEqual(r_ok["d_evg"]["before_findings_count"], 1)
        self.assertEqual(r_ok["d_evg"]["after_findings_count"], 0)
        self.assertTrue(r_ok["d_evg"]["verdict"]["accepted"])
        self.assertIn("#DIV/0!", _FakeACPClient.prompts_sent[1])

        # Scenario 2: Repair regresses clean /app/summary.json -> rejected + rollback invoked!
        r_bad, rb_bad = _run_scenario(after_devg_regressed)
        self.assertTrue(r_bad["turn2"]["executed"])
        self.assertFalse(r_bad["post_turn2"]["validated"])
        self.assertTrue(r_bad["post_turn2"]["rollback_attempted"])
        self.assertTrue(r_bad["post_turn2"]["rollback_applied"])
        rb_bad.assert_called_once()
        self.assertTrue(r_bad["d_evg"]["verdict"]["should_rollback"])


if __name__ == "__main__":
    unittest.main()
