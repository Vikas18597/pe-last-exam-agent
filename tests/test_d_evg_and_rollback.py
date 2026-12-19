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
from harness.gate_bridge import PreExitGateBridge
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

_FROZEN_GATE_HASH = "5df53d3958ecc6cf26c0940f35da91d2c672bf96b1f4a8fde0f3ad50d1e658a7"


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
    has_shared = shared_strings is not None or rich_shared_strings is not None
    if has_shared:
        wb_rels.append(
            '<Relationship Id="texts" Target="sharedStrings.xml" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/sharedStrings"/>'
        )
    workbook_rels = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        + "".join(wb_rels)
        + "</Relationships>"
    )

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        types = {
            "xl/workbook.xml": "sheet.main+xml",
            **dict.fromkeys(sheet_xmls, "worksheet+xml"),
        }
        if has_shared:
            types["xl/sharedStrings.xml"] = "sharedStrings+xml"
        zf.writestr(
            "[Content_Types].xml",
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            + "".join(
                f'<Override PartName="/{part}" '
                f'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.{ct}"/>'
                for part, ct in types.items()
            )
            + "</Types>",
        )
        zf.writestr(
            "_rels/.rels",
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="book" Target="xl/workbook.xml" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument"/>'
            '</Relationships>',
        )
        if include_workbook_xml:
            zf.writestr("xl/workbook.xml", workbook_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", workbook_rels)
        for member, body in sheet_xmls.items():
            zf.writestr(member, body)
        if has_shared:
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
    elif "path" in request:
        request["path"] = local(request["path"])
        if "root" in request:
            request["root"] = local(request["root"])
    else:
        paths = {local(path): path for path in request["paths"]}
        request["paths"] = list(paths)

    runner = """
import os, sys
def audit(event, args):
    if event == "open":
        path, mode, flags = args
        if (mode and any(c in mode for c in "wax+")) or flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND):
            raise RuntimeError("gate attempted a filesystem write")
    if event in ("os.mkdir", "os.remove", "os.rename", "os.rmdir", "os.system", "subprocess.Popen"):
        raise RuntimeError("gate attempted a mutating operation")
if sys.argv.pop(1) == "readonly":
    sys.addaudithook(audit)
program = sys.argv.pop(1)
exec(compile(program, "<container-probe>", "exec"))
"""
    proc = subprocess.run(
        [sys.executable, "-I", "-B", "-c", runner,
         "mutating" if request.get("op") in ("prepare", "unlink") else "readonly",
         argv[-2], json.dumps(request)],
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
    if proc.returncode == 0 and request.get("op") == "unlink":
        output = json.dumps({"removed": [paths[path] for path in json.loads(output)["removed"]]})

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
            self.assertEqual(len(roundtrip["files"]), 3)

            # Simulate destructive repair: overwrite summary, delete calc, drop junk.
            summary_file.write_bytes(b"{corrupt")
            calc_file.unlink()
            input_file.unlink()
            junk_file = root / ".bad_extra.csv"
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
            except OSError as exc:
                self.skipTest(f"cannot create symbolic link: {exc.winerror if os.name == 'nt' else exc.errno}")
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
                capture_snapshot([root], [f1], snapshot_dir=Path(tmp) / "file-limit", max_file_bytes=50)
            with self.assertRaises(ValueError):
                capture_snapshot(
                    [root], [f1, f2], snapshot_dir=Path(tmp) / "total-limit", max_total_bytes=150
                )

            manifest = capture_snapshot([root], [f1], snapshot_dir=snap_dir)
            with self.assertRaises(FileExistsError):
                capture_snapshot([root], [f1], snapshot_dir=snap_dir)
            # Tamper snapshot blob -> restore must fail closed before touching workspace.
            blob = snap_dir / "files" / manifest["files"][0]["blob_relpath"]
            orig_blob = blob.read_bytes()
            blob.write_bytes(b"X" * 100)
            f1.write_bytes(b"modified")
            with self.assertRaises(ValueError):
                restore_snapshot(manifest, [root])
            self.assertEqual(f1.read_bytes(), b"modified")

            # Replace a directory with a regular file and confirm recovery.
            blob.write_bytes(orig_blob)
            nested = root / "dir" / "out.json"
            nested.parent.mkdir()
            nested.write_bytes(b"{}")
            m2 = capture_snapshot([root], [nested], snapshot_dir=Path(tmp) / "snap2")
            nested.unlink()
            nested.parent.rmdir()
            (root / "dir").write_bytes(b"blocking_file")
            receipt = restore_snapshot(m2, [root])
            self.assertTrue(receipt["rollback_complete"])
            self.assertEqual(nested.read_bytes(), b"{}")

    def test_explicit_cleanup_never_unlinks_through_replaced_parent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            workspace, outside = root / "work", root / "outside"
            workspace.mkdir()
            outside.mkdir()
            protected = outside / "untouched.txt"
            protected.write_bytes(b"untouched")
            directory = workspace / "nested"
            directory.mkdir()
            input_path = directory / "input.txt"
            input_path.write_bytes(b"original")
            snap = capture_snapshot([workspace], [], root / "snap")
            input_path.unlink()
            directory.rmdir()
            try:
                directory.symlink_to(outside, target_is_directory=True)
            except OSError:
                self.skipTest("directory symlinks are unavailable")
            receipt = restore_snapshot(snap, [workspace], current_paths=[directory / protected.name])
            self.assertFalse(receipt["rollback_complete"])
            self.assertEqual(protected.read_bytes(), b"untouched")
            self.assertEqual(input_path.read_bytes(), b"original")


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
        request = json.loads(argv[-1])
        if request["op"] == "unlink":
            for fp in request["paths"]:
                self.files.pop(fp, None)
            result = {"removed": request["paths"]}
        elif request["op"] == "prepare":
            result = {"prepared": True}
        else:
            result = {"size": len(self.files[request["path"]])}
        return {
            "exit_code": 0,
            "output": json.dumps(result),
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
            sorted(session.files),
            allowed_roots=["/app"],
            pre_repair_inventory=["/app/input.csv", "/app/summary.json", "/app/calc.xlsx"],
        )
        self.assertTrue(snap["ok"])

        # Corrupt existing deliverables and add junk file.
        session.files["/app/summary.json"] = b"{broken"
        session.files["/app/calc.xlsx"] = b"not-a-zip"
        session.files.pop("/app/input.csv")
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
            session, ["/app/big.bin"], max_file_bytes=100, allowed_roots=["/app"],
            pre_repair_inventory=["/app/big.bin"]
        )
        self.assertFalse(bad_limit["ok"])

        bad_trav = await snapshot_via_session(
            session, ["/app/../etc/passwd"], allowed_roots=["/app"], pre_repair_inventory=[]
        )
        self.assertFalse(bad_trav["ok"])

        session.fail_read.add("/app/big.bin")
        bad_read = await snapshot_via_session(
            session, ["/app/big.bin"], allowed_roots=["/app"], pre_repair_inventory=["/app/big.bin"]
        )
        self.assertFalse(bad_read["ok"])

    async def test_rollback_via_session_reports_write_failure(self) -> None:
        session = _StubSession({"/app/a.json": b'{"ok":true}'})
        snap = await snapshot_via_session(
            session, ["/app/a.json"], allowed_roots=["/app"], pre_repair_inventory=["/app/a.json"]
        )
        self.assertTrue(snap["ok"])
        session.fail_write.add("/app/a.json")
        rb = await rollback_via_session(session, snap, ["/app/a.json"], allowed_roots=["/app"])
        self.assertFalse(rb["rollback_complete"])
        self.assertIn("/app/a.json", rb["failures"])

    async def test_unknown_or_unconfirmed_cleanup_is_incomplete(self) -> None:
        session = _StubSession({"/app/a.json": b'{"ok":true}'})
        snap = await snapshot_via_session(
            session, sorted(session.files), allowed_roots=["/app"], pre_repair_inventory=sorted(session.files),
        )
        session.files["/app/.new"] = b"junk"
        result = await rollback_via_session(session, snap, None, allowed_roots=["/app"])
        self.assertFalse(result["rollback_complete"])
        original_exec = session.exec

        async def unconfirmed(command, timeout_sec):
            payload = json.loads(shlex.split(command.split(" && ", 1)[1])[-1])
            if payload["op"] == "unlink":
                return {"exit_code": 0, "output": '{"removed":[]}'}
            return await original_exec(command, timeout_sec)

        with patch.object(session, "exec", side_effect=unconfirmed):
            result = await rollback_via_session(
                session, snap, sorted(session.files), allowed_roots=["/app"],
            )
        self.assertFalse(result["rollback_complete"])
        self.assertIn("/app/.new", result["failures"])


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
            self.assertTrue(bounded[0].startswith("UNVERIFIED_XLSX: /app/bigxml.xlsx"))

    def test_package_relationships_and_sheet_cap_apply_directly_and_inside_zip(self) -> None:
        good = _valid_xlsx_bytes()
        missing_opc = io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(good)) as source, zipfile.ZipFile(missing_opc, "w") as target:
            for name in source.namelist():
                if name not in ("[Content_Types].xml", "_rels/.rels"):
                    target.writestr(name, source.read(name))
        guessed = _build_xlsx_bytes([("S", [[{"v": "1"}]])], rel_target_prefix="xl/worksheets/")
        too_many = _build_xlsx_bytes(
            [(f"S{i}", [[{"v": "1"}]]) for i in range(200)]
            + [("Last", [[{"t": "e", "v": "#REF!"}]])]
        )
        for raw, code in ((missing_opc.getvalue(), "INVALID_XLSX"), (guessed, "INVALID_XLSX"),
                          (too_many, "UNVERIFIED_XLSX")):
            with self.subTest(code=code), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / "direct.xlsx").write_bytes(raw)
                with zipfile.ZipFile(root / "bundle.zip", "w") as archive:
                    archive.writestr("nested.xlsx", raw)
                result = d_evg.inspect_deliverables_extended([str(root)])
                self.assertEqual(result["total_findings"], 2)
                self.assertTrue(all(f.startswith(code + ":") for f in result["findings"]))
                self.assertEqual(result["inspection_incomplete"], code == "UNVERIFIED_XLSX")

    def test_whitespace_shared_text_and_textual_numbers(self) -> None:
        blank = _build_xlsx_bytes([("S", [[{"t": "s", "v": "0"}]])], shared_strings=[" \t "])
        self.assertEqual(d_evg.inspect_xlsx_bytes(blank, "blank.xlsx"), ["EMPTY_XLSX: blank.xlsx"])
        text = _build_xlsx_bytes([("S", [[{"t": "str", "v": "1E999"}]])])
        self.assertEqual(d_evg.inspect_xlsx_bytes(text, "id.xlsx"), [])
        numeric = _build_xlsx_bytes([("S", [[{"t": "n", "v": "1E999"}]])])
        self.assertIn("non-finite float", d_evg.inspect_xlsx_bytes(numeric, "numeric.xlsx")[0])

    def test_frozen_zip_reader_checks_expansion_limit_before_opening_members(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with zipfile.ZipFile(root / "bundle.zip", "w", zipfile.ZIP_DEFLATED) as archive:
                archive.writestr("data.json", " " * 2048)
                archive.writestr("nested.xlsx", _valid_xlsx_bytes())
            with patch.object(d_evg, "MAX_STRUCTURED_BYTES", 1024), patch.object(
                zipfile.ZipFile, "open", side_effect=AssertionError("archive member was opened")
            ):
                result = d_evg.inspect_deliverables_extended([str(root)])
            self.assertEqual(result["total_findings"], 2)
            self.assertTrue(result["inspection_incomplete"])
            self.assertTrue(any(f.startswith("INVALID_ZIP:") for f in result["findings"]))

    def test_display_cap_cannot_mask_new_defect_or_archive_disappearance(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            many, clean, bundle = (root / name for name in ("a.json", "z.xlsx", "bundle.zip"))
            many.write_text(json.dumps(["todo"] * 31), encoding="utf-8")
            clean.write_bytes(_valid_xlsx_bytes())
            with zipfile.ZipFile(bundle, "w") as archive:
                archive.writestr("ok.xlsx", _valid_xlsx_bytes())
                archive.writestr("empty.txt", b"")
            before = d_evg.inspect_deliverables_extended([str(root)])
            many.write_text(json.dumps(["todo"] * 22), encoding="utf-8")
            clean.write_bytes(_div0_xlsx_bytes())
            after = d_evg.inspect_deliverables_extended([str(root)])
            self.assertLess(after["total_findings"], before["total_findings"])
            self.assertFalse(any("z.xlsx" in finding for finding in after["findings"]))
            self.assertEqual(d_evg.compare_repair_outcome(before, after)["regressed_files"], [str(clean)])
            clean.write_bytes(_valid_xlsx_bytes())
            bundle.unlink()
            after = d_evg.inspect_deliverables_extended([str(root)])
            self.assertEqual(d_evg.compare_repair_outcome(before, after)["missing_deliverables"], [str(bundle)])

    def test_compare_repair_outcome_monotonic_rules(self) -> None:
        before = {
            "findings": [
                "XLSX_DEFECT: /app/calc.xlsx!Sheet1!B2 (formula error #DIV/0!)",
                "XLSX_DEFECT: /app/calc.xlsx!Sheet1!B3 (formula error #REF!)",
            ],
            "total_findings": 2,
            "checked_files": ["/app/calc.xlsx", "/app/summary.json"],
            "defective_files": ["/app/calc.xlsx"],
            "file_sizes": {"/app/calc.xlsx": 4000, "/app/summary.json": 120},
            "gate_error": None,
        }

        # 1. All defects resolved -> accept
        clean = {
            "findings": [],
            "total_findings": 0,
            "checked_files": ["/app/calc.xlsx", "/app/summary.json"],
            "defective_files": [],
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
            "defective_files": ["/app/calc.xlsx"],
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
        self.assertEqual(v_zero["reason"], "zero_progress")

        # 4. Regression on previously clean /app/summary.json even though count dropped 2 -> 1 -> reject
        regressed = {
            "findings": ["INVALID_JSON: /app/summary.json (Expecting value)"],
            "total_findings": 1,
            "checked_files": ["/app/calc.xlsx", "/app/summary.json"],
            "defective_files": ["/app/summary.json"],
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
            "defective_files": [],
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
            "defective_files": ["/app/summary.json"],
            "file_sizes": {"/app/calc.xlsx": 4010, "/app/summary.json": 0},
            "gate_error": None,
        }
        v_empty = d_evg.compare_repair_outcome(before, emptied)
        self.assertFalse(v_empty["accepted"])
        self.assertTrue(v_empty["should_rollback"])
        self.assertEqual(v_empty["emptied_deliverables"], ["/app/summary.json"])

    def test_inspection_builds_model_repair_prompt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            snap = d_evg.snapshot_workspace([str(root)])
            (root / "calc.xlsx").write_bytes(_div0_xlsx_bytes())
            res = d_evg.inspect_deliverables_extended([str(root)], snap)
            self.assertEqual(res["total_findings"], 1)
            self.assertIn("#DIV/0!", res["findings"][0])
            prompt = d_evg.build_d_evg_repair_prompt(res["findings"])
            self.assertIn("#DIV/0!", prompt)
            self.assertIn("Fix ONLY these listed defects", prompt)


class ServePyDEvgEndToEndTests(unittest.IsolatedAsyncioTestCase):
    async def test_cancelled_repair_returns_original_summary_without_claiming_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            client = ScriptedModelClient([
                make_tool_reply([
                    ("solve", "bash", {"command": "WRITE_B64 /app/calc.xlsx "
                                      + base64.b64encode(_div0_xlsx_bytes()).decode("ascii")}),
                ]),
                make_text_reply("Original summary"),
                make_tool_reply([
                    ("repair", "write_file", {"path": "/app/calc.xlsx", "content": "partial"}),
                ], content="Partial repair"),
                taskbridge.Cancelled(),
            ])
            server, url = await _start_serve_ws(
                client, env={"HARNESS_D_EVG": "true"}, gate=PreExitGateBridge(),
            )
            try:
                evaluator = _WorkspaceMockEvaluator(ws)
                done = await evaluator.run_task(url, "Build calc")
            finally:
                server.close()
                await server.wait_closed()
            self.assertEqual(done["final_message"], "Original summary")
            self.assertEqual((ws / "calc.xlsx").read_bytes(), b"partial")
            self.assertIn("d_evg: accepted=false rollback=unattempted_cancelled", evaluator.logs)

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
                                {"path": "/app/.extra/junk.csv", "content": "junk,1\n"},
                            ),
                            (
                                "c5",
                                "write_file",
                                {"path": "/app/input.csv", "content": "corrupted\n"},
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
            self.assertFalse((ws / ".extra" / "junk.csv").exists())
            self.assertEqual((ws / "input.csv").read_bytes(), input_bytes)
            self.assertFalse(any("/app/" in line or "Sheet1" in line for line in ev.logs))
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
                any("reason=strict_improvement before=2 after=1" in line for line in ev2.logs),
                msg=f"Logs: {ev2.logs}",
            )

    async def test_d_evg_rechecks_time_after_snapshot_capture(self) -> None:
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
                clock = {"remaining": 500}

                async def capture_until_wrap_up(*args, **kwargs):
                    captured = await snapshot_via_session(*args, **kwargs)
                    clock["remaining"] = 30
                    return captured

                with (
                    patch("harness.agent.snapshot_via_session", side_effect=capture_until_wrap_up),
                    patch.object(taskbridge.Session, "time_left", side_effect=lambda *_: clock["remaining"]),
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
                any("repair_budget_unavailable" in line for line in ev.logs),
                msg=f"Logs: {ev.logs}",
            )


class AcpDriverDEvgTests(unittest.TestCase):
    def test_cli_mode_choices(self) -> None:
        args_default = acp_driver._parse_args(
            ["--task-container", "c1", "--prompt-file", "p.txt"]
        )
        self.assertEqual(args_default.mode, "control")

        args_devg = acp_driver._parse_args(
            ["--task-container", "c1", "--prompt-file", "p.txt", "--mode", "d_evg"]
        )
        self.assertEqual(args_devg.mode, "d_evg")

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

    def _container_exec(self, temp_dir):
        wrapper = """
import builtins, pathlib, sys, types
temp_dir = sys.argv.pop(1)
script = sys.argv.pop(1)
def container_path(*args):
    return pathlib.Path(temp_dir) if args == ('/tmp',) else pathlib.Path(*args)
def container_import(name, globals=None, locals=None, fromlist=(), level=0):
    if name == 'pathlib' and not level:
        return types.SimpleNamespace(**{**vars(pathlib), 'Path': container_path})
    return builtins.__import__(name, globals, locals, fromlist, level)
exec(compile(script, '<container-check>', 'exec'),
     {'__name__': '__main__', '__builtins__': {**vars(builtins), '__import__': container_import}})
"""

        def execute(_toolbox, _container, workdir, argv, *, stdin_text, timeout_s):
            self.assertEqual(argv[:3], ["python3", "-I", "-c"])
            return subprocess.run(
                [sys.executable, "-I", "-B", "-c", wrapper, str(temp_dir), *argv[3:]],
                cwd=workdir, input=stdin_text, text=True, capture_output=True,
                timeout=timeout_s, check=False,
            )
        return execute

    def _readiness_fixture(self, directory):
        path = directory / "readiness_fixture.py"
        path.write_text(
            "import json\nfrom pathlib import Path\n"
            "def build_boot_manifest(workdir, *, out_path, **kwargs):\n"
            "    Path(out_path).write_text('{}', encoding='utf-8')\n"
            "if __name__ == '__main__':\n"
            "    import sys\n"
            "    workdir = Path(sys.argv[sys.argv.index('--workdir') + 1])\n"
            "    print(json.dumps({'passed': not (workdir / '.readiness-fail').exists()}))\n",
            encoding="utf-8",
        )
        return path

    def test_injected_helpers_and_boot_snapshot_execute(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            workspace = root / "work"
            workspace.mkdir()
            rc = self._readiness_fixture(root)
            for enabled in (False, True):
                with self.subTest(enabled=enabled):
                    target = root / str(enabled)
                    target.mkdir()
                    with patch.object(acp_driver, "_docker_exec_in_task", side_effect=self._container_exec(target)):
                        info = acp_driver.inject_container_helpers(
                            "tb", "tc", str(workspace), readiness_path=rc,
                            started_epoch=1.0, budget_sec=600.0, include_d_evg=enabled,
                        )
                        expected = {
                            "pre_exit_gate.py", "workspace_manifest.py", "readiness_check_v15a.py",
                            ".fm_boot_manifest.json", ".fm_w16_initial_snapshot.json",
                        }
                        if enabled:
                            expected |= {"d_evg.py", "snapshot.py", ".fm_d_evg_initial_snapshot.json"}
                            (workspace / "calc.xlsx").write_bytes(_div0_xlsx_bytes())
                            report = acp_driver.run_container_d_evg(
                                "tb", "tc", str(workspace), host_backup=info["_host_backup"]
                            )
                            self.assertEqual(report["total_findings"], 1)
                            self.assertIn("#DIV/0!", report["findings"][0])
                        self.assertEqual(set(info["_host_backup"]), expected)
                        self.assertEqual({p.name for p in target.iterdir()}, expected | {".fm_tool_calls"})
                        self.assertEqual(hashlib.sha256((target / "pre_exit_gate.py").read_bytes()).hexdigest(),
                                         _FROZEN_GATE_HASH)
                        self.assertEqual((target / "readiness_check_v15a.py").read_bytes(), rc.read_bytes())
                        for name, encoded in info["_host_backup"].items():
                            self.assertEqual((target / name).read_bytes(), base64.b64decode(encoded))
            tampered = root / "pre_exit_gate.py"
            tampered.write_bytes(b"modified")
            with patch.object(acp_driver, "_resolve_helper_file", return_value=tampered):
                with self.assertRaisesRegex(RuntimeError, "SHA mismatch"):
                    acp_driver.inject_container_helpers(
                        "tb", "tc", str(workspace), readiness_path=rc,
                        started_epoch=1.0, budget_sec=600.0,
                    )

    def test_run_acp_episode_d_evg_accept_and_rollback(self) -> None:
        class _FakeACPClient:
            prompts_sent: list[str] = []
            on_turn = None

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
                type(self).on_turn(self._turn)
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

        def workbook(a, b):
            return _build_xlsx_bytes([("PrivateSheet", [[a], [b], [{"v": "1234"}]])])

        error = {"t": "e", "v": "#DIV/0!"}
        fixed = {"v": "42"}
        broken, partial, valid = workbook(error, error), workbook(fixed, error), workbook(fixed, fixed)
        resolve_helper = acp_driver._resolve_helper_file
        for scenario in ("accept", "input_changed", "readiness_failed", "control"):
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                ws, target = root / "work", root / "container-tmp"
                ws.mkdir()
                target.mkdir()
                rc = self._readiness_fixture(root)
                input_bytes = b"\x00pre-existing input\r\n"
                (ws / ".input.bin").write_bytes(input_bytes)

                def on_turn(turn):
                    if turn == 1:
                        (ws / "calc.xlsx").write_bytes(broken)
                    else:
                        (ws / "calc.xlsx").write_bytes(partial if scenario == "readiness_failed" else valid)
                        if scenario == "input_changed":
                            (ws / ".input.bin").write_bytes(b"damaged")
                            (ws / ".new-file").write_bytes(b"junk")
                        if scenario == "readiness_failed":
                            (ws / ".readiness-fail").touch()

                _FakeACPClient.on_turn = on_turn
                _FakeACPClient.prompts_sent = []
                with (
                    patch.object(acp_driver, "find_copilot_exe", return_value="copilot"),
                    patch.object(acp_driver, "_resolve_helper_file", side_effect=lambda name: (
                        rc if name in ("readiness_check_v15a.py", "task_container_mcp_v5.py")
                        else resolve_helper(name)
                    )),
                    patch.object(acp_driver, "get_personal_token", return_value="tok"),
                    patch.object(acp_driver, "ACPClient", _FakeACPClient),
                    patch.object(acp_driver, "_docker_exec_in_task", side_effect=self._container_exec(target)),
                    patch.object(acp_driver, "DEFAULT_SNAPSHOT_DIR", str(root / "rollback")),
                ):
                    receipt = acp_driver.run_acp_episode(
                        task_container="tc", workdir=str(ws), turn1_prompt="Solve task",
                        mode="control" if scenario == "control" else "d_evg", model="m1",
                        wall_clock_cap_s=3600.0, out_receipt_path=root / "receipt.json",
                    )
                if scenario == "control":
                    self.assertFalse(receipt["turn2"]["executed"])
                    self.assertNotIn("d_evg", receipt)
                else:
                    self.assertTrue(receipt["turn2"]["executed"])
                    self.assertIn("#DIV/0!", _FakeACPClient.prompts_sent[1])
                    self.assertEqual(receipt["d_evg"]["before_findings_count"], 2)
                    self.assertEqual(receipt["d_evg"]["after_findings_count"],
                                     1 if scenario == "readiness_failed" else 0)
                    self.assertEqual(receipt["post_turn2"]["validated"], scenario == "accept")
                    self.assertEqual(receipt["post_turn2"]["rollback_applied"], scenario != "accept")
                    if scenario != "accept":
                        self.assertEqual(receipt["post_turn2"]["reason"],
                                         "pre_existing_input_changed" if scenario == "input_changed" else scenario)
                saved = (root / "receipt.json").read_text(encoding="utf-8")
                for private in ("PrivateSheet", "#DIV/0!", ".input.bin"):
                    self.assertNotIn(private, saved)
                self.assertEqual(
                    {p.name: p.read_bytes() for p in ws.iterdir()},
                    {".input.bin": input_bytes, "calc.xlsx": valid if scenario == "accept" else broken},
                )
                self.assertFalse((root / "rollback").exists())


if __name__ == "__main__":
    unittest.main()
