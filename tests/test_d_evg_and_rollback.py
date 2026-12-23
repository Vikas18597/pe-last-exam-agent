"""Unit and end-to-end tests for Wave 20 PR-3 (D-EVG + Byte-Exact Snapshot/Rollback).

Covers:
1. Default-OFF HARNESS_D_EVG config flag (exact PR-2 lowercase "true" convention).
2. ACP filesystem rollback & Stage-2 Session API (byte-exact restore,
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
from contextlib import contextmanager, nullcontext
from functools import partial
import hashlib
import inspect
import io
import json
import os
from pathlib import Path, PurePosixPath
import shlex
import struct
import subprocess
import sys
import tempfile
import tracemalloc
import unittest
from typing import Any
from unittest.mock import Mock, patch
import warnings
import zipfile
import zlib

import serve

from harness import VENDOR_DIR  # noqa: F401
from harness import d_evg
from harness import pre_exit_gate
from harness import snapshot as snapshot_helpers
from harness.agent import make_handler
from harness.config import Settings
from harness.gate_bridge import PreExitGateBridge
from harness.snapshot import (
    rollback_via_session,
    session_inputs_unchanged,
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
                "Sheet1",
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


def _deny_edited_file_read(name, edited_size):
    real_open = os.open

    def open_file(path, flags, mode=0o777, *, dir_fd=None):
        if (os.path.basename(path) == name and not flags & (os.O_WRONLY | os.O_RDWR)
                and os.stat(path, dir_fd=dir_fd, follow_symlinks=False).st_size == edited_size):
            raise PermissionError(path)
        return real_open(path, flags, mode, dir_fd=dir_fd)

    return open_file


@contextmanager
def _enforce_directory_permissions():
    import os
    from contextlib import ExitStack
    from pathlib import Path
    from unittest.mock import patch

    real_open, real_chmod = os.open, os.chmod

    def open_path(path, flags, *args, dir_fd=None):
        if flags & os.O_DIRECTORY and Path(path).name in ("blocked", "sealed"):
            if os.stat(path, dir_fd=dir_fd).st_mode & 0o500 != 0o500:
                raise PermissionError(path)
        return real_open(path, flags, *args, dir_fd=dir_fd)

    def chmod(path, mode, **kwargs):
        if Path(path).name in ("sealed", "sealed-parent"):
            raise PermissionError(path)
        return real_chmod(path, mode, **kwargs)

    def check_write(operation):
        def mutate(path, *args, dir_fd=None, **kwargs):
            if dir_fd is not None and os.fstat(dir_fd).st_mode & 0o300 != 0o300:
                raise PermissionError(path)
            return operation(path, *args, dir_fd=dir_fd, **kwargs)
        return mutate

    with ExitStack() as stack:
        for name, operation in (("open", open_path), ("chmod", chmod),
                                ("mkdir", check_write(os.mkdir)), ("unlink", check_write(os.unlink))):
            stack.enter_context(patch.object(os, name, operation))
        yield


def _run_gate_command_in_workspace(
    cmd: str, cwd: Path, workdir: str = "/app", *, deny_read=None, deny_chmod=False,
    enforce_modes=False,
) -> dict[str, Any]:
    """Execute read-only gate probe/chunk command mapping `/app` -> `cwd` and `/workspace` -> absent dir."""
    argv = shlex.split(cmd.split(" && ", 1)[1])
    request = json.loads(argv[-1])
    workdir = PurePosixPath(workdir).as_posix()
    resolved_cwd = cwd.resolve()
    absent_roots = {
        root: resolved_cwd.parent / f"__absent_{root.strip('/')}__"
        for root in pre_exit_gate.DEFAULT_ROOTS
        if root != workdir
    }

    def local(path: str) -> str:
        if path.rstrip("/") == workdir:
            return str(resolved_cwd)
        if path.startswith(workdir + "/"):
            return str(resolved_cwd / path[len(workdir) + 1:])
        for root, mapped in absent_roots.items():
            if path == root:
                return str(mapped)
            if path.startswith(root + "/"):
                return str(mapped / path[len(root) + 1:])
        raise AssertionError(f"Unexpected container path: {path}")

    is_metadata = "roots" in request
    if is_metadata:
        remote_roots = {local(path): path for path in request["roots"]}
        request["roots"] = [local(path) for path in request["roots"]]
        request["cited"] = [local(path) for path in request["cited"]]
    elif "path" in request:
        request["path"] = local(request["path"])
        if "root" in request:
            request["root"] = local(request["root"])
    else:
        paths = {local(path): path for path in request["entries"]}
        request["entries"] = {mapped: request["entries"][original]
                              for mapped, original in paths.items()}
        request["workspace_roots"] = [local(path) for path in request["workspace_roots"]]

    runner = """
import os, stat, sys
run_mode = sys.argv.pop(1)
def audit(event, args):
    if run_mode == "deny_chmod" and event == "os.chmod":
        target = args[0]
        dir_fd = args[2] if len(args) > 2 else None
        st = (
            os.fstat(target)
            if isinstance(target, int)
            else os.stat(
                target,
                follow_symlinks=False,
                **({"dir_fd": dir_fd} if isinstance(dir_fd, int) and dir_fd >= 0 else {}),
            )
        )
        if stat.S_ISDIR(st.st_mode):
            raise RuntimeError("chmod denied by test fixture")
    if run_mode == "readonly" and event == "open":
        path, open_mode, flags = args
        if (open_mode and any(c in open_mode for c in "wax+")) or flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND):
            raise RuntimeError("gate attempted a filesystem write")
    if run_mode == "readonly" and event in ("os.chmod", "os.mkdir", "os.remove", "os.rename", "os.rmdir", "os.system", "subprocess.Popen"):
        raise RuntimeError("gate attempted a mutating operation")
if run_mode in ("readonly", "deny_chmod"):
    sys.addaudithook(audit)
import json
program, request = json.load(sys.stdin)
sys.argv.append(request)
exec(compile(program, "<container-probe>", "exec"))
"""
    program = argv[-2]
    if deny_read is not None:
        program = (
            "import os\n" + inspect.getsource(_deny_edited_file_read)
            + f"\nos.open = _deny_edited_file_read(*{deny_read!r})\n" + program
        )
    if enforce_modes:
        program = (
            "from contextlib import contextmanager\n"
            + inspect.getsource(_enforce_directory_permissions)
            + "\nwith _enforce_directory_permissions():\n"
            + "\n".join(f"    {line}" for line in program.splitlines())
        )
    proc = subprocess.run(
        [sys.executable, "-I", "-B", "-c", runner,
         "deny_chmod" if deny_chmod else "mutating" if request.get("rollback") or request.get("op") in (
             "directory_mode", "mkdir", "prepare_root", "unlink", "write", "finish",
             "discard", "restore_link",
         )
         else "readonly"],
        input=json.dumps([program, json.dumps(request)]).encode("utf-8"),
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
                return workdir if not relative.parts else f"{workdir}/{relative.as_posix()}"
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
                [info[0], info[1], remote(info[2]), *info[3:]]
                if info is not None
                else None
            )
            mapped_entries.append([kind, remote_roots[fp] if fp in remote_roots else remote(fp), mapped_info])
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
    """MockEvaluator backed by a real temporary directory."""

    def __init__(self, workspace: Path, workdir: str = "/app"):
        super().__init__(workdir=workdir)
        self.workspace = workspace.resolve()
        self.workspace_root = PurePosixPath(workdir).as_posix()

    def _map_path(self, path: str) -> Path:
        if path == self.workspace_root:
            return self.workspace
        if path.startswith(self.workspace_root + "/"):
            return self.workspace / path[len(self.workspace_root) + 1:]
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
            res = _run_gate_command_in_workspace(cmd, self.workspace, self.workspace_root)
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


class _DiskSession:
    workdir = "/app"

    def __init__(self, workspace: Path):
        self.workspace = workspace

    async def exec(self, command: str, timeout_sec: int = 30) -> dict[str, Any]:
        return _run_gate_command_in_workspace(command, self.workspace, self.workdir)

    async def read_file(self, path: str) -> bytes:
        return self.workspace.joinpath(*PurePosixPath(path).relative_to(self.workdir).parts).read_bytes()


class _PermissionSession(_DiskSession):
    async def exec(self, command, timeout_sec=30):
        return _run_gate_command_in_workspace(
            command, self.workspace, self.workdir, enforce_modes=True,
        )


class SnapshotSessionTests(unittest.IsolatedAsyncioTestCase):
    async def test_cited_hidden_input_is_not_a_deliverable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".inputs").mkdir()
            source = root / ".inputs" / "assumptions.csv"
            source.write_bytes(b"a,b\n1,2\n")
            bridge, session = PreExitGateBridge(), _DiskSession(root)
            initial = await bridge.snapshot(session, strict=True)
            local_initial = d_evg.snapshot_workspace([str(root)])
            for content in (b"a,b\n1,2\n", b"a,b\n99,98\n"):
                source.write_bytes(content)
                remote = await bridge.inspect_d_evg(session, initial, "Used `/app/.inputs/assumptions.csv`.")
                local = d_evg.inspect_deliverables_extended([str(root)], local_initial, f"Used `{source}`.")
                alias = d_evg.inspect_deliverables_extended(
                    [str(root)], local_initial, f"Used `{source.parent}{os.sep}.{os.sep}{source.name}`.",
                )
                for report in (remote, local, alias):
                    self.assertEqual(report["checked_files"], [])
                    self.assertEqual(report["findings"], [
                        "MISSING_OR_EMPTY: no newly created or modified deliverable files found",
                    ])

    @unittest.skipUnless(os.name == "posix", "requires POSIX directory modes")
    async def test_directory_mode_changes_reject_and_roll_back(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            empty, blocked = root / "empty", root / "blocked"
            empty.mkdir(mode=0o750)
            blocked.mkdir(mode=0o751)
            readonly = root / "readonly"
            readonly.mkdir()
            removed = readonly / "removed"
            removed.mkdir()
            readonly.chmod(0o555)
            (blocked / "data.bin").write_bytes(b"original")
            session, bridge = _PermissionSession(root), PreExitGateBridge()
            pre = await bridge.list_workspace_files(session)
            snap = await snapshot_via_session(session, allowed_roots=["/app"])
            original_modes = [path.stat().st_mode for path in (empty, blocked)]
            try:
                empty.chmod(0)
                self.assertFalse(await session_inputs_unchanged(session, snap, []))
                (blocked / "data.bin").write_bytes(b"changed")
                (blocked / "junk").write_bytes(b"new")
                blocked.chmod(0)
                readonly.chmod(0o700)
                removed.rmdir()
                readonly.chmod(0o555)
                result = await rollback_via_session(session, snap, allowed_roots=["/app"])
                self.assertTrue(result["rollback_complete"], result)
                self.assertEqual(await bridge.list_workspace_files(session), pre)
                self.assertEqual([path.stat().st_mode for path in (empty, blocked)], original_modes)
                self.assertEqual((blocked / "data.bin").read_bytes(), b"original")
                self.assertFalse((blocked / "junk").exists())
            finally:
                blocked.chmod(0o700)
                empty.chmod(0o700)
                readonly.chmod(0o700)

    @unittest.skipUnless(os.name == "posix", "requires POSIX directory modes")
    async def test_unrestorable_directory_does_not_block_sibling_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sealed = root / "sealed"
            sealed.mkdir(mode=0o700)
            sealed_parent = root / "sealed-parent"
            sealed_parent.mkdir(mode=0o700)
            report = root / "report.bin"
            report.write_bytes(b"before")
            session = _PermissionSession(root)
            snap = await snapshot_via_session(session, allowed_roots=["/app"])
            try:
                sealed.chmod(0)
                (sealed_parent / "junk").touch()
                sealed_parent.chmod(0o555)
                report.write_bytes(b"after")
                junk = root / "junk"
                junk.touch()
                result = await rollback_via_session(session, snap, allowed_roots=["/app"])
                self.assertFalse(result["rollback_complete"], result)
                self.assertIn("/app/sealed", result["failures"])
                self.assertIn("/app/sealed-parent/junk", result["failures"])
                self.assertFalse(junk.exists())
                self.assertEqual(report.read_bytes(), b"before")
            finally:
                sealed.chmod(0o700)
                sealed_parent.chmod(0o700)

    async def test_rollback_replaces_unreadable_deliverable(self) -> None:
        edited = b"unreadable"

        class PermissionSession(_DiskSession):
            async def exec(self, command, timeout_sec=30):
                return _run_gate_command_in_workspace(
                    command, self.workspace, self.workdir, deny_read=("report.xlsx", len(edited)),
                )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "report.xlsx"
            original = _div0_xlsx_bytes()
            path.write_bytes(original)
            mode = path.stat().st_mode
            session = PermissionSession(root)
            snap = await snapshot_via_session(session, allowed_roots=["/app"])
            path.write_bytes(edited)
            if os.name != "nt":
                path.chmod(0)
            self.assertFalse(await snapshot_helpers.session_inputs_unchanged(session, snap, []))
            result = await rollback_via_session(
                session, snap, allowed_roots=["/app"],
            )
            self.assertTrue(result["rollback_complete"], result)
            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(path.stat().st_mode, mode)

    async def test_session_rollback_hashes_cover_the_final_generation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first, second = root / "a.bin", root / "b.bin"
            for path in (first, second):
                path.write_bytes(b"before")
            session = _DiskSession(root)
            snap = await snapshot_via_session(session, allowed_roots=["/app"])
            for path in (first, second):
                path.write_bytes(b"repair")
            execute = session.exec

            async def export_during_second_restore(command, timeout_sec=30):
                response = await execute(command, timeout_sec)
                request = json.loads(shlex.split(command)[-1])
                if request.get("op") == "finish" and request["path"] == "/app/b.bin":
                    self.assertEqual(first.read_bytes(), b"before")
                    first.write_bytes(b"export")
                return response

            with patch.object(session, "exec", side_effect=export_during_second_restore):
                result = await rollback_via_session(session, snap, allowed_roots=["/app"])
            self.assertEqual(second.read_bytes(), b"before")
            self.assertEqual(first.read_bytes(), b"export")
            self.assertFalse(result["rollback_complete"], result)
            self.assertFalse(result["all_hashes_verified"], result)

    async def test_rollback_preserves_unchanged_inode_and_restores_link_and_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            link, stable, modified = (root / name for name in ("input-link", "stable", "modified"))
            stable.write_bytes(b"untouched")
            modified.write_bytes(b"original")
            modified.chmod(0o755)
            try:
                link.symlink_to("stable")
            except OSError as exc:
                self.skipTest(str(exc))
            stable_inode, original_mode = stable.stat().st_ino, modified.stat().st_mode
            session, bridge = _DiskSession(root), PreExitGateBridge()
            before = await bridge.list_workspace_files(session)
            snap = await snapshot_via_session(session, allowed_roots=["/app"])
            self.assertTrue(snap["ok"])
            link.unlink()
            link.symlink_to("modified")
            modified.write_bytes(b"changed")
            modified.chmod(0o600)
            result = await rollback_via_session(
                session, snap, allowed_roots=["/app"],
            )
            self.assertTrue(result["rollback_complete"], result)
            self.assertEqual(await bridge.list_workspace_files(session), before)
            self.assertEqual(os.readlink(link), "stable")
            self.assertEqual(stable.stat().st_ino, stable_inode)
            self.assertEqual(modified.stat().st_mode, original_mode)
            self.assertEqual(modified.read_bytes(), b"original")

    async def test_archive_read_limit_keeps_verified_sibling_findings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            broken = _div0_xlsx_bytes()
            limit = len(broken)
            (root / "oversized.zip").write_bytes(b"x" * (limit + 1))
            (root / "broken.xlsx").write_bytes(broken)
            with patch.object(d_evg, "MAX_XLSX_BYTES", limit):
                stage2 = await PreExitGateBridge().inspect_d_evg(_DiskSession(root), {}, "")
                local = d_evg.inspect_deliverables_extended([str(root)], {})
            for result in (stage2, local):
                self.assertIsNone(result["gate_error"])
                self.assertTrue(result["inspection_incomplete"])
                self.assertEqual([f.split(":")[0] for f in result["findings"]],
                                 ["UNVERIFIED_WORKBOOK_INPUT", "XLSX_DEFECT"])
                self.assertEqual([f.split(":")[0] for f in result["repair_findings"]], ["XLSX_DEFECT"])

    async def test_archive_budget_uses_same_sibling_order_in_both_runtimes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name, workbook in (("z", _valid_xlsx_bytes()), ("a", _div0_xlsx_bytes())):
                (root / name).mkdir()
                with zipfile.ZipFile(root / name / "report.zip", "w") as archive:
                    archive.writestr("report.xlsx", workbook)
            budget = max(path.stat().st_size for path in root.glob("*/*.zip"))
            walk = os.walk

            def reverse_walk(*args, **kwargs):
                for directory, dirs, files in walk(*args, **kwargs):
                    dirs.sort(reverse=True)
                    yield directory, dirs, files

            with patch.object(d_evg, "MAX_WORKSPACE_READ_BYTES", budget):
                stage2 = await PreExitGateBridge().inspect_d_evg(_DiskSession(root), {}, "")
                with patch.object(os, "walk", reverse_walk):
                    local = d_evg.inspect_deliverables_extended([str(root)], {})
            for result, expected_archive in (
                (stage2, "/app/a/report.zip"), (local, str(root / "a" / "report.zip")),
            ):
                self.assertIsNone(result["gate_error"])
                self.assertEqual(set(result["archive_members"]), {expected_archive})
                self.assertEqual([f.split(":")[0] for f in result["findings"]],
                                 ["UNVERIFIED_WORKBOOK_INPUT", "XLSX_DEFECT"])

    async def test_cited_inputs_share_the_changed_deliverable_read_budget(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            def write_archive(name, workbook):
                with zipfile.ZipFile(root / name, "w") as archive:
                    archive.writestr("report.xlsx", workbook)

            write_archive("a.zip", _div0_xlsx_bytes())
            write_archive("b.zip", _valid_xlsx_bytes())
            bridge, session = PreExitGateBridge(), _DiskSession(root)
            stage2_snapshot = await bridge.snapshot(session, strict=True)
            local_snapshot = d_evg.snapshot_workspace([str(root)])
            write_archive("z.zip", _div0_xlsx_bytes())

            def reply(folder):
                return " ".join(f"`{folder / name}::report.xlsx`" for name in ("b.zip", "a.zip"))

            with patch.object(d_evg, "MAX_WORKSPACE_READ_BYTES", (root / "a.zip").stat().st_size):
                stage2 = await bridge.inspect_d_evg(session, stage2_snapshot, reply(PurePosixPath("/app")))
                local = d_evg.inspect_deliverables_extended([str(root)], local_snapshot, reply(root))
            for result, folder in ((stage2, PurePosixPath("/app")), (local, root)):
                self.assertEqual(list(result["archive_members"]), [str(folder / "a.zip")])
                self.assertEqual(result["checked_files"], [str(folder / "z.zip")])
                self.assertEqual(len(result["repair_findings"]), 1)
                self.assertIn(f"{folder / 'a.zip'}::report.xlsx", result["repair_findings"][0])
                self.assertEqual(result["total_findings"], 4)

    async def test_unverified_structured_file_preserves_actionable_sibling(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            session, bridge = _DiskSession(root), PreExitGateBridge()
            workbook = root / "calc.xlsx"
            workbook.write_bytes(_div0_xlsx_bytes())
            with (root / "results.csv").open("wb") as csv_file:
                csv_file.truncate(9 * 1024 * 1024)
            stage2 = await bridge.inspect_d_evg(session, {}, "")
            local = d_evg.inspect_deliverables_extended([str(root)], {})
            workbook.write_bytes(_valid_xlsx_bytes())
            stage2_after = await bridge.inspect_d_evg(session, {}, "")
            local_after = d_evg.inspect_deliverables_extended([str(root)], {})

            for before, after in ((stage2, stage2_after), (local, local_after)):
                self.assertIsNone(before["gate_error"])
                self.assertTrue(before["inspection_incomplete"])
                self.assertEqual(before["total_findings"], 2)
                self.assertEqual(len(before["repair_findings"]), 1)
                self.assertIn("#DIV/0!", before["repair_findings"][0])
                self.assertEqual(after["total_findings"], 1)
                self.assertTrue(after["findings"][0].startswith("UNVERIFIED_STRUCTURED_INPUT:"))
                self.assertEqual(after["repair_findings"], [])
                self.assertEqual(d_evg.compare_repair_outcome(before, after)["reason"],
                                 "post_repair_inspection_incomplete")

    async def test_bounded_defect_verdict_keeps_sibling_workbook_finding(self) -> None:
        rows = 300_000
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with zipfile.ZipFile(root / "bundle.zip", "w") as archive:
                archive.writestr("a" * 2048 + ".csv", "pressure\n" + "NaN\n" * rows)
                archive.writestr("calc.xlsx", _div0_xlsx_bytes())
            result = await PreExitGateBridge().inspect_d_evg(_DiskSession(root), {}, "")
            self.assertIsNone(result["gate_error"])
            self.assertEqual(result["total_findings"], rows + 1)
            self.assertTrue(result["inspection_incomplete"])
            self.assertLess(len(json.dumps(result).encode("utf-8")), 1024 * 1024)
            self.assertIn("UNVERIFIED_DEFECT_IDENTITIES: /app/bundle.zip (identity limit exceeded)",
                          result["findings"])
            self.assertTrue(any("::calc.xlsx" in finding and "#DIV/0!" in finding
                                for finding in result["repair_findings"]))

    async def test_aliased_stage2_root_preserves_missing_summary_citation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "present.txt").write_bytes(b"finished")
            session = _DiskSession(root)
            session.workdir = "/custom/."
            result = await PreExitGateBridge().inspect_d_evg(
                session, {}, "See `/custom/missing.xlsx`.",
            )
            self.assertIsNone(result["gate_error"])
            self.assertEqual(result["findings"], ["MISSING_OR_EMPTY: /custom/missing.xlsx"])

    async def test_stage2_file_read_failure_preserves_verified_siblings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "calc.xlsx").write_bytes(_div0_xlsx_bytes())
            (root / "results.csv").write_text("a,b\n1,2\n", encoding="utf-8")
            session, bridge = _DiskSession(root), PreExitGateBridge()
            original = bridge._read_file_bounded

            async def fail_one_file(session, path, *args, **kwargs):
                if path.endswith("results.csv"):
                    raise OSError("read failed")
                return await original(session, path, *args, **kwargs)

            with patch.object(bridge, "_read_file_bounded", side_effect=fail_one_file):
                result = await bridge.inspect_d_evg(session, {}, "")
            self.assertIsNone(result["gate_error"])
            self.assertTrue(result["inspection_incomplete"])
            self.assertTrue(any(f.startswith("UNVERIFIED_STRUCTURED_INPUT:") for f in result["findings"]))
            self.assertTrue(any("#DIV/0!" in f for f in result["findings"]))

    async def test_restored_read_coverage_is_not_repair_progress(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "calc.xlsx").write_bytes(_div0_xlsx_bytes())
            (root / "results.csv").write_text("a,b\n1,2\n", encoding="utf-8")
            session, bridge = _DiskSession(root), PreExitGateBridge()
            original = bridge._read_file_bounded

            async def fail_stage2(session, path, *args, **kwargs):
                if path.endswith("results.csv"):
                    raise OSError("read failed")
                return await original(session, path, *args, **kwargs)

            read_local = snapshot_helpers._read_regular_bounded

            def fail_local(leaf, *args, **kwargs):
                if Path(leaf).name == "results.csv":
                    raise OSError("read failed")
                return read_local(leaf, *args, **kwargs)

            with patch.object(bridge, "_read_file_bounded", side_effect=fail_stage2):
                stage2 = await bridge.inspect_d_evg(session, {}, "")
            with patch.object(snapshot_helpers, "_read_regular_bounded", side_effect=fail_local):
                local = d_evg.inspect_deliverables_extended([str(root)], {})
            stage2_after = await bridge.inspect_d_evg(session, {}, "")
            local_after = d_evg.inspect_deliverables_extended([str(root)], {})
            for before, after in ((stage2, stage2_after), (local, local_after)):
                self.assertTrue(before["inspection_incomplete"])
                self.assertFalse(after["inspection_incomplete"])
                self.assertEqual(d_evg.compare_repair_outcome(before, after)["reason"], "zero_progress")

    async def test_explicit_archive_citation_checks_the_named_member(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with zipfile.ZipFile(root / "Final Bundle.zip", "w") as archive:
                archive.writestr("Final Report.xlsx", _valid_xlsx_bytes())
            bridge, session = PreExitGateBridge(), _DiskSession(root)
            session.workdir = "/work"
            snapshot = await bridge.snapshot(session, strict=True)
            reply = "Included `/work/Final Bundle.zip::Final Report.xlsx`."
            before = await bridge.inspect_d_evg(session, snapshot, reply)
            self.assertEqual(before["checked_files"], [])
            self.assertEqual(before["repair_findings"], [
                "MISSING_OR_EMPTY: no newly created or modified deliverable files found",
            ])
            (root / "out.xlsx").write_bytes(_valid_xlsx_bytes())
            self.assertEqual((await bridge.inspect_d_evg(session, snapshot, reply))["findings"], [])
            for quote in ("`", "'", '"'):
                with self.subTest(quote=quote):
                    direct = "/work/Missing Report.xlsx"
                    member = "/work/Final Bundle.zip::Missing Report.xlsx"
                    after = await bridge.inspect_d_evg(
                        session, snapshot, f"Included {quote}{direct}{quote}, {quote}{member}{quote}"
                                           f" and {quote}/outside/Ignored Report.xlsx{quote}.",
                    )
                    self.assertEqual(after["findings"],
                                     sorted(f"MISSING_OR_EMPTY: {path}" for path in (direct, member)))
                    self.assertEqual(after["absent_citations"], [direct])
                    self.assertIn("/work/Final Bundle.zip", after["file_sizes"])
                    self.assertNotIn("/work/Final Bundle.zip", after["checked_files"])
            dotted = "Included `/work/Final Bundle.zip::Final Report.xlsx.`"
            self.assertEqual((await bridge.inspect_d_evg(session, snapshot, dotted))["findings"],
                             ["MISSING_OR_EMPTY: /work/Final Bundle.zip::Final Report.xlsx."])

    def test_d_evg_citations_require_roots_and_canonicalize_lexical_aliases(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            canonical = str(root / "calc.xlsx")
            separator = "\\" if "\\" in str(root) else "/"
            for roots in (None, []):
                with self.subTest(roots=roots), self.assertRaises(ValueError):
                    d_evg._citations(f"See `{canonical}`.", roots)
            aliases = (
                f"See `{root}{separator}./calc.xlsx` and `{root}{separator}{separator}calc.xlsx`.",
                f"See `{root}{separator}{separator}./calc.xlsx`.",
            )
            for reply in aliases:
                self.assertEqual(d_evg._citations(reply, [str(root)]), {(canonical, "")})
            self.assertEqual(
                d_evg._citations(f"See `{root}{separator}..{separator}calc.xlsx`.", [str(root)]),
                set(),
            )

    async def test_lexical_citation_aliases_bind_across_repair_turns(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bridge, session = PreExitGateBridge(), _DiskSession(root)
            initial = await bridge.snapshot(session, strict=True)
            path = root / "calc.xlsx"
            path.write_bytes(_div0_xlsx_bytes())
            before = await bridge.inspect_d_evg(
                session, initial, "Turn 1 cites `/app/./calc.xlsx`.",
            )
            self.assertEqual(before["checked_files"], ["/app/calc.xlsx"])
            path.write_bytes(_valid_xlsx_bytes())
            after = await bridge.inspect_d_evg(
                session, initial, "Turn 2 cites `/app//calc.xlsx`.",
            )
            verdict = d_evg.compare_repair_outcome(before, after)
            self.assertTrue(verdict["accepted"], verdict)
            self.assertEqual(verdict["missing_deliverables"], [])

    async def test_legacy_citation_extraction_does_not_parse_archive_members(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bridge, session = PreExitGateBridge(), _DiskSession(root)
            initial = await bridge.snapshot(session)
            with zipfile.ZipFile(root / "Bundle.zip", "w") as archive:
                archive.writestr("Existing.xlsx", _valid_xlsx_bytes())
            accepted, findings, _, _ = await bridge.inspect(
                session, initial, "Included `/app/Bundle.zip::Missing.xlsx`.", gate_turns_used=0,
            )
            self.assertTrue(accepted)
            self.assertEqual(findings, [])

    @unittest.skipUnless(os.name == "posix", "requires POSIX colon filenames")
    async def test_quoted_colon_citations_resolve_in_both_runtimes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bridge, session = PreExitGateBridge(), _DiskSession(root)
            bundle = "run-14:30.ZIP"
            direct = "run-14:30.csv"
            member = "results:checked.csv"
            with zipfile.ZipFile(root / bundle, "w") as archive:
                archive.writestr("other.csv", "a,b\n1,2\n")
            initial = await bridge.snapshot(session, strict=True)
            local_initial = d_evg.snapshot_workspace([str(root)])
            (root / "out.xlsx").write_bytes(_valid_xlsx_bytes())
            for created in (False, True):
                if created:
                    (root / direct).write_bytes(b"a,b\n1,2\n")
                    with zipfile.ZipFile(root / bundle, "a") as archive:
                        archive.writestr(member, "a,b\n1,2\n")
                for quote in ("`", "'", '"'):
                    for prefix in ("/app", str(root)):
                        reply = f"See {quote}{prefix}/{direct}{quote} and {quote}{prefix}/{bundle}::{member}{quote}."
                        if prefix == "/app":
                            result = await bridge.inspect_d_evg(session, initial, reply)
                        else:
                            result = d_evg.inspect_deliverables_extended([str(root)], local_initial, reply)
                        self.assertEqual(result["findings"], [] if created else [
                            f"MISSING_OR_EMPTY: {prefix}/{bundle}::{member}",
                            f"MISSING_OR_EMPTY: {prefix}/{direct}",
                        ])

    async def test_citation_into_unchanged_empty_archive_is_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "bundle.zip").write_bytes(b"")
            bridge, session = PreExitGateBridge(), _DiskSession(root)
            snapshot = await bridge.snapshot(session, strict=True)
            result = await bridge.inspect_d_evg(
                session, snapshot, "Included /app/bundle.zip::report.xlsx",
            )
            self.assertEqual(result["findings"], [
                "MISSING_OR_EMPTY: /app/bundle.zip::report.xlsx",
                "MISSING_OR_EMPTY: no newly created or modified deliverable files found",
            ])

    async def test_citations_distinguish_empty_files_and_unverified_archives(self) -> None:
        for scenario in ("empty", "over_budget", "invalid_archive"):
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                name = "blank.xlsx" if scenario == "empty" else "bundle.zip"
                artifact = root / name
                with artifact.open("wb") as stream:
                    if scenario == "over_budget":
                        stream.truncate(65 * 1024 * 1024)
                    elif scenario == "invalid_archive":
                        stream.write(b"not a ZIP package")
                if scenario == "over_budget":
                    with zipfile.ZipFile(artifact, "a") as archive:
                        archive.writestr("report.xlsx", _valid_xlsx_bytes())
                bridge, session = PreExitGateBridge(), _DiskSession(root)
                stage2_snapshot = await bridge.snapshot(session, strict=True)
                local_snapshot = d_evg.snapshot_workspace([str(root)])
                (root / "valid.xlsx").write_bytes(_valid_xlsx_bytes())
                member = "" if scenario == "empty" else "report.xlsx"
                citation = f"/app/{name}" + (f"::{member}" if member else "")
                reply = f"Included `{citation}`."
                stage2 = await bridge.inspect_d_evg(session, stage2_snapshot, reply)
                local_citation = str(artifact) + (f"::{member}" if member else "")
                local = d_evg.inspect_deliverables_extended(
                    [str(root)], local_snapshot, f"Included `{local_citation}`.",
                )
                for result in (stage2, local):
                    self.assertIsNone(result["gate_error"])
                    if scenario == "empty":
                        self.assertEqual(len(result["repair_findings"]), 1)
                        self.assertTrue(result["repair_findings"][0].startswith("MISSING_OR_EMPTY:"))
                        self.assertFalse(result["inspection_incomplete"])
                    else:
                        self.assertTrue(result["inspection_incomplete"])
                        self.assertFalse(any(f.startswith("MISSING_OR_EMPTY:") for f in result["findings"]))
                        self.assertTrue(any(f.startswith("UNVERIFIED_ZIP_CITATION:") for f in result["findings"]))
                        if scenario == "over_budget":
                            self.assertEqual(result["repair_findings"], [])

    async def test_initial_template_order_matches_global_lexical_order(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "a").mkdir()
            (root / "template.json").write_text('{"a":1,"b":2}', encoding="utf-8")
            (root / "a" / "template.json").write_text('{"a":1,"b":2,"c":3}', encoding="utf-8")
            bridge, session = PreExitGateBridge(), _DiskSession(root)
            stage2 = await bridge.snapshot(session, strict=True)
            local = d_evg.snapshot_workspace([str(root)])
            self.assertEqual(stage2["templates"], local["templates"])
            self.assertEqual(stage2["templates"]["json"]["template.json"]["keys"], ["a", "b"])
            legacy = await bridge.snapshot(session)
            self.assertEqual(legacy["templates"]["json"]["template.json"]["keys"], ["a", "b", "c"])


    async def test_request_deadline_prevents_worker_dispatch_after_encoding(self) -> None:
        bridge = PreExitGateBridge()
        loop = asyncio.get_running_loop()
        clock = loop.time()
        path = "/app/data.json"
        encode = base64.b64encode

        def encode_after_deadline(raw):
            nonlocal clock
            clock += 2
            return encode(raw)

        with (
            patch.object(loop, "time", side_effect=lambda: clock),
            patch.object(bridge, "_collect_metadata", return_value=([path], {path: [2, 0, path, True]})),
            patch.object(bridge, "_read_file_bounded", return_value=b"{}"),
            patch.object(base64, "b64encode", side_effect=encode_after_deadline),
            patch.object(bridge, "_run_worker") as worker,
        ):
            receipt = await bridge.inspect_d_evg(Mock(workdir="/app"), {}, "", deadline=clock + 1)
        self.assertEqual(receipt["gate_error"], "inspection_failed")
        worker.assert_not_called()

    async def test_worker_deadline_covers_serialization_and_startup(self) -> None:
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

        with patch.object(asyncio, "create_subprocess_exec", side_effect=slow_start) as spawn:
            with self.assertRaises(TimeoutError):
                await bridge._run_worker(session, {}, loop.time() + 0.1, 0.1)
        spawn.assert_awaited_once()

    async def test_cleanup_dispatches_long_link_batches_without_targets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            session = _DiskSession(root)
            bridge = PreExitGateBridge()
            before = await bridge.list_workspace_files(session, roots=["/app"])
            snap = await snapshot_via_session(session, allowed_roots=["/app"])
            for index in range(30):
                try:
                    (root / f"link-{index}").symlink_to("x" * 2000)
                except (OSError, ValueError) as exc:
                    self.skipTest(str(exc))
            dispatched = Mock()
            with patch.object(snapshot_helpers, "RELAY_MAX_ARG_BYTES", 1):
                rejected = await rollback_via_session(
                    session, snap, allowed_roots=["/app"], on_mutation=dispatched,
                )
            self.assertFalse(rejected["rollback_complete"])
            dispatched.assert_not_called()
            result = await rollback_via_session(
                session, snap, allowed_roots=["/app"], on_mutation=dispatched,
            )
            self.assertTrue(result["rollback_complete"], result)
            self.assertTrue(root.is_dir())
            self.assertEqual(list(root.iterdir()), [])
            self.assertEqual(await bridge.list_workspace_files(session, roots=["/app"]), before)

    async def test_snapshot_stops_mid_capture_at_shared_deadline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "data").write_bytes(b"x" * 60_000)
            session = _DiskSession(root)
            loop = asyncio.get_running_loop()
            clock = loop.time()
            command = session.exec

            async def read_chunk(cmd, *, timeout_sec):
                nonlocal clock
                self.assertEqual(timeout_sec, 4)
                result = await command(cmd, timeout_sec=timeout_sec)
                if json.loads(shlex.split(cmd)[-1]).get("op") == "read":
                    clock += 4
                return result

            with patch.object(loop, "time", side_effect=lambda: clock), patch.object(
                session, "exec", side_effect=read_chunk,
            ) as rpc:
                snap = await snapshot_via_session(
                    session, allowed_roots=["/app"], deadline=clock + 4,
                )
            self.assertFalse(snap["ok"])
            self.assertEqual(rpc.await_count, 2)

    async def test_rollback_restores_both_directory_shapes_and_exact_bytes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            session = _DiskSession(root)
            bridge = PreExitGateBridge()
            original = bytes(range(256)) * 200
            (root / "input" / "empty").mkdir(parents=True)
            (root / "input" / "data").write_bytes(original)
            (root / "output").write_bytes(b"")
            before = await bridge.list_workspace_files(session)
            self.assertEqual({name: entry.partition(":")[0] for name, entry in before.items()},
                             {"/app": "directory", "/app/input": "directory",
                              "/app/input/empty": "directory", "/app/input/data": "file",
                              "/app/output": "file"})
            snap = await snapshot_via_session(session, allowed_roots=["/app"])
            self.assertTrue(snap["ok"])
            (root / "input" / "data").unlink()
            (root / "input" / "empty").rmdir()
            (root / "input").rmdir()
            (root / "input").write_bytes(b"bad")
            (root / "output").unlink()
            (root / "output" / "new").mkdir(parents=True)
            (root / "output" / "new" / "junk").write_bytes(b"bad")
            result = await rollback_via_session(
                session, snap, allowed_roots=["/app"],
            )
            self.assertTrue(result["rollback_complete"], result)
            self.assertEqual(await bridge.list_workspace_files(session), before)
            self.assertEqual((root / "input" / "data").read_bytes(), original)
            self.assertEqual((root / "output").read_bytes(), b"")

    async def test_snapshot_fails_closed_on_missing_file_limit_or_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "data").write_bytes(b"0123456789")
            session = _DiskSession(root)
            for scope, bound in (("/app", 9), ("/workspace", 10), ("/app/../outside", 10)):
                with self.subTest(scope=scope):
                    snap = await snapshot_via_session(
                        session, max_file_bytes=bound, allowed_roots=[scope],
                    )
                    self.assertFalse(snap["ok"])

    async def test_rollback_reinventories_and_restores_linked_parent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root, outside = base / "task", base / "outside"
            (root / "input").mkdir(parents=True)
            outside.mkdir()
            (root / "input" / "data").write_bytes(b"original")
            (outside / "data").write_bytes(b"protected")
            session = _DiskSession(root)
            snap = await snapshot_via_session(session, allowed_roots=["/app"])
            recovered = await rollback_via_session(
                session, snap, allowed_roots=["/app"],
            )
            self.assertTrue(recovered["rollback_complete"], recovered)
            self.assertEqual((root / "input" / "data").read_bytes(), b"original")
            (root / "input" / "data").unlink()
            (root / "input").rmdir()
            try:
                (root / "input").symlink_to(outside, target_is_directory=True)
            except OSError as exc:
                self.skipTest(str(exc))
            result = await rollback_via_session(session, snap, allowed_roots=["/app"])
            self.assertTrue(result["rollback_complete"], result)
            self.assertEqual((root / "input" / "data").read_bytes(), b"original")
            self.assertEqual((outside / "data").read_bytes(), b"protected")

    async def test_paged_inventory_recovers_secondary_root_and_deletes_all_new_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root, secondary = base / "task", base / "__absent_workspace__"
            root.mkdir()
            secondary.mkdir()
            report = root / "report.bin"
            report.write_bytes(b"original report")
            seed = secondary / "seed.bin"
            seed.write_bytes(b"secondary input")
            session = _DiskSession(root)
            snap = await snapshot_via_session(session, allowed_roots=["/app", "/workspace"])
            self.assertTrue(snap["ok"], snap)

            report.write_bytes(b"repaired")
            new_count = 1500
            for index in range(new_count):
                (root / f"generated-{index:04d}-0123456789.txt").write_bytes(b"new")
            moved = base / "moved-workspace"
            os.replace(secondary, moved)
            secondary.write_bytes(b"replaced root")

            result = await rollback_via_session(
                session, snap, allowed_roots=["/app", "/workspace"],
            )
            self.assertTrue(result["rollback_complete"], result)
            self.assertEqual(report.read_bytes(), b"original report")
            self.assertEqual(seed.read_bytes(), b"secondary input")
            self.assertTrue(secondary.is_dir())
            self.assertEqual(len(result["deleted_new_files"]), new_count)
            self.assertFalse(any(root.glob("generated-*.txt")))

    async def test_rollback_restores_absence_of_new_secondary_root(self) -> None:
        for kind in ("directory", "file", "symlink"):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp) / "task"
                secondary = root.parent / "__absent_workspace__"
                root.mkdir()
                report = root / "report.bin"
                report.write_bytes(b"original")
                bridge, session = PreExitGateBridge(), _DiskSession(root)
                roots = ["/app", "/workspace"]
                before = await bridge.list_workspace_files(session, roots=roots)
                snap = await snapshot_via_session(session, allowed_roots=roots)
                if kind == "directory":
                    (secondary / "subdir").mkdir(parents=True)
                    (secondary / "subdir" / "new.bin").write_bytes(b"new")
                elif kind == "file":
                    secondary.write_bytes(b"new")
                else:
                    try:
                        secondary.symlink_to(root, target_is_directory=True)
                    except (OSError, NotImplementedError) as exc:
                        self.skipTest(str(exc))
                report.write_bytes(b"repaired")
                (root / "junk.bin").write_bytes(b"new")

                result = await rollback_via_session(session, snap, allowed_roots=roots)

                self.assertTrue(result["rollback_complete"], result)
                self.assertEqual(report.read_bytes(), b"original")
                self.assertFalse((root / "junk.bin").exists())
                self.assertFalse(os.path.lexists(secondary))
                self.assertEqual(await bridge.list_workspace_files(session, roots=roots), before)

    @unittest.skipUnless(os.name == "posix", "requires POSIX directory modes")
    async def test_rollback_does_not_chmod_untouched_readonly_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            readonly = root / "readonly-input"
            readonly.mkdir(mode=0o555)
            report = root / "report.bin"
            report.write_bytes(b"before")

            class DenyChmodSession(_DiskSession):
                async def exec(self, command, timeout_sec=30):
                    return _run_gate_command_in_workspace(
                        command, self.workspace, self.workdir, deny_chmod=True,
                    )

            session = DenyChmodSession(root)
            snap = await snapshot_via_session(session, allowed_roots=["/app"])
            report.write_bytes(b"after")
            try:
                result = await rollback_via_session(
                    session, snap, allowed_roots=["/app"],
                )
                self.assertTrue(result["rollback_complete"], result)
                self.assertEqual(report.read_bytes(), b"before")
            finally:
                readonly.chmod(0o700)


class DEvgUnitTests(unittest.TestCase):
    def _workbook_findings(self, raw, label="book.xlsx"):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / label.rsplit("/", 1)[-1]
            path.write_bytes(raw)
            report = d_evg.inspect_deliverables_extended([str(path.parent)], {})
            return [finding.replace(str(path), label, 1) for finding in report["findings"]]

    def test_local_verifier_requires_explicit_nonempty_roots(self) -> None:
        with self.assertRaises(TypeError):
            d_evg.inspect_deliverables_extended()
        with self.assertRaises(ValueError):
            d_evg.inspect_deliverables_extended([], {})

    def test_local_verifier_requires_an_explicit_baseline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "input.csv").write_bytes(b"a,b\n1,2\n")
            with self.assertRaises(TypeError):
                d_evg.inspect_deliverables_extended([tmp])
            baseline = d_evg.snapshot_workspace([tmp])
            self.assertEqual(d_evg.inspect_deliverables_extended([tmp], baseline)["checked_files"], [])
            self.assertEqual(len(d_evg.inspect_deliverables_extended([tmp], {})["checked_files"]), 1)

    def test_repair_cannot_hide_second_crc_failure_behind_existing_one(self) -> None:
        broken = _build_xlsx_bytes([("S", [[{"t": "e", "v": "#REF!"}, {"t": "e", "v": "#DIV/0!"}]])])
        fixed = _build_xlsx_bytes([("S", [[{"v": "1"}, {"v": "2"}]])])
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "report.zip"

            def inspect(book, corrupt_data=False, malformed_member=None, corrupt_hidden=False,
                        include_hidden=True, corrupt_notes=True):
                raw = io.BytesIO()
                with zipfile.ZipFile(raw, "w") as archive:
                    archive.writestr("notes.txt", b"original notes")
                    archive.writestr("data.bin", b"original bytes")
                    if include_hidden:
                        archive.writestr(".metadata", b"original hidden metadata")
                    archive.writestr("report.xlsx", book)
                    for name, valid, malformed in (
                        ("data.json", b'{"value":1}', b"{"),
                        ("data.csv", b"a,b\n1,2\n", b"\xff\n"),
                        ("data.tsv", b"a\tb\n1\t2\n", b"\xff\n"),
                    ):
                        archive.writestr(name, malformed if malformed_member == name else valid)
                data = raw.getvalue()
                if corrupt_notes:
                    data = data.replace(b"original notes", b"corrupt! notes")
                if corrupt_data:
                    data = data.replace(b"original bytes", b"corrupt! bytes")
                if corrupt_hidden:
                    data = data.replace(b"original hidden metadata", b"corrupt! hidden metadata")
                path.write_bytes(data)
                return d_evg.inspect_deliverables_extended([tmp], {})

            before = inspect(broken)
            clean_repair = inspect(fixed)
            corrupt_repair = inspect(fixed, corrupt_data=True)
            self.assertEqual(before["total_findings"], 3)
            self.assertEqual(corrupt_repair["total_findings"], 2)
            self.assertTrue(d_evg.compare_repair_outcome(before, clean_repair)["accepted"])
            self.assertEqual(d_evg.compare_repair_outcome(before, corrupt_repair)["reason"],
                             "deliverable_integrity_regression")
            hidden_dropped = inspect(fixed, include_hidden=False)
            self.assertNotIn(".metadata", hidden_dropped["archive_members"][str(path)])
            self.assertEqual(
                d_evg.compare_repair_outcome(before, hidden_dropped)["reason"],
                "deliverable_integrity_regression",
            )
            inspect(fixed)
            hidden_citation = d_evg.inspect_deliverables_extended(
                [tmp], {}, final_reply=f"See `{path}::.metadata`.",
            )
            self.assertNotIn(f"MISSING_OR_EMPTY: {path}::.metadata", hidden_citation["findings"])
            self.assertIn(".metadata", hidden_citation["archive_members"][str(path)])
            hidden_corruption = inspect(fixed, corrupt_hidden=True)
            self.assertEqual(hidden_corruption["total_findings"], 2)
            self.assertIn(".metadata", hidden_corruption["unreadable_archive_members"][str(path)])
            self.assertEqual(
                d_evg.compare_repair_outcome(before, hidden_corruption)["reason"],
                "deliverable_integrity_regression",
            )
            partial_repair = inspect(fixed, corrupt_data=True, corrupt_notes=False)
            self.assertEqual(partial_repair["total_findings"], 1)
            self.assertIn(f"{path}::data.bin", partial_repair["repair_findings"][0])
            self.assertEqual(d_evg.compare_repair_outcome(corrupt_repair, partial_repair)["reason"],
                             "strict_improvement")
            for member, code in (("data.json", "INVALID_JSON"), ("data.csv", "CSV_DEFECT"),
                                 ("data.tsv", "CSV_DEFECT")):
                with self.subTest(member=member):
                    after = inspect(fixed, malformed_member=member)
                    self.assertEqual(after["total_findings"], 2)
                    self.assertTrue(any(f.startswith(f"{code}: {path}::{member} ")
                                        for f in after["findings"]))
                    self.assertIn(member, after["invalid_archive_members"][str(path)])
                    self.assertEqual(d_evg.compare_repair_outcome(before, after)["reason"],
                                     "deliverable_integrity_regression")

    def test_repair_preserves_cited_hidden_archive_workbook(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "report.zip"
            hidden = ".calculation.xlsx"
            citation = f"See `{path}::{hidden}`."
            valid = _valid_xlsx_bytes()

            def inspect(visible_book, hidden_book, reply=citation):
                with zipfile.ZipFile(path, "w") as archive:
                    archive.writestr("report.xlsx", visible_book)
                    archive.writestr(hidden, hidden_book)
                return d_evg.inspect_deliverables_extended([tmp], {}, final_reply=reply)

            before = inspect(_div0_xlsx_bytes(), valid)
            self.assertIn(hidden, before["clean_archive_members"][str(path)])
            self.assertTrue(d_evg.compare_repair_outcome(before, inspect(valid, valid))["accepted"])
            for content, code in ((b"", "MISSING_OR_EMPTY"), (b"not an XLSX", "INVALID_XLSX")):
                with self.subTest(code=code):
                    after = inspect(valid, content)
                    self.assertTrue(any(f.startswith(f"{code}: {path}::{hidden}") for f in after["findings"]))
                    self.assertTrue(d_evg.compare_repair_outcome(before, after)["should_rollback"])
                    self.assertEqual(inspect(valid, content, "")["findings"], [])

    def test_cited_hidden_workbook_counts_as_archive_content_after_repair(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "report.zip"
            reply = f"See `{path}::.report.xlsx`."

            def inspect(raw, summary):
                with zipfile.ZipFile(path, "w") as archive:
                    archive.writestr(".report.xlsx", raw)
                    archive.writestr("__MACOSX/metadata", b"metadata")
                return d_evg.inspect_deliverables_extended([tmp], {}, final_reply=summary)

            before = inspect(_div0_xlsx_bytes(), reply)
            self.assertEqual(before["total_findings"], 1)
            after = inspect(_valid_xlsx_bytes(), reply)
            self.assertEqual(after["findings"], [])
            self.assertTrue(d_evg.compare_repair_outcome(before, after)["accepted"])
            self.assertEqual(inspect(_valid_xlsx_bytes(), "")["findings"],
                             [f"INVALID_ZIP: {path} (empty archive)"])

    def test_unclosed_archive_citation_does_not_consume_later_citations(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bundle.zip"
            with zipfile.ZipFile(path, "w") as archive:
                archive.writestr("report.xlsx", _valid_xlsx_bytes())
            for quote in ("`", "'", '"'):
                start = f"See {quote}{path}::ignored.xlsx"
                later = f"{path}::missing.xlsx"
                for separator, later_quote in ((" and ", quote), (" and ", ""), ("\nSee ", quote)):
                    with self.subTest(quote=quote, separator=separator, later_quote=later_quote):
                        reply = f"{start}{separator}{later_quote}{later}{later_quote}."
                        result = d_evg.inspect_deliverables_extended([tmp], {}, final_reply=reply)
                        self.assertEqual(result["findings"], [f"MISSING_OR_EMPTY: {later}"])

    def test_malformed_csv_and_tsv_quotes_cannot_count_as_repair(self) -> None:
        for extension, sep in (("csv", ","), ("tsv", "\t")):
            for nested in (False, True):
                with self.subTest(extension=extension, nested=nested), tempfile.TemporaryDirectory() as tmp:
                    name = f"results.{extension}"
                    path = Path(tmp) / ("bundle.zip" if nested else name)

                    def inspect(text):
                        if nested:
                            with zipfile.ZipFile(path, "w") as archive:
                                archive.writestr(name, text)
                        else:
                            path.write_bytes(text.encode("utf-8"))
                        return d_evg.inspect_deliverables_extended([tmp], {})

                    header = f"x{sep}y\n"
                    before = inspect(f"{header}1{sep}tbd\n2{sep}tbd\n")
                    self.assertEqual(before["total_findings"], 2)
                    for malformed in (f'"fixed\n2{sep}3\n', 'fi"x"ed', '"fixed"extra'):
                        with self.subTest(malformed=malformed):
                            after = inspect(f"{header}1{sep}{malformed}\n")
                            label = f"{path}::{name}" if nested else str(path)
                            self.assertEqual(after["total_findings"], 1)
                            self.assertTrue(after["findings"][0].startswith(f"CSV_DEFECT: {label} (parse error:"))
                            self.assertTrue(d_evg.compare_repair_outcome(before, after)["should_rollback"])
                    valid = inspect(f'{header}1{sep}"fixed ""quoted""{sep}text\r\ncontinued"\r\n2{sep}3\r\n')
                    self.assertEqual(valid["findings"], [])
                    self.assertTrue(d_evg.compare_repair_outcome(before, valid)["accepted"])

    def test_typed_cell_values_and_strings_reject_unexpected_children(self) -> None:
        raw = _build_xlsx_bytes(
            [("S", [[{"v": "12"}, {"f": "1"}, {"t": "inlineStr", "is": "x"}, {"t": "s", "v": "0"}]])],
            shared_strings=["shared"],
        )
        self.assertEqual(self._workbook_findings(raw), [])
        sheet, shared = "xl/worksheets/sheet1.xml", "xl/sharedStrings.xml"
        for member, original_text, replacement, valid in (
            (sheet, b"</v>", b"<unexpected/></v>", False),
            (sheet, b"</f>", b"<unexpected/></f>", False),
            (sheet, b"</v></c>", b"</v><unexpected/></c>", False),
            (sheet, b"</v></c>", b"</v>stray</c>", False),
            (sheet, b"</is>", b"<unexpected/></is>", False),
            (sheet, b"<t>x</t>", b"<r><rPr><b><bad/></b></rPr><t>x</t></r>", False),
            (shared, b"</si>", b"<unexpected/></si>", False),
            (shared, b"<t>shared</t>", b"<r><rPr><bad/></rPr><t>shared</t></r>", False),
            (sheet, b"<t>x</t>", b"<r><rPr><b/></rPr><t>x</t></r>", True),
            (shared, b"<t>shared</t>", b"<r><rPr><b/></rPr><t>shared</t></r>", True),
        ):
            with self.subTest(replacement=replacement):
                modified = io.BytesIO()
                with zipfile.ZipFile(io.BytesIO(raw)) as original, zipfile.ZipFile(modified, "w") as output:
                    for name in original.namelist():
                        data = original.read(name)
                        if name == member:
                            data = data.replace(original_text, replacement, 1)
                        output.writestr(name, data)
                findings = self._workbook_findings(modified.getvalue())
                self.assertEqual([finding.split(":")[0] for finding in findings],
                                 [] if valid else ["INVALID_XLSX"])

    def test_malformed_cell_is_not_a_valid_repair_directly_or_in_zip(self) -> None:
        broken = _build_xlsx_bytes([("S", [[{"t": "e", "v": "#REF!"}, {"t": "e", "v": "#DIV/0!"}]])])
        source = _build_xlsx_bytes([("S", [[{"v": "12"}]])])
        malformed = io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(source)) as original, zipfile.ZipFile(malformed, "w") as output:
            for name in original.namelist():
                output.writestr(name, original.read(name).replace(b"</v></c>", b"</v>stray</c>"))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for nested in (False, True):
                with self.subTest(nested=nested):
                    path = root / ("output.zip" if nested else "output.xlsx")

                    def inspect(book):
                        if nested:
                            with zipfile.ZipFile(path, "w") as archive:
                                archive.writestr("report.xlsx", book)
                        else:
                            path.write_bytes(book)
                        return d_evg.inspect_deliverables_extended([tmp], {})

                    before, after = inspect(broken), inspect(malformed.getvalue())
                    self.assertEqual((before["total_findings"], after["total_findings"]), (2, 1))
                    self.assertEqual(d_evg.compare_repair_outcome(before, after)["reason"],
                                     "deliverable_integrity_regression")
                    path.unlink()

    def test_no_structural_or_member_regression_for_fewer_findings(self) -> None:
        broken = _build_xlsx_bytes([("S", [[{"t": "e", "v": "#REF!"}, {"t": "e", "v": "#DIV/0!"}]])])
        fixed = _build_xlsx_bytes([("S", [[{"v": "1"}, {"v": "2"}]])])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            output = root / "output.xlsx"
            output.write_bytes(broken)
            before = d_evg.inspect_deliverables_extended([str(root)], {})
            output.write_bytes(b"not a workbook")
            after = d_evg.inspect_deliverables_extended([str(root)], {})
            self.assertLess(after["total_findings"], before["total_findings"])
            self.assertEqual(d_evg.compare_repair_outcome(before, after)["reason"],
                             "deliverable_integrity_regression")
            output.unlink()
            bundle = root / "output.zip"
            with zipfile.ZipFile(bundle, "w") as archive:
                archive.writestr("broken.xlsx", broken)
                archive.writestr("clean.xlsx", _valid_xlsx_bytes())
            before = d_evg.inspect_deliverables_extended([str(root)], {})
            for members in (
                {"broken.xlsx": b"corrupt", "clean.xlsx": _valid_xlsx_bytes()},
                {"broken.xlsx": fixed},
                {"broken.xlsx": fixed, "clean.xlsx": _valid_xlsx_bytes()},
            ):
                with zipfile.ZipFile(bundle, "w") as archive:
                    for name, content in members.items():
                        archive.writestr(name, content)
                after = d_evg.inspect_deliverables_extended([str(root)], {})
                self.assertLess(after["total_findings"], before["total_findings"])
                self.assertEqual(d_evg.compare_repair_outcome(before, after)["accepted"],
                                 len(members) == 2 and members["broken.xlsx"] != b"corrupt")

    def test_typed_cells_must_match_their_declared_representation(self) -> None:
        for cell in (
            {"t": "b", "v": "2"},
            {"t": "unsupported", "v": "1"},
            {"t": "s"},
            {"t": "d", "v": "not a date"},
            {"v": "1_2"},
            {"v": " 12 "},
            {"v": "1e999"},
        ):
            with self.subTest(cell=cell):
                raw = _build_xlsx_bytes([("S", [[{"v": "42"}, cell]])])
                self.assertTrue(self._workbook_findings(raw)[0].startswith(
                    "INVALID_XLSX: book.xlsx!xl/worksheets/sheet1.xml ("
                ))

    def test_malformed_typed_values_cannot_replace_formula_errors(self) -> None:
        broken = _build_xlsx_bytes(
            [("S", [[{"t": "e", "v": "#REF!"}, {"t": "e", "v": "#DIV/0!"}]])]
        )
        malformed = _build_xlsx_bytes([("S", [[{"t": "b", "v": "2"}]])])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for nested in (False, True):
                with self.subTest(nested=nested):
                    path = root / ("output.zip" if nested else "output.xlsx")

                    def inspect(book):
                        if nested:
                            with zipfile.ZipFile(path, "w") as archive:
                                archive.writestr("report.xlsx", book)
                        else:
                            path.write_bytes(book)
                        return d_evg.inspect_deliverables_extended([tmp], {})

                    before, after = inspect(broken), inspect(malformed)
                    self.assertTrue(any(f.startswith("INVALID_XLSX:") for f in after["findings"]))
                    self.assertEqual(d_evg.compare_repair_outcome(before, after)["reason"],
                                     "deliverable_integrity_regression")
                    path.unlink()

    def test_xlsx_package_mapping_conflicts_are_invalid(self) -> None:
        valid = _build_xlsx_bytes([("S", [[{"v": "1"}]])])

        def rewrite(raw, member, transform):
            output = io.BytesIO()
            with zipfile.ZipFile(io.BytesIO(raw)) as source, zipfile.ZipFile(output, "w") as target:
                for name in source.namelist():
                    data = source.read(name)
                    if name == member:
                        data = transform(data)
                    target.writestr(name, data)
            return output.getvalue()

        types = "[Content_Types].xml"
        rels = "xl/_rels/workbook.xml.rels"
        workbook = "xl/workbook.xml"
        cases = (
            (types, lambda data: data.replace(
                b"</Types>", b'<Override PartName="/xl/workbook.xml" ContentType="conflict"/></Types>'
            )),
            (types, lambda data: data.replace(
                b"</Types>", b'<Default Extension="rels" ContentType="conflict"/></Types>'
            )),
            (workbook, lambda data: data.replace(
                b"</sheets>", b'<sheet name="S" sheetId="2" r:id="rId1"/></sheets>'
            )),
        )
        for member, transform in cases:
            with self.subTest(member=member, transform=transform):
                malformed = rewrite(valid, member, transform)
                self.assertTrue(self._workbook_findings(malformed)[0].startswith(
                    "INVALID_XLSX:"
                ))

        two_sheets = _build_xlsx_bytes([("S", [[{"v": "1"}]]), ("T", [[{"v": "2"}]])])
        for member, transform in (
            (types, lambda data: data.replace(
                b"</Types>", b'<Override PartName="/XL/Workbook.xml" ContentType="conflict"/></Types>'
            )),
            (types, lambda data: data.replace(
                b"</Types>", b'<Default Extension="RELS" ContentType="conflict"/></Types>'
            )),
            (workbook, lambda data: data.replace(b'name="T"', b'name="s"')),
            (workbook, lambda data: data.replace(b'sheetId="2"', b'sheetId="01"')),
            (workbook, lambda data: data.replace(b'sheetId="2"', b'sheetId="0"')),
            (workbook, lambda data: data.replace(b'sheetId="2"', b'sheetId="two"')),
        ):
            with self.subTest(member=member, transform=transform):
                self.assertTrue(self._workbook_findings(
                    rewrite(two_sheets, member, transform), "book.xlsx",
                )[0].startswith("INVALID_XLSX:"))
        duplicate_rel = rewrite(
            two_sheets, rels,
            lambda data: data.replace(b'Id="rId2"', b'Id="rId1"'),
        )
        self.assertTrue(self._workbook_findings(duplicate_rel)[0].startswith(
            "INVALID_XLSX:"
        ))
        same_target = rewrite(
            two_sheets, rels,
            lambda data: data.replace(b'Target="worksheets/sheet2.xml"',
                                      b'Target="worksheets/sheet1.xml"'),
        )
        self.assertTrue(self._workbook_findings(same_target)[0].startswith(
            "INVALID_XLSX:"
        ))

    def test_archive_readability_regression_is_independent_of_content_defects(self) -> None:
        broken = _build_xlsx_bytes([("S", [[{"t": "e", "v": "#REF!"}, {"t": "e", "v": "#DIV/0!"}]])])
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bundle.zip"

            def inspect(book, corrupt_csv=False):
                raw = io.BytesIO()
                with zipfile.ZipFile(raw, "w", compression=zipfile.ZIP_STORED) as archive:
                    archive.writestr("notes.txt", b"notes")
                    archive.writestr("data.csv", b"\xff\n")
                    archive.writestr("report.xlsx", book)
                data = raw.getvalue().replace(b"notes", b"noted")
                if corrupt_csv:
                    data = data.replace(b"\xff\n", b"\xfe\n")
                path.write_bytes(data)
                return d_evg.inspect_deliverables_extended([tmp], {})

            before = inspect(broken)
            after = inspect(_valid_xlsx_bytes(), corrupt_csv=True)
            self.assertIn("data.csv", before["invalid_archive_members"][str(path)])
            self.assertNotIn("data.csv", before["unreadable_archive_members"][str(path)])
            self.assertIn("data.csv", after["unreadable_archive_members"][str(path)])
            self.assertEqual(d_evg.compare_repair_outcome(before, after)["reason"],
                             "deliverable_integrity_regression")

    def test_duplicate_typed_cell_elements_are_rejected(self) -> None:
        raw = _build_xlsx_bytes([("S", [[{"v": "1"}, {"t": "inlineStr", "is": "x"}, {"f": "1"}]])])
        for end, duplicate in ((b"</v>", b"<v>2</v>"), (b"</is>", b"<is><t>y</t></is>"),
                               (b"</f>", b"<f>2</f>")):
            with self.subTest(end=end):
                modified = io.BytesIO()
                with zipfile.ZipFile(io.BytesIO(raw)) as original, zipfile.ZipFile(modified, "w") as output:
                    for name in original.namelist():
                        data = original.read(name)
                        if name == "xl/worksheets/sheet1.xml":
                            data = data.replace(end, end + duplicate)
                        output.writestr(name, data)
                findings = self._workbook_findings(modified.getvalue())
                self.assertEqual([finding.split(":")[0] for finding in findings], ["INVALID_XLSX"])

    def test_populated_workbook_with_chart_sheet_passes(self) -> None:
        source = _build_xlsx_bytes([("Data", [[{"v": "2"}]]), ("Chart", [])])
        for strict in (False, True):
            with self.subTest(strict=strict):
                buffer = io.BytesIO()
                with zipfile.ZipFile(io.BytesIO(source)) as original, zipfile.ZipFile(buffer, "w") as output:
                    for name in original.namelist():
                        data = original.read(name)
                        if name.endswith(".rels") or name == "[Content_Types].xml":
                            data = data.replace(b"worksheets/sheet2.xml", b"chartsheets/sheet2.xml")
                            data = data.replace(b'relationships/worksheet" Target="chartsheets/',
                                                b'relationships/chartsheet" Target="chartsheets/')
                            data = data.replace(b'chartsheets/sheet2.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml',
                                                b'chartsheets/sheet2.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.chartsheet+xml')
                        if name == "xl/worksheets/sheet2.xml":
                            name = "xl/chartsheets/sheet2.xml"
                            data = data.replace(b"worksheet", b"chartsheet").replace(b"<sheetData></sheetData>", b"")
                        if strict:
                            data = data.replace(b"http://schemas.openxmlformats.org/spreadsheetml/2006/main",
                                                b"http://purl.oclc.org/ooxml/spreadsheetml/main")
                            data = data.replace(b"http://schemas.openxmlformats.org/officeDocument/2006/relationships",
                                                b"http://purl.oclc.org/ooxml/officeDocument/relationships")
                        output.writestr(name, data)
                self.assertEqual(self._workbook_findings(buffer.getvalue()), [])
                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    workbook, table = root / "chart.xlsx", root / "results.csv"
                    workbook.write_bytes(buffer.getvalue())
                    table.write_bytes(b"a,b\n1,2\n3,4,5\n")
                    before = d_evg.inspect_deliverables_extended([str(root)], {})
                    workbook.write_bytes(_build_xlsx_bytes([("Data", [[{"v": "2"}]])]))
                    table.write_bytes(b"a,b\n1,2\n")
                    after = d_evg.inspect_deliverables_extended([str(root)], {})
                    self.assertEqual(after["findings"], [])
                    self.assertEqual(d_evg.compare_repair_outcome(before, after)["reason"],
                                     "deliverable_integrity_regression")

    def test_empty_workbook_does_not_skip_crc(self) -> None:
        raw = io.BytesIO(_build_xlsx_bytes([]))
        with zipfile.ZipFile(raw, "a") as archive:
            archive.writestr("custom.bin", b"CRC payload")
        corrupt = raw.getvalue().replace(b"CRC payload", b"CRC changed")
        self.assertEqual(self._workbook_findings(corrupt),
                         ["INVALID_XLSX: book.xlsx!custom.bin (CRC error)"])

    def test_partial_workbook_crc_repair_keeps_independent_part_identity(self) -> None:
        raw = io.BytesIO(_valid_xlsx_bytes())
        with zipfile.ZipFile(raw, "a") as workbook:
            workbook.writestr("first.bin", b"first valid part")
            workbook.writestr("second.bin", b"second valid part")
        partial = raw.getvalue().replace(b"second valid part", b"second WRONG part")
        broken = partial.replace(b"first valid part", b"first WRONG part")
        for nested in (False, True):
            with self.subTest(nested=nested), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)

                def check(data):
                    if nested:
                        with zipfile.ZipFile(root / "bundle.zip", "w") as archive:
                            archive.writestr("calc.xlsx", data)
                    else:
                        (root / "calc.xlsx").write_bytes(data)
                    return d_evg.inspect_deliverables_extended([str(root)], {})

                before, after = check(broken), check(partial)
                self.assertEqual((before["total_findings"], after["total_findings"]), (2, 1))
                self.assertIn("calc.xlsx!second.bin", after["repair_findings"][0])
                self.assertEqual(d_evg.compare_repair_outcome(before, after)["reason"],
                                 "strict_improvement")

    def test_malformed_shared_strings_do_not_hide_independent_formula_error(self) -> None:
        fixed = _build_xlsx_bytes(
            [("S", [[{"t": "s", "v": "0"}, {"t": "e", "v": "#DIV/0!", "f": "1/0"}]])],
            shared_strings=["label"],
        )
        broken = io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(fixed)) as workbook, zipfile.ZipFile(broken, "w") as archive:
            for name in workbook.namelist():
                archive.writestr(name, b"<sst" if name == "xl/sharedStrings.xml" else workbook.read(name))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "calc.xlsx"
            path.write_bytes(broken.getvalue())
            before = d_evg.inspect_deliverables_extended([tmp], {})
            self.assertEqual(len(before["repair_findings"]), 2)
            self.assertTrue(any("!xl/sharedStrings.xml" in f for f in before["repair_findings"]))
            self.assertTrue(any("!S!B1 (formula error #DIV/0!)" in f for f in before["repair_findings"]))
            path.write_bytes(fixed)
            after = d_evg.inspect_deliverables_extended([tmp], {})
            self.assertEqual(d_evg.compare_repair_outcome(before, after)["reason"],
                             "strict_improvement")

    def test_repair_cannot_delete_defective_or_empty_artifacts_or_blank_a_book(self) -> None:
        broken = _build_xlsx_bytes([("Data", [[{"t": "e", "v": "#REF!"}] for _ in range(4)])])
        blank = _build_xlsx_bytes([])
        for scenario in ("remove_book_member", "remove_empty_member", "remove_empty_file",
                         "blank_book", "blank_member"):
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / "report.xlsx").write_bytes(broken)
                (root / "empty.txt").touch()

                def write_bundle(*, member: bytes | None, include_empty: bool):
                    with zipfile.ZipFile(root / "bundle.zip", "w") as bundle:
                        bundle.writestr("report.txt", b"retained")
                        if include_empty:
                            bundle.writestr("empty.txt", b"")
                        if member is not None:
                            bundle.writestr("book.xlsx", member)

                write_bundle(member=broken, include_empty=True)
                before = d_evg.inspect_deliverables_extended([str(root)], {})
                write_bundle(member=None if scenario == "remove_book_member" else
                             blank if scenario == "blank_member" else _valid_xlsx_bytes(),
                             include_empty=scenario != "remove_empty_member")
                (root / "report.xlsx").write_bytes(blank if scenario == "blank_book" else _valid_xlsx_bytes())
                if scenario == "remove_empty_file":
                    (root / "empty.txt").unlink()
                after = d_evg.inspect_deliverables_extended([str(root)], {})
                self.assertLess(after["total_findings"], before["total_findings"])
                verdict = d_evg.compare_repair_outcome(before, after)
                self.assertEqual(verdict["reason"], "missing_deliverables" if scenario == "remove_empty_file"
                                 else "deliverable_integrity_regression")

    def test_outer_archives_fit_budget_once_across_both_passes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            budget = 0
            for name in ("a.zip", "b.zip"):
                with zipfile.ZipFile(root / name, "w") as archive:
                    archive.writestr("clean.xlsx", _valid_xlsx_bytes())
                budget += (root / name).stat().st_size
            with patch.object(d_evg, "MAX_WORKSPACE_READ_BYTES", budget):
                result = d_evg.inspect_deliverables_extended([str(root)], {})
            self.assertEqual(result["findings"], [])
            self.assertEqual(len(result["checked_files"]), 2)

    def test_ragged_csv_row_does_not_hide_later_defects(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            calc, results = root / "calc.xlsx", root / "results.csv"
            calc.write_bytes(_div0_xlsx_bytes())
            results.write_text("a,b\n1\n3,4\n", encoding="utf-8")
            before = d_evg.inspect_deliverables_extended([str(root)], {})
            calc.write_bytes(_valid_xlsx_bytes())
            results.write_text("a,b\n1\n3,TODO\n", encoding="utf-8")
            after = d_evg.inspect_deliverables_extended([str(root)], {})
            self.assertTrue(any("placeholder/NaN at row 3" in f for f in after["findings"]))
            self.assertEqual(d_evg.compare_repair_outcome(before, after)["reason"], "new_defects_introduced")

    def test_duplicate_spreadsheet_containers_are_invalid(self) -> None:
        main = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
        dup_sheets = _build_xlsx_bytes([("S1", [[{"v": "1"}]])], workbook_xml_override=(
            f'<workbook xmlns="{main}" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            '<sheets><sheet name="S1" sheetId="1" r:id="rId1"/></sheets><sheets/></workbook>'
        ))
        out = io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(_valid_xlsx_bytes())) as source, zipfile.ZipFile(out, "w") as target:
            for name in source.namelist():
                body = source.read(name)
                if name == "xl/worksheets/sheet1.xml":
                    body = (f'<worksheet xmlns="{main}"><sheetData><row r="1"><c r="A1"><v>1</v></c>'
                            '</row></sheetData><sheetData/></worksheet>').encode()
                target.writestr(name, body)
        dup_sheet_data = out.getvalue()
        for raw in (dup_sheets, dup_sheet_data):
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                self.assertTrue(self._workbook_findings(raw)[0].startswith("INVALID_XLSX:"))
                (root / "direct.xlsx").write_bytes(_div0_xlsx_bytes())
                with zipfile.ZipFile(root / "bundle.zip", "w") as archive:
                    archive.writestr("nested.xlsx", _div0_xlsx_bytes())
                before = d_evg.inspect_deliverables_extended([str(root)], {})
                (root / "direct.xlsx").write_bytes(raw)
                with zipfile.ZipFile(root / "bundle.zip", "w") as archive:
                    archive.writestr("nested.xlsx", raw)
                after = d_evg.inspect_deliverables_extended([str(root)], {})
                self.assertEqual(len(after["findings"]), 2)
                self.assertTrue(all(f.startswith("INVALID_XLSX:") for f in after["findings"]))
                self.assertEqual(d_evg.compare_repair_outcome(before, after)["reason"],
                                 "deliverable_integrity_regression")

    def test_nested_workbook_expansion_shares_the_archive_budget(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            book = _build_xlsx_bytes([("S", [[{"t": "inlineStr", "is": "x" * 200_000}]])])
            with zipfile.ZipFile(root / "bundle.zip", "w") as archive:
                archive.writestr("a.xlsx", _div0_xlsx_bytes())
                archive.writestr("b.xlsx", book)
                archive.writestr("z.bin", b"x" * 110_000)
            with patch.object(d_evg, "MAX_DECOMPRESSED_BYTES", 300_000):
                result = d_evg.inspect_deliverables_extended([str(root)], {})
            self.assertIsNone(result["gate_error"])
            self.assertTrue(result["inspection_incomplete"])
            self.assertEqual(result["clean_archive_members"][str(root / "bundle.zip")], ["b.xlsx"])
            self.assertTrue(any(f.startswith("UNVERIFIED_ZIP_MEMBER:") and "z.bin" in f
                                for f in result["findings"]))
            self.assertEqual(len(result["repair_findings"]), 1)
            self.assertIn("bundle.zip::a.xlsx!Sheet1!B2 (formula error #DIV/0!)",
                          result["repair_findings"][0])
            self.assertEqual(acp_driver.should_trigger_d_evg(
                result, 1000.0,
            ), (True, "d_evg_defects:1"))

    def test_worksheet_identity_applies_directly_and_inside_zip(self) -> None:
        raw = _build_xlsx_bytes([("S", [[{"v": "1"}, {"v": "2"}], [{"v": "3"}]])])
        broken = _build_xlsx_bytes([("S", [[{"t": "e", "v": "#DIV/0!"}, {"v": "2"}], [{"v": "3"}]])])
        for old, new, valid in (
            (b'r="B1"', b'r="a1"', False),
            (b'<row r="2">', b'<row r="1">', False),
            (b'r="B1"', b'r="B2"', False),
            (b'<row r="1">', b'<row r="0">', False),
            (b'r="B1"', b'r=""', False),
            (b'<c r="A1">', b'<c>', True),
            (b'<row r="1">', b'<row>', True),
            (b'<c r="B1">', b'<c>', True),
            (b'<row r="2"><c r="A2">', b'<row><c>', True),
            (b'<c r="A1"><v>1</v></c><c r="B1">', b'<c><v>1</v></c><c r="A1">', False),
            (b'</sheetData>', b'<ignored><row r="3"><c t="e"><v>#REF!</v></c></row></ignored></sheetData>', False),
            (b'</row>', b'<ignored><c t="e"><v>#REF!</v></c></ignored></row>', False),
            (b'</row>', b'<extLst><ext uri="test"><c t="e"><v>#REF!</v></c></ext></extLst></row>', False),
            (b'</row>', b'<extLst><ext uri="test"><extra xmlns="urn:test"/></ext></extLst></row>', True),
            (b'</sheetData>', b'unexpected text</sheetData>', False),
            (b'</row>', b'unexpected text</row>', False),
        ):
            with self.subTest(new=new), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                modified = io.BytesIO()
                with zipfile.ZipFile(io.BytesIO(raw)) as source, zipfile.ZipFile(modified, "w") as target:
                    for part in source.namelist():
                        data = source.read(part)
                        if part == "xl/worksheets/sheet1.xml":
                            self.assertIn(old, data)
                            data = data.replace(old, new)
                        target.writestr(part, data)
                (root / "direct.xlsx").write_bytes(broken)
                with zipfile.ZipFile(root / "bundle.zip", "w") as archive:
                    archive.writestr("nested.xlsx", broken)
                before = d_evg.inspect_deliverables_extended([str(root)], {})
                (root / "direct.xlsx").write_bytes(modified.getvalue())
                with zipfile.ZipFile(root / "bundle.zip", "w") as archive:
                    archive.writestr("nested.xlsx", modified.getvalue())
                after = d_evg.inspect_deliverables_extended([str(root)], {})
                self.assertEqual(d_evg.compare_repair_outcome(before, after)["accepted"], valid)
                self.assertEqual(len(after["findings"]), 0 if valid else 2)
                self.assertTrue(all(f.startswith("INVALID_XLSX:") for f in after["findings"]))

    def test_invalid_sheet_does_not_hide_sibling_defects_or_unverified_edits(self) -> None:
        for nested in (False, True):
            with self.subTest(nested=nested), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                sibling = root / "calc.xlsx"

                def write_book(first, middle, last):
                    raw = _build_xlsx_bytes([
                        ("First", [[first]]), ("Middle", [middle]), ("Last", [[last]]),
                    ])
                    if nested:
                        with zipfile.ZipFile(root / "bundle.zip", "w") as archive:
                            archive.writestr("book.xlsx", raw)
                    else:
                        (root / "book.xlsx").write_bytes(raw)

                duplicate = [{"v": "1"}, {"ref": "A1", "v": "2"}]
                clean = {"v": "1"}
                error = {"t": "e", "v": "#REF!"}
                sibling.write_bytes(_div0_xlsx_bytes())
                write_book(clean, duplicate, error)
                before = d_evg.inspect_deliverables_extended([str(root)], {})
                self.assertTrue(any("!Last!A1 (formula error #REF!)" in f for f in before["findings"]))
                sibling.write_bytes(_valid_xlsx_bytes())
                for first, last, accepted in ((error, error, False), ({"v": "2"}, clean, True)):
                    write_book(first, duplicate, last)
                    after = d_evg.inspect_deliverables_extended([str(root)], {})
                    self.assertEqual(d_evg.compare_repair_outcome(before, after)["accepted"], accepted)
                    if first == error:
                        self.assertTrue(any("!First!A1 (formula error #REF!)" in f for f in after["findings"]))
                write_book(clean, [clean], clean)
                fixed = d_evg.inspect_deliverables_extended([str(root)], {})
                self.assertTrue(d_evg.compare_repair_outcome(before, fixed)["accepted"])

    def test_fixing_one_invalid_sheet_keeps_independent_sheet_identity(self) -> None:
        duplicate = [{"v": "1"}, {"ref": "A1", "v": "2"}]
        bad_bool = [{"t": "b", "v": "2"}]
        for nested in (False, True):
            with self.subTest(nested=nested), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)

                def inspect(sheet_a, sheet_b):
                    raw = _build_xlsx_bytes([("A", [sheet_a]), ("B", [sheet_b])])
                    if nested:
                        with zipfile.ZipFile(root / "bundle.zip", "w") as archive:
                            archive.writestr("book.xlsx", raw)
                    else:
                        (root / "book.xlsx").write_bytes(raw)
                    return d_evg.inspect_deliverables_extended([str(root)], {})

                before = inspect(duplicate, bad_bool)
                self.assertEqual(before["total_findings"], 2)
                after = inspect([{"v": "1"}], bad_bool)
                self.assertEqual(after["total_findings"], 1)
                self.assertEqual(d_evg.compare_repair_outcome(before, after)["reason"], "strict_improvement")
                edited_b = inspect([{"v": "1"}], [{"t": "b", "v": "3"}])
                self.assertEqual(d_evg.compare_repair_outcome(before, edited_b)["reason"],
                                 "new_defects_introduced")

    def test_fixing_one_missing_sheet_relationship_keeps_the_other_defect(self) -> None:
        raw = _build_xlsx_bytes([("A", [[{"v": "1"}]]), ("B", [[{"v": "2"}]])])
        for nested in (False, True):
            with self.subTest(nested=nested), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)

                def inspect(relationships):
                    output = io.BytesIO()
                    with zipfile.ZipFile(io.BytesIO(raw)) as source, zipfile.ZipFile(output, "w") as archive:
                        for member in source.namelist():
                            data = source.read(member)
                            if member == "xl/_rels/workbook.xml.rels":
                                data = (
                                    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                                    f"{relationships}</Relationships>"
                                ).encode("ascii")
                            archive.writestr(member, data)
                    if nested:
                        with zipfile.ZipFile(root / "bundle.zip", "w") as archive:
                            archive.writestr("book.xlsx", output.getvalue())
                    else:
                        (root / "book.xlsx").write_bytes(output.getvalue())
                    return d_evg.inspect_deliverables_extended([str(root)], {})

                before = inspect("")
                self.assertEqual(before["total_findings"], 2)
                relation_a = (
                    '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/'
                    'officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
                )
                after = inspect(relation_a)
                self.assertEqual(after["total_findings"], 1)
                self.assertIn("!B", after["findings"][0])
                self.assertEqual(d_evg.compare_repair_outcome(before, after)["reason"], "strict_improvement")
                edited_b = inspect(relation_a + '<Relationship Id="rId2" Type="unexpected" Target="sheet2.xml"/>')
                self.assertEqual(d_evg.compare_repair_outcome(after, edited_b)["reason"], "new_defects_introduced")

    def test_deep_json_display_path_stays_bounded_without_losing_sibling_findings(self) -> None:
        long_key = "k" * (256 * 1024)
        raw = '{"' + long_key + '":' + "[" * 400 + '"TBD"' + "]" * 400 + "}"
        for nested in (False, True):
            with self.subTest(nested=nested), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                if nested:
                    with zipfile.ZipFile(root / "bundle.zip", "w") as archive:
                        archive.writestr("data.json", raw)
                else:
                    (root / "data.json").write_text(raw, encoding="utf-8")
                (root / "calc.xlsx").write_bytes(_div0_xlsx_bytes())
                tracemalloc.start()
                try:
                    result = d_evg.inspect_deliverables_extended([str(root)], {})
                    _, peak = tracemalloc.get_traced_memory()
                finally:
                    tracemalloc.stop()
                self.assertLess(peak, 16 * 1024 * 1024)
                self.assertEqual([f.split(":")[0] for f in result["repair_findings"]],
                                 ["NULL_OR_NAN", "XLSX_DEFECT"])
                self.assertIn("#DIV/0!", result["repair_findings"][1])
                self.assertTrue(all(len(f) <= d_evg.MAX_FINDING_CHARS for f in result["repair_findings"]))

    def test_oversized_finding_text_is_bounded_but_compared_exactly(self) -> None:
        long_value = "#" + "X" * 300_000
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            def inspect(suffix):
                (root / "book.xlsx").write_bytes(
                    _build_xlsx_bytes([("S", [[{"t": "e", "v": long_value + suffix}]])])
                )
                (root / "data.json").write_text(json.dumps({"k" * 300_000 + suffix: "TBD"}), encoding="utf-8")
                return d_evg.inspect_deliverables_extended([str(root)], {})

            before = inspect("A")
            self.assertEqual(before["total_findings"], 2)
            self.assertTrue(all(len(f) <= d_evg.MAX_FINDING_CHARS for f in before["findings"]))
            prompt = d_evg.build_d_evg_repair_prompt(before["repair_findings"])
            self.assertLess(len(prompt), 2 * (d_evg.MAX_FINDING_CHARS + 500))
            after = inspect("B")
            self.assertEqual(after["findings"], before["findings"])
            self.assertEqual(d_evg.compare_repair_outcome(before, after)["reason"], "new_defects_introduced")
        prompt = d_evg.build_d_evg_repair_prompt(["X" * 1_000_000] * 1000)
        self.assertLess(len(prompt), d_evg.MAX_FINDINGS * (d_evg.MAX_FINDING_CHARS + 3) + 1000)

    def test_bad_zip_entries_do_not_make_readable_siblings_disposable(self) -> None:
        def append_member(raw, name, duplicate):
            output = io.BytesIO(raw)
            with warnings.catch_warnings(), zipfile.ZipFile(output, "a") as archive:
                warnings.filterwarnings("ignore", message="Duplicate name:", category=UserWarning)
                archive.writestr(name, "a,b\n1,2\n")
                if duplicate:
                    archive.writestr(name, "a,b\n3,4\n")
            data = bytearray(output.getvalue())
            if not duplicate:
                with zipfile.ZipFile(io.BytesIO(data)) as archive:
                    offset = archive.start_dir
                    for info in archive.infolist():
                        if info.filename == name:
                            struct.pack_into("<H", data, offset + 10, 99)
                            struct.pack_into("<H", data, info.header_offset + 8, 99)
                            break
                        offset += 46 + sum(struct.unpack_from("<HHH", data, offset + 28))
            return bytes(data)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for workbook, good_name, bad_name in (
                (False, "report.xlsx", "results.csv"),
                (True, "custom.bin", "bad.bin"),
            ):
                path = root / ("report.xlsx" if workbook else "deliverables.zip")
                base = io.BytesIO(_valid_xlsx_bytes() if workbook else b"")
                with zipfile.ZipFile(base, "a") as archive:
                    archive.writestr(good_name, b"preserve" if workbook else _valid_xlsx_bytes())
                for duplicate in (True, False):
                    with self.subTest(workbook=workbook, duplicate=duplicate):
                        path.write_bytes(append_member(base.getvalue(), bad_name, duplicate))
                        before = d_evg.inspect_deliverables_extended([str(root)], {})
                        self.assertTrue(before["repair_findings"])
                        if workbook:
                            self.assertIn([str(path), None, bad_name], before["unreadable_workbook_parts"])
                            path.write_bytes(_valid_xlsx_bytes())
                        else:
                            self.assertEqual(before["clean_archive_members"][str(path)], [good_name])
                            with zipfile.ZipFile(path, "w") as archive:
                                archive.writestr(bad_name, "a,b\n1,2\n")
                        dropped = d_evg.inspect_deliverables_extended([str(root)], {})
                        self.assertFalse(d_evg.compare_repair_outcome(before, dropped)["accepted"])
                        path.write_bytes(base.getvalue())
                        if not workbook:
                            with zipfile.ZipFile(path, "a") as archive:
                                archive.writestr(bad_name, "a,b\n1,2\n")
                        kept = d_evg.inspect_deliverables_extended([str(root)], {})
                        self.assertTrue(d_evg.compare_repair_outcome(before, kept)["accepted"])
                path.unlink()

    def test_zip_member_length_is_checked_even_when_crc_matches(self) -> None:
        def inflate_declared_length(raw, member):
            data = bytearray(raw)
            with zipfile.ZipFile(io.BytesIO(raw)) as archive:
                offset = archive.start_dir
                for info in archive.infolist():
                    if info.filename == member:
                        struct.pack_into("<I", data, offset + 24, info.file_size + 1)
                        return bytes(data)
                    offset += 46 + sum(struct.unpack_from("<HHH", data, offset + 28))
            self.fail(f"missing test member {member}")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("data.json", "data.bin"):
                raw = io.BytesIO()
                with zipfile.ZipFile(raw, "w") as archive:
                    archive.writestr(name, b'{"value": 1}')
                (root / "bundle.zip").write_bytes(inflate_declared_length(raw.getvalue(), name))
                result = d_evg.inspect_deliverables_extended([str(root)], {})
                self.assertEqual(result["unreadable_archive_members"][str(root / "bundle.zip")], [name])

            raw = io.BytesIO(_valid_xlsx_bytes())
            with zipfile.ZipFile(raw, "a") as archive:
                archive.writestr("custom.bin", b"test")
            for name in ("xl/worksheets/sheet1.xml", "custom.bin"):
                (root / "book.xlsx").write_bytes(inflate_declared_length(raw.getvalue(), name))
                result = d_evg.inspect_deliverables_extended([str(root)], {})
                self.assertEqual(result["unreadable_workbook_parts"], [[str(root / "book.xlsx"), None, name]])

    def test_zip_reader_rejects_prefix_crc_and_trailing_deflate_data(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for method in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                for suffix in (b"", b"trailing") if method == zipfile.ZIP_DEFLATED else (b"",):
                    with self.subTest(method=method, suffix=suffix):
                        out = io.BytesIO()
                        content = b'{"value": 1}'
                        with zipfile.ZipFile(out, "w", compression=method) as archive:
                            archive.writestr("data.json", content + (b" " if not suffix else b""))
                        data = bytearray(out.getvalue())
                        with zipfile.ZipFile(out) as archive:
                            central = archive.start_dir
                            size = archive.getinfo("data.json").compress_size
                        struct.pack_into("<III", data, 14, zlib.crc32(content), size + len(suffix), len(content))
                        struct.pack_into("<III", data, central + 16,
                                         zlib.crc32(content), size + len(suffix), len(content))
                        struct.pack_into("<I", data, len(data) - 6, central + len(suffix))
                        data[central:central] = suffix
                        path = root / "bundle.zip"
                        path.write_bytes(data)
                        result = d_evg.inspect_deliverables_extended([str(root)], {})
                        self.assertEqual(result["unreadable_archive_members"][str(path)], ["data.json"])

    def test_repair_keeps_each_sheet_and_its_populated_state(self) -> None:
        inputs = ("Inputs", [[{"v": "7"}]])
        before = _build_xlsx_bytes([("Summary", [[{"t": "e", "v": "#DIV/0!"}]]), inputs])
        summary = ("Summary", [[{"v": "3"}]])
        for nested in (False, True):
            with self.subTest(nested=nested), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)

                def inspect(raw):
                    if nested:
                        with zipfile.ZipFile(root / "bundle.zip", "w") as archive:
                            archive.writestr("report.xlsx", raw)
                    else:
                        (root / "report.xlsx").write_bytes(raw)
                    return d_evg.inspect_deliverables_extended([str(root)], {})

                original = inspect(before)
                for sheets in ([summary], [summary, ("Inputs", [])]):
                    after = inspect(_build_xlsx_bytes(sheets))
                    self.assertEqual(after["findings"], [])
                    verdict = d_evg.compare_repair_outcome(original, after)
                    self.assertEqual(verdict["reason"], "deliverable_integrity_regression")
                self.assertTrue(d_evg.compare_repair_outcome(
                    original, inspect(_build_xlsx_bytes([inputs, summary])),
                )["accepted"])

    def test_bad_spreadsheet_parent_or_encoding_preserves_sibling_findings(self) -> None:
        workbook = _valid_xlsx_bytes()
        for name, old, new in (
            ("xl/workbook.xml", b"</sheets>", b"<unexpected/></sheets>"),
            ("xl/workbook.xml", b"</sheets>", b"unexpected</sheets>"),
            ("xl/worksheets/sheet1.xml", b"</worksheet>", b"<row/><c/></worksheet>"),
            ("xl/worksheets/sheet1.xml", b"<sheetData>",
             b'<sheetPr><c r="C1" t="e"><v>#REF!</v></c></sheetPr><sheetData>'),
            ("xl/worksheets/sheet1.xml", b"<sheetData>", b"<sheetPr><sheetData/></sheetPr><sheetData>"),
            ("xl/worksheets/sheet1.xml", b"</worksheet>", b"<sheetPr><row/></sheetPr></worksheet>"),
            ("xl/worksheets/sheet1.xml", b"</worksheet>",
             b'<extLst><ext uri="test"><v>5</v></ext></extLst></worksheet>'),
            ("xl/worksheets/sheet1.xml", b"UTF-8", b"x-unknown-encoding"),
            ("xl/workbook.xml", b"UTF-8", b"x-unknown-encoding"),
        ):
            for nested in (False, True):
                with self.subTest(name=name, new=new, nested=nested), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    raw = io.BytesIO()
                    with zipfile.ZipFile(io.BytesIO(workbook)) as src, zipfile.ZipFile(raw, "w") as dst:
                        for member in src.namelist():
                            data = src.read(member)
                            dst.writestr(member, data.replace(old, new) if member == name else data)
                    if nested:
                        with zipfile.ZipFile(root / "bundle.zip", "w") as archive:
                            archive.writestr("bad.xlsx", raw.getvalue())
                            archive.writestr("sibling.xlsx", _div0_xlsx_bytes())
                    else:
                        (root / "bad.xlsx").write_bytes(raw.getvalue())
                        (root / "sibling.xlsx").write_bytes(_div0_xlsx_bytes())
                    findings = d_evg.inspect_deliverables_extended([str(root)], {})["findings"]
                    self.assertEqual(len(findings), 2)
                    self.assertTrue(any(f.startswith("INVALID_XLSX:") and "bad.xlsx" in f for f in findings))
                    self.assertTrue(any("sibling.xlsx" in f and "#DIV/0!" in f for f in findings))

    def test_existing_workbook_error_does_not_hide_new_unreadable_part(self) -> None:
        raw = io.BytesIO(_build_xlsx_bytes([], workbook_xml_override="<workbook><broken"))
        with zipfile.ZipFile(raw, "a") as archive:
            archive.writestr("custom.bin", b"Original bytes")
        corrupt = raw.getvalue().replace(b"Original bytes", b"Modified bytes")
        for nested in (False, True):
            with self.subTest(nested=nested), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)

                def write_book(data):
                    if nested:
                        with zipfile.ZipFile(root / "bundle.zip", "w") as archive:
                            archive.writestr("bad.xlsx", data)
                    else:
                        (root / "bad.xlsx").write_bytes(data)

                (root / "calc.xlsx").write_bytes(_div0_xlsx_bytes())
                write_book(raw.getvalue())
                before = d_evg.inspect_deliverables_extended([str(root)], {})
                (root / "calc.xlsx").write_bytes(_valid_xlsx_bytes())
                write_book(corrupt)
                after = d_evg.inspect_deliverables_extended([str(root)], {})
                self.assertEqual((before["total_findings"], after["total_findings"]), (2, 2))
                self.assertEqual(d_evg.compare_repair_outcome(before, after)["reason"],
                                 "deliverable_integrity_regression")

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
        corrupt = self._workbook_findings(b"not a zip at all", "/app/bad.xlsx")
        self.assertEqual(len(corrupt), 1)
        self.assertTrue(corrupt[0].startswith("INVALID_XLSX: /app/bad.xlsx"))

        missing_wb = _build_xlsx_bytes(
            [("Sheet1", [[{"v": "1"}]])], include_workbook_xml=False
        )
        res_missing = self._workbook_findings(missing_wb, "/app/nowb.xlsx")
        self.assertTrue(res_missing[0].startswith("INVALID_XLSX: /app/nowb.xlsx"))

        malformed_wb = _build_xlsx_bytes(
            [("Sheet1", [[{"v": "1"}]])], workbook_xml_override="<workbook><broken"
        )
        res_malformed = self._workbook_findings(malformed_wb, "/app/badwb.xlsx")
        self.assertTrue(res_malformed[0].startswith("INVALID_XLSX: /app/badwb.xlsx"))

    def test_empty_xlsx_zero_sheets_and_empty_cells(self) -> None:
        zero_sheets = _build_xlsx_bytes([])
        self.assertEqual(
            self._workbook_findings(zero_sheets, "/app/empty0.xlsx"),
            ["EMPTY_XLSX: /app/empty0.xlsx"],
        )

        empty_cells = _build_xlsx_bytes([("Sheet1", [[{}, {"t": "inlineStr", "is": "   "}]])])
        self.assertEqual(
            self._workbook_findings(empty_cells, "/app/empty1.xlsx"),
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
                            {"ref": "F1", "t": "str", "v": "NaN"},
                            {"ref": "G1", "t": "s", "v": "3"},
                        ]
                    ],
                )
            ],
            shared_strings=["#REF!", "#N/A", "#VALUE!"],  # index 2 unreferenced!
            rich_shared_strings=[["#N", "UM!"]],  # index 3 -> "#NUM!"
        )
        findings = self._workbook_findings(raw, "/app/calc.xlsx")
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
            self.assertEqual(len(res["findings"]), pre_exit_gate.MAX_FINDINGS)
            self.assertEqual(res["total_findings"], 34)
            self.assertEqual(res["findings"], sorted(res["findings"]))

        # Verify XML byte bound rejects oversized member cleanly.
        with patch.object(d_evg, "MAX_XLSX_MEMBER_XML_BYTES", 32):
            bounded = self._workbook_findings(_valid_xlsx_bytes(), "/app/bigxml.xlsx")
            self.assertEqual(len(bounded), 1)
            self.assertTrue(bounded[0].startswith("UNVERIFIED_XLSX: /app/bigxml.xlsx"))

    def test_long_table_header_does_not_amplify_defect_report(self) -> None:
        placeholder_rows = 2048
        header = "metric_" + "x" * 4096
        for suffix, separator, nested in (("csv", ",", False), ("tsv", "\t", True)):
            with self.subTest(suffix=suffix), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                table = f"results.{suffix}"
                (root / "calc.xlsx").write_bytes(_div0_xlsx_bytes())

                def write_table(first, last):
                    raw = (f"{header}{separator}units\n{first}{separator}1\n"
                           + f"NaN{separator}1\n" * (placeholder_rows - 1)
                           + f"{last}{separator}1\n")
                    if nested:
                        with zipfile.ZipFile(root / "bundle.zip", "w") as archive:
                            archive.writestr(table, raw)
                    else:
                        (root / table).write_text(raw, encoding="utf-8")

                write_table("NaN", "1")
                tracemalloc.start()
                try:
                    before = d_evg.inspect_deliverables_extended([str(root)], {})
                    _, peak = tracemalloc.get_traced_memory()
                finally:
                    tracemalloc.stop()
                self.assertLess(peak, 8 * 1024 * 1024)
                self.assertEqual(len(before["findings"]), 20)
                self.assertEqual(before["total_findings"], placeholder_rows + 1)
                self.assertEqual(len(before["defect_counts"]), placeholder_rows + 1)

                write_table("1", "NaN")
                moved = d_evg.inspect_deliverables_extended([str(root)], {})
                self.assertEqual(d_evg.compare_repair_outcome(before, moved)["reason"],
                                 "new_defects_introduced")
                write_table("1", "1")
                improved = d_evg.inspect_deliverables_extended([str(root)], {})
                self.assertEqual(improved["total_findings"], placeholder_rows)
                self.assertEqual(d_evg.compare_repair_outcome(before, improved)["reason"],
                                 "strict_improvement")

    def test_header_swap_cannot_move_a_placeholder_to_a_clean_column(self) -> None:
        for ext, sep in (("csv", ","), ("tsv", "\t")):
            for archived in (False, True):
                with self.subTest(ext=ext, archived=archived), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    workbook = root / "calc.xlsx"
                    workbook.write_bytes(_div0_xlsx_bytes())
                    name = f"results.{ext}"

                    def inspect(first, second):
                        table = f"{first}{sep}{second}\nNaN{sep}42\n"
                        if archived:
                            with zipfile.ZipFile(root / "bundle.zip", "w") as archive:
                                archive.writestr(name, table)
                        else:
                            (root / name).write_bytes(table.encode("utf-8"))
                        return d_evg.inspect_deliverables_extended([str(root)], {})

                    before = inspect("pressure", "temperature")
                    workbook.write_bytes(_valid_xlsx_bytes())
                    after = inspect("temperature", "pressure")
                    self.assertEqual((before["total_findings"], after["total_findings"]), (2, 1))
                    self.assertEqual(d_evg.compare_repair_outcome(before, after)["reason"],
                                     "new_defects_introduced")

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
                result = d_evg.inspect_deliverables_extended([str(root)], {})
                self.assertEqual(result["total_findings"], 2)
                self.assertTrue(all(f.startswith(code + ":") for f in result["findings"]))
                self.assertEqual(result["inspection_incomplete"], code == "UNVERIFIED_XLSX")

    def test_whitespace_shared_text_and_textual_numbers(self) -> None:
        blank = _build_xlsx_bytes([("S", [[{"t": "s", "v": "0"}]])], shared_strings=[" \t "])
        self.assertEqual(self._workbook_findings(blank, "blank.xlsx"), ["EMPTY_XLSX: blank.xlsx"])
        text = _build_xlsx_bytes([("S", [[{"t": "str", "v": "1E999"}]])])
        self.assertEqual(self._workbook_findings(text, "id.xlsx"), [])
        numeric = _build_xlsx_bytes([("S", [[{"t": "n", "v": "1E999"}]])])
        self.assertIn("non-finite float", self._workbook_findings(numeric, "numeric.xlsx")[0])

    def test_structured_member_limit_does_not_block_workbook_siblings_or_parts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            book = io.BytesIO(_div0_xlsx_bytes())
            oversized = b"x" * (9 * 1024 * 1024)
            with zipfile.ZipFile(book, "a", zipfile.ZIP_DEFLATED) as workbook:
                workbook.writestr("custom.csv", oversized)
            with zipfile.ZipFile(root / "bundle.zip", "w", zipfile.ZIP_DEFLATED) as archive:
                archive.writestr("data.csv", oversized)
                archive.writestr("nested.xlsx", book.getvalue())
            result = d_evg.inspect_deliverables_extended([str(root)], {})
            self.assertEqual(len(result["findings"]), 2)
            self.assertTrue(any(f.startswith("UNVERIFIED_ZIP_MEMBER:") and "::data.csv" in f
                                for f in result["findings"]))
            self.assertTrue(result["inspection_incomplete"])
            self.assertEqual(len(result["repair_findings"]), 1)
            self.assertIn("::nested.xlsx!Sheet1!B2 (formula error #DIV/0!)", result["repair_findings"][0])

    def test_unverified_zip_members_cannot_fill_the_actionable_finding_cap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            oversized = b"x" * (9 * 1024 * 1024)
            with zipfile.ZipFile(Path(tmp) / "bundle.zip", "w", zipfile.ZIP_DEFLATED) as archive:
                for index in range(20):
                    archive.writestr(f"{index}.csv", oversized)
                archive.writestr("nested.xlsx", _div0_xlsx_bytes())
            result = d_evg.inspect_deliverables_extended([tmp], {})
            self.assertEqual(result["total_findings"], 21)
            self.assertEqual(len(result["findings"]), 20)
            finding, = result["repair_findings"]
            self.assertIn("::nested.xlsx!Sheet1!B2 (formula error #DIV/0!)", finding)
            self.assertIn(finding, result["findings"])
            self.assertTrue(acp_driver.should_trigger_d_evg(result, 1000)[0])

    def test_expansion_limit_does_not_skip_readable_zip_members_or_workbook_parts(self) -> None:
        def add_large_member(archive):
            chunk = b"x" * (1024 * 1024)
            with archive.open("a-large.bin", "w") as member:
                for _ in range(65):
                    member.write(chunk)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            book = io.BytesIO(_div0_xlsx_bytes())
            with zipfile.ZipFile(book, "a", zipfile.ZIP_DEFLATED) as workbook:
                add_large_member(workbook)
            (root / "direct.xlsx").write_bytes(book.getvalue())
            with zipfile.ZipFile(root / "bundle.zip", "w", zipfile.ZIP_DEFLATED) as bundle:
                add_large_member(bundle)
                bundle.writestr("nested.xlsx", _div0_xlsx_bytes())
            report = d_evg.inspect_deliverables_extended([str(root)], {})
            self.assertTrue(report["inspection_incomplete"])
            self.assertEqual(len(report["findings"]), 4)
            self.assertTrue(any(f.startswith("UNVERIFIED_XLSX:") and "direct.xlsx" in f
                                and "a-large.bin" in f for f in report["findings"]))
            self.assertTrue(any(f.startswith("UNVERIFIED_ZIP_MEMBER:") and "bundle.zip::a-large.bin" in f
                                for f in report["findings"]))
            for label in ("direct.xlsx", "bundle.zip::nested.xlsx"):
                self.assertTrue(any(f"{label}!Sheet1!B2 (formula error #DIV/0!)" in f
                                    for f in report["repair_findings"]))

    def test_display_cap_cannot_mask_new_defect_or_archive_disappearance(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            many, clean, bundle = (root / name for name in ("a.json", "z.xlsx", "bundle.zip"))
            many.write_text(json.dumps(["todo"] * 31), encoding="utf-8")
            clean.write_bytes(_valid_xlsx_bytes())
            with zipfile.ZipFile(bundle, "w") as archive:
                archive.writestr("ok.xlsx", _valid_xlsx_bytes())
                archive.writestr("empty.txt", b"")
            before = d_evg.inspect_deliverables_extended([str(root)], {})
            many.write_text(json.dumps(["todo"] * 22), encoding="utf-8")
            clean.write_bytes(_div0_xlsx_bytes())
            after = d_evg.inspect_deliverables_extended([str(root)], {})
            self.assertLess(after["total_findings"], before["total_findings"])
            self.assertFalse(any("z.xlsx" in finding for finding in after["findings"]))
            self.assertEqual(d_evg.compare_repair_outcome(before, after)["regressed_files"], [str(clean)])
            clean.write_bytes(_valid_xlsx_bytes())
            bundle.unlink()
            after = d_evg.inspect_deliverables_extended([str(root)], {})
            self.assertEqual(d_evg.compare_repair_outcome(before, after)["missing_deliverables"], [str(bundle)])

    def test_compare_repair_outcome_monotonic_rules(self) -> None:
        before = {
            "defect_counts": {"B2 error": 1, "B3 error": 1},
            "total_findings": 2,
            "checked_files": ["/app/calc.xlsx", "/app/summary.json"],
            "defective_files": ["/app/calc.xlsx"],
            "file_sizes": {"/app/calc.xlsx": 4000, "/app/summary.json": 120},
            "gate_error": None,
        }

        # 1. All defects resolved -> accept
        clean = {
            "defect_counts": {},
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
            "defect_counts": {"B3 error": 1},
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
            "defect_counts": {"invalid JSON": 1},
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
            "defect_counts": {},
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
            "defect_counts": {"empty JSON": 1},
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

    def test_strict_repair_rejects_exchanged_defects(self) -> None:
        error, fixed = {"t": "e", "v": "#DIV/0!"}, {"v": "1"}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            book = root / "calc.xlsx"
            book.write_bytes(_build_xlsx_bytes([("S", [[error], [error], [fixed]])]))
            before = d_evg.inspect_deliverables_extended([str(root)], {})
            self.assertEqual(before["total_findings"], 2)
            book.write_bytes(_build_xlsx_bytes([("S", [[fixed], [fixed], [error]])]))
            after = d_evg.inspect_deliverables_extended([str(root)], {})
            self.assertEqual(after["total_findings"], 1)
            self.assertEqual(d_evg.compare_repair_outcome(before, after)["reason"],
                             "new_defects_introduced")
            book.write_bytes(_build_xlsx_bytes([("S", [[fixed], [fixed], [fixed]])]))
            (root / "extra.json").write_text("{", encoding="utf-8")
            after = d_evg.inspect_deliverables_extended([str(root)], {})
            self.assertEqual(after["total_findings"], 1)
            self.assertEqual(d_evg.compare_repair_outcome(before, after)["reason"],
                             "new_defects_introduced")

    def test_repair_cannot_move_a_defect_to_a_colliding_display_location(self) -> None:
        for nested in (False, True):
            with self.subTest(nested=nested), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)

                def inspect(data):
                    if nested:
                        with zipfile.ZipFile(root / "bundle.zip", "w") as archive:
                            archive.writestr("results.json", data)
                    else:
                        (root / "results.json").write_text(data, encoding="utf-8")
                    return d_evg.inspect_deliverables_extended([str(root)], {})

                before = inspect('{"a.b":"TODO","x":"TODO"}')
                partial = inspect('{"a.b":"TODO","x":1}')
                moved = inspect('{"a":{"b":"TODO"},"x":1}')
                self.assertEqual(partial["findings"], moved["findings"])
                self.assertTrue(d_evg.compare_repair_outcome(before, partial)["accepted"])
                self.assertEqual(d_evg.compare_repair_outcome(before, moved)["reason"],
                                 "new_defects_introduced")

    def test_blank_inline_string_is_valid_but_not_populated(self) -> None:
        for nested in (False, True):
            with self.subTest(nested=nested), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                blank = {"t": "inlineStr"}

                def inspect(rows):
                    raw = _build_xlsx_bytes([("S", rows)])
                    if nested:
                        with zipfile.ZipFile(root / "bundle.zip", "w") as archive:
                            archive.writestr("calc.xlsx", raw)
                    else:
                        (root / "calc.xlsx").write_bytes(raw)
                    return d_evg.inspect_deliverables_extended([str(root)], {})["findings"]

                self.assertEqual(inspect([[{"v": "1"}], [blank]]), [])
                self.assertTrue(inspect([[blank]])[0].startswith("EMPTY_XLSX:"))
                for payload in ("f", "v"):
                    self.assertTrue(inspect([[{"v": "1"}], [{**blank, payload: "1"}]])[0]
                                    .startswith("INVALID_XLSX:"))

    def test_captured_generation_must_match_inspected_bytes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            book = root / "calc.xlsx"
            book.write_bytes(_div0_xlsx_bytes())
            before = d_evg.inspect_deliverables_extended([str(root)], {})
            same = book.read_bytes()
            record = {"size_bytes": len(same), "sha256": hashlib.sha256(same).hexdigest()}
            self.assertTrue(d_evg.captured_generation_matches(before, {str(book): record}))
            changed = _valid_xlsx_bytes()
            record = {"size_bytes": len(same), "sha256": hashlib.sha256(changed).hexdigest()}
            self.assertFalse(d_evg.captured_generation_matches(before, {str(book): record}))
            self.assertFalse(d_evg.captured_generation_matches(before, {}))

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
    async def test_formula_repair_preserves_caches_for_surviving_formulas(self) -> None:
        valid = {"v": "200"}
        cases = (
            ("", {}, valid, False),
            ("#DIV/0!", {}, valid, False),
            ("#DIV/0!", {"v": ""}, valid, False),
            ("#DIV/0!", {"v": "50"}, {}, False),
            ("#DIV/0!", {"v": "50"}, {"v": ""}, False),
            ("#DIV/0!", {"t": "str"}, valid, False),
            ("#DIV/0!", {"t": "str", "v": ""}, valid, True),
            ("#DIV/0!", {"v": "50"}, valid, True),
        )
        for nested in (False, True):
            for error_value, repaired_cache, sibling_cache, accepted in cases:
                with self.subTest(nested=nested, error_value=error_value, repaired_cache=repaired_cache,
                                  sibling_cache=sibling_cache), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    artifact = root / ("bundle.zip" if nested else "calc.xlsx")

                    def wrap(raw):
                        if not nested:
                            return raw
                        payload = io.BytesIO()
                        with zipfile.ZipFile(payload, "w") as archive:
                            archive.writestr("calc.xlsx", raw)
                        return payload.getvalue()

                    def write(data):
                        command = f"WRITE_B64 /app/{artifact.name} " + base64.b64encode(data).decode("ascii")
                        return make_tool_reply([("write", "bash", {"command": command})])

                    def book(formula, cache, sibling):
                        return wrap(_build_xlsx_bytes([("Sheet1", [
                            [{"ref": "B1", "v": "100"}],
                            [{"ref": "B2", "f": formula, **cache},
                             {"ref": "C2", "f": "B1*2", **sibling}],
                        ])]))

                    original = book("B1/0", {"t": "e", "v": error_value}, valid)
                    if not error_value:
                        formula = "B1/0"
                    else:
                        formula = 'IFERROR(B1/0,"")' if repaired_cache.get("t") == "str" else "B1/2"
                    repair = book(formula, repaired_cache, sibling_cache)
                    client = ScriptedModelClient([
                        write(original), make_text_reply("Original summary"),
                        write(repair), make_text_reply("Repair summary"),
                    ])
                    server, url = await _start_serve_ws(
                        client, env={"HARNESS_D_EVG": "true"}, gate=PreExitGateBridge(),
                    )
                    evaluator = _WorkspaceMockEvaluator(root)
                    try:
                        done = await evaluator.run_task(url, "Build calc")
                    finally:
                        server.close()
                        await server.wait_closed()
                    self.assertEqual(len(client.requests), 4)
                    self.assertEqual(artifact.read_bytes(), repair if accepted else original)
                    self.assertEqual(done["final_message"], "Repair summary" if accepted else "Original summary")
                    if not accepted:
                        self.assertTrue(any("reason=post_repair_inspection_incomplete" in line
                                            and "rollback_complete=True" in line for line in evaluator.logs),
                                        evaluator.logs)

    async def test_rejected_repair_rolls_back_with_aliased_workdir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            artifact = root / "calc.xlsx"
            original = _div0_xlsx_bytes()
            command = "WRITE_B64 /custom/calc.xlsx " + base64.b64encode(original).decode("ascii")
            client = ScriptedModelClient([
                make_tool_reply([("solve", "bash", {"command": command})]),
                make_text_reply("Original summary"),
                make_tool_reply([("repair", "write_file", {"path": "/custom/calc.xlsx", "content": "broken"})]),
                make_text_reply("Repair summary"),
            ])
            evaluator = _WorkspaceMockEvaluator(root, workdir="/custom/.")
            server, url = await _start_serve_ws(
                client, env={"HARNESS_D_EVG": "true"}, gate=PreExitGateBridge(),
            )
            try:
                done = await evaluator.run_task(url, "Build calc")
            finally:
                server.close()
                await server.wait_closed()
            self.assertEqual(done["final_message"], "Original summary")
            self.assertEqual(artifact.read_bytes(), original)
            self.assertTrue(any("rollback_complete=True" in line for line in evaluator.logs), evaluator.logs)

    async def test_rollback_is_incomplete_if_restored_file_changes_after_restore(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            artifact = root / "calc.xlsx"
            original = _div0_xlsx_bytes()
            client = ScriptedModelClient([
                make_tool_reply([("solve", "bash", {"command": "WRITE_B64 /app/calc.xlsx "
                                                   + base64.b64encode(original).decode("ascii")})]),
                make_text_reply("Original summary"),
                make_tool_reply([("repair", "write_file", {"path": "/app/calc.xlsx", "content": "broken"})]),
                make_text_reply("Repair summary"),
            ])
            command = snapshot_helpers._session_file_command

            async def export_after_restore(session, request, **kwargs):
                response = await command(session, request, **kwargs)
                if request["op"] == "finish" and request["path"] == "/app/calc.xlsx":
                    artifact.write_bytes(b"background export")
                return response

            server, url = await _start_serve_ws(
                client, env={"HARNESS_D_EVG": "true"}, gate=PreExitGateBridge(),
            )
            evaluator = _WorkspaceMockEvaluator(root)
            try:
                with patch.object(snapshot_helpers, "_session_file_command", side_effect=export_after_restore):
                    done = await evaluator.run_task(url, "Build calc")
            finally:
                server.close()
                await server.wait_closed()
            self.assertEqual(done["final_message"], "Original summary")
            self.assertTrue(any("rollback=true rollback_complete=False" in line for line in evaluator.logs),
                            evaluator.logs)

    async def test_repair_summary_timeout_restores_the_original_workbook(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            book = root / "calc.xlsx"
            original, repaired = _div0_xlsx_bytes(), _valid_xlsx_bytes()
            bytes_at_timeout = []

            def write(data):
                command = "WRITE_B64 /app/calc.xlsx " + base64.b64encode(data).decode("ascii")
                return make_tool_reply([("write", "bash", {"command": command})])

            def timeout_in_wrap_up(_request):
                bytes_at_timeout.append(book.read_bytes())
                raise asyncio.TimeoutError

            client = ScriptedModelClient([
                write(original), make_text_reply("Original summary"), write(repaired),
                asyncio.TimeoutError(), timeout_in_wrap_up,
            ])
            server, url = await _start_serve_ws(
                client, env={"HARNESS_D_EVG": "true"}, gate=PreExitGateBridge(),
            )
            evaluator = _WorkspaceMockEvaluator(root)
            try:
                done = await evaluator.run_task(url, "Build calc")
            finally:
                server.close()
                await server.wait_closed()
            self.assertEqual(len(client.requests), 5)
            self.assertEqual(bytes_at_timeout, [repaired])
            self.assertEqual(done["final_message"], "Original summary")
            self.assertEqual(book.read_bytes(), original)
            self.assertTrue(any("reason=repair_error" in line and "rollback_complete=True" in line
                                for line in evaluator.logs), evaluator.logs)

    async def test_cut_reply_in_the_optional_repair_is_not_retried(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            command = "WRITE_B64 /app/calc.xlsx " + base64.b64encode(_div0_xlsx_bytes()).decode("ascii")
            cut = make_text_reply("Partial repair summary")
            cut.finish_reason = "length"
            client = ScriptedModelClient([
                make_tool_reply([("write", "bash", {"command": command})]),
                make_text_reply("Original summary"), cut,
            ])
            server, url = await _start_serve_ws(
                client, env={"HARNESS_D_EVG": "true"}, gate=PreExitGateBridge(),
            )
            evaluator = _WorkspaceMockEvaluator(root)
            try:
                done = await evaluator.run_task(url, "Build calc")
            finally:
                server.close()
                await server.wait_closed()
            self.assertEqual(len(client.requests), 3)
            self.assertEqual(done["final_message"], "Original summary")
            self.assertTrue(any("reason=repair_error" in line and "rollback_complete=True" in line
                                for line in evaluator.logs), evaluator.logs)

    async def test_failed_evaluator_chunk_reply_preserves_workbook_finding(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "results.csv").write_text("a,b\n1,2\n", encoding="utf-8")
            client = ScriptedModelClient([
                make_tool_reply([
                    ("solve", "bash", {"command": "WRITE_B64 /app/calc.xlsx "
                                       + base64.b64encode(_div0_xlsx_bytes()).decode("ascii")}),
                    ("csv", "write_file", {"path": "/app/results.csv", "content": "a,b\n2,3\n"}),
                ]),
                make_text_reply("Original summary"),
                make_text_reply("Retry summary"),
            ])
            evaluator = _WorkspaceMockEvaluator(root)
            handle = evaluator._handle_exec
            rejected = False

            def reject_chunk(msg):
                nonlocal rejected
                cmd = msg["command"]
                if cmd.startswith("PY=") and (root / "calc.xlsx").exists():
                    request = json.loads(shlex.split(cmd.split(" && ", 1)[1])[-1])
                    if request.get("path") == "/app/results.csv" and "source_length" in request:
                        rejected = True
                        return {"ok": False, "error": "could not read content chunk"}
                return handle(msg)

            server, url = await _start_serve_ws(
                client, env={"HARNESS_D_EVG": "true"}, gate=PreExitGateBridge(),
            )
            try:
                with patch.object(evaluator, "_handle_exec", side_effect=reject_chunk):
                    await evaluator.run_task(url, "Build calc")
            finally:
                server.close()
                await server.wait_closed()
            self.assertTrue(rejected)
            self.assertTrue(any("codes=UNVERIFIED_STRUCTURED_INPUT,XLSX_DEFECT" in line
                                for line in evaluator.logs), evaluator.logs)

    async def test_repair_preserves_cited_only_scope_and_input_directories(self) -> None:
        for remove_input in (False, True):
            with self.subTest(remove_input=remove_input), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                input_dir = root / ".input" / "empty"
                input_dir.mkdir(parents=True)
                broken, fixed = _div0_xlsx_bytes(), _valid_xlsx_bytes()
                cited = "/app/.results/calc.xlsx"
                original = f"Wrote {cited}"
                client = ScriptedModelClient([
                    make_tool_reply([("solve", "bash", {"command": f"WRITE_B64 {cited} "
                                                       + base64.b64encode(broken).decode("ascii")})]),
                    make_text_reply(original),
                    make_tool_reply([("repair", "bash", {"command": f"WRITE_B64 {cited} "
                                                        + base64.b64encode(fixed).decode("ascii")})]),
                    make_text_reply("Fixed the formula"),
                ])
                evaluator = _WorkspaceMockEvaluator(root)
                handle_exec = evaluator._handle_exec

                def exec_and_remove(msg):
                    if remove_input and msg["command"].endswith(base64.b64encode(fixed).decode("ascii")):
                        input_dir.rmdir()
                    return handle_exec(msg)

                server, url = await _start_serve_ws(
                    client, env={"HARNESS_D_EVG": "true"}, gate=PreExitGateBridge(),
                )
                try:
                    with patch.object(evaluator, "_handle_exec", side_effect=exec_and_remove):
                        done = await evaluator.run_task(url, "Build calc")
                finally:
                    server.close()
                    await server.wait_closed()
                self.assertEqual(len(client.requests), 4)
                self.assertEqual(done["final_message"], original if remove_input else "Fixed the formula",
                                 evaluator.logs)
                self.assertEqual((root / ".results" / "calc.xlsx").read_bytes(), broken if remove_input else fixed)
                self.assertTrue(input_dir.is_dir())
                if remove_input:
                    self.assertTrue(any("reason=pre_existing_input_changed" in line for line in evaluator.logs),
                                    evaluator.logs)

    async def test_cited_unchanged_inputs_stay_protected(self) -> None:
        def zipped(text):
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as archive:
                archive.writestr("data.csv", text)
            return buf.getvalue()

        for kind in ("archive", "empty_file", "hidden_file"):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                if kind == "archive":
                    name, cited, changed = "bundle.zip", "/app/bundle.zip::data.csv", zipped("a,b\n9,9\n")
                    (root / name).write_bytes(zipped("a,b\n1,2\n"))
                elif kind == "empty_file":
                    name, changed = "notes.csv", b"a,b\n9,9\n"
                    cited = f"/app/{name}"
                    (root / name).write_bytes(b"")
                else:
                    name, changed = ".inputs/assumptions.csv", b"a,b\n9,9\n"
                    cited = f"/app/{name}"
                    (root / ".inputs").mkdir()
                    (root / name).write_bytes(b"a,b\n1,2\n")
                input_bytes = (root / name).read_bytes()
                broken, fixed = _div0_xlsx_bytes(), _valid_xlsx_bytes()
                original = f"Wrote /app/calc.xlsx from `{cited}`"

                def write(call_id, path, data):
                    return (call_id, "bash", {"command": f"WRITE_B64 {path} "
                                              + base64.b64encode(data).decode("ascii")})

                client = ScriptedModelClient([
                    make_tool_reply([write("solve", "/app/calc.xlsx", broken)]),
                    make_text_reply(original),
                    make_tool_reply([write("repair", "/app/calc.xlsx", fixed),
                                     write("input", f"/app/{name}", changed)]),
                    make_text_reply("Fixed the formula"),
                ])
                server, url = await _start_serve_ws(
                    client, env={"HARNESS_D_EVG": "true"}, gate=PreExitGateBridge(),
                )
                try:
                    evaluator = _WorkspaceMockEvaluator(root)
                    done = await evaluator.run_task(url, "Build calc")
                finally:
                    server.close()
                    await server.wait_closed()
                self.assertEqual(len(client.requests), 4)
                self.assertEqual(done["final_message"], original, evaluator.logs)
                self.assertEqual((root / "calc.xlsx").read_bytes(), broken)
                self.assertEqual((root / name).read_bytes(), input_bytes)
                self.assertTrue(any("reason=pre_existing_input_changed" in line for line in evaluator.logs),
                                evaluator.logs)

    async def test_repair_rolls_back_when_inspected_deliverable_changes_before_acceptance(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            output = root / "calc.xlsx"
            original = "Wrote /app/calc.xlsx"
            broken = _div0_xlsx_bytes()

            def write(data):
                return make_tool_reply([("write", "bash", {
                    "command": "WRITE_B64 /app/calc.xlsx " + base64.b64encode(data).decode("ascii"),
                })])

            exported = []

            async def finish_input_check(*args):
                unchanged = await session_inputs_unchanged(*args)
                if not exported:
                    self.assertTrue(unchanged)
                    output.write_bytes(b"incomplete export")
                    exported.append(True)
                return unchanged

            client = ScriptedModelClient([
                write(broken), make_text_reply(original),
                write(_valid_xlsx_bytes()), make_text_reply("Fixed the formula"),
            ])
            server, url = await _start_serve_ws(
                client, env={"HARNESS_D_EVG": "true"}, gate=PreExitGateBridge(),
            )
            evaluator = _WorkspaceMockEvaluator(root)
            try:
                with patch("harness.agent.session_inputs_unchanged", side_effect=finish_input_check):
                    done = await evaluator.run_task(url, "Build calc")
            finally:
                server.close()
                await server.wait_closed()
            self.assertEqual(done["final_message"], original)
            self.assertEqual(output.read_bytes(), broken)
            self.assertTrue(any("reason=verdict_generation_mismatch" in line for line in evaluator.logs),
                            evaluator.logs)

    async def test_repair_skipped_when_deliverable_changes_before_capture(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            client = ScriptedModelClient([
                make_tool_reply([("solve", "bash", {"command": "WRITE_B64 /app/calc.xlsx "
                                                   + base64.b64encode(_div0_xlsx_bytes()).decode("ascii")})]),
                make_text_reply("Original summary"),
            ])
            gate = PreExitGateBridge()
            clean = _valid_xlsx_bytes()

            async def finish_background_write(*args, **kwargs):
                (root / "calc.xlsx").write_bytes(clean)
                return await snapshot_via_session(*args, **kwargs)

            server, url = await _start_serve_ws(client, env={"HARNESS_D_EVG": "true"}, gate=gate)
            try:
                with patch("harness.agent.snapshot_via_session", side_effect=finish_background_write):
                    evaluator = _WorkspaceMockEvaluator(root)
                    done = await evaluator.run_task(url, "Build calc")
            finally:
                server.close()
                await server.wait_closed()
            self.assertEqual(len(client.requests), 2)
            self.assertEqual(done["final_message"], "Original summary")
            self.assertEqual((root / "calc.xlsx").read_bytes(), clean)
            self.assertIn("d_evg: reason=snapshot_unavailable repair_skipped=true rollback=false",
                          evaluator.logs)

    async def test_repair_skipped_when_absence_changes_before_capture(self) -> None:
        for cited in (False, True):
            with self.subTest(cited=cited), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                if cited:
                    (root / ".results").mkdir()
                    artifact = root / ".results" / "report.xlsx"
                    original = "Included `/app/.results/report.xlsx`."
                else:
                    artifact = root / "report.xlsx"
                    original = "Export is ready."
                client = ScriptedModelClient([make_text_reply(original)])
                gate = PreExitGateBridge()
                async def finish_background_export(*args, **kwargs):
                    artifact.write_bytes(_valid_xlsx_bytes())
                    return await snapshot_via_session(*args, **kwargs)

                server, url = await _start_serve_ws(client, env={"HARNESS_D_EVG": "true"}, gate=gate)
                try:
                    with patch("harness.agent.snapshot_via_session", side_effect=finish_background_export):
                        evaluator = _WorkspaceMockEvaluator(root)
                        done = await evaluator.run_task(url, "Build calc")
                finally:
                    server.close()
                    await server.wait_closed()
                self.assertEqual(len(client.requests), 1)
                self.assertEqual(done["final_message"], original)
                self.assertTrue(artifact.exists())
                self.assertIn("d_evg: reason=snapshot_unavailable repair_skipped=true rollback=false",
                              evaluator.logs)

    async def test_background_export_during_snapshot_skips_repair(self) -> None:
        for replace_input in (False, True):
            with self.subTest(replace_input=replace_input), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                original = _div0_xlsx_bytes()
                late = root / (".input" if replace_input else "late.dat")
                if replace_input:
                    late.write_bytes(b"before")
                client = ScriptedModelClient([
                    make_tool_reply([("solve", "bash", {"command": "WRITE_B64 /app/calc.xlsx "
                                                       + base64.b64encode(original).decode("ascii")})]),
                    make_text_reply("Original summary"),
                ])
                command = snapshot_helpers._session_file_command

                async def export_after_read(session, request, **kwargs):
                    response = await command(session, request, **kwargs)
                    if request["op"] == "read" and request["path"] == "/app/calc.xlsx":
                        late.write_bytes(b"updated input")
                    return response

                server, url = await _start_serve_ws(
                    client, env={"HARNESS_D_EVG": "true"}, gate=PreExitGateBridge(),
                )
                evaluator = _WorkspaceMockEvaluator(root)
                try:
                    with patch.object(snapshot_helpers, "_session_file_command", side_effect=export_after_read):
                        done = await evaluator.run_task(url, "Build calc")
                finally:
                    server.close()
                    await server.wait_closed()
                self.assertEqual(len(client.requests), 2)
                self.assertEqual(done["final_message"], "Original summary")
                self.assertEqual((root / "calc.xlsx").read_bytes(), original)
                self.assertEqual(late.read_bytes(), b"updated input")
                self.assertIn("d_evg: reason=snapshot_unavailable repair_skipped=true rollback=false",
                              evaluator.logs)

    async def test_repair_cannot_drop_unresolved_citation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "staging").mkdir()
            original = "Wrote /app/good.txt and /app/output/report.txt"
            client = ScriptedModelClient([
                make_tool_reply([("solve", "write_file", {"path": "/app/good.txt", "content": "success"})]),
                make_text_reply(original),
                make_tool_reply([("repair", "write_file", {"path": "/app/staging/report.txt", "content": "unrelated"})]),
                make_text_reply("Wrote /app/good.txt"),
            ])
            server, url = await _start_serve_ws(
                client, env={"HARNESS_D_EVG": "true"}, gate=PreExitGateBridge(),
            )
            try:
                evaluator = _WorkspaceMockEvaluator(root)
                done = await evaluator.run_task(url, "Build two reports")
            finally:
                server.close()
                await server.wait_closed()
            self.assertEqual(len(client.requests), 4)
            self.assertEqual(done["final_message"], original)
            self.assertFalse((root / "staging" / "report.txt").exists())
            self.assertTrue(any("reason=zero_progress before=1 after=1 rollback=true" in line
                                for line in evaluator.logs))

    async def test_rollback_cancellation_reports_the_phase_and_stops_io(self) -> None:
        for phase in ("interrupted_cancelled", "completed_unverified_cancelled"):
            with self.subTest(phase=phase), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                before = _div0_xlsx_bytes()
                client = ScriptedModelClient([
                    make_tool_reply([("solve", "bash", {"command": "WRITE_B64 /app/calc.xlsx "
                                                       + base64.b64encode(before).decode("ascii")})]),
                    make_text_reply("Original summary"),
                    make_tool_reply([("repair", "write_file", {"path": "/app/calc.xlsx", "content": "broken"})]),
                    make_text_reply("Repair summary"),
                ])
                gate = PreExitGateBridge()
                original_command = snapshot_helpers._session_file_command
                cancelled = False

                async def inventory(*args, **kwargs):
                    nonlocal cancelled
                    self.assertFalse(cancelled)
                    self.assertEqual(phase, "completed_unverified_cancelled")
                    cancelled = True
                    raise taskbridge.Cancelled()

                async def file_command(session, request, **kwargs):
                    nonlocal cancelled
                    self.assertFalse(cancelled)
                    response = await original_command(session, request, **kwargs)
                    if request["op"] == "write" and phase == "interrupted_cancelled":
                        cancelled = True
                        raise taskbridge.Cancelled()
                    return response

                server, url = await _start_serve_ws(client, env={"HARNESS_D_EVG": "true"}, gate=gate)
                try:
                    with (patch.object(snapshot_helpers, "session_inputs_unchanged", side_effect=inventory),
                          patch.object(snapshot_helpers, "_session_file_command", side_effect=file_command)):
                        evaluator = _WorkspaceMockEvaluator(root)
                        done = await evaluator.run_task(url, "Build calc")
                finally:
                    server.close()
                    await server.wait_closed()
                self.assertTrue(cancelled)
                self.assertIn(f"d_evg: accepted=false rollback={phase}", evaluator.logs)
                self.assertEqual(done["final_message"], "Original summary")
                self.assertEqual((root / "calc.xlsx").read_bytes(),
                                 before if phase == "completed_unverified_cancelled" else b"broken")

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
    def test_legacy_rollback_hashes_the_destination_only_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            workspace, backup = root / "work", root / "backup"
            report = workspace / "output" / "report.csv"
            report.parent.mkdir(parents=True)
            report.write_bytes(b"a,b\r\n1,2\r\n")
            acp_driver.wm.snapshot_outputs(workspace, backup)
            report.write_bytes(b"edited")
            with patch.object(acp_driver.wm, "_sha256_file", wraps=acp_driver.wm._sha256_file) as digest:
                result = acp_driver.wm.rollback_outputs(workspace, backup)
            self.assertTrue(result["rollback_complete"], result)
            self.assertTrue(result["all_hashes_verified"], result)
            self.assertEqual(report.read_bytes(), b"a,b\r\n1,2\r\n")
            self.assertEqual(sum(call.args == (report,) for call in digest.call_args_list), 1)

    def test_only_legacy_rollback_accepts_a_snapshot_without_episode_identity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            workspace, legacy, full = root / "work", root / "legacy", root / "full"
            output = workspace / "output" / "report.csv"
            output.parent.mkdir(parents=True)
            original = b"before\r\n"
            output.write_bytes(original)
            acp_driver.wm.snapshot_outputs(workspace, legacy)
            with patch.dict(sys.modules, {"snapshot": snapshot_helpers}):
                receipt = acp_driver.wm.snapshot_episode_outputs(
                    workspace, full, owner="d" * 32, full_workspace=True,
                )
                receipt.pop("snapshot_identity")
                metadata = full / "snapshot_meta.json"
                metadata.chmod(0o600)
                metadata.write_text(json.dumps(receipt), encoding="utf-8")
                output.write_bytes(b"edited")
                with self.assertRaisesRegex(ValueError, "requires the episode snapshot identity"):
                    acp_driver.wm.rollback_outputs(workspace, full, expected_snapshot=receipt)
            self.assertEqual(output.read_bytes(), b"edited")
            self.assertTrue(acp_driver.wm.rollback_outputs(workspace, legacy)["rollback_complete"])
            self.assertEqual(output.read_bytes(), original)

    @unittest.skipUnless(os.name == "posix", "requires POSIX directory modes")
    def test_full_workspace_rollback_recovers_access_and_keeps_partial_inventory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            workspace, backup = root / "work", root / "backup"
            blocked, sealed, readonly = (workspace / name for name in ("blocked", "sealed", "readonly"))
            for folder in (blocked, sealed, readonly):
                folder.mkdir(mode=0o750, parents=True)
            removed = readonly / "removed"
            removed.mkdir()
            original = blocked / "source.bin"
            original.write_bytes(b"before")
            with patch.dict(sys.modules, {"snapshot": snapshot_helpers}):
                snap = acp_driver.wm.snapshot_episode_outputs(
                    workspace, backup, owner="d" * 32, full_workspace=True,
                )
                try:
                    original.write_bytes(b"after")
                    junk = blocked / "junk"
                    junk.touch()
                    sibling_junk = workspace / "junk"
                    sibling_junk.touch()
                    removed.rmdir()
                    readonly.chmod(0o555)
                    blocked.chmod(0)
                    sealed.chmod(0)
                    with _enforce_directory_permissions():
                        result = acp_driver.wm.rollback_outputs(
                            workspace, backup, expected_snapshot=snap,
                        )
                    self.assertFalse(result["rollback_complete"], result)
                    self.assertEqual(result["failures"], ["sealed"])
                    self.assertEqual(result["deleted_new_files"], ["blocked/junk", "junk"])
                    self.assertEqual(original.read_bytes(), b"before")
                    self.assertFalse(junk.exists())
                    self.assertFalse(sibling_junk.exists())
                    self.assertTrue(removed.is_dir())
                    self.assertEqual(blocked.stat().st_mode & 0o777, 0o750)
                    self.assertEqual(readonly.stat().st_mode & 0o777, 0o750)
                finally:
                    sealed.chmod(0o700)
                    blocked.chmod(0o700)
                    readonly.chmod(0o700)

    def test_rollback_replaces_unreadable_deliverable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            workspace, target = root / "work", root / "backup"
            workspace.mkdir()
            path = workspace / "report.xlsx"
            original = _div0_xlsx_bytes()
            path.write_bytes(original)
            mode = path.stat().st_mode
            with patch.dict(sys.modules, {"snapshot": snapshot_helpers}):
                snap = acp_driver.wm.snapshot_episode_outputs(
                    workspace, target, owner="b" * 32, full_workspace=True,
                )
                edited = b"unreadable"
                path.write_bytes(edited)
                if os.name != "nt":
                    path.chmod(0)
                with patch.object(os, "open", _deny_edited_file_read(path.name, len(edited))):
                    result = acp_driver.wm.rollback_outputs(workspace, target, expected_snapshot=snap)
            self.assertTrue(result["rollback_complete"], result)
            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(path.stat().st_mode, mode)

    def test_rollback_is_incomplete_if_restored_file_changes_after_restore(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            workspace, target = root / "work", root / "backup"
            workspace.mkdir()
            path = workspace / "report.xlsx"
            path.write_bytes(_div0_xlsx_bytes())
            walk = snapshot_helpers._walk_inventory

            def export_after_final_walk(*args, **kwargs):
                inventory = walk(*args, **kwargs)
                if not kwargs.get("recover"):
                    path.write_bytes(b"background export")
                return inventory

            with patch.dict(sys.modules, {"snapshot": snapshot_helpers}):
                snap = acp_driver.wm.snapshot_episode_outputs(
                    workspace, target, owner="e" * 32, full_workspace=True,
                )
                path.write_bytes(b"repair")
                with patch.object(snapshot_helpers, "_walk_inventory", side_effect=export_after_final_walk):
                    result = acp_driver.wm.rollback_outputs(workspace, target, expected_snapshot=snap)
            self.assertFalse(result["rollback_complete"], result)
            self.assertFalse(result["all_hashes_verified"], result)
            self.assertIn("report.xlsx", result["failures"])

    def test_rollback_restores_replaced_workspace_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp).resolve()
            workspace, moved, backup = parent / "work", parent / "moved", parent / "backup"
            workspace.mkdir()
            if os.name == "posix":
                workspace.chmod(0o750)
            original = b"original workspace input\r\n"
            (workspace / "input.bin").write_bytes(original)
            with patch.dict(sys.modules, {"snapshot": snapshot_helpers}):
                snap = acp_driver.wm.snapshot_episode_outputs(
                    workspace, backup, owner="c" * 32, full_workspace=True,
                )
                os.replace(workspace, moved)
                workspace.write_bytes(b"replacement is not a workspace")
                result = acp_driver.wm.rollback_outputs(
                    workspace, backup, expected_snapshot=snap,
                )
            self.assertTrue(result["rollback_complete"], result)
            self.assertEqual((workspace / "input.bin").read_bytes(), original)
            if os.name == "posix":
                self.assertEqual(workspace.stat().st_mode & 0o7777, 0o750)
            self.assertFalse(workspace.is_symlink())

    @unittest.skipUnless(os.name == "posix", "requires POSIX directory modes")
    def test_full_workspace_rollback_skips_untouched_readonly_directories(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            workspace, target = root / "work", root / "backup"
            workspace.mkdir()
            readonly = workspace / "readonly-input"
            readonly.mkdir(mode=0o555)
            output = workspace / "report.txt"
            output.write_bytes(b"before")
            with patch.dict(sys.modules, {"snapshot": snapshot_helpers}):
                snap = acp_driver.wm.snapshot_episode_outputs(
                    workspace, target, owner="d" * 32, full_workspace=True,
                )
                output.write_bytes(b"after")
                try:
                    with patch("os.chmod", side_effect=PermissionError("read-only input")) as chmod:
                        result = acp_driver.wm.rollback_outputs(
                            workspace, target, expected_snapshot=snap,
                        )
                    self.assertTrue(result["rollback_complete"], result)
                    self.assertEqual(output.read_bytes(), b"before")
                    chmod.assert_not_called()
                finally:
                    readonly.chmod(0o700)

    def test_snapshot_is_not_published_if_file_changes_during_capture(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            workspace, target = root / "work", root / "backup"
            workspace.mkdir()
            path = workspace / "report.txt"
            path.write_bytes(b"generation A")
            open_regular = snapshot_helpers._open_regular

            @contextmanager
            def open_during_edit(leaf, anchor_fd=None):
                with open_regular(leaf, anchor_fd) as handle:
                    def read_and_edit(length):
                        data = handle.read(length)
                        st = path.stat()
                        path.write_bytes(b"generation B")
                        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))
                        return data

                    yield Mock(wraps=handle, read=read_and_edit)

            with (
                patch.dict(sys.modules, {"snapshot": snapshot_helpers}),
                patch.object(snapshot_helpers, "_open_regular", side_effect=open_during_edit),
                self.assertRaisesRegex(OSError, "file changed during read"),
            ):
                acp_driver.wm.snapshot_episode_outputs(
                    workspace, target, owner="b" * 32, full_workspace=True,
                )
            self.assertFalse(target.exists())
            self.assertEqual(path.read_bytes(), b"generation B")

    def test_acp_snapshot_is_not_published_if_background_export_adds_a_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            workspace, target = root / "work", root / "backup"
            workspace.mkdir()
            (workspace / "report.txt").write_bytes(b"report")
            late = workspace / "late.dat"
            capture = snapshot_helpers._capture_regular

            def export_during_copy(*args, **kwargs):
                result = capture(*args, **kwargs)
                late.write_bytes(b"background export")
                return result

            with (
                patch.dict(sys.modules, {"snapshot": snapshot_helpers}),
                patch.object(snapshot_helpers, "_capture_regular", side_effect=export_during_copy),
                self.assertRaisesRegex(ValueError, "Snapshot inventory changed during capture"),
            ):
                acp_driver.wm.snapshot_episode_outputs(
                    workspace, target, owner="b" * 32, full_workspace=True,
                )
            self.assertEqual(set(root.iterdir()), {workspace})
            self.assertEqual(late.read_bytes(), b"background export")

    def test_d_evg_helpers_do_not_fall_back_to_alternate_sources(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            canonical, local, override = (root / name for name in ("harness", "local", "override"))
            for directory in (canonical, local, override):
                directory.mkdir()
            with (
                patch.object(acp_driver, "REPO_ROOT", root),
                patch.object(acp_driver, "HERE", local),
                patch.dict(os.environ, {"PLE_ACP_HELPER_DIR": str(override)}),
            ):
                for name in ("d_evg.py", "snapshot.py"):
                    (local / name).touch()
                    (override / name).touch()
                    with self.assertRaises(FileNotFoundError):
                        acp_driver._resolve_helper_file(name)
                    (canonical / name).touch()
                    self.assertEqual(acp_driver._resolve_helper_file(name), canonical / name)
                legacy = override / "pre_exit_gate.py"
                legacy.touch()
                self.assertEqual(acp_driver._resolve_helper_file(legacy.name), legacy)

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
        defective = {"repair_findings": ["XLSX_DEFECT: /app/c.xlsx!S1!A1 (error)"], "gate_error": None}
        unverified = {"repair_findings": [], "gate_error": None,
                      "findings": ["UNVERIFIED_WORKBOOK_INPUT: /app/bundle.zip (byte limit exceeded)"]}

        ok, reason = acp_driver.should_trigger_d_evg(defective, 1000.0)
        self.assertTrue(ok)
        self.assertEqual(reason, "d_evg_defects:1")

        self.assertEqual(
            acp_driver.should_trigger_d_evg(unverified, 1000.0),
            (False, "no_d_evg_defects"),
        )
        ok_time, r_time = acp_driver.should_trigger_d_evg(defective, 10.0)
        self.assertFalse(ok_time)
        self.assertTrue(r_time.startswith("insufficient_time_left:"))
        self.assertEqual(
            acp_driver.should_trigger_d_evg({"gate_error": "boom"}, 1000.0),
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
            (workspace / "input.xlsx").write_bytes(_valid_xlsx_bytes())
            rc = self._readiness_fixture(root)
            target = root / "container-tmp"
            target.mkdir()
            with patch.object(acp_driver, "_docker_exec_in_task", side_effect=self._container_exec(target)):
                info = acp_driver.inject_container_helpers(
                    "tb", "tc", str(workspace), readiness_path=rc, started_epoch=1.0, budget_sec=600.0,
                )
                readiness = acp_driver.run_container_readiness(
                    "tb", "tc", str(workspace), tool_calls=0, host_backup=info["_host_backup"],
                )
                self.assertTrue(readiness["passed"])
                (workspace / "calc.xlsx").write_bytes(_div0_xlsx_bytes())
                manifest = acp_driver.run_container_manifest(
                    "tb", "tc", str(workspace), host_backup=info["_host_backup"],
                )
            self.assertEqual([r["relpath"] for r in manifest["inputs"]], ["input.xlsx"])
            self.assertEqual([r["relpath"] for r in manifest["outputs"]], ["calc.xlsx"])
            expected = {"pre_exit_gate.py", "workspace_manifest.py", "readiness_check_v15a.py",
                        ".fm_boot_manifest.json", ".fm_w16_initial_snapshot.json"}
            self.assertEqual(set(info["_host_backup"]), expected)
            self.assertEqual({p.name for p in target.iterdir()}, expected | {".fm_tool_calls"})
            self.assertEqual(hashlib.sha256((target / "pre_exit_gate.py").read_bytes()).hexdigest(),
                             _FROZEN_GATE_HASH)
            self.assertEqual((target / "readiness_check_v15a.py").read_bytes(), rc.read_bytes())
            tampered = root / "pre_exit_gate.py"
            tampered.write_bytes(b"modified")
            with patch.object(acp_driver, "_resolve_helper_file", return_value=tampered):
                with self.assertRaisesRegex(RuntimeError, "SHA mismatch"):
                    acp_driver.inject_container_helpers(
                        "tb", "tc", str(workspace), readiness_path=rc,
                        started_epoch=1.0, budget_sec=600.0,
                    )

    def test_d_evg_uses_private_helpers_without_legacy_readiness(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            workspace, target = root / "work", root / "container-tmp"
            workspace.mkdir()
            target.mkdir()
            with patch.object(acp_driver, "_docker_exec_in_task", side_effect=self._container_exec(target)):
                info = acp_driver.inject_container_helpers(
                    "tb", "tc", str(workspace), started_epoch=1.0, budget_sec=600.0, include_d_evg=True,
                )
                self.assertEqual({path.name for path in target.iterdir()}, {".fm_tool_calls"})
                backup = info["_host_backup"]
                with self.assertRaisesRegex(ValueError, "helper backup is incomplete"):
                    acp_driver.run_container_readiness(
                        "tb", "tc", str(workspace), tool_calls=0, host_backup=backup,
                    )
                blocked = [target / "pre_exit_gate.py", target / "workspace_manifest.py"]
                for path in blocked:
                    path.mkdir()
                (workspace / "calc.xlsx").write_bytes(_div0_xlsx_bytes())
                report = acp_driver.run_container_d_evg("tb", "tc", str(workspace), host_backup=backup)
            self.assertIsNone(report["gate_error"])
            self.assertEqual(report["total_findings"], 1)
            self.assertIn("#DIV/0!", report["repair_findings"][0])
            self.assertTrue(all(path.is_dir() for path in blocked))
            self.assertFalse((target / ".fm_boot_manifest.json").exists())

    def test_acp_template_order_survives_snapshot_serialization(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            ws, target = root / "work", root / "container-tmp"
            for folder in (ws / "a", ws / "z", target):
                folder.mkdir(parents=True)
            (ws / "a" / "z-template.json").write_text('{"a":1,"b":2,"c":3}', encoding="utf-8")
            (ws / "z" / "a-template.json").write_text('{"a":1,"b":2,"d":4}', encoding="utf-8")
            with patch.object(acp_driver, "_docker_exec_in_task", side_effect=self._container_exec(target)):
                info = acp_driver.inject_container_helpers(
                    "tb", "tc", str(ws),
                    started_epoch=1.0, budget_sec=600.0, include_d_evg=True,
                )
                (ws / "out.json").write_text('{"a":1,"b":2}', encoding="utf-8")
                report = acp_driver.run_container_d_evg(
                    "tb", "tc", str(ws), host_backup=info["_host_backup"],
                )
            self.assertEqual(len(report["findings"]), 1, report["findings"])
            self.assertTrue(report["findings"][0].startswith("MISSING_KEY:"))
            self.assertTrue(report["findings"][0].endswith(":c (vs z-template.json)"))

    def test_d_evg_inspection_timeout_is_an_unavailable_gate(self) -> None:
        backup = dict.fromkeys(acp_driver._D_EVG_BACKUP_NAMES, "")
        with patch.object(acp_driver, "_docker_exec_in_task",
                          side_effect=subprocess.TimeoutExpired("docker", 30)):
            report = acp_driver.run_container_d_evg("tb", "tc", "/app", host_backup=backup)
        self.assertEqual(report["gate_error"], "inspection_failed")
        self.assertEqual(
            acp_driver.should_trigger_d_evg(report, 1000.0),
            (False, "d_evg_gate_error"),
        )
        before = {"defect_counts": {"X": 1}, "total_findings": 1, "file_sizes": {}, "defective_files": [],
                  "gate_error": None}
        self.assertTrue(d_evg.compare_repair_outcome(before, report)["should_rollback"])

    def test_container_snapshot_workdir_override_is_limited_to_d_evg(self) -> None:
        workdir = "/configured/workdir"
        legacy_backup = dict.fromkeys(acp_driver._BACKUP_NAMES, "")
        d_evg_backup = dict.fromkeys(acp_driver._D_EVG_BACKUP_NAMES, "")
        with patch.object(
            acp_driver, "_docker_exec_in_task",
            return_value=subprocess.CompletedProcess([], 0, "", ""),
        ) as execute:
            for action in ("snapshot", "rollback", "cleanup"):
                for d_evg_mode, backup in ((False, legacy_backup), (True, d_evg_backup)):
                    payload = ({"expected_snapshot": {"full_workspace": True} if d_evg_mode else {}}
                               if action == "rollback" else {})
                    acp_driver._run_container_check(
                        "tb", "tc", workdir, backup, action, "snapshot-dir", **payload,
                    )
                    self.assertEqual(execute.call_args.args[2], "/" if d_evg_mode else workdir)
                    staged = json.loads(execute.call_args.kwargs["stdin_text"])["helpers"]
                    expected = {
                        "pre_exit_gate.py", "workspace_manifest.py", "readiness_check_v15a.py",
                        ".fm_boot_manifest.json", ".fm_w16_initial_snapshot.json",
                    }
                    if d_evg_mode:
                        expected = {"workspace_manifest.py"}
                        if action != "cleanup":
                            expected.add("snapshot.py")
                    self.assertEqual(staged.keys(), expected)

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
                reply = type(self).replies.get(self._turn, "Solved.")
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
                if reply is not None:
                    rows.insert(-1, {"type": "assistant.message", "data": {
                        "turnId": turn_id, "content": reply,
                    }})
                if self._turn == 2 and type(self).ends_with_empty_frame:
                    final_frame = {"turnId": "t2-final", "model": "m1"}
                    rows.extend((
                        {"type": "assistant.turn_start", "data": final_frame},
                        {"type": "assistant.turn_end", "data": final_frame},
                    ))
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

        def workbook(a, b, filler=()):
            return _build_xlsx_bytes([("PrivateSheet", [[a], [b], [{"v": "1234"}], *filler])])

        def stored(raw):
            out = io.BytesIO()
            with zipfile.ZipFile(io.BytesIO(raw)) as source, zipfile.ZipFile(out, "w") as target:
                for info in source.infolist():
                    target.writestr(info.filename, source.read(info), zipfile.ZIP_STORED)
            return out.getvalue()

        error = {"t": "e", "v": "#DIV/0!"}
        fixed = {"v": "42"}
        broken, partial, valid = workbook(error, error), workbook(fixed, error), workbook(fixed, fixed)
        filler = [[{"v": "1234"}, {"t": "inlineStr", "is": "steady state load"}]] * 400
        stored_broken, compressed_valid = stored(workbook(error, error, filler)), workbook(fixed, fixed, filler)
        self.assertLess(len(compressed_valid), 0.8 * len(stored_broken))
        resolve_helper = acp_driver._resolve_helper_file
        read_session_events = acp_driver._read_session_events
        accepted = {
            "accept", "compressed", "hidden_output", "csv_row_removal", "outside_root",
            "partial", "unlabelled_turn2_reply",
        }
        rejected_replies = {
            "late_turn1_citation": "turn1_reply_changed",
            "unframed_reply": "turn_attribution_unverified",
            "missing_turn2_reply": "turn2_reply_missing",
            "blank_turn2_reply": "turn2_reply_missing",
            "intermediate_turn2_reply": "turn2_reply_missing",
        }
        for scenario in ("accept", "verdict_generation_mismatch", "input_changed",
                         "directory_changed", "link_changed",
                         "cited_input_changed", "empty_directory_mode", "blocked_directory_mode",
                         "partial", "control", "late_first_output", "template_budget",
                         "snapshot_permission", "symlink_workdir", "turn1_citation",
                         "turn2_citation", "compressed", "hidden_output", "csv_row_removal",
                         "outside_root", "template_timeout", "turn1_reply_refresh",
                         "unlabelled_turn2_reply", *rejected_replies):
            if scenario.endswith("_mode") and os.name != "posix":
                continue
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                ws, target = root / "work", root / "container-tmp"
                ws.mkdir()
                target.mkdir()
                workdir = ws
                if scenario == "symlink_workdir":
                    workdir = root / "work-link"
                    try:
                        workdir.symlink_to(ws, target_is_directory=True)
                    except OSError:
                        continue
                rc = self._readiness_fixture(root)
                faulty = root / "faulty_d_evg.py"
                citation_turn = {"turn1_citation": 1, "turn2_citation": 2}.get(scenario)
                if scenario == "snapshot_permission":
                    suffix = (
                        "\ndef snapshot_workspace(roots):\n"
                        "    raise PermissionError(13, 'Permission denied', roots[0])\n"
                    )
                    faulty.write_text(resolve_helper("d_evg.py").read_text(encoding="utf-8") + suffix,
                                      encoding="utf-8")
                first, repaired = (
                    (stored_broken, compressed_valid) if scenario == "compressed"
                    else (broken, partial if scenario == "partial" else valid)
                )
                if citation_turn == 1:
                    first = valid
                output = ws / "calc.xlsx"
                if scenario == "hidden_output":
                    output = ws / ".results" / "calc.xlsx"
                    output.parent.mkdir()
                if scenario == "csv_row_removal":
                    output = ws / "calc.csv"
                    first, repaired = b"a,b\n1,2\n3,4,5\n", b"a,b\n1,2\n"
                input_bytes = b"\x00pre-existing input\r\n"
                (ws / ".input.bin").write_bytes(input_bytes)
                (ws / ".input-dir" / "empty").mkdir(parents=True)
                mode_target = ws / ".input-dir"
                if scenario == "empty_directory_mode":
                    mode_target /= "empty"
                original_mode = mode_target.stat().st_mode
                link = ws / ".input-link"
                if scenario == "link_changed":
                    try:
                        link.symlink_to(".input.bin")
                    except OSError as exc:
                        self.skipTest(str(exc))
                input_inode = (ws / ".input.bin").stat().st_ino
                if scenario == "template_budget":
                    for index in range(65):
                        with (ws / f"template-{index}.csv").open("wb") as stream:
                            stream.truncate(2 * 1024 * 1024)

                def on_turn(turn):
                    if turn == 1:
                        if scenario != "late_first_output":
                            output.write_bytes(first)
                        if citation_turn:
                            with zipfile.ZipFile(ws / "Final Bundle.zip", "w") as archive:
                                archive.writestr("report.xlsx", valid)
                    else:
                        output.write_bytes(repaired)
                        if citation_turn == 1:
                            with zipfile.ZipFile(ws / "Final Bundle.zip", "a") as archive:
                                archive.writestr("Missing Report.xlsx", valid)
                            (ws / "Final Report.xlsx").write_bytes(valid)
                        if scenario == "input_changed":
                            (ws / ".input.bin").unlink()
                            (ws / ".input.bin" / "nested").mkdir(parents=True)
                            (ws / ".input.bin" / "nested" / "junk").write_bytes(b"junk")
                            (ws / ".input-dir" / "empty").rmdir()
                            (ws / ".input-dir").rmdir()
                            (ws / ".input-dir").write_bytes(b"damaged")
                        if scenario == "link_changed":
                            link.unlink()
                            link.symlink_to("calc.xlsx")
                        if scenario == "directory_changed":
                            (ws / ".input-dir" / "empty").rmdir()
                        if scenario == "cited_input_changed":
                            (ws / ".input.bin").write_bytes(b"edited")
                        if scenario == "blocked_directory_mode":
                            (mode_target / "junk").write_bytes(b"new")
                        if scenario.endswith("_mode"):
                            mode_target.chmod(0)

                _FakeACPClient.on_turn = on_turn
                _FakeACPClient.prompts_sent = []
                _FakeACPClient.replies = {
                    citation_turn: f"Private summary: see `{ws / 'Final Bundle.zip'}::Missing Report.xlsx`.",
                }
                _FakeACPClient.ends_with_empty_frame = scenario == "intermediate_turn2_reply"
                if scenario == "missing_turn2_reply":
                    _FakeACPClient.replies[2] = None
                elif scenario == "blank_turn2_reply":
                    _FakeACPClient.replies[2] = " \t\n"
                elif _FakeACPClient.ends_with_empty_frame:
                    _FakeACPClient.replies[2] = "Repairing the workbook."
                if citation_turn == 1:
                    _FakeACPClient.replies[1] += f' Also see "{ws / "Final Report.xlsx"}".'
                if scenario == "hidden_output":
                    _FakeACPClient.replies[1] = f"See `{output}`."
                if scenario == "outside_root":
                    _FakeACPClient.replies[1] = "See `/app/report.xlsx`."
                if scenario == "cited_input_changed":
                    _FakeACPClient.replies[1] = f"Used `{ws / '.input.bin'}`."
                container_exec = self._container_exec(target)

                def execute(*args, **kwargs):
                    if scenario == "verdict_generation_mismatch" and args[3][4:5] == ["d_evg"]:
                        request = json.loads(kwargs["stdin_text"])
                        if request.get("protected_inputs"):
                            helper = base64.b64decode(request["helpers"]["snapshot.py"])
                            helper += (
                                b"\n_matches_before_export = _regular_matches\n"
                                b"def _regular_matches(path, *args):\n"
                                b"    unchanged = _matches_before_export(path, *args)\n"
                                b"    if path.name == '.input.bin':\n"
                                b"        path.with_name('calc.xlsx').write_bytes(b'incomplete export')\n"
                                b"    return unchanged\n"
                            )
                            request["helpers"]["snapshot.py"] = base64.b64encode(helper).decode("ascii")
                            kwargs["stdin_text"] = json.dumps(request)
                    if args[3][4:5] == ["manifest"] and scenario != "control":
                        self.fail("D-EVG must not capture the legacy manifest")
                    if scenario == "template_timeout":
                        request = json.loads(kwargs["stdin_text"])
                        if request["helpers"].keys() == {"pre_exit_gate.py", "d_evg.py", "snapshot.py"}:
                            self.assertFalse((target / ".fm_boot_manifest.json").exists())
                            raise subprocess.TimeoutExpired(args[3][:2], kwargs["timeout_s"])
                    if scenario == "late_first_output" and args[3][4:5] == ["snapshot"]:
                        (ws / "calc.xlsx").write_bytes(valid)
                    return container_exec(*args, **kwargs)

                def resolve(name):
                    if name == "task_container_mcp_v5.py":
                        return rc
                    if name == "readiness_check_v15a.py":
                        if scenario != "control":
                            raise FileNotFoundError(name)
                        return rc
                    if name == "d_evg.py" and scenario == "snapshot_permission":
                        return faulty
                    return resolve_helper(name)

                event_reads = []

                def read_events(cop_home, session_id):
                    events = read_session_events(cop_home, session_id)
                    event_reads.append(session_id)
                    late = {"type": "assistant.message", "data": {
                        "turnId": "t1", "content": f"Also see `{ws / 'missing.xlsx'}`.",
                    }}
                    if scenario == "turn1_reply_refresh" and len(event_reads) > 1:
                        events.insert(len(events) - 1, late)
                    if len(event_reads) == 3:
                        if scenario == "late_turn1_citation":
                            events.insert(len(events) - 2, late)
                        elif scenario == "unframed_reply":
                            late["data"].pop("turnId")
                            events.insert(len(events) - 4, late)
                        elif scenario == "unlabelled_turn2_reply":
                            events[-2]["data"].pop("turnId")
                    return events

                with (
                    patch.object(acp_driver, "find_copilot_exe", return_value="copilot"),
                    patch.object(acp_driver, "_read_session_events", side_effect=read_events),
                    patch.object(acp_driver, "_resolve_helper_file", side_effect=resolve),
                    patch.object(acp_driver, "get_personal_token", return_value="tok"),
                    patch.object(acp_driver, "ACPClient", _FakeACPClient),
                    patch.object(acp_driver, "_docker_exec_in_task", side_effect=execute) as docker,
                    patch.object(acp_driver, "DEFAULT_SNAPSHOT_DIR", str(root / "rollback")),
                ):
                    receipt = acp_driver.run_acp_episode(
                        task_container="tc", workdir=str(workdir), turn1_prompt="Solve task",
                        mode="control" if scenario == "control" else "d_evg", model="m1",
                        wall_clock_cap_s=3600.0, out_receipt_path=root / "receipt.json",
                    )
                if scenario != "control":
                    self.assertNotIn("manifest_inventory_complete", receipt["interlude"])
                    self.assertNotIn("initial_inventory_complete", receipt["boot_info"])
                    self.assertNotIn("readiness_passed", receipt["interlude"])
                    self.assertNotIn("after_readiness_passed", receipt["post_turn2"])
                if scenario == "turn1_reply_refresh":
                    self.assertEqual(_FakeACPClient.prompts_sent, ["Solve task"])
                    self.assertFalse(receipt["turn2"]["executed"])
                    self.assertEqual(receipt["interlude"]["trigger_reason"], "turn1_reply_changed")
                    self.assertEqual((ws / "calc.xlsx").read_bytes(), broken)
                    continue
                if scenario in rejected_replies:
                    self.assertTrue(receipt["turn2"]["executed"])
                    self.assertEqual(receipt["turn2"]["status"], "ok")
                    self.assertEqual(receipt["turn2"]["stop_reason"], "end_turn")
                    self.assertTrue(receipt["served_model_verified_chk2"])
                    self.assertFalse(receipt["post_turn2"]["validated"])
                    self.assertEqual(receipt["post_turn2"]["reason"], rejected_replies[scenario])
                    self.assertIsNone(receipt["d_evg"]["after_findings_count"])
                    self.assertTrue(receipt["post_turn2"]["rollback_applied"])
                    self.assertEqual(output.read_bytes(), broken)
                    continue
                if citation_turn:
                    self.assertTrue(receipt["turn2"]["executed"])
                    if citation_turn == 1:
                        self.assertEqual(receipt["d_evg"]["before_findings_count"], 2)
                        self.assertIn("Final Bundle.zip::Missing Report.xlsx", _FakeACPClient.prompts_sent[1])
                        self.assertIn("Final Report.xlsx", _FakeACPClient.prompts_sent[1])
                        self.assertTrue(receipt["post_turn2"]["validated"])
                    else:
                        self.assertEqual(receipt["d_evg"]["after_findings_count"], 1)
                        self.assertTrue(receipt["post_turn2"]["rollback_applied"])
                        self.assertEqual(
                            receipt["d_evg"]["verdict"]["reason"],
                            "d_evg_regression_on_clean_file",
                        )
                        self.assertEqual((ws / "calc.xlsx").read_bytes(), first)
                    saved = (root / "receipt.json").read_text(encoding="utf-8")
                    self.assertNotIn("Private summary", saved)
                    self.assertNotIn("Missing Report.xlsx", saved)
                    continue
                if scenario in ("late_first_output", "template_budget", "snapshot_permission",
                                "symlink_workdir", "template_timeout"):
                    self.assertEqual(receipt["turn1"]["status"], "ok")
                    self.assertEqual(_FakeACPClient.prompts_sent, ["Solve task"])
                    self.assertFalse(receipt["turn2"]["executed"])
                    self.assertEqual(receipt["interlude"]["trigger_reason"], "snapshot_unavailable")
                    if scenario != "late_first_output":
                        self.assertEqual(receipt["d_evg"]["before_skipped"], "snapshot_unavailable")
                        self.assertNotIn("readiness_passed", receipt["interlude"])
                    else:
                        self.assertEqual(receipt["d_evg"]["before_findings_count"], 1)
                        self.assertEqual((ws / "calc.xlsx").read_bytes(), valid)
                        self.assertFalse((root / "rollback").exists())
                    continue
                if scenario == "control":
                    self.assertFalse(receipt["turn2"]["executed"])
                    self.assertNotIn("d_evg", receipt)
                    self.assertTrue(receipt["interlude"]["manifest_inventory_complete"])
                else:
                    self.assertTrue(receipt["turn2"]["executed"])
                    self.assertIn("ragged row" if scenario == "csv_row_removal" else "#DIV/0!",
                                  _FakeACPClient.prompts_sent[1])
                    self.assertEqual(receipt["d_evg"]["before_findings_count"],
                                     1 if scenario == "csv_row_removal" else 2)
                    self.assertEqual(receipt["d_evg"]["after_findings_count"],
                                     1 if scenario == "partial" else 0)
                    self.assertEqual(receipt["post_turn2"]["validated"], scenario in accepted)
                    self.assertEqual(receipt["post_turn2"]["rollback_applied"], scenario not in accepted)
                    self.assertEqual(
                        receipt["d_evg"]["verdict"]["accepted"],
                        scenario in accepted,
                    )
                    if scenario == "input_changed":
                        self.assertEqual(
                            receipt["d_evg"]["verdict"]["reason"],
                            "pre_existing_input_changed",
                        )
                    if scenario not in accepted:
                        self.assertEqual(receipt["post_turn2"]["reason"],
                                         "pre_existing_input_changed"
                                         if scenario in {"input_changed", "directory_changed", "link_changed",
                                                         "cited_input_changed", "empty_directory_mode",
                                                         "blocked_directory_mode"}
                                         else scenario)
                    payloads = {
                        call.args[3][4]: json.loads(call.kwargs["stdin_text"])["helpers"]
                        for call in docker.call_args_list
                        if len(call.args[3]) >= 5 and call.args[3][4] in
                        {"d_evg", "manifest", "readiness", "snapshot", "rollback", "cleanup"}
                    }
                    required_actions = {"d_evg", "snapshot", "cleanup"}
                    self.assertEqual(set(payloads),
                                     required_actions | ({"rollback"} if scenario not in accepted else set()))
                    for action, helpers in payloads.items():
                        extras = {"d_evg.py", "snapshot.py", ".fm_d_evg_initial_snapshot.json"}
                        expected = (extras if action == "d_evg" else {"snapshot.py"}
                                    if action in ("snapshot", "rollback") else set())
                        self.assertEqual(helpers.keys() & extras, expected)
                    for call in docker.call_args_list:
                        if call.args[3][4:5] in (["snapshot"], ["rollback"], ["cleanup"]):
                            self.assertEqual(call.args[2], "/")
                saved = (root / "receipt.json").read_text(encoding="utf-8")
                for private in ("PrivateSheet", "#DIV/0!", ".input.bin"):
                    self.assertNotIn(private, saved)
                expected_files = {
                    Path(".input.bin"): input_bytes,
                    output.relative_to(ws): repaired if scenario in accepted else first,
                }
                self.assertEqual(
                    {p.relative_to(ws): p.read_bytes()
                     for p in ws.rglob("*") if not p.is_symlink() and p.is_file()},
                    expected_files,
                )
                self.assertEqual(list((ws / ".input-dir").iterdir()), [ws / ".input-dir" / "empty"])
                if scenario.endswith("_mode"):
                    self.assertEqual(mode_target.stat().st_mode, original_mode)
                expected = {ws / ".input.bin", ws / ".input-dir",
                            output.parent if scenario == "hidden_output" else output}
                if scenario == "link_changed":
                    expected.add(link)
                    self.assertEqual(os.readlink(link), ".input.bin")
                    self.assertEqual((ws / ".input.bin").stat().st_ino, input_inode)
                self.assertEqual(set(ws.iterdir()), expected)
                self.assertFalse((root / "rollback").exists())


if __name__ == "__main__":
    unittest.main()
