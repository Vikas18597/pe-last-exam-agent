"""Unit and end-to-end tests for Wave 20 PR-4 (Shared Cold-Context Executable Verifier CC-EVG).

Covers all 9 acceptance-criteria areas across both Stage-2 (serve.py) and ACP (tools/acp/):
1. Cold-context isolation canary tests (Stage-2 & ACP).
2. Fail-closed INCONCLUSIVE matrix (empty, prose-only, malformed JSON, syntax error,
   timeout, runtime crash, workspace mutation -> 0 repairs).
3. Shadow mode (HARNESS_CC_EVG_SHADOW=true & ACP --mode cc_evg_shadow -> 0 repairs,
   byte-identical workspace, privacy-safe receipt).
4. Passing executable assertions (PASS -> 0 repairs).
5. Failing assertion -> surgical repair -> exact frozen script re-run PASS (verifier LLM
   called only once).
6. Failing assertion -> bad repair (regression, still failing, pre-existing input mutation,
   junk file, D-EVG defect) -> rejected + byte-exact rollback + pre-repair reply restored.
7. Shared <= 1 repair budget across D-EVG and CC-EVG.
8. Privacy-safe logging and receipts (zero raw instruction, canary, or file content).
9. ACP driver modes, distinct cold session/new, telemetry accounting, frozen gate SHA-256,
   and backward compatibility for existing modes.
"""

from __future__ import annotations

import asyncio
import base64
from contextlib import nullcontext, redirect_stderr, redirect_stdout
from functools import partial
import hashlib
import io
import json
import logging
import os
from pathlib import Path, PurePosixPath
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import tempfile
import unittest
from typing import Any
from unittest.mock import Mock, patch
import zipfile

import serve

from harness import VENDOR_DIR  # noqa: F401
from harness import cc_evg
from harness import d_evg
from harness import pre_exit_gate
from harness.agent import make_handler
from harness.config import Settings
from harness.gate_bridge import PreExitGateBridge
import taskbridge
from tools.acp import acp_single_session_driver as acp_driver
import websockets

from tests.fakes import ScriptedModelClient, make_text_reply, make_tool_reply
from tests.mock_evaluator import MockEvaluator
import protocol

_FROZEN_GATE_HASH = "5df53d3958ecc6cf26c0940f35da91d2c672bf96b1f4a8fde0f3ad50d1e658a7"
_FROZEN_BASELINE_HASH = "7e302627d5d6ec264bac7d48ddc164a72194be84e179494fd1820940d5faedae"


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _minimal_div0_xlsx_bytes() -> bytes:
    """Builds a minimal valid .xlsx containing a #DIV/0! error cell."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/xl/workbook.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            '<Override PartName="/xl/worksheets/sheet1.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            "</Types>",
        )
        zf.writestr(
            "_rels/.rels",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
            'Target="xl/workbook.xml"/></Relationships>',
        )
        zf.writestr(
            "xl/workbook.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            '<sheets><sheet name="Calc" sheetId="1" r:id="rId1"/></sheets></workbook>',
        )
        zf.writestr(
            "xl/_rels/workbook.xml.rels",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
            'Target="worksheets/sheet1.xml"/></Relationships>',
        )
        zf.writestr(
            "xl/worksheets/sheet1.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            '<sheetData><row r="1">'
            '<c r="A1" t="e"><f>1/0</f><v>#DIV/0!</v></c>'
            "</row></sheetData></worksheet>",
        )
    return buf.getvalue()


def _minimal_clean_xlsx_bytes() -> bytes:
    """Builds a minimal valid .xlsx with zero formula errors."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/xl/workbook.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            '<Override PartName="/xl/worksheets/sheet1.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            "</Types>",
        )
        zf.writestr(
            "_rels/.rels",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
            'Target="xl/workbook.xml"/></Relationships>',
        )
        zf.writestr(
            "xl/workbook.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            '<sheets><sheet name="Calc" sheetId="1" r:id="rId1"/></sheets></workbook>',
        )
        zf.writestr(
            "xl/_rels/workbook.xml.rels",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
            'Target="worksheets/sheet1.xml"/></Relationships>',
        )
        zf.writestr(
            "xl/worksheets/sheet1.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            '<sheetData><row r="1">'
            '<c r="A1" t="n"><f>21+21</f><v>42</v></c>'
            "</row></sheetData></worksheet>",
        )
    return buf.getvalue()


def _verifier_json_payload(checklist: list[dict[str, str]], script: str) -> str:
    return json.dumps({
        "checklist": checklist,
        "verification_script": script,
    })


def _result_total_verifier_payload(expected_total: int = 42) -> str:
    script = f"""import json, os
p = os.path.join("output", "result.json")
if not os.path.isfile(p):
    out = [{{"id": "total_exact", "passed": False, "code": "MISSING_FILE", "detail": "output/result.json missing"}}]
else:
    data = json.loads(open(p, encoding="utf-8").read())
    ok = data.get("total") == {expected_total}
    out = [{{
        "id": "total_exact",
        "passed": ok,
        "code": "OK" if ok else "TOTAL_MISMATCH",
        "detail": "ok" if ok else f"SECRET_DETAIL_TOKEN got={{data.get('total')}}",
    }}]
print(json.dumps({{"results": out}}))
"""
    return _verifier_json_payload(
        [{"id": "total_exact", "requirement": f"output/result.json total must equal {expected_total}"}],
        script,
    )


def _run_gate_command_in_workspace(
    cmd: str,
    workspace: Path,
    workdir: str = "/app",
) -> dict[str, Any]:
    """Executes a PreExitGateBridge PY=... command locally against a temp workspace."""
    resolved_cwd = workspace.resolve()
    parts = cmd.split(" && ", 1)
    if len(parts) != 2:
        raise AssertionError(f"Unexpected gate command format: {cmd[:120]}")
    argv = shlex.split(parts[1])
    request = json.loads(argv[-1])
    program = argv[-2]
    is_metadata = "roots" in request and "script_zlib_b64" not in request and "op" not in request
    remote_roots: dict[str, str] = {}
    absent_roots: dict[str, Path] = {}
    paths: dict[str, str] = {}

    def map_remote(path: str) -> str:
        if path == workdir:
            local = str(resolved_cwd)
        elif path.startswith(workdir + "/"):
            local = str(resolved_cwd / path[len(workdir) + 1 :])
        else:
            mapped = resolved_cwd.parent / "_absent" / path.lstrip("/")
            absent_roots[path] = mapped
            local = str(mapped)
        paths[local] = path
        return local

    if "roots" in request:
        mapped_roots = []
        for r in request["roots"]:
            lr = map_remote(r)
            remote_roots[lr] = r
            mapped_roots.append(lr)
        request["roots"] = mapped_roots
    if "cited" in request and isinstance(request["cited"], list):
        request["cited"] = [map_remote(p) for p in request["cited"]]
    if "workspace_roots" in request and isinstance(request["workspace_roots"], list):
        request["workspace_roots"] = [map_remote(p) for p in request["workspace_roots"]]
    if "workdir" in request and isinstance(request["workdir"], str):
        request["workdir"] = map_remote(request["workdir"])
    if "root" in request and isinstance(request["root"], str):
        request["root"] = map_remote(request["root"])
    if "path" in request and isinstance(request["path"], str):
        request["path"] = map_remote(request["path"])
    if "paths" in request and isinstance(request["paths"], list):
        request["paths"] = [map_remote(p) for p in request["paths"]]
    if "files" in request and isinstance(request["files"], list):
        for item in request["files"]:
            if isinstance(item, dict) and isinstance(item.get("path"), str):
                item["path"] = map_remote(item["path"])
    if "entries" in request and isinstance(request["entries"], dict):
        request["entries"] = {
            map_remote(k): v for k, v in request["entries"].items()
        }
    elif "entries" in request and isinstance(request["entries"], list):
        for item in request["entries"]:
            if isinstance(item, dict) and isinstance(item.get("path"), str):
                item["path"] = map_remote(item["path"])
    if "directories" in request and isinstance(request["directories"], list):
        for item in request["directories"]:
            if isinstance(item, dict) and isinstance(item.get("path"), str):
                item["path"] = map_remote(item["path"])
    if "links" in request and isinstance(request["links"], list):
        for item in request["links"]:
            if isinstance(item, dict) and isinstance(item.get("path"), str):
                item["path"] = map_remote(item["path"])

    proc = subprocess.run(
        [sys.executable, "-I", "-B", "-c", program, json.dumps(request)],
        capture_output=True,
        cwd=str(resolved_cwd),
        timeout=20,
        check=False,
    )
    output = proc.stdout.decode("utf-8", "replace")
    if proc.returncode == 0 and is_metadata:
        view = json.loads(output)

        def remote(path: str) -> str:
            p = Path(path)
            try:
                rel = p.relative_to(resolved_cwd)
                return workdir if not rel.parts else f"{workdir}/{rel.as_posix()}"
            except ValueError:
                pass
            for root_str, mapped in absent_roots.items():
                try:
                    rel = p.relative_to(mapped)
                    return root_str if not rel.parts else f"{root_str}/{rel.as_posix()}"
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
            mapped_entries.append([kind, remote_roots.get(fp, remote(fp)), mapped_info])
        view["entries"] = mapped_entries
        output = json.dumps(view)
    if proc.returncode == 0 and request.get("op") == "unlink":
        output = json.dumps({"removed": [paths[p] for p in json.loads(output)["removed"]]})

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
            return self.workspace / path[len(self.workspace_root) + 1 :]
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


class ConfigCCEvgFlagTests(unittest.TestCase):
    def test_cc_evg_flags_default_off_and_require_exact_lowercase_true(self) -> None:
        s_default = Settings.from_env({})
        self.assertFalse(s_default.enable_cc_evg)
        self.assertFalse(s_default.cc_evg_shadow)

        for non_true in ("", "1", "True", "TRUE", "yes", "false", "0"):
            s = Settings.from_env({
                "HARNESS_CC_EVG": non_true,
                "HARNESS_CC_EVG_SHADOW": non_true,
            })
            self.assertFalse(s.enable_cc_evg, non_true)
            self.assertFalse(s.cc_evg_shadow, non_true)

        s_on = Settings.from_env({
            "HARNESS_CC_EVG": "true",
            "HARNESS_CC_EVG_SHADOW": "true",
            "HARNESS_MAX_REPAIR_TURNS": "99",
        })
        self.assertTrue(s_on.enable_cc_evg)
        self.assertTrue(s_on.cc_evg_shadow)

    def test_frozen_files_sha256_intact(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        gate_hash = _sha256_bytes((repo_root / "harness" / "pre_exit_gate.py").read_bytes())
        prompt_hash = _sha256_bytes(
            (repo_root / "harness" / "prompts" / "system_baseline.txt").read_bytes()
        )
        self.assertEqual(gate_hash, _FROZEN_GATE_HASH)
        self.assertEqual(prompt_hash, _FROZEN_BASELINE_HASH)


class CCEvgCoreUnitTests(unittest.TestCase):
    def test_cold_context_builder_bounds_excerpts_and_skips_binary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp).resolve()
            (ws / "output").mkdir()
            multi_byte = "\u20ac" * 155
            (ws / "output" / "summary.json").write_text(json.dumps({"note": multi_byte}, ensure_ascii=False), encoding="utf-8")
            (ws / "output" / "binary.bin").write_bytes(b"\x00\x01\x02\x03PNGDATA")
            (ws / "output" / "big.txt").write_text("X" * 5000, encoding="utf-8")
            (ws / "output" / "zr.txt").write_text(multi_byte, encoding="utf-8")

            ctx = cc_evg.collect_cold_workspace_context(
                [ws], max_file_bytes=512, max_total_excerpt_bytes=403, max_excerpt_bytes_per_file=400,
            )
            self.assertTrue(ctx["ok"], ctx)
            rel_paths = [Path(row["path"]).relative_to(ws).as_posix() for row in ctx["inventory"]]
            self.assertEqual(
                rel_paths,
                ["output/big.txt", "output/binary.bin", "output/summary.json", "output/zr.txt"],
            )
            excerpt_rels = [Path(p).relative_to(ws).as_posix() for p in ctx["excerpts"]]
            self.assertIn("output/summary.json", excerpt_rels)
            self.assertNotIn("output/binary.bin", excerpt_rels)
            self.assertLessEqual(sum(len(v.encode("utf-8")) for v in ctx["excerpts"].values()), 403)
            self.assertIn("\u20ac", ctx["excerpts"][str(ws / "output" / "summary.json")])

            cold_messages = cc_evg.build_cold_verifier_messages(
                "Compute total=42 in output/summary.json",
                ctx["inventory"],
                ctx["excerpts"],
            )
            self.assertEqual(len(cold_messages), 2)
            self.assertEqual(cold_messages[0]["role"], "system")
            self.assertIn("verification_script", cold_messages[0]["content"])
            self.assertEqual(cold_messages[1]["role"], "user")
            self.assertIn("Compute total=42", cold_messages[1]["content"])
            self.assertIn("summary.json", cold_messages[1]["content"])

    def test_cold_prompt_keeps_the_instruction_and_bounds_encoded_excerpts(self) -> None:
        raw = "Task description\n" + "x" * 49_000 + "\x00\nRequired final deliverable."
        excerpts = {f"{i}.txt": "\u20ac" * 4000 for i in range(10)}
        for content in (
            cc_evg.build_cold_verifier_messages(raw, [], excerpts)[1]["content"],
            cc_evg.build_cold_verifier_prompt(raw, [], excerpts),
        ):
            payload = json.loads(content.split("\n\n")[-1])
            self.assertEqual(payload["task_instruction"], raw)
            sizes = [len(text.encode("utf-8")) for text in payload["readonly_excerpts"].values()]
            self.assertGreater(sum(sizes), 0)
            self.assertLessEqual(max(sizes), 4000)
            self.assertLessEqual(sum(sizes), 24000)

    def test_parse_verifier_response_accepts_raw_and_single_json_fence(self) -> None:
        raw = _result_total_verifier_payload(42)
        parsed_raw = cc_evg.parse_verifier_response(raw)
        self.assertEqual(parsed_raw["status"], "READY")
        self.assertEqual(len(parsed_raw["checklist"]), 1)
        self.assertEqual(parsed_raw["checklist"][0]["id"], "total_exact")

        fenced = f"```json\n{raw}\n```"
        parsed_fenced = cc_evg.parse_verifier_response(fenced)
        self.assertEqual(parsed_fenced["status"], "READY")
        self.assertEqual(parsed_fenced["verification_script"], parsed_raw["verification_script"])

    def test_parse_verifier_response_fail_closed_inconclusive_matrix(self) -> None:
        cases = [
            ("empty", "", "empty_verifier_response"),
            ("whitespace", "   \n\t ", "empty_verifier_response"),
            ("prose_only", "The deliverable looks wrong. Please fix total.", "malformed_or_prose_response"),
            (
                "mixed_prose_and_fence",
                f"Here is my review:\n```json\n{_result_total_verifier_payload(42)}\n```",
                "malformed_or_prose_response",
            ),
            ("malformed_json", '{"checklist": [}', "invalid_json"),
            ("not_object", "[1, 2, 3]", "malformed_or_prose_response"),
            ("bare_fence", f"```\n{_result_total_verifier_payload()}\n```", "malformed_or_prose_response"),
            ("uppercase_fence", f"```JSON\n{_result_total_verifier_payload()}\n```", "malformed_or_prose_response"),
            ("duplicate_keys", '{"checklist": [], "checklist": [], "verification_script": "print(1)"}', "invalid_json"),
            ("whitespace_id", _verifier_json_payload([{"id": " check ", "requirement": "r"}], "print(1)"), "invalid_checklist"),
            ("empty_checklist", json.dumps({"checklist": [], "verification_script": "print(1)"}), "invalid_checklist"),
            (
                "duplicate_ids",
                json.dumps({
                    "checklist": [
                        {"id": "dup_id", "requirement": "a"},
                        {"id": "dup_id", "requirement": "b"},
                    ],
                    "verification_script": "print(1)",
                }),
                "invalid_checklist",
            ),
            (
                "invalid_id_chars",
                json.dumps({
                    "checklist": [{"id": "../escape", "requirement": "bad"}],
                    "verification_script": "print(1)",
                }),
                "invalid_checklist",
            ),
            (
                "too_many_checklist_items",
                json.dumps({
                    "checklist": [
                        {"id": f"c_{i}", "requirement": "req"}
                        for i in range(26)
                    ],
                    "verification_script": "print(1)",
                }),
                "invalid_checklist",
            ),
            (
                "missing_script",
                json.dumps({"checklist": [{"id": "a", "requirement": "r"}]}),
                "missing_verification_script",
            ),
            (
                "script_too_large",
                json.dumps({
                    "checklist": [{"id": "a", "requirement": "r"}],
                    "verification_script": "x = 1\n" * 6000,
                }),
                "script_too_large",
            ),
            (
                "syntax_error",
                json.dumps({
                    "checklist": [{"id": "a", "requirement": "r"}],
                    "verification_script": "def broken(:\n    pass\n",
                }),
                "invalid_script_syntax",
            ),
        ]
        for label, text, expected_reason in cases:
            with self.subTest(case=label):
                res = cc_evg.parse_verifier_response(text)
                self.assertEqual(res["status"], "INCONCLUSIVE", res)
                self.assertEqual(res["reason"], expected_reason, res)

    def test_run_verification_script_pass_fail_timeout_crash_mutation_and_env_strip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "output").mkdir()
            (ws / "output" / "result.json").write_text('{"total": 42}', encoding="utf-8")

            # 1. PASS
            parsed = cc_evg.parse_verifier_response(_result_total_verifier_payload(42))
            res_pass = cc_evg.run_verification_script(
                parsed["verification_script"], parsed["checklist"], [ws], timeout_s=10.0,
            )
            self.assertEqual(res_pass["status"], "PASS", res_pass)
            self.assertEqual(res_pass["passed_count"], 1)
            self.assertEqual(res_pass["failed_count"], 0)
            self.assertFalse(res_pass["workspace_mutated"])

            # 2. FAIL
            (ws / "output" / "result.json").write_text('{"total": 7}', encoding="utf-8")
            res_fail = cc_evg.run_verification_script(
                parsed["verification_script"], parsed["checklist"], [ws], timeout_s=10.0,
            )
            self.assertEqual(res_fail["status"], "FAIL", res_fail)
            self.assertEqual(res_fail["failed_count"], 1)
            self.assertEqual(res_fail["failed_assertions"][0]["id"], "total_exact")
            self.assertEqual(res_fail["failed_assertions"][0]["code"], "TOTAL_MISMATCH")

            # 3. Timeout -> INCONCLUSIVE
            res_timeout = cc_evg.run_verification_script(
                "import time\ntime.sleep(5)\nprint('{\"results\": []}')\n",
                parsed["checklist"],
                [ws],
                timeout_s=0.3,
            )
            self.assertEqual(res_timeout["status"], "INCONCLUSIVE", res_timeout)
            self.assertEqual(res_timeout["reason"], "script_timeout")

            # 4. Runtime crash -> INCONCLUSIVE
            res_crash = cc_evg.run_verification_script(
                "raise RuntimeError('boom')\n",
                parsed["checklist"],
                [ws],
                timeout_s=5.0,
            )
            self.assertEqual(res_crash["status"], "INCONCLUSIVE", res_crash)
            self.assertEqual(res_crash["reason"], "script_runtime_error")

            # 5. Missing checklist ID -> INCONCLUSIVE
            res_missing = cc_evg.run_verification_script(
                'import json; print(json.dumps({"results": []}))\n',
                parsed["checklist"],
                [ws],
                timeout_s=5.0,
            )
            self.assertEqual(res_missing["status"], "INCONCLUSIVE", res_missing)
            self.assertEqual(res_missing["reason"], "missing_checklist_results")

            # 6. Script mutates workspace -> INCONCLUSIVE (even if it prints PASS!)
            mut_script = (
                'import json\n'
                'open("output/sneaky.txt", "w").write("mutated")\n'
                'print(json.dumps({"results": [{"id": "total_exact", "passed": True, "code": "OK", "detail": "ok"}]}))\n'
            )
            res_mut = cc_evg.run_verification_script(
                mut_script, parsed["checklist"], [ws], timeout_s=5.0,
            )
            self.assertEqual(res_mut["status"], "INCONCLUSIVE", res_mut)
            self.assertEqual(res_mut["reason"], "workspace_mutated_by_verifier")
            self.assertTrue(res_mut["workspace_mutated"])
            self.assertEqual(sorted(p.name for p in (ws / "output").iterdir()), ["result.json"])

            # 7. Credential stripping in subprocess environment
            env_script = (
                'import json, os\n'
                'leaked = [k for k in ("OPENAI_API_KEY", "GH_TOKEN", "AWS_SECRET_ACCESS_KEY", "COPILOT_TOKEN") if k in os.environ]\n'
                'print(json.dumps({"results": [{"id": "total_exact", "passed": not leaked, "code": "OK" if not leaked else "LEAK", "detail": ",".join(leaked)}]}))\n'
            )
            with patch.dict(
                os.environ,
                {
                    "OPENAI_API_KEY": "sk-secret",
                    "GH_TOKEN": "ghp_secret",
                    "AWS_SECRET_ACCESS_KEY": "aws_secret",
                    "COPILOT_TOKEN": "cop_secret",
                },
            ):
                res_env = cc_evg.run_verification_script(
                    env_script, parsed["checklist"], [ws], timeout_s=5.0,
                )
            self.assertEqual(res_env["status"], "PASS", res_env)

    def test_verifier_restores_absent_roots_on_success_or_crash(self) -> None:
        creations = [
            "root.write_bytes(b'new')",
            "root.mkdir(); (root / 'nested.txt').write_bytes(b'new')",
        ]
        if os.name != "nt":
            creations.append("root.symlink_to('missing-target')")
        for create in creations:
            for crash in (False, True):
                with self.subTest(create=create, crash=crash), tempfile.TemporaryDirectory() as tmp:
                    workspace = Path(tmp).resolve() / "workspace"
                    workspace.mkdir()
                    (workspace / "original.txt").write_bytes(b"original")
                    absent = workspace.with_name("absent")
                    script = (
                        "from pathlib import Path\n"
                        "assert Path('original.txt').read_bytes() == b'original'\n"
                        f"root = Path({str(absent)!r})\n"
                        f"{create}\n"
                        'print(\'{"results":[{"id":"check","passed":true,"code":"OK","detail":"ok"}]}\')\n'
                        + ("raise SystemExit(2)\n" if crash else "")
                    )
                    verdict = cc_evg.run_verification_script(
                        script, [{"id": "check"}], [absent, workspace],
                    )
                    self.assertEqual(verdict["status"], "INCONCLUSIVE", verdict)
                    self.assertEqual(verdict["reason"], "workspace_mutated_by_verifier")
                    self.assertFalse(os.path.lexists(absent))
                    self.assertEqual((workspace / "original.txt").read_bytes(), b"original")

    def test_verifier_generation_and_restore_exclude_git_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp).resolve()
            report = workspace / "report.txt"
            report.write_bytes(b"original")
            git = workspace / ".git"
            git.mkdir()
            index = git / "index"
            index.write_bytes(b"old index")
            nested = workspace / "nested"
            nested.mkdir()
            generation = cc_evg.workspace_generation([workspace])

            index.write_bytes(b"new index")
            git_file = nested / ".git"
            git_file.write_bytes(b"gitdir: elsewhere\n")
            self.assertEqual(cc_evg.workspace_generation([workspace]), generation)

            verdict = cc_evg.run_verification_script(
                "from pathlib import Path\n"
                "Path('report.txt').write_bytes(b'mutated')\n",
                [{"id": "check"}], [workspace],
            )
            self.assertEqual(verdict["status"], "INCONCLUSIVE", verdict)
            self.assertEqual(verdict["reason"], "workspace_mutated_by_verifier")
            self.assertEqual(report.read_bytes(), b"original")
            self.assertEqual(index.read_bytes(), b"new index")
            self.assertEqual(git_file.read_bytes(), b"gitdir: elsewhere\n")

    def test_verifier_rolls_back_readonly_file_replacement_and_creation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp).resolve()
            report = workspace / "report.txt"
            report.write_bytes(b"original")
            report.chmod(stat.S_IREAD)
            original_mode = stat.S_IMODE(report.stat().st_mode)
            verdict = cc_evg.run_verification_script(
                "from pathlib import Path\n"
                "import stat\n"
                "report, extra = Path('report.txt'), Path('extra.txt')\n"
                "report.chmod(stat.S_IREAD | stat.S_IWRITE)\n"
                "for path in (report, extra):\n"
                "    path.write_bytes(b'mutated')\n"
                "    path.chmod(stat.S_IREAD)\n"
                "raise SystemExit(2)\n",
                [{"id": "check"}], [workspace],
            )
            self.assertEqual(verdict["status"], "INCONCLUSIVE", verdict)
            self.assertEqual(verdict["reason"], "workspace_mutated_by_verifier")
            self.assertEqual(report.read_bytes(), b"original")
            self.assertEqual(stat.S_IMODE(report.stat().st_mode), original_mode)
            self.assertFalse((workspace / "extra.txt").exists())

    def test_script_failure_rejects_nonzero_and_ambiguous_results(self) -> None:
        checklist = [{"id": "check", "requirement": "r"}]
        valid = '{"results":[{"id":"check","passed":false,"code":"BAD","detail":"bad"}]}'
        with tempfile.TemporaryDirectory() as tmp:
            res = cc_evg.run_verification_script(
                f"print({valid!r}, flush=True)\nraise SystemExit(2)", checklist, [tmp],
            )
        self.assertEqual(res["status"], "INCONCLUSIVE", res)
        self.assertEqual(res["reason"], "script_runtime_error")
        for invalid in (
            valid.replace('"passed":false', '"passed":true,"passed":false'),
            valid.replace('"check"', '"check "'),
            valid.replace('"code":"BAD",', ""),
            valid.replace('"code":"BAD"', '"code":2'),
            valid.replace(',"detail":"bad"', ""),
            valid.replace('"detail":"bad"', '"detail":null'),
        ):
            with self.subTest(invalid=invalid):
                self.assertEqual(cc_evg.parse_script_results(invalid, checklist)["status"], "INCONCLUSIVE")

    def test_compare_cc_evg_repair_strict_monotonic_and_d_evg_guard(self) -> None:
        before_2 = {
            "status": "FAIL",
            "results": [
                {"id": "c0", "passed": True, "code": "OK", "detail": "ok"},
                {"id": "c1", "passed": False, "code": "ERR1", "detail": "d1"},
                {"id": "c2", "passed": False, "code": "ERR2", "detail": "d2"},
            ],
            "passed_count": 1,
            "failed_count": 2,
            "failed_assertions": [
                {"id": "c1", "code": "ERR1", "detail": "d1"},
                {"id": "c2", "code": "ERR2", "detail": "d2"},
            ],
            "script_sha256": "a" * 64,
        }
        after_pass = {
            "status": "PASS",
            "results": [
                {"id": "c0", "passed": True, "code": "OK", "detail": "ok"},
                {"id": "c1", "passed": True, "code": "OK", "detail": "ok"},
                {"id": "c2", "passed": True, "code": "OK", "detail": "ok"},
            ],
            "passed_count": 3,
            "failed_count": 0,
            "failed_assertions": [],
            "script_sha256": "a" * 64,
        }
        after_partial = {
            "status": "FAIL",
            "results": [
                {"id": "c0", "passed": True, "code": "OK", "detail": "ok"},
                {"id": "c1", "passed": True, "code": "OK", "detail": "ok"},
                {"id": "c2", "passed": False, "code": "ERR2", "detail": "d2"},
            ],
            "passed_count": 2,
            "failed_count": 1,
            "failed_assertions": [{"id": "c2", "code": "ERR2", "detail": "d2"}],
            "script_sha256": "a" * 64,
        }
        after_regressed = {
            "status": "FAIL",
            "results": [
                {"id": "c0", "passed": False, "code": "REGR", "detail": "regressed"},
                {"id": "c1", "passed": True, "code": "OK", "detail": "ok"},
                {"id": "c2", "passed": True, "code": "OK", "detail": "ok"},
            ],
            "passed_count": 2,
            "failed_count": 1,
            "failed_assertions": [{"id": "c0", "code": "REGR", "detail": "regressed"}],
            "script_sha256": "a" * 64,
        }
        after_zero = {
            "status": "FAIL",
            "results": list(before_2["results"]),
            "passed_count": 1,
            "failed_count": 2,
            "failed_assertions": before_2["failed_assertions"],
            "script_sha256": "a" * 64,
        }
        after_inconc = {
            "status": "INCONCLUSIVE",
            "reason": "script_timeout",
            "results": [],
            "passed_count": 0,
            "failed_count": 0,
            "failed_assertions": [],
            "script_sha256": "a" * 64,
        }
        after_diff_script = {
            **after_pass,
            "script_sha256": "b" * 64,
        }

        self.assertTrue(cc_evg.compare_cc_evg_repair(before_2, after_pass)["accepted"])
        self.assertTrue(cc_evg.compare_cc_evg_repair(before_2, after_partial)["accepted"])

        v_reg = cc_evg.compare_cc_evg_repair(before_2, after_regressed)
        self.assertFalse(v_reg["accepted"])
        self.assertTrue(v_reg["should_rollback"])
        self.assertEqual(v_reg["reason"], "assertion_regression")

        v_zero = cc_evg.compare_cc_evg_repair(before_2, after_zero)
        self.assertFalse(v_zero["accepted"])
        self.assertTrue(v_zero["should_rollback"])
        self.assertEqual(v_zero["reason"], "zero_progress")

        v_inc = cc_evg.compare_cc_evg_repair(before_2, after_inconc)
        self.assertFalse(v_inc["accepted"])
        self.assertTrue(v_inc["should_rollback"])
        self.assertEqual(v_inc["reason"], "post_repair_inconclusive")

        v_sha = cc_evg.compare_cc_evg_repair(before_2, after_diff_script)
        self.assertFalse(v_sha["accepted"])
        self.assertEqual(v_sha["reason"], "script_hash_mismatch")
        for missing_or_invalid in (None, "z" * 64, "A" * 64, "a" * 63):
            for left, right in ((missing_or_invalid, "a" * 64), ("a" * 64, missing_or_invalid),
                                (missing_or_invalid, missing_or_invalid)):
                self.assertFalse(cc_evg.compare_cc_evg_repair(
                    dict(before_2, script_sha256=left), dict(after_pass, script_sha256=right),
                )["accepted"])

        clean_d = {
            "defect_counts": {},
            "total_findings": 0,
            "file_sizes": {"output/result.json": 14},
            "defective_files": [],
            "gate_error": None,
        }
        regressed_d = {
            "defect_counts": {"XLSX_FORMULA_ERROR": 1},
            "total_findings": 1,
            "file_sizes": {"output/result.json": 14, "output/model.xlsx": 900},
            "defective_files": ["output/model.xlsx"],
            "gate_error": None,
        }
        self.assertTrue(
            cc_evg.compare_cc_evg_repair(
                before_2, after_pass, d_evg_before=clean_d, d_evg_after=clean_d,
            )["accepted"]
        )
        v_dreg = cc_evg.compare_cc_evg_repair(
            before_2, after_pass, d_evg_before=clean_d, d_evg_after=regressed_d,
        )
        self.assertFalse(v_dreg["accepted"])
        self.assertTrue(v_dreg["should_rollback"])
        self.assertTrue(v_dreg["reason"].startswith("d_evg_"), v_dreg)
        self.assertTrue(bool(v_dreg["d_evg_reason"]))
        for left, right in ((clean_d, dict(clean_d, inspection_incomplete=True)),
                            (dict(clean_d, inspection_incomplete=True), clean_d)):
            self.assertFalse(cc_evg.compare_cc_evg_repair(
                before_2, after_pass, d_evg_before=left, d_evg_after=right,
            )["accepted"])

    def test_privacy_safe_receipt_and_log_line_strip_all_details(self) -> None:
        receipt = cc_evg.format_cc_evg_receipt(
            status="FAIL",
            reason="assertions_failed",
            checklist_count=2,
            passed_count=1,
            failed_count=1,
            results=[
                {"passed": True},
                {
                    "id": "PRIVATE_ID_3089",
                    "code": "PRIVATE_CODE_1925",
                    "passed": False,
                    "detail": "PRIVATE_RAW_FILE_CONTENT_SHOULD_NEVER_LOG",
                }
            ],
            shadow=True,
            repair_attempted=False,
        )
        line = cc_evg.format_cc_evg_log_line(receipt)
        blob = json.dumps(receipt) + "\n" + line
        self.assertIn("failed_ids=item_2", line)
        self.assertIn("codes=ASSERTION_FAILED", line)
        self.assertNotIn("PRIVATE_ID_3089", blob)
        self.assertNotIn("PRIVATE_CODE_1925", blob)
        self.assertIn("shadow=true", line)
        self.assertNotIn("PRIVATE_RAW_FILE_CONTENT_SHOULD_NEVER_LOG", blob)
        self.assertNotIn("detail", receipt)


class ServePyCCEvgEndToEndTests(unittest.IsolatedAsyncioTestCase):
    async def _run_episode(
        self,
        workspace: Path,
        client: ScriptedModelClient,
        *,
        env: dict[str, str],
        instruction: str = "Compute total=42 in output/result.json",
        budget_sec: float = 600.0,
        evaluator: _WorkspaceMockEvaluator | None = None,
    ) -> tuple[dict[str, Any], list[str]]:
        if evaluator is None:
            evaluator = _WorkspaceMockEvaluator(workspace)
        gate = PreExitGateBridge()
        records: list[str] = []

        class _ListHandler(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                records.append(record.getMessage())

        logger = logging.getLogger("harness.agent")
        handler = _ListHandler()
        logger.addHandler(handler)
        prev_level = logger.level
        logger.setLevel(logging.INFO)
        server, url = await _start_serve_ws(client, env=env, gate=gate)
        try:
            done = await evaluator.run_task(
                url, instruction, limits={"time_sec": int(budget_sec)},
            )
        finally:
            server.close()
            await server.wait_closed()
            logger.removeHandler(handler)
            logger.setLevel(prev_level)
        return done, list(evaluator.logs) + records

    async def test_baseline_default_off_never_calls_verifier(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            b64_good = base64.b64encode(b'{"total": 42}\n').decode()
            client = ScriptedModelClient([
                make_tool_reply([("c1", "bash", {"command": f"WRITE_B64 /app/output/result.json {b64_good}"})]),
                make_text_reply("All done."),
            ])
            done, logs = await self._run_episode(ws, client, env={})
            self.assertEqual(done["final_message"], "All done.")
            self.assertEqual(len(client.requests), 2)
            self.assertFalse(any("cc_evg:" in line for line in logs))

    async def test_cold_context_isolation_canary_and_pass_zero_repairs(self) -> None:
        canary = "CANARY_STAGE2_SOLVER_THOUGHT_99182"
        raw_instruction = "UNIQUE_INSTRUCTION_PHRASE_4410: write total=42 into output/result.json"
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            b64_good = base64.b64encode(b'{"total": 42, "note": "SECRET_FILE_EXCERPT_881"}\n').decode()
            client = ScriptedModelClient([
                make_tool_reply(
                    [("c1", "bash", {"command": f"WRITE_B64 /app/output/result.json {b64_good}"})],
                    content=f"Reasoning: {canary}",
                ),
                make_text_reply(f"Solver final summary with {canary}"),
                # Cold verifier call:
                make_text_reply(_result_total_verifier_payload(42)),
            ])
            done, logs = await self._run_episode(
                ws, client, env={"HARNESS_CC_EVG": "true"}, instruction=raw_instruction,
            )
            self.assertEqual(len(client.requests), 3)
            verifier_req = client.requests[2]
            # Cold verifier must have empty/omitted tools and fresh messages without canary
            self.assertFalse(verifier_req.get("tools"))
            verifier_blob = json.dumps(verifier_req)
            self.assertNotIn(canary, verifier_blob)
            self.assertIn("UNIQUE_INSTRUCTION_PHRASE_4410", verifier_blob)
            self.assertEqual(done["final_message"], f"Solver final summary with {canary}")

            # Privacy-safe log check
            cc_logs = [line for line in logs if "cc_evg:" in line]
            self.assertEqual(len(cc_logs), 1, logs)
            self.assertIn("status=PASS", cc_logs[0])
            self.assertNotIn(canary, cc_logs[0])
            self.assertNotIn("UNIQUE_INSTRUCTION_PHRASE_4410", cc_logs[0])
            self.assertNotIn("SECRET_FILE_EXCERPT_881", cc_logs[0])

    async def test_stage2_transports_full_unicode_checklist_and_verdict(self) -> None:
        checklist = [{"id": f"check-{i}", "requirement": "\U0001f680" * 300} for i in range(25)]
        rows = [
            {"id": item["id"], "passed": i != 0, "code": "MATCH" if i else "MISMATCH",
             "detail": chr(0x1F680 + i) * 400}
            for i, item in enumerate(checklist)
        ]
        script = f"print({json.dumps({'results': rows[::-1]}, ensure_ascii=False)!r})"
        with tempfile.TemporaryDirectory() as tmp:
            session = Mock(workdir="/app")

            async def exec_in_workspace(command, *, timeout_sec):
                return _run_gate_command_in_workspace(command, Path(tmp))

            session.exec = exec_in_workspace
            verdict = await PreExitGateBridge().run_cc_evg_script(
                session, script, checklist, ["/app", "/filesystem"],
            )

        self.assertEqual(verdict["status"], "FAIL", verdict["reason"])
        self.assertEqual(verdict["results"], rows)
        self.assertEqual(verdict["passed_assertions"], rows[1:])
        self.assertEqual(verdict["failed_assertions"], rows[:1])
        self.assertEqual((verdict["passed_count"], verdict["failed_count"]), (24, 1))

    async def test_stage2_protocol_root_uses_guarded_filesystem_for_both_runs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            evaluator = _WorkspaceMockEvaluator(workspace, workdir="/filesystem")
            evaluator.workdir = "/"
            orig = base64.b64encode(b'{"total": 9}').decode()
            fixed = base64.b64encode(b'{"total": 42}').decode()
            client = ScriptedModelClient([
                make_tool_reply([("c1", "bash", {"command": f"WRITE_B64 /filesystem/output/result.json {orig}"})]),
                make_text_reply("Original answer."),
                make_text_reply(_result_total_verifier_payload()),
                make_tool_reply([("c2", "bash", {"command": f"WRITE_B64 /filesystem/output/result.json {fixed}"})]),
                make_text_reply("Repaired answer."),
            ])

            done, logs = await self._run_episode(
                workspace, client, env={"HARNESS_CC_EVG": "true"}, evaluator=evaluator,
            )

            self.assertEqual(len(client.requests), 5)
            self.assertEqual(done["final_message"], "Repaired answer.")
            self.assertEqual((workspace / "output" / "result.json").read_bytes(), b'{"total": 42}')
            self.assertTrue(any("cc_evg:" in line and "accepted=true" in line for line in logs), logs)

    async def test_stage2_skips_cold_request_without_script_cleanup_budget(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            good = base64.b64encode(b'{"total": 42}').decode()
            client = ScriptedModelClient([
                make_tool_reply([("c1", "bash", {"command": f"WRITE_B64 /app/output/result.json {good}"})]),
                make_text_reply("Original answer."),
                make_text_reply(_result_total_verifier_payload()),
            ])
            with patch.object(taskbridge.Session, "time_left", return_value=Settings().wrap_up_sec + 8):
                done, logs = await self._run_episode(
                    workspace, client, env={"HARNESS_CC_EVG": "true"},
                )

            self.assertEqual(len(client.requests), 2)
            self.assertEqual(done["final_message"], "Original answer.")
            self.assertTrue(any(
                "cc_evg:" in line and "reason=repair_budget_unavailable" in line for line in logs
            ), logs)

    async def test_fail_closed_inconclusive_matrix_triggers_zero_repairs(self) -> None:
        scenarios = [
            ("empty_reply", ""),
            ("prose_only", "Your file is wrong, please fix output/result.json!"),
            ("malformed_json", '{"checklist": [}'),
            (
                "syntax_error_script",
                json.dumps({
                    "checklist": [{"id": "c1", "requirement": "r"}],
                    "verification_script": "if True print('oops')",
                }),
            ),
            (
                "runtime_crash_script",
                _verifier_json_payload(
                    [{"id": "c1", "requirement": "r"}],
                    "raise ValueError('crash')\n",
                ),
            ),
            (
                "mutating_script",
                _verifier_json_payload(
                    [{"id": "c1", "requirement": "r"}],
                    'from pathlib import Path\n'
                    'Path("output/result.json").unlink()\n'
                    'Path("output/touched.txt").write_text("bad")\n'
                    'raise ValueError("crash after write")\n',
                ),
            ),
            (
                "timeout_script",
                _verifier_json_payload(
                    [{"id": "c1", "requirement": "r"}],
                    "import time\ntime.sleep(5)\n",
                ),
            ),
        ]
        for name, verifier_reply in scenarios:
            with self.subTest(scenario=name), tempfile.TemporaryDirectory() as tmp:
                ws = Path(tmp)
                b64_zero = base64.b64encode(b'{"total": 0}').decode()
                client = ScriptedModelClient([
                    make_tool_reply([("c1", "bash", {"command": f"WRITE_B64 /app/output/result.json {b64_zero}"})]),
                    make_text_reply("Initial answer."),
                    make_text_reply(verifier_reply),
                ])
                timeout_patch = (
                    patch.object(cc_evg, "DEFAULT_SCRIPT_TIMEOUT_S", 0.3)
                    if name == "timeout_script"
                    else nullcontext()
                )
                with timeout_patch:
                    done, logs = await self._run_episode(
                        ws, client, env={"HARNESS_CC_EVG": "true"},
                    )
                self.assertEqual(len(client.requests), 3, f"{name}: must not trigger repair")
                self.assertEqual(done["final_message"], "Initial answer.")
                cc_logs = [line for line in logs if "cc_evg:" in line]
                self.assertTrue(any("status=INCONCLUSIVE" in line for line in cc_logs), cc_logs)
                if name == "timeout_script":
                    self.assertIn("reason=script_timeout", cc_logs[-1])
                if name == "mutating_script":
                    self.assertIn("reason=workspace_mutated_by_verifier", cc_logs[-1])
                self.assertEqual(sorted(p.name for p in (ws / "output").iterdir()), ["result.json"])
                self.assertEqual(
                    (ws / "output" / "result.json").read_text(encoding="utf-8"), '{"total": 0}',
                )

    async def test_shadow_mode_detects_failure_without_repair_or_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            orig_bytes = b'{"total": 9}\n'
            orig_hash = _sha256_bytes(orig_bytes)
            b64_orig = base64.b64encode(orig_bytes).decode()
            client = ScriptedModelClient([
                make_tool_reply([("c1", "bash", {"command": f"WRITE_B64 /app/output/result.json {b64_orig}"})]),
                make_text_reply("Shadow final."),
                make_text_reply(_result_total_verifier_payload(42)),
            ])
            done, logs = await self._run_episode(
                ws,
                client,
                env={"HARNESS_CC_EVG": "true", "HARNESS_CC_EVG_SHADOW": "true"},
            )
            self.assertEqual(len(client.requests), 3)
            self.assertEqual(done["final_message"], "Shadow final.")
            self.assertEqual(_sha256_bytes((ws / "output" / "result.json").read_bytes()), orig_hash)
            cc_logs = [line for line in logs if "cc_evg:" in line]
            self.assertEqual(len(cc_logs), 1)
            self.assertIn("status=FAIL", cc_logs[0])
            self.assertIn("shadow=true", cc_logs[0])
            self.assertIn("repair_attempted=false", cc_logs[0])
            self.assertNotIn("SECRET_DETAIL_TOKEN", cc_logs[0])

    async def test_failing_assertion_surgical_repair_reruns_exact_frozen_script_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            b64_bad = base64.b64encode(b'{"total": 10}\n').decode()
            b64_good = base64.b64encode(b'{"total": 42}\n').decode()
            client = ScriptedModelClient([
                # Turn 1 solver writes wrong total
                make_tool_reply([("c1", "bash", {"command": f"WRITE_B64 /app/output/result.json {b64_bad}"})]),
                make_text_reply("Done with total=10."),
                # Cold verifier (ONLY verifier LLM call!)
                make_text_reply(_result_total_verifier_payload(42)),
                # Repair turn fixes total to 42
                make_tool_reply([("c2", "bash", {"command": f"WRITE_B64 /app/output/result.json {b64_good}"})]),
                make_text_reply("Fixed total to 42."),
            ])
            done, logs = await self._run_episode(ws, client, env={"HARNESS_CC_EVG": "true"})
            # Exactly 5 LLM calls: 2 Turn-1 + 1 cold verifier + 2 repair (verifier NEVER called twice!)
            self.assertEqual(len(client.requests), 5)
            self.assertEqual(done["final_message"], "Fixed total to 42.")
            self.assertEqual(
                json.loads((ws / "output" / "result.json").read_text(encoding="utf-8")),
                {"total": 42},
            )
            cc_logs = [line for line in logs if "cc_evg:" in line]
            self.assertTrue(any("accepted=true" in line and "rollback=false" in line for line in cc_logs), cc_logs)
            self.assertFalse(any("SECRET_DETAIL_TOKEN" in line for line in cc_logs))

    async def test_stage2_generation_change_cannot_admit_or_accept_repair(self) -> None:
        run_script = PreExitGateBridge.run_cc_evg_script
        for drift_on_run in (1, 2):
            with self.subTest(drift_on_run=drift_on_run), tempfile.TemporaryDirectory() as tmp:
                ws = Path(tmp)
                result_file = ws / "output" / "result.json"
                runs = 0

                async def run_then_drift(bridge, *args, **kwargs):
                    nonlocal runs
                    result = await run_script(bridge, *args, **kwargs)
                    runs += 1
                    if runs == drift_on_run:
                        result_file.write_bytes(b'{"total": 12}')
                    return result

                orig = b'{"total": 9}'
                steps = [
                    make_tool_reply([("c1", "bash", {
                        "command": f"WRITE_B64 /app/output/result.json {base64.b64encode(orig).decode()}",
                    })]),
                    make_text_reply("Original answer."),
                    make_text_reply(_result_total_verifier_payload()),
                ]
                if drift_on_run == 2:
                    fixed = base64.b64encode(b'{"total": 42}').decode()
                    steps.extend([
                        make_tool_reply([("c2", "bash", {"command": f"WRITE_B64 /app/output/result.json {fixed}"})]),
                        make_text_reply("Repaired answer."),
                    ])
                client = ScriptedModelClient(steps)
                with patch.object(PreExitGateBridge, "run_cc_evg_script", run_then_drift):
                    done, logs = await self._run_episode(ws, client, env={"HARNESS_CC_EVG": "true"})
                self.assertEqual(len(client.requests), 3 if drift_on_run == 1 else 5)
                self.assertEqual(done["final_message"], "Original answer.")
                self.assertEqual(result_file.read_bytes(), b'{"total": 12}' if drift_on_run == 1 else orig)
                if drift_on_run == 2:
                    self.assertTrue(any("reason=verdict_generation_mismatch" in line for line in logs))

    async def test_bad_repair_still_failing_and_junk_file_rolls_back_byte_exact(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "inputs").mkdir()
            orig_input = b"id,val\n1,42\n"
            (ws / "inputs" / "spec.csv").write_bytes(orig_input)
            orig_out = b'{"total": 10}\n'
            b64_orig_out = base64.b64encode(orig_out).decode()
            b64_still_bad = base64.b64encode(b'{"total": 11}\n').decode()
            b64_junk = base64.b64encode(b"junk leftover").decode()

            client = ScriptedModelClient([
                make_tool_reply([("c1", "bash", {"command": f"WRITE_B64 /app/output/result.json {b64_orig_out}"})]),
                make_text_reply("Pre-repair summary."),
                make_text_reply(_result_total_verifier_payload(42)),
                # Bad repair edits result.json to still-failing AND drops junk file
                make_tool_reply([("c2", "bash", {"command": f"WRITE_B64 /app/output/result.json {b64_still_bad}"})]),
                make_tool_reply([("c3", "bash", {"command": f"WRITE_B64 /app/output/junk.tmp {b64_junk}"})]),
                make_text_reply("Broken repair reply."),
            ])
            done, logs = await self._run_episode(ws, client, env={"HARNESS_CC_EVG": "true"})
            # Pre-repair final message restored
            self.assertEqual(done["final_message"], "Pre-repair summary.")
            # Byte-exact SHA-256 restored & junk file deleted
            self.assertEqual(
                _sha256_bytes((ws / "output" / "result.json").read_bytes()),
                _sha256_bytes(orig_out),
            )
            self.assertFalse((ws / "output" / "junk.tmp").exists())
            self.assertEqual((ws / "inputs" / "spec.csv").read_bytes(), orig_input)
            cc_logs = [line for line in logs if "cc_evg:" in line]
            self.assertTrue(
                any("accepted=false" in line and "rollback=true" in line and "rollback_complete=true" in line for line in cc_logs),
                cc_logs,
            )

    async def test_repair_mutating_preexisting_input_is_rejected_and_rolled_back(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "inputs").mkdir()
            orig_input = b"id,val\n1,42\n"
            (ws / "inputs" / "spec.csv").write_bytes(orig_input)
            orig_out = b'{"total": 10}\n'
            b64_orig_out = base64.b64encode(orig_out).decode()
            b64_good_out = base64.b64encode(b'{"total": 42}\n').decode()
            b64_tampered_input = base64.b64encode(b"id,val\n1,999\n").decode()

            client = ScriptedModelClient([
                make_tool_reply([("c1", "bash", {"command": f"WRITE_B64 /app/output/result.json {b64_orig_out}"})]),
                make_text_reply("Original answer."),
                make_text_reply(_result_total_verifier_payload(42)),
                # Repair fixes result.json BUT tampers with pre-existing input file!
                make_tool_reply([("c2", "bash", {"command": f"WRITE_B64 /app/output/result.json {b64_good_out}"})]),
                make_tool_reply([("c3", "bash", {"command": f"WRITE_B64 /app/inputs/spec.csv {b64_tampered_input}"})]),
                make_text_reply("Tampered repair reply."),
            ])
            done, logs = await self._run_episode(ws, client, env={"HARNESS_CC_EVG": "true"})
            self.assertEqual(done["final_message"], "Original answer.")
            self.assertEqual((ws / "inputs" / "spec.csv").read_bytes(), orig_input)
            self.assertEqual((ws / "output" / "result.json").read_bytes(), orig_out)
            cc_logs = [line for line in logs if "cc_evg:" in line]
            self.assertTrue(any("reason=pre_existing_input_changed" in line and "rollback=true" in line for line in cc_logs), cc_logs)

    async def test_repair_introducing_d_evg_defect_is_rejected_and_rolled_back(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            orig_out = b'{"total": 10}\n'
            b64_orig_out = base64.b64encode(orig_out).decode()
            b64_good_out = base64.b64encode(b'{"total": 42}\n').decode()
            b64_bad_xlsx = base64.b64encode(_minimal_div0_xlsx_bytes()).decode()

            client = ScriptedModelClient([
                make_tool_reply([("c1", "bash", {"command": f"WRITE_B64 /app/output/result.json {b64_orig_out}"})]),
                make_text_reply("Original clean answer."),
                make_text_reply(_result_total_verifier_payload(42)),
                # Repair fixes result.json BUT writes a broken #DIV/0! workbook!
                make_tool_reply([("c2", "bash", {"command": f"WRITE_B64 /app/output/result.json {b64_good_out}"})]),
                make_tool_reply([("c3", "bash", {"command": f"WRITE_B64 /app/output/model.xlsx {b64_bad_xlsx}"})]),
                make_text_reply("Introduced xlsx error."),
            ])
            done, logs = await self._run_episode(ws, client, env={"HARNESS_CC_EVG": "true"})
            self.assertEqual(done["final_message"], "Original clean answer.")
            self.assertEqual((ws / "output" / "result.json").read_bytes(), orig_out)
            self.assertFalse((ws / "output" / "model.xlsx").exists())
            cc_logs = [line for line in logs if "cc_evg:" in line]
            self.assertTrue(any("reason=d_evg_" in line and "rollback=true" in line for line in cc_logs), cc_logs)

    async def test_shared_single_repair_budget_d_evg_then_cc_evg_skips_second_repair(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            b64_div0 = base64.b64encode(_minimal_div0_xlsx_bytes()).decode()
            b64_clean = base64.b64encode(_minimal_clean_xlsx_bytes()).decode()
            b64_wrong_json = base64.b64encode(b'{"total": 5}\n').decode()

            client = ScriptedModelClient([
                # Turn 1 writes broken xlsx + wrong result.json
                make_tool_reply([("c1", "bash", {"command": f"WRITE_B64 /app/output/model.xlsx {b64_div0}"})]),
                make_tool_reply([("c2", "bash", {"command": f"WRITE_B64 /app/output/result.json {b64_wrong_json}"})]),
                make_text_reply("Turn-1 complete."),
                # D-EVG consumes the 1 shared repair turn to fix model.xlsx
                make_tool_reply([("c3", "bash", {"command": f"WRITE_B64 /app/output/model.xlsx {b64_clean}"})]),
                make_text_reply("Fixed workbook formula."),
                # CC-EVG runs cold verifier (no repair turn allowed!)
                make_text_reply(_result_total_verifier_payload(42)),
            ])
            done, logs = await self._run_episode(
                ws,
                client,
                env={"HARNESS_D_EVG": "true", "HARNESS_CC_EVG": "true"},
            )
            # No 2nd repair turn and no wasted verifier call: exactly 5 calls (3 Turn-1 + 2 D-EVG repair)
            self.assertEqual(len(client.requests), 5)
            self.assertEqual(done["final_message"], "Fixed workbook formula.")
            cc_logs = [line for line in logs if "cc_evg:" in line]
            self.assertTrue(
                any("repair_skipped=true" in line and "reason=repair_budget_exhausted" in line for line in cc_logs),
                cc_logs,
            )

    async def test_shared_repair_budget_skip_is_reported_in_wrap_up(self) -> None:
        original_time_left = taskbridge.Session.time_left
        bad = base64.b64encode(b'{"total": }\n').decode()
        good = base64.b64encode(b'{"total": 42}\n').decode()
        for enable_d_evg in ("false", "true"):
            with self.subTest(d_evg=enable_d_evg), tempfile.TemporaryDirectory() as tmp:
                wrapped_up = False

                def time_left(session):
                    return 1.0 if wrapped_up else original_time_left(session)

                def repair_reply(_request):
                    nonlocal wrapped_up
                    wrapped_up = True
                    return make_text_reply("Repaired JSON.")

                client = ScriptedModelClient([
                    make_tool_reply([("c1", "bash", {"command": f"WRITE_B64 /app/output/result.json {bad}"})]),
                    make_text_reply("Wrote result.json."),
                    make_tool_reply([("c2", "bash", {"command": f"WRITE_B64 /app/output/result.json {good}"})]),
                    repair_reply,
                ])
                ws = Path(tmp)
                with patch.object(taskbridge.Session, "time_left", time_left):
                    done, logs = await self._run_episode(
                        ws, client, env={"HARNESS_D_EVG": enable_d_evg, "HARNESS_CC_EVG": "true"},
                    )
                self.assertEqual(len(client.requests), 4)
                self.assertEqual(done["final_message"], "Repaired JSON.")
                self.assertEqual((ws / "output" / "result.json").read_bytes(), b'{"total": 42}\n')
                self.assertTrue(any(
                    "cc_evg:" in line and "repair_skipped=true" in line
                    and "reason=repair_budget_exhausted" in line for line in logs
                ), logs)


class AcpDriverCCEvgTests(unittest.TestCase):
    def test_only_bounded_acp_close_requires_both_readers_to_exit(self) -> None:
        for close_options in ({}, {"timeout_s": 0.1}):
            for stdout_alive, stderr_alive in ((True, False), (False, True), (False, False)):
                with self.subTest(close_options=close_options, stdout_alive=stdout_alive, stderr_alive=stderr_alive):
                    proc = Mock(stdin=io.StringIO(), stdout=io.StringIO(), stderr=io.StringIO())
                    proc.wait.return_value = proc.poll.return_value = 0
                    stdout_thread, stderr_thread = Mock(), Mock()
                    stdout_thread.is_alive.return_value = stdout_alive
                    stderr_thread.is_alive.return_value = stderr_alive
                    with (
                        patch.object(acp_driver.subprocess, "Popen", return_value=proc),
                        patch.object(acp_driver.threading, "Thread", side_effect=[stdout_thread, stderr_thread]),
                    ):
                        client = acp_driver.ACPClient(["mock-acp"], cwd=".", env={})
                    confirmed = not close_options or not (stdout_alive or stderr_alive)
                    expected_exit_code = 0 if confirmed else None
                    self.assertEqual(client.close(**close_options), expected_exit_code)
                    self.assertTrue(proc.stdin.closed)
                    self.assertEqual(proc.stdout.closed, confirmed)
                    self.assertEqual(proc.stderr.closed, confirmed)
                    self.assertEqual(client.close(**close_options), expected_exit_code)

    def _container_exec(self, temp_dir: Path):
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

        def execute(_toolbox, _container, workdir, argv, *, stdin_text=None, timeout_s=45):
            self.assertEqual(argv[:3], ["python3", "-I", "-c"])
            return subprocess.run(
                [sys.executable, "-I", "-B", "-c", wrapper, str(temp_dir), *argv[3:]],
                cwd=workdir if os.path.isdir(workdir) else str(temp_dir),
                input=stdin_text, text=True, capture_output=True,
                timeout=timeout_s, check=False,
            )
        return execute

    def _readiness_fixture(self, directory: Path) -> Path:
        path = directory / "readiness_fixture.py"
        path.write_text(
            "import json\nfrom pathlib import Path\n"
            "def build_boot_manifest(workdir, *, out_path, **kwargs):\n"
            "    Path(out_path).write_text('{}', encoding='utf-8')\n"
            "if __name__ == '__main__':\n"
            "    import sys\n"
            "    print(json.dumps({'ok': True}))\n",
            encoding="utf-8",
        )
        return path

    def test_valid_modes_and_default_mode_backward_compatible(self) -> None:
        self.assertEqual(acp_driver.DEFAULT_MODE, "control")
        self.assertIn("cc_evg", acp_driver.VALID_MODES)
        self.assertIn("cc_evg_shadow", acp_driver.VALID_MODES)
        for mode in ("control", "verify", "ic_w16_v", "d_evg", "cc_evg", "cc_evg_shadow"):
            ns = acp_driver._parse_args([
                "--mode", mode,
                "--task-container", "tc-1",
                "--prompt-file", "p.txt",
            ])
            self.assertEqual(ns.mode, mode)

    def test_inject_container_helpers_cc_evg_preserves_frozen_gate_sha(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            ws, target = root / "work", root / "container-tmp"
            ws.mkdir()
            target.mkdir()
            (ws / "input.csv").write_text("a,b\n1,2\n", encoding="utf-8")
            with patch.object(acp_driver, "_docker_exec_in_task", side_effect=self._container_exec(target)):
                info = acp_driver.inject_container_helpers(
                    "tb", "tc", str(ws),
                    started_epoch=1.0, budget_sec=600.0,
                    include_d_evg=True, include_cc_evg=True,
                )
            self.assertEqual(info["pre_exit_gate_sha256"], _FROZEN_GATE_HASH)
            frozen_gate = base64.b64decode(info["_host_backup"]["pre_exit_gate.py"], validate=True)
            self.assertEqual(_sha256_bytes(frozen_gate), _FROZEN_GATE_HASH)

            (ws / "output").mkdir()
            (ws / "output" / "result.json").write_text('{"total": 42}', encoding="utf-8")
            (ws / "scratch.log").write_text("ignored scratch", encoding="utf-8")
            (target / "pre_exit_gate.py").write_text("raise RuntimeError('wrong helper')", encoding="utf-8")
            with patch.object(acp_driver, "_docker_exec_in_task", side_effect=self._container_exec(target)):
                ctx = acp_driver.run_container_cc_evg_context(
                    "tb", "tc", str(ws), host_backup=info["_host_backup"],
                )
                parsed = cc_evg.parse_verifier_response(_result_total_verifier_payload(42))
                run_res = acp_driver.run_container_cc_evg_script(
                    "tb", "tc", str(ws),
                    script=parsed["verification_script"],
                    checklist=parsed["checklist"],
                    host_backup=info["_host_backup"],
                )
            self.assertTrue(any(Path(r["path"]).relative_to(ws).as_posix() == "output/result.json" for r in ctx["inventory"]))
            self.assertNotIn("scratch.log", {row["relpath"] for row in ctx["inventory"]})
            self.assertEqual(run_res["status"], "PASS", run_res)

    def _run_fake_acp_episode(
        self,
        ws: Path,
        target: Path,
        *,
        mode: str,
        prompt: str,
        turn1_reply: str,
        verifier_reply: str,
        turn2_reply: str = "Repaired.",
        on_turn1=None,
        on_turn2=None,
        on_solver_close=None,
        late_verifier_model: str | None = None,
        verifier_tool_call: bool = False,
        after_verification=None,
        on_snapshot=None,
        wall_clock_cap_s: float = 3600.0,
        sub_deadline_cap_s: float = 300.0,
        turn2_sub_deadline_cap_s: float | None = None,
        cancel_margin_s: float = 10.0,
        export_t1_archive: str | None = None,
        export_t2_candidate_archive: str | None = None,
        reset_turn_ids: bool = False,
        late_turn1_model: str | None = None,
        late_turn1_metrics_model: str | None = None,
        malformed_reply_at: str | None = None,
        confirm_solver_shutdown: bool = True,
        toolbox_exec=None,
        turn1_route_records: tuple[str | None, str | None] | None = None,
        route_record_during_export: str | None = None,
        turn1_timeouts: list[float] | None = None,
        verifier_timeouts: list[float] | None = None,
        turn2_timeouts: list[float] | None = None,
        call_log: list[str] | None = None,
        detailed_call_log: list[str] | None = None,
    ) -> tuple[dict[str, Any], list[tuple[str, str]], list[str]]:
        sent_prompts: list[tuple[str, str]] = []
        created_sessions: list[str] = []
        rc = self._readiness_fixture(target.parent)
        resolve_helper = acp_driver._resolve_helper_file
        turn1_log = None

        def append_model_record(log, model):
            if model is not None:
                with log.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps({"type": "session.usage_record", "data": {
                        "modelMetrics": {model: {}},
                    }}) + "\n")

        def resolve(name: str) -> Path:
            if name in ("task_container_mcp_v5.py", "readiness_check_v15a.py"):
                return rc
            return resolve_helper(name)

        class _FakeACPClient:
            def __init__(self, cmd, *, cwd, env, allow_permissions=True):
                self._cop_home = env["COPILOT_HOME"]
                self.stderr_lines: list[str] = []
                self.permission_requests: list[dict[str, Any]] = []
                self.last_cancel_reason: str | None = None
                self._turn_counter = 0
                self._verifier_log = None
                self._closed = False
                self.shutdown_clean = False
                self._cold = not allow_permissions
                if self._cold:
                    self_outer.assertNotIn("--allow-all", cmd)
                    self_outer.assertNotIn("--additional-mcp-config", cmd)
                    self_outer.assertIn("--available-tools=", cmd)
                    self_outer.assertEqual(list(Path(self._cop_home).iterdir()), [])
                    self_outer.assertNotEqual(cwd, warm_cwd[0])
                else:
                    warm_cwd.append(cwd)

            def request(self, method, _params, *, timeout_s):
                if method == "initialize":
                    return {"result": {"agentInfo": {"name": "fake-acp"}}}
                if method == "session/new":
                    sid = f"sess-{len(created_sessions) + 1}"
                    created_sessions.append(sid)
                    return {"result": {"sessionId": sid}}
                raise AssertionError(method)

            def send_prompt(self, session_id, text, *, timeout_s, cancel_grace_s=None):
                nonlocal turn1_log
                self._turn_counter += 1
                sent_prompts.append((session_id, text))
                if session_id == "sess-1" and len([s for s, _ in sent_prompts if s == "sess-1"]) == 1:
                    log_call("turn1")
                    if turn1_timeouts is not None:
                        turn1_timeouts.append(timeout_s)
                    if on_turn1:
                        on_turn1()
                    reply = turn1_reply
                    in_tok, out_tok = 100, 25
                elif session_id != "sess-1":
                    self_outer.assertTrue(self._cold)
                    log_call("verifier")
                    if verifier_timeouts is not None:
                        verifier_timeouts.append(timeout_s)
                    reply = verifier_reply
                    in_tok, out_tok = 40, 15
                else:
                    log_call("turn2")
                    if turn2_timeouts is not None:
                        turn2_timeouts.append(timeout_s)
                    if on_turn2:
                        on_turn2()
                    reply = turn2_reply
                    in_tok, out_tok = 60, 20

                ev_dir = Path(self._cop_home) / "session-state" / session_id
                ev_dir.mkdir(parents=True, exist_ok=True)
                ev_path = ev_dir / "events.jsonl"
                if reset_turn_ids and not self._cold:
                    # Simulate real Copilot CLI v1.0.128/1.0.129 resetting turnId to "0", "1"
                    # after every user.message prompt boundary.
                    rows = [
                        {"type": "user.message", "data": {"content": text}},
                        {"type": "assistant.turn_start", "data": {"turnId": "0", "model": "m1"}},
                        {
                            "type": "assistant.usage",
                            "data": {
                                "turnId": "0",
                                "model": "m1",
                                "inputTokens": in_tok // 2,
                                "cachedReadTokens": 0,
                                "cachedWriteTokens": 0,
                                "outputTokens": out_tok // 2,
                                "thoughtTokens": 0,
                                "totalTokens": (in_tok // 2) + (out_tok // 2),
                            },
                        },
                        {
                            "type": "assistant.message",
                            "data": {
                                "turnId": "0",
                                "content": "Inspecting workspace...",
                                "toolRequests": [{"name": "bash"}],
                            },
                        },
                        {"type": "assistant.turn_end", "data": {"turnId": "0", "model": "m1"}},
                        {"type": "assistant.turn_start", "data": {"turnId": "1", "model": "m1"}},
                        {
                            "type": "assistant.usage",
                            "data": {
                                "turnId": "1",
                                "model": "m1",
                                "inputTokens": in_tok - (in_tok // 2),
                                "cachedReadTokens": 0,
                                "cachedWriteTokens": 0,
                                "outputTokens": out_tok - (out_tok // 2),
                                "thoughtTokens": 0,
                                "totalTokens": (in_tok - (in_tok // 2)) + (out_tok - (out_tok // 2)),
                            },
                        },
                        {"type": "assistant.message", "data": {"turnId": "1", "content": reply}},
                        {"type": "assistant.turn_end", "data": {"turnId": "1", "model": "m1"}},
                    ]
                else:
                    turn_id = f"t{self._turn_counter}"
                    rows = [
                        {"type": "assistant.turn_start", "data": {"turnId": turn_id, "model": "m1"}},
                        {
                            "type": "assistant.usage",
                            "data": {
                                "turnId": turn_id,
                                "model": "m1",
                                "inputTokens": in_tok,
                                "cachedReadTokens": 0,
                                "cachedWriteTokens": 0,
                                "outputTokens": out_tok,
                                "thoughtTokens": 0,
                                "totalTokens": in_tok + out_tok,
                            },
                        },
                        {"type": "assistant.message", "data": {"turnId": turn_id, "content": reply}},
                        {"type": "assistant.turn_end", "data": {"turnId": turn_id, "model": "m1"}},
                    ]
                if not self._cold and self._turn_counter == 1:
                    turn1_log = ev_path
                    if turn1_route_records is not None:
                        for row in rows:
                            row["data"].pop("model", None)
                with ev_path.open("a", encoding="utf-8") as fh:
                    if not self._cold and self._turn_counter == 2 and late_turn1_model is not None:
                        fh.write(json.dumps({"type": "assistant.usage", "data": {
                            "turnId": "0", "model": late_turn1_model,
                        }}) + "\n")
                    if not self._cold and self._turn_counter == 2 and late_turn1_metrics_model is not None:
                        fh.write(json.dumps({"type": "session.usage_record", "data": {
                            "modelMetrics": {late_turn1_metrics_model: {}},
                        }}) + "\n")
                    for row in rows:
                        fh.write(json.dumps(row) + "\n")
                    if (self._cold and malformed_reply_at == "verifier") or (
                        not self._cold and self._turn_counter == 1 and malformed_reply_at == "turn1"
                    ):
                        fh.write('{"type":"assistant.message","data":[1]}\n')
                if turn1_log == ev_path and turn1_route_records is not None and self._turn_counter == 1:
                    append_model_record(turn1_log, turn1_route_records[0])
                if self._cold:
                    self._verifier_log = ev_path
                return (
                    {
                        "result": {
                            "stopReason": "end_turn",
                            "usage": {
                                "inputTokens": in_tok,
                                "cachedReadTokens": 0,
                                "cachedWriteTokens": 0,
                                "outputTokens": out_tok,
                                "thoughtTokens": 0,
                                "totalTokens": in_tok + out_tok,
                            },
                        }
                    },
                    "ok",
                    None,
                )

            def close(self, *, timeout_s=None):
                if turn1_route_records is not None and not self._cold and not self._closed:
                    append_model_record(turn1_log, turn1_route_records[1])
                if self._verifier_log is not None and not self._closed:
                    with self._verifier_log.open("a", encoding="utf-8") as fh:
                        if late_verifier_model is not None:
                            fh.write(json.dumps({"type": "session.usage_record", "data": {
                                "modelMetrics": {late_verifier_model: {}},
                            }}) + "\n")
                        if verifier_tool_call:
                            fh.write(json.dumps({"type": "tool.execution_start", "data": {}}) + "\n")
                if not self._cold and not confirm_solver_shutdown:
                    return None
                if on_solver_close is not None and not self._cold and not self._closed:
                    on_solver_close(timeout_s)
                if detailed_call_log is not None and not self._cold and not self._closed:
                    detailed_call_log.append("solver_closed")
                self._closed = True
                self.shutdown_clean = True
                return 0

        self_outer = self
        warm_cwd = []
        container_exec = self._container_exec(target)

        def log_call(name):
            if call_log is not None and (not call_log or call_log[-1] != name):
                call_log.append(name)
            if detailed_call_log is not None:
                detailed_call_log.append(name)

        def execute(toolbox, container, workdir, argv, **kwargs):
            if call_log:
                if not call_log or call_log[-1] != "interlude":
                    call_log.append("interlude")
            if detailed_call_log is not None and len(argv) >= 5:
                detailed_call_log.append(f"exec:{argv[4]}")
            result = container_exec(toolbox, container, workdir, argv, **kwargs)
            if after_verification is not None and argv[4:5] == ["cc_evg_run"]:
                after_verification()
            if on_snapshot is not None and argv[4:5] == ["snapshot"]:
                on_snapshot()
            if malformed_reply_at == "snapshot" and argv[4:5] == ["snapshot"]:
                assert turn1_log is not None
                with turn1_log.open("a", encoding="utf-8") as fh:
                    fh.write('{"type":"assistant.message","data":[1]}\n')
            return result

        def export(*args, **kwargs):
            if call_log is not None and (not call_log or call_log[-1] != "export"):
                call_log.append("export")
            if detailed_call_log is not None:
                payload = json.loads(kwargs.get("stdin_text") or "{}")
                detailed_call_log.append(f"export:{payload.get('archive_path')}")
            result = toolbox_exec(*args, **kwargs)
            if route_record_during_export is not None:
                append_model_record(turn1_log, route_record_during_export)
            return result

        toolbox_ctx = (
            patch.object(acp_driver, "_docker_exec_in_toolbox", side_effect=export)
            if toolbox_exec is not None
            else nullcontext()
        )
        with (
            patch.object(acp_driver, "find_copilot_exe", return_value="copilot"),
            patch.object(acp_driver, "_resolve_helper_file", side_effect=resolve),
            patch.object(acp_driver, "get_personal_token", return_value="tok"),
            patch.object(acp_driver, "ACPClient", _FakeACPClient),
            patch.object(acp_driver, "_docker_exec_in_task", side_effect=execute),
            patch.object(acp_driver, "DEFAULT_SNAPSHOT_DIR", str(target.parent / "rollback")),
            toolbox_ctx,
        ):
            receipt = acp_driver.run_acp_episode(
                task_container="tc-1",
                workdir=str(ws),
                turn1_prompt=prompt,
                mode=mode,
                model="m1",
                effort="medium",
                toolbox=acp_driver.DEFAULT_TOOLBOX,
                wall_clock_cap_s=wall_clock_cap_s,
                sub_deadline_cap_s=sub_deadline_cap_s,
                turn2_sub_deadline_cap_s=turn2_sub_deadline_cap_s,
                cancel_margin_s=cancel_margin_s,
                usage_accounting_mode="auto",
                out_receipt_path=target.parent / f"receipt_{mode}.json",
                export_t1_archive=export_t1_archive,
                export_t2_candidate_archive=export_t2_candidate_archive,
            )
        return receipt, sent_prompts, created_sessions

    def test_acp_cc_evg_shadow_cold_session_canary_and_zero_repair(self) -> None:
        canary = "CANARY_ACP_SOLVER_7741"
        raw_prompt = "ACP_UNIQUE_TASK_5512: produce total=42 in output/result.json"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            ws, target = root / "work", root / "ctmp"
            ws.mkdir()
            target.mkdir()
            orig_out = b'{"total": 9}\n'

            def _t1():
                (ws / "output").mkdir(exist_ok=True)
                (ws / "output" / "result.json").write_bytes(orig_out)

            receipt, prompts, sessions = self._run_fake_acp_episode(
                ws, target,
                mode="cc_evg_shadow",
                prompt=raw_prompt,
                turn1_reply=f"Finished with {canary}",
                verifier_reply=_result_total_verifier_payload(42),
                on_turn1=_t1,
            )
            # Distinct cold session created for verifier
            self.assertEqual(sessions, ["sess-1", "sess-2"])
            self.assertEqual(len(prompts), 2)
            self.assertEqual(prompts[0][0], "sess-1")
            self.assertEqual(prompts[1][0], "sess-2")
            # Cold-context canary NEVER enters verifier prompt
            self.assertNotIn(canary, prompts[1][1])
            self.assertIn("ACP_UNIQUE_TASK_5512", prompts[1][1])
            # Zero repairs & byte-identical workspace
            self.assertFalse(receipt["turn2"]["executed"])
            self.assertEqual((ws / "output" / "result.json").read_bytes(), orig_out)
            self.assertTrue(receipt["cc_evg"]["shadow"])
            self.assertEqual(receipt["cc_evg"]["status"], "FAIL")
            self.assertEqual(receipt["cc_evg"]["verifier_session_id"], "sess-2")
            self.assertTrue(receipt["cc_evg"]["cold_session_distinct"])
            # Telemetry recorded separately and in episode totals
            self.assertEqual(receipt["telemetry"]["verifier_telemetry"]["delta_input_tokens"], 40)
            self.assertEqual(receipt["telemetry"]["episode_totals_including_verifier"]["input_tokens"], 140)
            self.assertEqual(receipt["cc_evg"]["verifier_telemetry"]["delta_input_tokens"], 40)
            # Privacy-safe cc_evg receipt
            cc_blob = json.dumps(receipt["cc_evg"])
            self.assertNotIn(canary, cc_blob)
            self.assertNotIn("ACP_UNIQUE_TASK_5512", cc_blob)
            self.assertNotIn("SECRET_DETAIL_TOKEN", cc_blob)

    def test_acp_cc_evg_accept_and_rollback_paths(self) -> None:
        # 1. Accept path: Turn-2 fixes total -> frozen script re-runs PASS (verifier called ONCE!)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            ws, target = root / "work", root / "ctmp"
            ws.mkdir()
            target.mkdir()

            def _t1():
                (ws / "output").mkdir(exist_ok=True)
                (ws / "output" / "result.json").write_text('{"total": 10}', encoding="utf-8")

            def _t2_fix():
                (ws / "output" / "result.json").write_text('{"total": 42}', encoding="utf-8")

            receipt, prompts, sessions = self._run_fake_acp_episode(
                ws, target,
                mode="cc_evg",
                prompt="Write total=42 in output/result.json",
                turn1_reply="Done.",
                verifier_reply=_result_total_verifier_payload(42),
                on_turn1=_t1,
                on_turn2=_t2_fix,
            )
            self.assertEqual(sessions, ["sess-1", "sess-2"])
            # 3 prompts: Turn-1 (sess-1), Cold Verifier (sess-2), Turn-2 Repair (warm sess-1)
            self.assertEqual([s for s, _ in prompts], ["sess-1", "sess-2", "sess-1"])
            self.assertTrue(receipt["turn2"]["executed"])
            self.assertTrue(receipt["post_turn2"]["validated"])
            self.assertFalse(receipt["post_turn2"]["rollback_applied"])
            self.assertTrue(receipt["cc_evg"]["accepted"])
            self.assertEqual(
                json.loads((ws / "output" / "result.json").read_text(encoding="utf-8")),
                {"total": 42},
            )

        # 2. Rollback path: Turn-2 tampers with pre-existing input & drops junk -> byte-exact rollback
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            ws, target = root / "work", root / "ctmp"
            ws.mkdir()
            target.mkdir()
            (ws / "inputs").mkdir()
            orig_input = b"k,v\nx,42\n"
            (ws / "inputs" / "in.csv").write_bytes(orig_input)
            orig_out = b'{"total": 10}\n'

            def _t1():
                (ws / "output").mkdir(exist_ok=True)
                (ws / "output" / "result.json").write_bytes(orig_out)

            def _t2_bad():
                (ws / "output" / "result.json").write_text('{"total": 42}', encoding="utf-8")
                (ws / "inputs" / "in.csv").write_bytes(b"CORRUPTED")
                (ws / "output" / "junk.bin").write_bytes(b"junk")

            receipt, _prompts, _sessions = self._run_fake_acp_episode(
                ws, target,
                mode="cc_evg",
                prompt="Write total=42 in output/result.json",
                turn1_reply="Done.",
                verifier_reply=_result_total_verifier_payload(42),
                on_turn1=_t1,
                on_turn2=_t2_bad,
            )
            self.assertTrue(receipt["turn2"]["executed"])
            self.assertFalse(receipt["post_turn2"]["validated"])
            self.assertTrue(receipt["post_turn2"]["rollback_applied"])
            self.assertTrue(receipt["cc_evg"]["rollback"])
            self.assertEqual((ws / "inputs" / "in.csv").read_bytes(), orig_input)
            self.assertEqual((ws / "output" / "result.json").read_bytes(), orig_out)
            self.assertFalse((ws / "output" / "junk.bin").exists())

    def test_acp_rejects_late_verifier_route_or_tool_evidence(self) -> None:
        for options, reason in (
            ({"late_verifier_model": "different-model"}, "verifier_model_unverified"),
            ({"verifier_tool_call": True}, "verifier_tool_call"),
        ):
            with self.subTest(reason=reason), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                ws, target = root / "work", root / "ctmp"
                ws.mkdir()
                target.mkdir()
                result = ws / "output" / "result.json"

                def write_first_result():
                    result.parent.mkdir()
                    result.write_text('{"total": 9}', encoding="utf-8")

                receipt, prompts, _ = self._run_fake_acp_episode(
                    ws, target, mode="cc_evg", prompt="Produce total=42.",
                    turn1_reply="Done.", verifier_reply=_result_total_verifier_payload(),
                    on_turn1=write_first_result,
                    after_verification=lambda: self.fail("unverified script was executed"), **options,
                )
                self.assertEqual(len(prompts), 2)
                self.assertFalse(receipt["turn2"]["executed"])
                self.assertEqual(receipt["cc_evg"]["status"], "INCONCLUSIVE")
                self.assertEqual(receipt["cc_evg"]["reason"], reason)
                if reason == "verifier_model_unverified":
                    self.assertFalse(receipt["served_model_verified_chk2"])

    def test_acp_generation_change_cannot_admit_or_accept_repair(self) -> None:
        for drift_on_run in (1, 2):
            with self.subTest(drift_on_run=drift_on_run), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                ws, target = root / "work", root / "ctmp"
                ws.mkdir()
                target.mkdir()
                fake_work = root / "toolbox_work"
                fake_work.mkdir()
                archive = fake_work / "w20" / "exports" / "t2_drift.tar.gz"
                result = ws / "output" / "result.json"
                observed_runs = 0

                def drift():
                    nonlocal observed_runs
                    observed_runs += 1
                    if observed_runs == drift_on_run:
                        result.write_bytes(b'{"total": 12}')

                def write_first_result():
                    result.parent.mkdir()
                    result.write_bytes(b'{"total": 9}')

                receipt, _, _ = self._run_fake_acp_episode(
                    ws, target, mode="cc_evg", prompt="Produce total=42.",
                    turn1_reply="Done.", verifier_reply=_result_total_verifier_payload(),
                    on_turn1=write_first_result,
                    on_turn2=lambda: result.write_bytes(b'{"total": 42}'),
                    after_verification=drift,
                    export_t2_candidate_archive="/work/w20/exports/t2_drift.tar.gz",
                    toolbox_exec=self._fake_toolbox_exporter(fake_work),
                )
                if drift_on_run == 1:
                    self.assertFalse(receipt["turn2"]["executed"])
                    self.assertEqual(result.read_bytes(), b'{"total": 12}')
                    self.assertFalse(archive.exists())
                else:
                    self.assertTrue(receipt["post_turn2"]["rollback_applied"])
                    self.assertEqual(result.read_bytes(), b'{"total": 9}')
                    self.assertTrue(receipt["t2_candidate_export"]["ok"])
                    with tarfile.open(archive, "r:gz") as tf:
                        member = tf.extractfile("output/result.json")
                        assert member is not None
                        self.assertEqual(member.read(), b'{"total": 42}')
                self.assertEqual(receipt["cc_evg"]["reason"], "verdict_generation_mismatch")

    def test_acp_malformed_reply_evidence_prevents_repair(self) -> None:
        for mode, stage in (
            ("cc_evg", "turn1"), ("d_evg", "turn1"),
            ("cc_evg", "snapshot"), ("cc_evg", "verifier"),
        ):
            with self.subTest(mode=mode, stage=stage), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                ws, target = root / "work", root / "ctmp"
                (ws / "output").mkdir(parents=True)
                target.mkdir()
                (ws / "output" / "result.json").write_bytes(b'{"total": 9}')
                receipt, _, _ = self._run_fake_acp_episode(
                    ws, target, mode=mode, prompt="Produce total=42.",
                    turn1_reply="Done.", verifier_reply=_result_total_verifier_payload(),
                    malformed_reply_at=stage,
                )
                self.assertFalse(receipt["turn2"]["executed"])
                self.assertEqual(receipt["interlude"]["trigger_reason"], "turn_attribution_unverified")
                if stage == "verifier":
                    self.assertEqual(receipt["cc_evg"]["verifier_route_status"], "malformed")
                if stage == "snapshot":
                    self.assertEqual(receipt["interlude"]["snapshot_cleanup"], "removed")

    def test_acp_skips_cold_request_without_script_and_shutdown_budget(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            ws, target = root / "work", root / "ctmp"
            ws.mkdir()
            target.mkdir()
            with (
                patch.object(acp_driver, "time", Mock(wraps=acp_driver.time)) as clock,
                patch.object(acp_driver, "run_container_cc_evg_context", return_value={
                    "ok": True, "inventory": [], "excerpts": {},
                }),
            ):
                clock.monotonic.return_value = 100.0
                receipt, prompts, sessions = self._run_fake_acp_episode(
                    ws, target, mode="cc_evg_shadow", prompt="Check task.",
                    turn1_reply="Done.", verifier_reply=_result_total_verifier_payload(),
                    wall_clock_cap_s=38,
                )
            self.assertEqual(len(prompts), 1)
            self.assertEqual(sessions, ["sess-1"])
            self.assertEqual(receipt["cc_evg"]["status"], "INCONCLUSIVE")
            self.assertEqual(receipt["cc_evg"]["reason"], "verifier_timeout")

    def test_acp_cc_evg_inconclusive_and_control_mode_unaffected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            ws, target = root / "work", root / "ctmp"
            ws.mkdir()
            target.mkdir()

            # Prose-only verifier -> INCONCLUSIVE -> 0 repairs
            receipt_inc, prompts_inc, sessions_inc = self._run_fake_acp_episode(
                ws, target,
                mode="cc_evg",
                prompt="Check task.",
                turn1_reply="Done.",
                verifier_reply="Prose only verdict: looks bad, please redo everything.",
            )
            self.assertEqual(sessions_inc, ["sess-1", "sess-2"])
            self.assertEqual(len(prompts_inc), 2)
            self.assertFalse(receipt_inc["turn2"]["executed"])
            self.assertEqual(receipt_inc["cc_evg"]["status"], "INCONCLUSIVE")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            ws, target = root / "work", root / "ctmp"
            ws.mkdir()
            target.mkdir()

            # Control mode: single session, no verifier
            receipt_ctrl, prompts_ctrl, sessions_ctrl = self._run_fake_acp_episode(
                ws, target,
                mode="control",
                prompt="Control task.",
                turn1_reply="Control done.",
                verifier_reply="NEVER_CALLED",
            )
            self.assertEqual(sessions_ctrl, ["sess-1"])
            self.assertEqual(len(prompts_ctrl), 1)
            self.assertFalse(receipt_ctrl["turn2"]["executed"])
            self.assertNotIn("cc_evg", receipt_ctrl)

    def test_should_trigger_cc_evg_min_time_left_and_shadow_parity(self) -> None:
        failing = {
            "status": "FAIL",
            "reason": "assertions_failed",
            "workspace_generation": "gen-1",
            "failed_assertions": [{"id": "c1", "description": "total=42"}],
        }
        baseline = {"gate_error": None, "skipped": None, "generation_matches": True}

        self.assertEqual(
            acp_driver.should_trigger_cc_evg(
                failing, 10.0, shadow=True, d_evg_baseline=baseline,
            ),
            (False, "cc_evg_shadow"),
        )
        ok_low, reason_low = acp_driver.should_trigger_cc_evg(
            failing, 179.9, d_evg_baseline=baseline,
        )
        self.assertFalse(ok_low)
        self.assertEqual(reason_low, "insufficient_time_left:179.9s")

        ok_nan, reason_nan = acp_driver.should_trigger_cc_evg(
            failing, float("nan"), d_evg_baseline=baseline,
        )
        self.assertFalse(ok_nan)
        self.assertTrue(reason_nan.startswith("insufficient_time_left:"))

        self.assertEqual(
            acp_driver.should_trigger_cc_evg(
                failing, 180.0, d_evg_baseline=baseline,
            ),
            (True, "cc_evg_failures:1"),
        )

    def test_acp_cc_evg_enforces_180s_floor_at_initial_trigger_and_pre_turn2_recheck(self) -> None:
        # 1. Initial trigger refused when remaining wall-clock budget < 180 s
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            ws, target = root / "work", root / "ctmp"
            ws.mkdir()
            target.mkdir()
            orig_out = b'{"total": 10}\n'

            def _t1():
                (ws / "output").mkdir(exist_ok=True)
                (ws / "output" / "result.json").write_bytes(orig_out)

            receipt, prompts, sessions = self._run_fake_acp_episode(
                ws, target,
                mode="cc_evg",
                prompt="Write total=42 in output/result.json",
                turn1_reply="Done.",
                verifier_reply=_result_total_verifier_payload(42),
                on_turn1=_t1,
                on_turn2=lambda: self.fail("Turn 2 must not run with < 180s left"),
                wall_clock_cap_s=150.0,
            )
            self.assertEqual(sessions, ["sess-1", "sess-2"])
            self.assertEqual(len(prompts), 2)
            self.assertFalse(receipt["turn2"]["executed"])
            self.assertFalse(receipt["interlude"]["trigger_fired"])
            self.assertTrue(receipt["interlude"]["trigger_reason"].startswith("insufficient_time_left:"))
            self.assertEqual(receipt["cc_evg"]["status"], "FAIL")
            self.assertTrue(receipt["cc_evg"]["repair_skipped"])
            self.assertEqual(receipt["cc_evg"]["reason"], "insufficient_time_left")
            self.assertEqual((ws / "output" / "result.json").read_bytes(), orig_out)

        for delay_at in ("snapshot", "repair_prompt"):
            with self.subTest(delay_at=delay_at), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                ws, target = root / "work", root / "ctmp"
                ws.mkdir()
                target.mkdir()
                orig_out = b'{"total": 10}\n'
                now = [1000.0]

                def _t1():
                    (ws / "output").mkdir(exist_ok=True)
                    (ws / "output" / "result.json").write_bytes(orig_out)

                def _advance_clock():
                    now[0] = 1121.0

                build_prompt = cc_evg.build_cc_evg_repair_prompt

                def _build_prompt(findings):
                    _advance_clock()
                    return build_prompt(findings)

                clock = Mock(wraps=acp_driver.time)
                clock.monotonic.side_effect = lambda: now[0]
                prompt_patch = (
                    patch.object(cc_evg, "build_cc_evg_repair_prompt", side_effect=_build_prompt)
                    if delay_at == "repair_prompt" else nullcontext()
                )
                with patch.object(acp_driver, "time", clock), prompt_patch:
                    receipt, prompts, _sessions = self._run_fake_acp_episode(
                        ws, target,
                        mode="cc_evg",
                        prompt="Write total=42 in output/result.json",
                        turn1_reply="Done.",
                        verifier_reply=_result_total_verifier_payload(42),
                        on_turn1=_t1,
                        on_turn2=lambda: self.fail("Pre-Turn-2 re-check must block Turn 2"),
                        on_snapshot=_advance_clock if delay_at == "snapshot" else None,
                        wall_clock_cap_s=300.0,
                    )
                self.assertEqual(len(prompts), 2)
                self.assertFalse(receipt["turn2"]["executed"])
                self.assertFalse(receipt["interlude"]["trigger_fired"])
                self.assertEqual(receipt["interlude"]["trigger_reason"], "insufficient_time_left:179.0s")
                self.assertEqual(receipt["cc_evg"]["reason"], "insufficient_time_left")
                self.assertEqual(receipt["interlude"]["snapshot_cleanup"], "removed")

    def test_export_t1_archive_path_validation_and_cli_parsing(self) -> None:
        valid_paths = (
            "/work/w20/t1_exports/task_1-run.01.tar.gz",
            "/work/episode.tar.gz",
        )
        for path in valid_paths:
            self.assertEqual(acp_driver.validate_t1_export_path(path), path)

        invalid_paths = (
            "",
            "/work",
            "/work/",
            "/tmp/t1.tar.gz",
            "/work2/t1.tar.gz",
            "work/t1.tar.gz",
            "t1.tar.gz",
            r"C:\work\t1.tar.gz",
            "C:/work/t1.tar.gz",
            "/work/w20/../escape.tar.gz",
            "/work/./t1.tar.gz",
            "/work//t1.tar.gz",
            "/work/a b.tar.gz",
            "/work/a\x00.tar.gz",
            "/work/a;rm.tar.gz",
            "/work/$(id).tar.gz",
            "/work/a.tar.gz\n",
        )
        for bad in invalid_paths:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    acp_driver.validate_t1_export_path(bad)
                with self.assertRaises(ValueError):
                    acp_driver.run_acp_episode(
                        task_container="tc-1",
                        workdir="/app",
                        turn1_prompt="p",
                        export_t1_archive=bad,
                    )

        ns_default = acp_driver._parse_args([
            "--task-container", "tc-1",
            "--prompt-file", "p.txt",
        ])
        self.assertIsNone(ns_default.export_t1_archive)
        ns_set = acp_driver._parse_args([
            "--task-container", "tc-1",
            "--prompt-file", "p.txt",
            "--export-t1-archive", "/work/w20/t1_exports/a.tar.gz",
        ])
        self.assertEqual(ns_set.export_t1_archive, "/work/w20/t1_exports/a.tar.gz")

    def _fake_toolbox_exporter(self, fake_work_root: Path):
        def _exec(toolbox, argv, *, stdin_text=None, timeout_s=120.0):
            self.assertEqual(toolbox, "ple-practice")
            self.assertEqual(argv[:3], ["python3", "-I", "-c"])
            payload = json.loads(stdin_text or "{}")
            archive_path = payload["archive_path"]
            rel = PurePosixPath(archive_path).relative_to("/work")
            dest = fake_work_root.joinpath(*rel.parts)
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp_dest = dest.with_name(dest.name + ".tmp")
            with tarfile.open(tmp_dest, "w:gz") as tf:
                src_root = Path(payload["workdir"])
                for item in sorted(src_root.rglob("*")):
                    if item.is_file():
                        tf.add(item, arcname=item.relative_to(src_root).as_posix())
            os.replace(tmp_dest, dest)
            raw = dest.read_bytes()
            return subprocess.CompletedProcess(
                ["docker", "exec"],
                0,
                stdout=json.dumps({
                    "ok": True,
                    "toolbox_path": archive_path,
                    "sha256": hashlib.sha256(raw).hexdigest(),
                    "bytes": len(raw),
                }) + "\n",
                stderr="",
            )
        return _exec

    def test_acp_t1_export_before_turn2_rollback_control_and_fail_closed(self) -> None:
        # 1. Turn 2 triggers and rolls back -> archive has untouched T1 state & survives cleanup
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            ws, target, fake_work = root / "work", root / "ctmp", root / "toolbox_work"
            ws.mkdir()
            target.mkdir()
            fake_work.mkdir()
            (ws / "inputs").mkdir()
            orig_input = b"k,v\nx,42\n"
            (ws / "inputs" / "in.csv").write_bytes(orig_input)
            orig_out = b'{"total": 10}\n'
            archive_posix = "/work/w20/t1_exports/rollback_case.tar.gz"

            def _t1():
                (ws / "output").mkdir(exist_ok=True)
                (ws / "output" / "result.json").write_bytes(orig_out)

            def _t2_bad():
                (ws / "output" / "result.json").write_text('{"total": 42}', encoding="utf-8")
                (ws / "inputs" / "in.csv").write_bytes(b"CORRUPTED")
                (ws / "output" / "junk.bin").write_bytes(b"junk")

            call_log: list[str] = []
            receipt, _prompts, _sessions = self._run_fake_acp_episode(
                ws, target,
                mode="cc_evg",
                prompt="Write total=42 in output/result.json",
                turn1_reply="Done.",
                verifier_reply=_result_total_verifier_payload(42),
                on_turn1=_t1,
                on_turn2=_t2_bad,
                export_t1_archive=archive_posix,
                toolbox_exec=self._fake_toolbox_exporter(fake_work),
                call_log=call_log,
            )
            self.assertEqual(call_log[:6], ["turn1", "export", "interlude", "verifier", "interlude", "turn2"])
            self.assertEqual(call_log.count("export"), 1)
            self.assertTrue(receipt["turn2"]["executed"])
            self.assertTrue(receipt["post_turn2"]["rollback_applied"])
            self.assertEqual(receipt["interlude"]["snapshot_cleanup"], "removed")
            exported = fake_work / "w20" / "t1_exports" / "rollback_case.tar.gz"
            self.assertTrue(exported.is_file())
            exp_bytes = exported.read_bytes()
            self.assertEqual(receipt["t1_export"], {
                "requested": True,
                "ok": True,
                "toolbox_path": archive_posix,
                "sha256": hashlib.sha256(exp_bytes).hexdigest(),
                "bytes": len(exp_bytes),
                "error": None,
            })
            with tarfile.open(exported, "r:gz") as tf:
                names = set(tf.getnames())
                self.assertIn("output/result.json", names)
                self.assertNotIn("output/junk.bin", names)
                member = tf.extractfile("output/result.json")
                assert member is not None
                self.assertEqual(member.read(), orig_out)

        # 2. Turn 2 triggers and accepts -> archive preserves pre-Turn-2 state while live ws updated
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            ws, target, fake_work = root / "work", root / "ctmp", root / "toolbox_work"
            ws.mkdir()
            target.mkdir()
            fake_work.mkdir()
            archive_posix = "/work/w20/t1_exports/accept_case.tar.gz"

            def _t1():
                (ws / "output").mkdir(exist_ok=True)
                (ws / "output" / "result.json").write_bytes(b'{"total": 10}\n')

            def _t2_fix():
                (ws / "output" / "result.json").write_bytes(b'{"total": 42}\n')

            receipt, _prompts, _sessions = self._run_fake_acp_episode(
                ws, target,
                mode="cc_evg",
                prompt="Write total=42 in output/result.json",
                turn1_reply="Done.",
                verifier_reply=_result_total_verifier_payload(42),
                on_turn1=_t1,
                on_turn2=_t2_fix,
                export_t1_archive=archive_posix,
                toolbox_exec=self._fake_toolbox_exporter(fake_work),
            )
            self.assertTrue(receipt["turn2"]["executed"])
            self.assertTrue(receipt["post_turn2"]["validated"])
            self.assertEqual((ws / "output" / "result.json").read_bytes(), b'{"total": 42}\n')
            exported = fake_work / "w20" / "t1_exports" / "accept_case.tar.gz"
            self.assertTrue(exported.is_file())
            self.assertTrue(receipt["t1_export"]["ok"])
            with tarfile.open(exported, "r:gz") as tf:
                member = tf.extractfile("output/result.json")
                assert member is not None
                self.assertEqual(member.read(), b'{"total": 10}\n')

        # 3. Turn 2 does NOT trigger (control mode) -> export still runs unconditionally
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            ws, target, fake_work = root / "work", root / "ctmp", root / "toolbox_work"
            ws.mkdir()
            target.mkdir()
            fake_work.mkdir()
            archive_posix = "/work/w20/t1_exports/control_case.tar.gz"

            def _t1():
                (ws / "output").mkdir(exist_ok=True)
                (ws / "output" / "result.json").write_bytes(b'{"total": 7}\n')

            receipt, prompts, _sessions = self._run_fake_acp_episode(
                ws, target,
                mode="control",
                prompt="Control task.",
                turn1_reply="Done.",
                verifier_reply="NEVER_CALLED",
                on_turn1=_t1,
                export_t1_archive=archive_posix,
                toolbox_exec=self._fake_toolbox_exporter(fake_work),
            )
            self.assertEqual(len(prompts), 1)
            self.assertFalse(receipt["turn2"]["executed"])
            self.assertTrue(receipt["t1_export"]["ok"])
            self.assertTrue((fake_work / "w20" / "t1_exports" / "control_case.tar.gz").is_file())

        # 4. Export fails -> fail closed (no interlude/Turn 2, trigger_reason=t1_export_failed)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            ws, target = root / "work", root / "ctmp"
            ws.mkdir()
            target.mkdir()
            orig_out = b'{"total": 10}\n'
            archive_posix = "/work/w20/t1_exports/fail_case.tar.gz"

            def _t1():
                (ws / "output").mkdir(exist_ok=True)
                (ws / "output" / "result.json").write_bytes(orig_out)

            def _failing_export(_toolbox, _argv, *, stdin_text=None, timeout_s=120.0):
                return subprocess.CompletedProcess(
                    ["docker", "exec"],
                    1,
                    stdout=json.dumps({"ok": False, "error": "t1_export_source_failed"}) + "\n",
                    stderr="sensitive stderr must not leak",
                )

            receipt, prompts, sessions = self._run_fake_acp_episode(
                ws, target,
                mode="cc_evg",
                prompt="Write total=42 in output/result.json",
                turn1_reply="Done.",
                verifier_reply=_result_total_verifier_payload(42),
                on_turn1=_t1,
                on_turn2=lambda: self.fail("Turn 2 must be skipped when T1 export fails"),
                export_t1_archive=archive_posix,
                toolbox_exec=_failing_export,
            )
            self.assertEqual(sessions, ["sess-1"])
            self.assertEqual(len(prompts), 1)
            self.assertFalse(receipt["turn2"]["executed"])
            self.assertFalse(receipt["interlude"]["trigger_fired"])
            self.assertEqual(receipt["interlude"]["trigger_reason"], "t1_export_failed")
            self.assertEqual(receipt["t1_export"], {
                "requested": True,
                "ok": False,
                "toolbox_path": archive_posix,
                "sha256": None,
                "bytes": None,
                "error": "t1_export_source_failed",
            })
            self.assertNotIn("sensitive stderr", json.dumps(receipt))
            self.assertEqual((ws / "output" / "result.json").read_bytes(), orig_out)
            prompt_file = root / "prompt.txt"
            prompt_file.write_text("Control task.", encoding="utf-8")
            with patch.object(acp_driver, "_run_acp_episode", return_value=(receipt, True)), \
                    patch.object(sys, "stdout", new_callable=io.StringIO) as stdout:
                rc = acp_driver.main([
                    "--task-container", "tc-1", "--prompt-file", str(prompt_file),
                    "--export-t1-archive", archive_posix,
                ])
            self.assertEqual(rc, 1)
            self.assertEqual(json.loads(stdout.getvalue())["t1_export"], receipt["t1_export"])

    def test_export_is_provisional_and_chk2_checks_records_through_shutdown(self) -> None:
        for records, exported, chk2 in ((("m1", "m2"), True, False), ((None, "m1"), False, True),
                                        (("m2", "m1"), False, False)):
            with self.subTest(records=records), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                ws, target = root / "work", root / "ctmp"
                ws.mkdir()
                target.mkdir()
                fake_work = root / "toolbox"
                receipt, _, _ = self._run_fake_acp_episode(
                    ws, target, mode="control", prompt="Write a deliverable",
                    turn1_reply="Done.", verifier_reply="",
                    on_turn1=lambda: (ws / "result.txt").write_text("result", encoding="utf-8"),
                    export_t1_archive="/work/t1.tar.gz",
                    toolbox_exec=self._fake_toolbox_exporter(fake_work),
                    turn1_route_records=records,
                )
                self.assertEqual(receipt["served_model_verified_chk2"], chk2)
                self.assertEqual(receipt["turn1"]["summary"]["route_verified"], chk2)
                self.assertEqual(receipt["t1_export"]["ok"], exported)
                self.assertEqual((fake_work / "t1.tar.gz").exists(), exported)
                self.assertEqual(receipt["t1_export"]["error"], None if exported else "turn1_model_unverified")

    def test_export_preflight_and_publication_preserve_episode_budget(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            ws, target = root / "work", root / "ctmp"
            ws.mkdir()
            target.mkdir()
            (ws / "output").mkdir()
            result = ws / "output" / "result.json"
            identify = acp_driver._identify_t1_export_workspace
            publish = self._fake_toolbox_exporter(root / "toolbox")
            now = 100.0
            turn1_timeouts: list[float] = []

            def slow_probe(*args):
                nonlocal now
                now += 20
                return identify(*args)

            def turn1():
                nonlocal now
                now += 15
                result.write_bytes(b'{"total": 10}')

            def slow_publish(*args, **kwargs):
                nonlocal now
                now += 15
                return publish(*args, **kwargs)

            clock = Mock(wraps=acp_driver.time)
            clock.monotonic.side_effect = lambda: now
            with (
                patch.object(acp_driver, "time", clock),
                patch.object(acp_driver, "_identify_t1_export_workspace", side_effect=slow_probe),
            ):
                receipt, _, _ = self._run_fake_acp_episode(
                    ws, target, mode="cc_evg", prompt="Write total=42 in output/result.json",
                    turn1_reply="Done.", verifier_reply=_result_total_verifier_payload(42),
                    on_turn1=turn1, on_turn2=lambda: result.write_bytes(b'{"total": 42}'),
                    wall_clock_cap_s=195, turn1_timeouts=turn1_timeouts,
                    export_t1_archive="/work/t1.tar.gz", toolbox_exec=slow_publish,
                )
            self.assertEqual(turn1_timeouts, [195.0])
            self.assertTrue(receipt["t1_export"]["ok"])
            self.assertTrue(receipt["turn2"]["executed"])
            self.assertTrue(receipt["post_turn2"]["validated"])
            self.assertEqual(receipt["total_elapsed_s"], 50.0)

    def test_route_mismatch_during_export_skips_every_interlude(self) -> None:
        for mode in acp_driver.VALID_MODES:
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                ws, target = root / "work", root / "ctmp"
                ws.mkdir()
                target.mkdir()
                fake_work = root / "toolbox"
                call_log: list[str] = []
                receipt, _, sessions = self._run_fake_acp_episode(
                    ws, target, mode=mode, prompt="Write a deliverable",
                    turn1_reply="Done.", verifier_reply=_result_total_verifier_payload(42),
                    on_turn1=lambda: (ws / "result.txt").write_bytes(b"untouched"),
                    export_t1_archive="/work/t1.tar.gz",
                    toolbox_exec=self._fake_toolbox_exporter(fake_work),
                    route_record_during_export="m2", call_log=call_log,
                )
                self.assertEqual(call_log, ["turn1", "export"])
                self.assertEqual(sessions, ["sess-1"])
                self.assertFalse(receipt["turn2"]["executed"])
                if mode != "control":
                    self.assertEqual(receipt["interlude"]["trigger_reason"], "turn1_model_unverified")
                self.assertFalse(receipt["served_model_verified_chk2"])
                self.assertEqual(receipt["served_models"], ["m1", "m2"])
                self.assertTrue(receipt["t1_export"]["ok"])
                self.assertIsNone(receipt["t1_export"]["error"])
                with tarfile.open(fake_work / "t1.tar.gz", "r:gz") as archive:
                    self.assertEqual(archive.extractfile("result.txt").read(), b"untouched")

    def test_export_turn1_workspace_archive_error_and_receipt_validation(self) -> None:
        path = "/work/w20/t1_exports/edge.tar.gz"
        export = partial(acp_driver.export_turn1_workspace_archive, "ple-practice", "tc-1", "/app", path,
                         workspace_id=[1, 2])
        with patch.object(acp_driver, "_docker_exec_in_toolbox") as docker_exec:
            res = acp_driver.export_turn1_workspace_archive("other-toolbox", "tc-1", "/app", path,
                                                           workspace_id=None)
        docker_exec.assert_not_called()
        self.assertEqual(res["error"], "t1_export_invalid_toolbox")

        with patch.object(
            acp_driver,
            "_docker_exec_in_toolbox",
            side_effect=subprocess.TimeoutExpired(["docker", "exec"], 120.0),
        ):
            res = export()
        self.assertEqual(res["error"], "t1_export_publication_unconfirmed")
        self.assertFalse(res["ok"])

        bad_payloads = (
            {"ok": True, "toolbox_path": "/work/other.tar.gz", "sha256": "a" * 64, "bytes": 10},
            {"ok": True, "toolbox_path": path, "sha256": "not-a-sha", "bytes": 10},
            {"ok": True, "toolbox_path": path, "sha256": "a" * 64, "bytes": 0},
            {"ok": True, "toolbox_path": path, "sha256": "a" * 64, "bytes": True},
        )
        valid = json.dumps({"ok": True, "toolbox_path": path, "sha256": "a" * 64, "bytes": 10})
        bad_frames = [json.dumps(payload) for payload in bad_payloads] + [
            f"unexpected stdout\n{valid}", f"{valid}\n{valid}",
        ]
        for frame in bad_frames:
            with self.subTest(frame=frame), patch.object(
                acp_driver,
                "_docker_exec_in_toolbox",
                return_value=subprocess.CompletedProcess(["docker"], 0, stdout=frame, stderr=""),
            ):
                res = export()
                self.assertFalse(res["ok"])
                self.assertEqual(res["error"], "t1_export_invalid_receipt")
        for rc, error, expected in (
            (1, "t1_export_target_exists", "t1_export_target_exists"),
            (1, "private_token", "t1_export_invalid_receipt"),
            (125, None, "t1_export_invalid_receipt"),
        ):
            with self.subTest(rc=rc, error=error), patch.object(
                acp_driver, "_docker_exec_in_toolbox", return_value=subprocess.CompletedProcess(
                    ["docker"], rc, stdout=json.dumps({"ok": False, "error": error}), stderr="",
                ),
            ):
                self.assertEqual(export()["error"], expected)

    @unittest.skipUnless(sys.platform == "linux", "publisher uses Linux fdinfo and dir_fd")
    def test_toolbox_publisher_archive_and_destination_guards(self) -> None:
        content = b"Turn-1 deliverable"
        tar_bytes = io.BytesIO()
        with tarfile.open(fileobj=tar_bytes, mode="w") as tf:
            item = tarfile.TarInfo("result.txt")
            item.size = len(content)
            tf.addfile(item, io.BytesIO(content))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work = root / "work"
            work.mkdir()
            outside = root / "outside"
            outside.mkdir()
            (work / "symlink").symlink_to(outside, target_is_directory=True)
            (work / "mounted").mkdir()
            dest = work / "new" / "t1.tar.gz"
            real_open = os.open
            now = acp_driver.time.time()
            deadline = now + 60

            def open_at_test_root(path, *args, **kwargs):
                return real_open(root if path == "/" else path, *args, **kwargs)

            def fdinfo(path, *args, **kwargs):
                fd = Path(path).name
                if Path(os.readlink(f"/proc/self/fd/{fd}")) == work / "mounted":
                    return io.StringIO("mnt_id:\t-1\n")
                return open(path, *args, **kwargs)

            def publish(path, *, race=False, expire=False, alarm_at_link=False, stream=None, source_rc=0):
                def copy(argv, *, stdout, stderr):
                    self.assertEqual(argv[:8], ["docker", "exec", "-w", "/", "task", "python3", "-I", "-c"])
                    if race:
                        dest.write_bytes(b"racing archive")
                    if expire:
                        clock.return_value = deadline
                    return Mock(stdout=io.BytesIO(tar_bytes.getvalue() if stream is None else stream),
                                wait=Mock(return_value=source_rc), poll=Mock(return_value=source_rc))

                real_link = os.link

                def link(*args, **kwargs):
                    real_link(*args, **kwargs)
                    if alarm_at_link:
                        signal.raise_signal(signal.SIGALRM)

                stdin = io.StringIO(json.dumps({
                    "task_container": "task", "workdir": "/app",
                    "archive_path": path, "deadline": deadline,
                    "source_script": acp_driver._EXPORT_T1_SOURCE_SCRIPT, "workspace_id": [1, 2],
                }))
                stdout = io.StringIO()
                handler = signal.getsignal(signal.SIGALRM)
                try:
                    with patch.object(os, "open", side_effect=open_at_test_root), \
                            patch.object(acp_driver.time, "time", return_value=now) as clock, \
                            patch.object(os, "link", side_effect=link), \
                            patch.object(subprocess, "Popen", side_effect=copy) as popen, \
                            patch.object(sys, "stdin", stdin), patch.object(sys, "stdout", stdout):
                        try:
                            exec(acp_driver._EXPORT_T1_ARCHIVE_SCRIPT, {"open": fdinfo})
                        except SystemExit as exc:
                            self.assertEqual(exc.code, 1)
                finally:
                    signal.signal(signal.SIGALRM, handler)
                return json.loads(stdout.getvalue()), popen.call_count

            archive = "/work/new/t1.tar.gz"
            result, copies = publish(archive, alarm_at_link=True)
            self.assertEqual(copies, 1)
            data = dest.read_bytes()
            self.assertEqual(result, {
                "ok": True, "toolbox_path": archive,
                "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(),
            })
            with tarfile.open(dest, "r:gz") as tf:
                self.assertEqual(tf.extractfile("result.txt").read(), content)
            self.assertEqual(stat.S_IMODE(dest.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(dest.parent.stat().st_mode), 0o700)

            for path, error in (
                (archive, "t1_export_target_exists"),
                ("/work/symlink/sub/t1.tar.gz", "t1_export_os_error"),
                ("/work/mounted/sub/t1.tar.gz", "t1_export_path_escape"),
            ):
                with self.subTest(path=path):
                    self.assertEqual(publish(path), ({"ok": False, "error": error}, 0))
            self.assertEqual(dest.read_bytes(), data)
            self.assertEqual(list(outside.iterdir()), [])
            self.assertEqual(list((work / "mounted").iterdir()), [])

            dest.unlink()
            self.assertEqual(publish(archive, source_rc=1), ({"ok": False, "error": "t1_export_source_failed"}, 1))
            self.assertEqual(publish(archive, stream=tar_bytes.getvalue()[:1024]),
                             ({"ok": False, "error": "t1_export_invalid_archive"}, 1))
            self.assertEqual(publish(archive, expire=True), ({"ok": False, "error": "t1_export_timeout"}, 1))
            self.assertEqual(list(dest.parent.iterdir()), [])
            self.assertEqual(publish(archive, race=True), ({"ok": False, "error": "t1_export_target_exists"}, 1))
            self.assertEqual(dest.read_bytes(), b"racing archive")
            self.assertEqual(list(dest.parent.iterdir()), [dest])

    @unittest.skipUnless(sys.platform == "linux" and shutil.which("tar"), "producer uses Linux GNU tar")
    def test_toolbox_archive_source_rejects_redirects_and_changes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            ws = root / "task" / "workspace"
            ws.mkdir(parents=True)
            output = ws / "result.txt"
            output.write_bytes(b"untouched")
            alias = root / "alias"
            alias.symlink_to(ws.parent, target_is_directory=True)

            def run(workdir, *args, env=None):
                return subprocess.run(
                    [sys.executable, "-I", "-c", acp_driver._EXPORT_T1_SOURCE_SCRIPT, str(workdir), *args],
                    capture_output=True, env=env, timeout=30,
                )

            identity = run(ws)
            self.assertEqual(identity.returncode, 0, identity.stderr)
            self.assertNotEqual(run("/").returncode, 0)
            self.assertNotEqual(run(alias / ws.name).returncode, 0)
            deadline = str(acp_driver.time.time() + 30)
            args = (identity.stdout.decode().strip(), deadline)
            archive = run(ws, *args)
            self.assertEqual(archive.returncode, 0, archive.stderr)
            with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tf:
                self.assertEqual(tf.extractfile("./result.txt").read(), b"untouched")

            fake_tar = root / "tar"
            real_tar = shlex.quote(shutil.which("tar"))
            fake_tar.write_text(
                f'#!/bin/sh\n{real_tar} "$@" || exit $?\nrm -- result.txt\n', encoding="utf-8",
            )
            fake_tar.chmod(0o700)
            self.assertNotEqual(run(ws, *args, env={**os.environ, "PATH": f"{root}:{os.environ['PATH']}"}).returncode, 0)
            ws.rename(ws.with_name("old"))
            ws.mkdir()
            self.assertNotEqual(run(ws, *args).returncode, 0)

    @unittest.skipUnless(sys.platform == "linux" and shutil.which("tar"), "producer uses Linux GNU tar")
    def test_toolbox_archive_source_deadline_bounds_both_inventories(self) -> None:
        delay_inventory = """
import os, sys, time
source = sys.argv.pop(1)
remaining_walks = int(sys.argv.pop(1))
fwalk = os.fwalk
def delayed_fwalk(*args, **kwargs):
    global remaining_walks
    remaining_walks -= 1
    if remaining_walks == 0:
        print("inventory blocked", file=sys.stderr, flush=True)
        time.sleep(30)
    return fwalk(*args, **kwargs)
os.fwalk = delayed_fwalk
exec(source)
"""
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp).resolve()
            source = acp_driver._EXPORT_T1_SOURCE_SCRIPT
            identity = subprocess.run(
                [sys.executable, "-I", "-c", source, str(ws)],
                capture_output=True, text=True, timeout=10, check=True,
            ).stdout.strip()
            for walk in (1, 2):
                with self.subTest(walk=walk):
                    deadline = str(acp_driver.time.time() + 2)
                    result = subprocess.run(
                        [sys.executable, "-I", "-c", delay_inventory, source, str(walk), str(ws), identity, deadline],
                        capture_output=True, timeout=10,
                    )
                    self.assertIn(b"inventory blocked\n", result.stderr)
                    self.assertNotEqual(result.returncode, 0)

    def test_pr7_d_evg_followup_reply_resetting_turn_ids_and_fail_closed(self) -> None:
        ws = "/app"
        t1_events = [
            {"type": "user.message", "data": {"content": "Solve the task."}},
            {"type": "assistant.turn_start", "data": {"turnId": "0"}},
            {"type": "assistant.message", "data": {"turnId": "0", "content": "Checking...", "toolRequests": [{"name": "bash"}]}},
            {"type": "assistant.turn_end", "data": {"turnId": "0"}},
            {"type": "assistant.turn_start", "data": {"turnId": "1"}},
            {"type": "assistant.message", "data": {"turnId": "1", "content": "Wrote output/result.json"}},
            {"type": "assistant.turn_end", "data": {"turnId": "1"}},
        ]
        t1_reply = "Wrote `/app/output/result.json`"

        # 1. Real Copilot CLI layout: Turn 2 emits user.message then resets turnId to "0", "1"
        t2_reset_events = [
            {"type": "user.message", "data": {"content": "Repair failed assertion."}},
            {"type": "assistant.turn_start", "data": {"turnId": "0"}},
            {"type": "assistant.message", "data": {"turnId": "0", "content": "Inspecting...", "toolRequests": [{"name": "bash"}]}},
            {"type": "assistant.turn_end", "data": {"turnId": "0"}},
            {"type": "assistant.turn_start", "data": {"turnId": "1"}},
            {"type": "assistant.message", "data": {"turnId": "1", "content": "Fixed output/result.json to 42."}},
            {"type": "assistant.turn_end", "data": {"turnId": "1"}},
        ]
        self.assertEqual(
            acp_driver._d_evg_followup_reply(t1_events, t2_reset_events, t1_reply, ws),
            ("Fixed output/result.json to 42.", None),
        )

        # 1b. Unlabelled assistant.message inside resetting Turn-2 frame also succeeds
        t2_unlabelled = [
            {"type": "user.message", "data": {"content": "Repair."}},
            {"type": "assistant.turn_start", "data": {"turnId": "0"}},
            {"type": "assistant.message", "data": {"content": "Fixed without explicit turnId."}},
            {"type": "assistant.turn_end", "data": {"turnId": "0"}},
        ]
        self.assertEqual(
            acp_driver._d_evg_followup_reply(t1_events, t2_unlabelled, t1_reply, ws),
            ("Fixed without explicit turnId.", None),
        )

        # 2. Backward compatibility: monotonic non-resetting turnId ("t2") with or without user.message
        t1_mono = [
            {"type": "assistant.turn_start", "data": {"turnId": "t1"}},
            {"type": "assistant.message", "data": {"turnId": "t1", "content": t1_reply}},
            {"type": "assistant.turn_end", "data": {"turnId": "t1"}},
        ]
        t2_mono_no_boundary = [
            {"type": "assistant.turn_start", "data": {"turnId": "t2"}},
            {"type": "assistant.message", "data": {"turnId": "t2", "content": "Monotonic fix."}},
            {"type": "assistant.turn_end", "data": {"turnId": "t2"}},
        ]
        self.assertEqual(
            acp_driver._d_evg_followup_reply(t1_mono, t2_mono_no_boundary, t1_reply, ws),
            ("Monotonic fix.", None),
        )
        self.assertEqual(
            acp_driver._d_evg_followup_reply(
                t1_mono, [{"type": "user.message", "data": {"content": "Repair."}}, *t2_mono_no_boundary], t1_reply, ws
            ),
            ("Monotonic fix.", None),
        )

        # 3. Late Turn-1 assistant.message before user.message: unchanged citations allowed, drift rejected
        late_t1_same = [
            {"type": "assistant.message", "data": {"turnId": "1", "content": "Confirmed `/app/output/result.json`"}},
            *t2_reset_events,
        ]
        self.assertEqual(
            acp_driver._d_evg_followup_reply(t1_events, late_t1_same, t1_reply, ws),
            ("Fixed output/result.json to 42.", None),
        )
        late_t1_drift = [
            {"type": "assistant.message", "data": {"turnId": "1", "content": "Also wrote `/app/output/extra.json`"}},
            *t2_reset_events,
        ]
        self.assertEqual(
            acp_driver._d_evg_followup_reply(t1_events, late_t1_drift, t1_reply, ws),
            ("", "turn1_reply_changed"),
        )

        # 4. Missing / blank / intermediate-only Turn-2 reply -> turn2_reply_missing
        for label, route in (
            ("no_message", [
                {"type": "user.message", "data": {"content": "Repair."}},
                {"type": "assistant.turn_start", "data": {"turnId": "0"}},
                {"type": "assistant.turn_end", "data": {"turnId": "0"}},
            ]),
            ("blank_reply", [
                {"type": "user.message", "data": {"content": "Repair."}},
                {"type": "assistant.turn_start", "data": {"turnId": "0"}},
                {"type": "assistant.message", "data": {"turnId": "0", "content": "   "}},
                {"type": "assistant.turn_end", "data": {"turnId": "0"}},
            ]),
            ("tool_request_empty_content", [
                {"type": "user.message", "data": {"content": "Repair."}},
                {"type": "assistant.turn_start", "data": {"turnId": "0"}},
                {"type": "assistant.message", "data": {"turnId": "0", "content": "", "toolRequests": [{"name": "bash"}]}},
                {"type": "assistant.turn_end", "data": {"turnId": "0"}},
            ]),
        ):
            with self.subTest(missing=label):
                self.assertEqual(
                    acp_driver._d_evg_followup_reply(t1_events, route, t1_reply, ws),
                    ("", "turn2_reply_missing"),
                )

        # 5. Strictly fail-closed ("turn_attribution_unverified") cases
        t1_unclosed = [
            {"type": "assistant.turn_start", "data": {"turnId": "0"}},
            {"type": "assistant.message", "data": {"turnId": "0", "content": t1_reply}},
        ]
        t1_with_none = [*t1_events, None]
        malformed_usage = {"type": "assistant.usage", "data": []}
        unknown_turn1_reply = {"type": "assistant.message", "turnId": "unknown", "data": {"content": t1_reply}}
        conflicting_reply = {
            "type": "assistant.message", "turnId": "0", "data": {"turnId": "1", "content": t1_reply},
        }
        self.assertIsNone(acp_driver._assistant_summary([*t1_events, unknown_turn1_reply]))
        self.assertIsNone(acp_driver._assistant_summary([*t1_events, conflicting_reply]))
        self.assertEqual(acp_driver._assistant_summary([*t1_events, late_t1_same[0]]), late_t1_same[0]["data"]["content"])
        fail_closed_cases = (
            ("turn1_unclosed", t1_unclosed, t2_reset_events),
            ("turn1_none", t1_with_none, t2_reset_events),
            ("turn1_unknown_late_id", [*t1_events, unknown_turn1_reply], t2_reset_events),
            ("turn1_conflicting_late_ids", [*t1_events, conflicting_reply], t2_reset_events),
            ("late_turn1_conflicting_ids", t1_events, [conflicting_reply, *t2_reset_events]),
            ("turn2_conflicting_reply_ids", t1_events, [*t2_reset_events[:-2], conflicting_reply, t2_reset_events[-1]]),
            ("route_none", t1_events, None),
            ("route_empty", t1_events, []),
            ("route_has_none_event", t1_events, [None, *t2_reset_events]),
            ("route_non_dict_event", t1_events, ["bad", *t2_reset_events]),
            ("route_non_dict_data", t1_events, [{"type": "user.message", "data": "bad"}, *t2_reset_events[1:]]),
            ("turn1_malformed_usage", [*t1_events, malformed_usage], t2_reset_events),
            ("turn2_malformed_usage", t1_events, [*t2_reset_events, malformed_usage]),
            ("late_message_bad_id", t1_events, [
                {"type": "assistant.message", "data": {"turnId": [], "content": t1_reply}},
                *t2_reset_events,
            ]),
            ("late_record_bad_nested_id", t1_events, [
                {"type": "session.usage_record", "data": {"usage": {"turnId": ""}}},
                *t2_reset_events,
            ]),
            ("route_empty_turn_id", t1_events, [
                {"type": "user.message", "data": {"content": "Repair."}},
                {"type": "assistant.turn_start", "data": {"turnId": ""}},
                {"type": "assistant.turn_end", "data": {"turnId": ""}},
            ]),
            ("route_non_string_turn_id", t1_events, [
                {"type": "user.message", "data": {"content": "Repair."}},
                {"type": "assistant.turn_start", "data": {"turnId": 0}},
                {"type": "assistant.turn_end", "data": {"turnId": 0}},
            ]),
            ("reused_zero_without_user_message", t1_events, t2_reset_events[1:]),
            ("nested_turn_start", t1_events, [
                {"type": "user.message", "data": {"content": "Repair."}},
                {"type": "assistant.turn_start", "data": {"turnId": "0"}},
                {"type": "assistant.turn_start", "data": {"turnId": "1"}},
                {"type": "assistant.turn_end", "data": {"turnId": "1"}},
                {"type": "assistant.turn_end", "data": {"turnId": "0"}},
            ]),
            ("mismatched_turn_end", t1_events, [
                {"type": "user.message", "data": {"content": "Repair."}},
                {"type": "assistant.turn_start", "data": {"turnId": "0"}},
                {"type": "assistant.message", "data": {"turnId": "0", "content": "Fixed."}},
                {"type": "assistant.turn_end", "data": {"turnId": "1"}},
            ]),
            ("unclosed_active_turn", t1_events, [
                {"type": "user.message", "data": {"content": "Repair."}},
                {"type": "assistant.turn_start", "data": {"turnId": "0"}},
                {"type": "assistant.message", "data": {"turnId": "0", "content": "Fixed."}},
            ]),
            ("mismatched_message_turn_id", t1_events, [
                {"type": "user.message", "data": {"content": "Repair."}},
                {"type": "assistant.turn_start", "data": {"turnId": "0"}},
                {"type": "assistant.message", "data": {"turnId": "1", "content": "Fixed."}},
                {"type": "assistant.turn_end", "data": {"turnId": "0"}},
            ]),
            ("duplicate_user_message", t1_events, [
                {"type": "user.message", "data": {"content": "Repair."}},
                {"type": "user.message", "data": {"content": "Repair again."}},
                *t2_reset_events[1:],
            ]),
        )
        for label, t1_ev, route in fail_closed_cases:
            with self.subTest(fail_closed=label):
                self.assertEqual(
                    acp_driver._d_evg_followup_reply(t1_ev, route, t1_reply, ws),
                    ("", "turn_attribution_unverified"),
                )

    def test_pr7_cc_evg_resetting_turn_ids_runs_after_accepts_and_rolls_back(self) -> None:
        # 1. Valid Turn-2 repair with resetting turnId ("0", "1" -> user.message -> "0", "1"):
        #    cc_evg_after MUST run (not None), compare_cc_evg_repair accepts, no rollback.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            ws, target = root / "work", root / "ctmp"
            ws.mkdir()
            target.mkdir()

            def _t1():
                (ws / "output").mkdir(exist_ok=True)
                (ws / "output" / "result.json").write_text('{"total": 10}\n', encoding="utf-8")

            def _t2_fix():
                (ws / "output" / "result.json").write_text('{"total": 42}\n', encoding="utf-8")

            receipt, _prompts, _sessions = self._run_fake_acp_episode(
                ws, target,
                mode="cc_evg",
                prompt="Write total=42 in output/result.json",
                turn1_reply="Wrote output/result.json",
                verifier_reply=_result_total_verifier_payload(42),
                turn2_reply="Repaired output/result.json to 42.",
                on_turn1=_t1,
                on_turn2=_t2_fix,
                reset_turn_ids=True,
                late_turn1_model="foreign-model",
            )
            self.assertFalse(receipt["served_model_verified_chk2"])
            self.assertEqual(receipt["turn1"]["summary"]["served_models"], ["foreign-model", "m1"])
            self.assertEqual(receipt["turn2"]["summary"]["served_models"], ["m1"])
            self.assertTrue(receipt["turn2"]["summary"]["event_frames_complete"])
            self.assertTrue(receipt["turn2"]["executed"])
            self.assertEqual(receipt["cc_evg"]["status"], "FAIL")
            self.assertIsNotNone(receipt["cc_evg"]["after_status"])
            self.assertEqual(receipt["cc_evg"]["after_status"], "PASS")
            self.assertEqual(receipt["cc_evg"]["after_passed_count"], 1)
            self.assertEqual(receipt["cc_evg"]["after_failed_count"], 0)
            self.assertTrue(receipt["cc_evg"]["accepted"])
            self.assertTrue(receipt["post_turn2"]["validated"])
            self.assertFalse(receipt["post_turn2"]["rollback_applied"])
            self.assertEqual(json.loads((ws / "output" / "result.json").read_text(encoding="utf-8")), {"total": 42})

        # 2. No-improvement Turn-2 with resetting turnId: cc_evg_after MUST run (FAIL) and roll back cleanly.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            ws, target = root / "work", root / "ctmp"
            ws.mkdir()
            target.mkdir()

            def _t1():
                (ws / "output").mkdir(exist_ok=True)
                (ws / "output" / "result.json").write_text('{"total": 10}\n', encoding="utf-8")

            def _t2_no_improve():
                (ws / "output" / "result.json").write_text('{"total": 11}\n', encoding="utf-8")
                (ws / "output" / "candidate_only.txt").write_text("candidate\n", encoding="utf-8")

            receipt, _prompts, _sessions = self._run_fake_acp_episode(
                ws, target,
                mode="cc_evg",
                prompt="Write total=42 in output/result.json",
                turn1_reply="Wrote output/result.json",
                verifier_reply=_result_total_verifier_payload(42),
                turn2_reply="Tried updating output/result.json.",
                on_turn1=_t1,
                on_turn2=_t2_no_improve,
                reset_turn_ids=True,
            )
            self.assertTrue(receipt["served_model_verified_chk2"])
            self.assertTrue(receipt["turn2"]["executed"])
            self.assertIsNotNone(receipt["cc_evg"]["after_status"])
            self.assertEqual(receipt["cc_evg"]["after_status"], "FAIL")
            self.assertEqual(receipt["cc_evg"]["after_passed_count"], 0)
            self.assertEqual(receipt["cc_evg"]["after_failed_count"], 1)
            self.assertFalse(receipt["cc_evg"]["accepted"])
            self.assertFalse(receipt["post_turn2"]["validated"])
            self.assertNotEqual(receipt["post_turn2"]["reason"], "turn_attribution_unverified")
            self.assertTrue(receipt["post_turn2"]["rollback_applied"])
            self.assertEqual(json.loads((ws / "output" / "result.json").read_text(encoding="utf-8")), {"total": 10})
            self.assertFalse((ws / "output" / "candidate_only.txt").exists())

    def test_pr7_export_t2_candidate_archive_pre_rollback_cli_and_edge_cases(self) -> None:
        # 1. CLI parsing & validation (including identical T1/T2 path rejection)
        base_argv = ["--task-container", "tc-1", "--prompt-file", "p.txt"]
        self.assertIsNone(acp_driver._parse_args(base_argv).export_t2_candidate_archive)
        parsed = acp_driver._parse_args([
            *base_argv, "--export-t2-candidate-archive", "/work/w20/t2_cand.tar.gz",
        ])
        self.assertEqual(parsed.export_t2_candidate_archive, "/work/w20/t2_cand.tar.gz")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            ws, target = root / "work", root / "ctmp"
            ws.mkdir()
            target.mkdir()
            with self.assertRaises(ValueError):
                acp_driver.run_acp_episode(
                    task_container="tc-1", workdir=str(ws), turn1_prompt="x",
                    mode="cc_evg", model="m1", effort="medium",
                    export_t2_candidate_archive="/tmp/not_under_work.tar.gz",
                )
            with self.assertRaises(ValueError):
                acp_driver.run_acp_episode(
                    task_container="tc-1", workdir=str(ws), turn1_prompt="x",
                    mode="cc_evg", model="m1", effort="medium",
                    export_t1_archive="/work/w20/same.tar.gz",
                    export_t2_candidate_archive="/work/w20/same.tar.gz",
                )

        # 2. Rollback case with resetting turnIds + BOTH T1 & T2 exports:
        #    T2 candidate archive MUST capture post-Turn-2 state BEFORE rollback restores T1.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            ws, target, fake_work = root / "work", root / "ctmp", root / "toolbox_work"
            ws.mkdir()
            target.mkdir()
            fake_work.mkdir()
            t1_posix = "/work/w20/exports/t1_state.tar.gz"
            t2_posix = "/work/w20/exports/t2_candidate.tar.gz"
            t1_bytes = b'{"total": 10}\n'
            t2_bytes = b'{"total": 11}\n'

            def _t1():
                (ws / "output").mkdir(exist_ok=True)
                (ws / "output" / "result.json").write_bytes(t1_bytes)

            def _t2_candidate():
                (ws / "output" / "result.json").write_bytes(t2_bytes)
                (ws / "output" / "t2_only.txt").write_bytes(b"post-turn2-artifact\n")

            detailed_log: list[str] = []
            receipt, _prompts, _sessions = self._run_fake_acp_episode(
                ws, target,
                mode="cc_evg",
                prompt="Write total=42 in output/result.json",
                turn1_reply="Wrote output/result.json",
                verifier_reply=_result_total_verifier_payload(42),
                turn2_reply="Updated output/result.json.",
                on_turn1=_t1,
                on_turn2=_t2_candidate,
                export_t1_archive=t1_posix,
                export_t2_candidate_archive=t2_posix,
                reset_turn_ids=True,
                toolbox_exec=self._fake_toolbox_exporter(fake_work),
                detailed_call_log=detailed_log,
            )
            t2_export_idx = detailed_log.index(f"export:{t2_posix}")
            rollback_idx = detailed_log.index("exec:rollback")
            turn2_idx = detailed_log.index("turn2")
            close_idx = detailed_log.index("solver_closed")
            self.assertLess(turn2_idx, close_idx)
            self.assertLess(close_idx, t2_export_idx)
            self.assertLess(t2_export_idx, rollback_idx)

            self.assertTrue(receipt["post_turn2"]["rollback_applied"])
            self.assertEqual(receipt["cc_evg"]["after_status"], "FAIL")

            t2_file = fake_work / "w20" / "exports" / "t2_candidate.tar.gz"
            self.assertTrue(t2_file.is_file())
            raw_t2 = t2_file.read_bytes()
            self.assertEqual(receipt["t2_candidate_export"], {
                "ok": True,
                "path": t2_posix,
                "sha256": hashlib.sha256(raw_t2).hexdigest(),
                "bytes": len(raw_t2),
                "error": None,
            })
            with tarfile.open(t2_file, "r:gz") as tf:
                self.assertIn("output/t2_only.txt", set(tf.getnames()))
                res_member = tf.extractfile("output/result.json")
                assert res_member is not None
                self.assertEqual(res_member.read(), t2_bytes)
                extra_member = tf.extractfile("output/t2_only.txt")
                assert extra_member is not None
                self.assertEqual(extra_member.read(), b"post-turn2-artifact\n")

            # Meanwhile T1 archive and rolled-back live workspace both have untouched T1 state
            t1_file = fake_work / "w20" / "exports" / "t1_state.tar.gz"
            with tarfile.open(t1_file, "r:gz") as tf:
                self.assertNotIn("output/t2_only.txt", set(tf.getnames()))
                t1_member = tf.extractfile("output/result.json")
                assert t1_member is not None
                self.assertEqual(t1_member.read(), t1_bytes)
            self.assertEqual((ws / "output" / "result.json").read_bytes(), t1_bytes)
            self.assertFalse((ws / "output" / "t2_only.txt").exists())

            unconfirmed_path = "/work/w20/exports/unconfirmed.tar.gz"
            unconfirmed, _, _ = self._run_fake_acp_episode(
                ws, target,
                mode="cc_evg",
                prompt="Write total=42 in output/result.json",
                turn1_reply="Wrote output/result.json",
                verifier_reply=_result_total_verifier_payload(42),
                on_turn1=_t1,
                on_turn2=_t2_candidate,
                reset_turn_ids=True,
                confirm_solver_shutdown=False,
                export_t2_candidate_archive=unconfirmed_path,
                toolbox_exec=self._fake_toolbox_exporter(fake_work),
            )
            self.assertTrue(unconfirmed["turn2"]["executed"])
            self.assertEqual(unconfirmed["t2_candidate_export"], {
                "ok": False,
                "path": unconfirmed_path,
                "sha256": None,
                "bytes": None,
                "error": "acp_shutdown_unconfirmed",
            })
            self.assertFalse((fake_work / "w20" / "exports" / "unconfirmed.tar.gz").exists())

        # 3. Accepted Turn-2 with ONLY --export-t2-candidate-archive (no T1 export)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            ws, target, fake_work = root / "work", root / "ctmp", root / "toolbox_work"
            ws.mkdir()
            target.mkdir()
            fake_work.mkdir()
            t2_posix = "/work/w20/exports/t2_accepted.tar.gz"

            def _t1():
                (ws / "output").mkdir(exist_ok=True)
                (ws / "output" / "result.json").write_bytes(b'{"total": 10}\n')

            def _t2_fix():
                (ws / "output" / "result.json").write_bytes(b'{"total": 42}\n')

            receipt, _prompts, _sessions = self._run_fake_acp_episode(
                ws, target,
                mode="cc_evg",
                prompt="Write total=42 in output/result.json",
                turn1_reply="Wrote output/result.json",
                verifier_reply=_result_total_verifier_payload(42),
                turn2_reply="Fixed to 42.",
                on_turn1=_t1,
                on_turn2=_t2_fix,
                export_t2_candidate_archive=t2_posix,
                reset_turn_ids=True,
                late_turn1_metrics_model="unassigned-model",
                toolbox_exec=self._fake_toolbox_exporter(fake_work),
            )
            self.assertFalse(receipt["t1_export"]["requested"])
            self.assertTrue(receipt["post_turn2"]["validated"])
            self.assertEqual(receipt["turn1"]["summary"]["served_models"], ["m1"])
            self.assertEqual(receipt["turn2"]["summary"]["served_models"], ["m1"])
            self.assertTrue(receipt["turn2"]["summary"]["event_frames_complete"])
            self.assertFalse(receipt["served_model_verified_chk2"])
            for turn, expected_tokens in (("turn1", 125), ("turn2", 80)):
                calls = receipt[turn]["summary"]["per_call_usage"]
                self.assertEqual(sum(call["total_tokens"] for call in calls), expected_tokens)
            self.assertTrue(receipt["t2_candidate_export"]["ok"])
            t2_file = fake_work / "w20" / "exports" / "t2_accepted.tar.gz"
            with tarfile.open(t2_file, "r:gz") as tf:
                member = tf.extractfile("output/result.json")
                assert member is not None
                self.assertEqual(member.read(), b'{"total": 42}\n')

        # 4. Turn 2 not executed (control mode) -> recorded as turn2_not_executed, no file written
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            ws, target, fake_work = root / "work", root / "ctmp", root / "toolbox_work"
            ws.mkdir()
            target.mkdir()
            fake_work.mkdir()
            t2_posix = "/work/w20/exports/t2_control.tar.gz"
            receipt, _prompts, _sessions = self._run_fake_acp_episode(
                ws, target,
                mode="control",
                prompt="Control run",
                turn1_reply="Done.",
                verifier_reply="",
                export_t2_candidate_archive=t2_posix,
                toolbox_exec=self._fake_toolbox_exporter(fake_work),
            )
            self.assertFalse(receipt["turn2"]["executed"])
            self.assertEqual(receipt["t2_candidate_export"], {
                "ok": False,
                "path": t2_posix,
                "sha256": None,
                "bytes": None,
                "error": "turn2_not_executed",
            })
            self.assertFalse((fake_work / "w20" / "exports" / "t2_control.tar.gz").exists())

        # 5. Omitted flag -> t2_candidate_export is None; export failure does NOT block rollback
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            ws, target = root / "work", root / "ctmp"
            ws.mkdir()
            target.mkdir()

            def _t1():
                (ws / "output").mkdir(exist_ok=True)
                (ws / "output" / "result.json").write_bytes(b'{"total": 10}\n')

            def _t2_bad():
                (ws / "output" / "result.json").write_bytes(b'{"total": 11}\n')

            def _failing_export(*_args, stdin_text, timeout_s):
                self.assertGreater(timeout_s, 0)
                self.assertLessEqual(timeout_s, 90)
                self.assertLessEqual(json.loads(stdin_text)["deadline"], acp_driver.time.time() + 80)
                clock.monotonic.return_value += timeout_s
                return subprocess.CompletedProcess(
                    ["docker", "exec"], 1,
                    stdout=json.dumps({"ok": False, "error": "t1_export_os_error"}) + "\n",
                    stderr="",
                )

            clock = Mock(wraps=acp_driver.time)
            clock.monotonic.return_value = 0.0

            def _t2_with_export_window():
                (ws / "output" / "result.json").write_bytes(b'{"total": 42}\n')
                clock.monotonic.return_value = 3445.0

            with patch.object(acp_driver, "time", clock):
                receipt, _prompts, _sessions = self._run_fake_acp_episode(
                    ws, target,
                    mode="cc_evg",
                    prompt="Write total=42 in output/result.json",
                    turn1_reply="Wrote output/result.json",
                    verifier_reply=_result_total_verifier_payload(42),
                    on_turn1=_t1,
                    on_turn2=_t2_with_export_window,
                    export_t2_candidate_archive="/work/w20/exports/t2_fail.tar.gz",
                    reset_turn_ids=True,
                    toolbox_exec=_failing_export,
                )
            self.assertFalse(receipt["t2_candidate_export"]["ok"])
            self.assertEqual(receipt["t2_candidate_export"]["error"], "t1_export_os_error")
            self.assertTrue(receipt["post_turn2"]["validated"])
            self.assertEqual((ws / "output" / "result.json").read_bytes(), b'{"total": 42}\n')

            export = Mock()
            clock.monotonic.return_value = 0.0

            def _t2_near_deadline():
                _t2_bad()
                clock.monotonic.return_value = 3520.0

            with patch.object(acp_driver, "time", clock):
                near_deadline, _, _ = self._run_fake_acp_episode(
                    ws, target,
                    mode="cc_evg",
                    prompt="Write total=42 in output/result.json",
                    turn1_reply="Wrote output/result.json",
                    verifier_reply=_result_total_verifier_payload(42),
                    on_turn1=_t1,
                    on_turn2=_t2_near_deadline,
                    export_t2_candidate_archive="/work/w20/exports/t2_late.tar.gz",
                    reset_turn_ids=True,
                    toolbox_exec=export,
                )
            export.assert_not_called()
            self.assertEqual(near_deadline["t2_candidate_export"]["error"], "t2_export_insufficient_budget")
            self.assertTrue(near_deadline["post_turn2"]["rollback_applied"])

            receipt_no_flag, _, _ = self._run_fake_acp_episode(
                ws, target,
                mode="control",
                prompt="No export flag",
                turn1_reply="Done.",
                verifier_reply="",
            )
            self.assertIsNone(receipt_no_flag["t2_candidate_export"])

        with tempfile.TemporaryDirectory() as tmp:
            prompt_file = Path(tmp) / "prompt.txt"
            prompt_file.write_text("p", encoding="utf-8")
            seen: dict[str, Any] = {}

            def fake_run(**kwargs):
                seen.update(kwargs)
                return ({
                    "mode": kwargs["mode"],
                    "session_id": "s1",
                    "same_session_verified": True,
                    "served_models": ["m1"],
                    "served_model_verified_chk2": True,
                    "total_elapsed_s": 1.0,
                    "acp_exit_code": 0,
                    "usage_accounting_mode": "auto",
                    "telemetry": {
                        "usage_source": "acp_response_usage",
                        "reconciliation_verified": True,
                        "session_total_stage2_usd": 0.01,
                        "added_token_cost_pct": 12.5,
                    },
                    "turn1": {"status": "ok", "turn_incomplete": False, "cancel_reason": None},
                    "interlude": {"trigger_fired": True, "trigger_reason": "cc_evg_fail"},
                    "turn2": {"executed": True, "status": "ok", "turn_incomplete": False, "cancel_reason": None},
                    "post_turn2": {"validated": False, "rollback_attempted": True, "rollback_applied": True},
                    "t1_export": {"requested": False, "ok": False, "toolbox_path": None, "sha256": None, "bytes": None, "error": None},
                }, True)

            with patch.object(acp_driver, "_run_acp_episode", side_effect=fake_run):
                with redirect_stdout(io.StringIO()):
                    rc = acp_driver.main([
                        "--task-container", "tc-1", "--prompt-file", str(prompt_file),
                        "--export-t2-candidate-archive", "/work/w20/t2.tar.gz",
                    ])
                self.assertEqual(rc, 0)
                self.assertEqual(seen["export_t2_candidate_archive"], "/work/w20/t2.tar.gz")

    def test_pr8_turn2_sub_deadline_cap_decoupling_validation_and_reserve(self) -> None:
        base_argv = ["--task-container", "tc-1", "--prompt-file", "p.txt"]
        self.assertIsNone(acp_driver._parse_args(base_argv).turn2_sub_deadline_cap_s)
        self.assertEqual(
            acp_driver._parse_args([*base_argv, "--turn2-sub-deadline-cap-s", "600"]).turn2_sub_deadline_cap_s,
            600.0,
        )

        # Fail-closed CLI and Python API validation for invalid cap values
        for flag in ("--turn2-sub-deadline-cap-s", "--sub-deadline-cap-s"):
            for bad_raw in ("0", "-10", "nan", "inf", "-inf"):
                with self.subTest(flag=flag, cli_bad=bad_raw), redirect_stderr(io.StringIO()) as stderr:
                    with self.assertRaises(SystemExit):
                        acp_driver._parse_args([*base_argv, f"{flag}={bad_raw}"])
                    self.assertIn(flag, stderr.getvalue().splitlines()[-1])
                    self.assertIn("finite positive number", stderr.getvalue())
        for param in ("turn2_sub_deadline_cap_s", "sub_deadline_cap_s"):
            for bad_val in (0, -5.0, float("nan"), float("inf"), float("-inf"), True, "600"):
                with self.subTest(param=param, api_bad=bad_val), patch.object(acp_driver, "ACPClient") as client:
                    with self.assertRaisesRegex(ValueError, param):
                        acp_driver.run_acp_episode(
                            task_container="tc-1", workdir=".", turn1_prompt="x",
                            mode="cc_evg", model="m1", effort="medium", **{param: bad_val},
                        )
                    client.assert_not_called()

        # CLI main() forwards --turn2-sub-deadline-cap-s
        with tempfile.TemporaryDirectory() as tmp:
            prompt_file = Path(tmp) / "prompt.txt"
            prompt_file.write_text("Write result.", encoding="utf-8")
            seen: dict[str, Any] = {}

            def fake_run(**kwargs: Any) -> tuple[dict[str, Any], bool]:
                seen.update(kwargs)
                return ({
                    "session_id": "s1",
                    "mode": "cc_evg",
                    "usage_accounting_mode": "auto",
                    "served_models": ["m1"],
                    "served_model_verified_chk2": True,
                    "telemetry": {"added_token_cost_pct": 0.0},
                    "turn1": {"status": "ok", "turn_incomplete": False, "cancel_reason": None},
                    "turn2": {"executed": False, "status": "skipped", "turn_incomplete": False, "cancel_reason": None},
                    "post_turn2": {"validated": True, "rollback_attempted": False, "rollback_applied": False},
                    "t1_export": {"requested": False, "ok": False, "toolbox_path": None, "sha256": None, "bytes": None, "error": None},
                }, True)

            with patch.object(acp_driver, "_run_acp_episode", side_effect=fake_run):
                with redirect_stdout(io.StringIO()):
                    rc = acp_driver.main([
                        "--task-container", "tc-1", "--prompt-file", str(prompt_file),
                        "--turn2-sub-deadline-cap-s", "600",
                    ])
            self.assertEqual(rc, 0)
            self.assertEqual(seen["turn2_sub_deadline_cap_s"], 600.0)

        # Default preservation (300s) vs decoupled Turn-2 cap (600s) with verifier pinned to 300s
        for label, sub_cap, t2_cap, expected_cfg, expected_t2 in (
            ("default_neutral_300", 300.0, None, 300.0, 300),
            ("decoupled_600_verifier_300", 300.0, 600.0, 600.0, 600),
            ("decoupled_600_verifier_120", 120.0, 600.0, 600.0, 600),
        ):
            with self.subTest(label=label), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                ws, target = root / "work", root / "ctmp"
                ws.mkdir()
                target.mkdir()
                v_timeouts: list[float] = []
                t2_timeouts: list[float] = []

                def _t1():
                    (ws / "output").mkdir(exist_ok=True)
                    (ws / "output" / "result.json").write_bytes(b'{"total": 10}\n')

                def _t2():
                    (ws / "output" / "result.json").write_bytes(b'{"total": 42}\n')

                receipt, _prompts, _sessions = self._run_fake_acp_episode(
                    ws, target,
                    mode="cc_evg",
                    prompt="Write total=42 in output/result.json",
                    turn1_reply="Done.",
                    verifier_reply=_result_total_verifier_payload(42),
                    on_turn1=_t1,
                    on_turn2=_t2,
                    wall_clock_cap_s=3600.0,
                    sub_deadline_cap_s=sub_cap,
                    turn2_sub_deadline_cap_s=t2_cap,
                    cancel_margin_s=60.0,
                    verifier_timeouts=v_timeouts,
                    turn2_timeouts=t2_timeouts,
                )
                self.assertEqual(len(v_timeouts), 1)
                self.assertLessEqual(v_timeouts[0], sub_cap)
                self.assertGreater(v_timeouts[0], sub_cap - 10.0)
                self.assertEqual(t2_timeouts, [expected_t2])
                self.assertEqual(receipt["turn2"]["turn2_sub_deadline_cap_s"], expected_cfg)
                self.assertEqual(receipt["turn2"]["sub_deadline_s"], expected_t2)
                self.assertTrue(receipt["post_turn2"]["validated"])

        for label, wall_cap, with_t1_export, with_t2_export, expected_exec in (
            ("accept_after_full_checks", 600.0, False, False, True),
            ("export_before_full_checks_and_rollback", 600.0, False, True, True),
            ("turn1_export_extends_all_post_repair_cutoffs", 330.0, True, True, True),
            ("refused_when_export_reserve_leaves_lt_1s", 200.0, False, True, False),
        ):
            with self.subTest(label=label), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                ws, target, fake_work = root / "work", root / "ctmp", root / "toolbox_work"
                ws.mkdir()
                target.mkdir()
                fake_work.mkdir()
                t2_timeouts = []
                clock = Mock(wraps=acp_driver.time)
                clock.monotonic.return_value = 0.0
                stages: list[str] = []
                container_exec = self._container_exec(target)
                read_events = acp_driver._read_session_events
                export = self._fake_toolbox_exporter(fake_work)

                def _t1():
                    if with_t1_export:
                        clock.monotonic.return_value += 15
                    (ws / "output").mkdir(exist_ok=True)
                    (ws / "output" / "result.json").write_bytes(b'{"total": 10}\n')

                def _t2():
                    stages.append("prompt")
                    clock.monotonic.return_value += t2_timeouts[-1] + (4 if with_t2_export else 0)
                    result = 11 if with_t2_export else 42
                    (ws / "output" / "result.json").write_bytes(f'{{"total": {result}}}\n'.encode())

                def close(timeout_s):
                    stages.append("shutdown")
                    clock.monotonic.return_value += timeout_s

                def read(*args, **kwargs):
                    if "shutdown" in stages:
                        stages.append("attribution")
                        clock.monotonic.return_value += 4
                    return read_events(*args, **kwargs)

                def run_check(*args, timeout_s=45, **kwargs):
                    action = next(iter(args[3][4:5]), None)
                    if "prompt" in stages and action in ("cc_evg_run", "d_evg", "rollback", "cleanup"):
                        stages.append(action)
                        self.assertEqual(timeout_s, 45 if action == "cc_evg_run" else 30)
                        clock.monotonic.return_value += timeout_s
                        cutoff = wall_cap + (45 if with_t1_export else 0)
                        if action in ("cc_evg_run", "d_evg"):
                            cutoff -= 60
                        self.assertLessEqual(clock.monotonic.return_value, cutoff)
                    return container_exec(*args, timeout_s=timeout_s, **kwargs)

                def timed_export(*args, timeout_s, **kwargs):
                    if json.loads(kwargs["stdin_text"])["archive_path"].endswith("/t1_reserve.tar.gz"):
                        clock.monotonic.return_value += 45
                        return export(*args, timeout_s=timeout_s, **kwargs)
                    stages.append("export")
                    clock.monotonic.return_value += timeout_s
                    return export(*args, timeout_s=timeout_s, **kwargs)

                with (
                    patch.object(acp_driver, "time", clock),
                    patch.object(acp_driver, "_read_session_events", side_effect=read),
                    patch.object(self, "_container_exec", return_value=run_check),
                ):
                    receipt, _prompts, _sessions = self._run_fake_acp_episode(
                        ws, target,
                        mode="cc_evg",
                        prompt="Write total=42 in output/result.json",
                        turn1_reply="Done.",
                        verifier_reply=_result_total_verifier_payload(42),
                        on_turn1=_t1,
                        on_turn2=_t2 if expected_exec else (lambda: self.fail("Turn 2 must be refused")),
                        on_solver_close=close,
                        wall_clock_cap_s=wall_cap,
                        sub_deadline_cap_s=300.0,
                        turn2_sub_deadline_cap_s=600.0,
                        cancel_margin_s=60.0,
                        export_t1_archive="/work/w20/exports/t1_reserve.tar.gz" if with_t1_export else None,
                        export_t2_candidate_archive=(
                            "/work/w20/exports/t2_reserve.tar.gz" if with_t2_export else None
                        ),
                        toolbox_exec=timed_export if with_t2_export else None,
                        turn2_timeouts=t2_timeouts,
                    )
                self.assertEqual(receipt["turn2"]["turn2_sub_deadline_cap_s"], 600.0)
                self.assertEqual(receipt["turn2"]["executed"], expected_exec)
                if expected_exec:
                    self.assertEqual(t2_timeouts, [receipt["turn2"]["sub_deadline_s"]])
                    if with_t1_export:
                        self.assertTrue(receipt["t1_export"]["ok"])
                        self.assertEqual(t2_timeouts, [39])
                    self.assertEqual(receipt["interlude"]["snapshot_cleanup"], "removed")
                    self.assertEqual(receipt["post_turn2"]["validated"], not with_t2_export)
                    if with_t2_export:
                        self.assertEqual(stages, [
                            "prompt", "shutdown", "export", "attribution", "cc_evg_run", "d_evg",
                            "rollback", "cleanup",
                        ])
                        self.assertTrue(receipt["t2_candidate_export"]["ok"])
                        self.assertTrue(receipt["post_turn2"]["rollback_applied"])
                    else:
                        self.assertEqual(stages, ["prompt", "shutdown", "attribution", "cc_evg_run", "d_evg", "cleanup"])
                    total = json.loads((ws / "output" / "result.json").read_text())["total"]
                    self.assertEqual(total, 10 if with_t2_export else 42)
                else:
                    self.assertIsNone(receipt["turn2"]["sub_deadline_s"])
                    self.assertFalse(receipt["interlude"]["trigger_fired"])
                    self.assertEqual(receipt["interlude"]["trigger_reason"], "insufficient_verification_budget")
                    self.assertEqual(receipt["cc_evg"]["reason"], "insufficient_verification_budget")
                    self.assertEqual(receipt["cc_evg"]["before_reason"], "assertions_failed")
                    self.assertIsNone(receipt["cc_evg"]["after_reason"])

    def test_pr8_cc_evg_before_and_after_reason_persistence_and_sanitization(self) -> None:
        # 1. Direct format_cc_evg_receipt & format_cc_evg_log_line closed-enum sanitization
        rec_none = cc_evg.format_cc_evg_receipt(
            status="FAIL",
            reason="cc_evg_shadow",
            before_reason=None,
            after_reason=None,
        )
        self.assertIsNone(rec_none["before_reason"])
        self.assertIsNone(rec_none["after_reason"])
        self.assertNotIn("after_reason=", cc_evg.format_cc_evg_log_line(rec_none))

        rec_inc = cc_evg.format_cc_evg_receipt(
            status="FAIL",
            reason="post_repair_inconclusive",
            after_status="INCONCLUSIVE",
            before_reason="assertions_failed",
            after_reason="script_runtime_error",
            repair_attempted=True,
            accepted=False,
            rollback=True,
            rollback_complete=True,
        )
        self.assertEqual(rec_inc["reason"], "post_repair_inconclusive")
        self.assertEqual(rec_inc["before_reason"], "assertions_failed")
        self.assertEqual(rec_inc["after_reason"], "script_runtime_error")
        self.assertIn("after_reason=script_runtime_error", cc_evg.format_cc_evg_log_line(rec_inc))

        rec_unknown = cc_evg.format_cc_evg_receipt(
            status="FAIL",
            reason="post_repair_inconclusive",
            before_reason="PRIVATE_BEFORE_TEXT_9911",
            after_reason="PRIVATE_AFTER_TEXT_8822",
        )
        self.assertEqual(rec_unknown["before_reason"], "unknown")
        self.assertEqual(rec_unknown["after_reason"], "unknown")
        log_unknown = cc_evg.format_cc_evg_log_line(rec_unknown)
        self.assertIn("after_reason=unknown", log_unknown)
        self.assertNotIn("PRIVATE_BEFORE_TEXT_9911", json.dumps(rec_unknown) + log_unknown)
        self.assertNotIn("PRIVATE_AFTER_TEXT_8822", json.dumps(rec_unknown) + log_unknown)

        # 2. End-to-end ACP post_repair_inconclusive preserves after_reason="script_runtime_error"
        crash_on_after_script = "\n".join([
            "import json, pathlib, sys",
            "p = pathlib.Path('output/result.json')",
            "data = json.loads(p.read_text(encoding='utf-8'))",
            "if data.get('total') == -999:",
            "    raise RuntimeError('simulated post-repair crash')",
            "ok = data.get('total') == 42",
            "print(json.dumps({'results': [{'id': 'total_42', 'passed': ok, 'code': 'OK' if ok else 'VALUE_MISMATCH', 'detail': f'got={data.get(\"total\")}'}]}))",
        ])
        crash_verifier_payload = json.dumps({
            "checklist": [{"id": "total_42", "requirement": "output/result.json total == 42"}],
            "verification_script": crash_on_after_script,
        })
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            ws, target = root / "work", root / "ctmp"
            ws.mkdir()
            target.mkdir()

            def _t1():
                (ws / "output").mkdir(exist_ok=True)
                (ws / "output" / "result.json").write_bytes(b'{"total": 10}\n')

            def _t2_crash_after():
                (ws / "output" / "result.json").write_bytes(b'{"total": -999}\n')

            receipt_inc, _, _ = self._run_fake_acp_episode(
                ws, target,
                mode="cc_evg",
                prompt="Write total=42 in output/result.json",
                turn1_reply="Done.",
                verifier_reply=crash_verifier_payload,
                on_turn1=_t1,
                on_turn2=_t2_crash_after,
            )
            self.assertEqual(receipt_inc["cc_evg"]["status"], "FAIL")
            self.assertEqual(receipt_inc["cc_evg"]["reason"], "post_repair_inconclusive")
            self.assertEqual(receipt_inc["cc_evg"]["before_reason"], "assertions_failed")
            self.assertEqual(receipt_inc["cc_evg"]["after_status"], "INCONCLUSIVE")
            self.assertEqual(receipt_inc["cc_evg"]["after_reason"], "script_runtime_error")
            self.assertTrue(receipt_inc["post_turn2"]["rollback_applied"])

        # 3. End-to-end accepted repair (all_assertions_passed) & skipped repair (after_reason=None)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            ws, target = root / "work", root / "ctmp"
            ws.mkdir()
            target.mkdir()

            def _t1():
                (ws / "output").mkdir(exist_ok=True)
                (ws / "output" / "result.json").write_bytes(b'{"total": 10}\n')

            def _t2_fix():
                (ws / "output" / "result.json").write_bytes(b'{"total": 42}\n')

            receipt_ok, _, _ = self._run_fake_acp_episode(
                ws, target,
                mode="cc_evg",
                prompt="Write total=42 in output/result.json",
                turn1_reply="Done.",
                verifier_reply=_result_total_verifier_payload(42),
                on_turn1=_t1,
                on_turn2=_t2_fix,
            )
            self.assertTrue(receipt_ok["post_turn2"]["validated"])
            self.assertEqual(receipt_ok["cc_evg"]["reason"], "all_assertions_passed")
            self.assertEqual(receipt_ok["cc_evg"]["before_reason"], "assertions_failed")
            self.assertEqual(receipt_ok["cc_evg"]["after_reason"], "all_assertions_passed")

            receipt_shadow, _, _ = self._run_fake_acp_episode(
                ws, target,
                mode="cc_evg_shadow",
                prompt="Write total=42 in output/result.json",
                turn1_reply="Done.",
                verifier_reply=_result_total_verifier_payload(42),
                on_turn1=_t1,
            )
            self.assertFalse(receipt_shadow["turn2"]["executed"])
            self.assertEqual(receipt_shadow["cc_evg"]["reason"], "cc_evg_shadow")
            self.assertEqual(receipt_shadow["cc_evg"]["before_reason"], "assertions_failed")
            self.assertIsNone(receipt_shadow["cc_evg"]["after_reason"])


class PR6ColdVerifierAndTelemetryTests(unittest.IsolatedAsyncioTestCase):
    """Focused PR-6 tests: raw instruction, verifier effort, compact prompt, fail-closed CHK-2, Neon pricing."""

    def test_pr6_parser_defensive_limits_without_truncation(self) -> None:
        for count, size, reason in (
            (25, 32_768, None),
            (26, 32_768, "invalid_checklist"),
            (25, 32_769, "script_too_large"),
        ):
            with self.subTest(count=count, size=size):
                items = [{"id": f"chk_{i}", "requirement": f"Check {i}"} for i in range(count)]
                script = "pass\n#" + "x" * (size - 6)
                parsed = cc_evg.parse_verifier_response(json.dumps({
                    "checklist": items,
                    "verification_script": script,
                }))
                if reason is None:
                    self.assertEqual(parsed["status"], "READY")
                    self.assertEqual(parsed["checklist"], items)
                    self.assertEqual(parsed["verification_script"], script)
                else:
                    self.assertEqual(parsed["status"], "INCONCLUSIVE")
                    self.assertEqual(parsed["reason"], reason)

    async def test_pr6_stage2_verifier_effort_config_and_request_bounds(self) -> None:
        default_s = Settings.from_env({"MODEL_NAME": "gemini-4-neon"})
        self.assertEqual(default_s.effort, "high")
        self.assertEqual(default_s.cc_evg_verifier_effort, "low")

        med_s = Settings.from_env({
            "MODEL_NAME": "gemini-4-neon",
            "HARNESS_CC_EVG_VERIFIER_EFFORT": "medium",
        })
        self.assertEqual(med_s.cc_evg_verifier_effort, "medium")

        clamped_s = Settings.from_env({
            "MODEL_NAME": "gemini-4-neon",
            "HARNESS_CC_EVG_VERIFIER_EFFORT": "xhigh",
        })
        self.assertEqual(clamped_s.cc_evg_verifier_effort, "high")

        claude_s = Settings.from_env({
            "MODEL_NAME": "claude-opus-5.5",
            "HARNESS_CC_EVG_VERIFIER_EFFORT": "max",
        })
        self.assertEqual(claude_s.cc_evg_verifier_effort, "max")

        with self.assertRaises(ValueError):
            Settings.from_env({
                "MODEL_NAME": "gemini-4-neon",
                "HARNESS_CC_EVG_VERIFIER_EFFORT": "bogus",
            })

        # End-to-end Stage-2 request check: Turn 1 stays high/32k, cold verifier uses low/16k.
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp).resolve()
            b64_good = base64.b64encode(b'{"total": 42}\n').decode()
            client = ScriptedModelClient([
                make_tool_reply([("c1", "bash", {"command": f"WRITE_B64 /app/output/result.json {b64_good}"})]),
                make_text_reply("Turn 1 complete."),
                make_text_reply(_result_total_verifier_payload(42)),
            ])
            await ServePyCCEvgEndToEndTests()._run_episode(
                ws,
                client,
                env={"MODEL_NAME": "gemini-4-neon", "HARNESS_CC_EVG": "true"},
                instruction="Produce total=42 in output/result.json",
            )
            self.assertEqual(len(client.requests), 3)
            t1_req, t1_final_req, cold_req = client.requests
            self.assertEqual(t1_req["reasoning_effort"], "high")
            self.assertEqual(t1_req["max_completion_tokens"], 32_000)
            self.assertEqual(t1_final_req["reasoning_effort"], "high")
            self.assertEqual(t1_final_req["max_completion_tokens"], 32_000)
            self.assertEqual(cold_req["reasoning_effort"], "low")
            self.assertEqual(cold_req["max_completion_tokens"], 16_000)
            self.assertNotIn("tools", cold_req)

    def _run_custom_verifier_acp(
        self,
        ws: Path,
        target: Path,
        *,
        model: str = "gemini-4-neon",
        effort: str = "high",
        verifier_effort: str = "low",
        turn1_prompt: str = "SYSTEM_BASELINE_SENTINEL_99\n\nRAW_TASK_INSTR_88: produce total=42",
        task_instruction: str | None = "RAW_TASK_INSTR_88: produce total=42",
        verifier_status: str = "ok",
        verifier_reply: str = "",
        verifier_events: list[dict[str, Any] | str | bytes] | None = None,
        write_verifier_log: bool = True,
        verifier_close_rc: int | None = 0,
        verifier_forced_close: bool = False,
        verifier_cancel_ack: bool = True,
        sub_deadline_cap_s: float = 300.0,
        turn1_usage: tuple[int, int, int] = (1_000_000, 500_000, 100_000),
        verifier_usage: tuple[int, int, int] | None = (200_000, 50_000, 20_000),
        verifier_thought_tokens: int | None = 0,
    ) -> tuple[dict[str, Any], bool, list[list[str]], list[tuple[str, str]]]:
        seen_cmds: list[list[str]] = []
        sent_prompts: list[tuple[str, str]] = []
        created_sessions: list[str] = []
        helper_dummy = target.parent / "dummy_helper.py"
        helper_dummy.write_text("# dummy\n", encoding="utf-8")
        resolve_helper = acp_driver._resolve_helper_file

        def resolve(name: str) -> Path:
            if name in ("task_container_mcp_v5.py", "readiness_check_v15a.py"):
                return helper_dummy
            return resolve_helper(name)

        class _CustomACPClient:
            def __init__(self, cmd, *, cwd, env, allow_permissions=True):
                seen_cmds.append(list(cmd))
                self._cop_home = env["COPILOT_HOME"]
                self._cold = not allow_permissions
                self.shutdown_clean = False
                self.stderr_lines: list[str] = []
                self.permission_requests: list[dict[str, Any]] = []
                self.last_cancel_reason: str | None = None

            def request(self, method, _params, *, timeout_s):
                if method == "initialize":
                    return {"result": {"agentInfo": {"name": "fake-acp"}}}
                if method == "session/new":
                    sid = f"sess-{len(created_sessions) + 1}"
                    created_sessions.append(sid)
                    return {"result": {"sessionId": sid}}
                raise AssertionError(method)

            def send_prompt(self, session_id, text, *, timeout_s, cancel_grace_s=None):
                sent_prompts.append((session_id, text))
                ev_dir = Path(self._cop_home) / "session-state" / session_id
                ev_dir.mkdir(parents=True, exist_ok=True)
                ev_log = ev_dir / "events.jsonl"
                if not self._cold:
                    (ws / "output").mkdir(exist_ok=True)
                    (ws / "output" / "result.json").write_text('{"total": 42}\n', encoding="utf-8")
                    in_tok, cache_r, out_tok = turn1_usage
                    rows = [
                        {"type": "assistant.turn_start", "data": {"turnId": "0", "model": model}},
                        {"type": "assistant.message", "data": {"content": "Turn 1 done."}},
                        {"type": "assistant.usage", "data": {
                            "turnId": "0", "model": model,
                            "inputTokens": in_tok, "outputTokens": out_tok,
                            "cachedReadTokens": cache_r, "cachedWriteTokens": 0,
                            "thoughtTokens": 0,
                        }},
                        {"type": "assistant.turn_end", "data": {"turnId": "0", "model": model}},
                    ]
                    ev_log.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
                    return (
                        {"result": {"stopReason": "end_turn", "usage": {
                            "inputTokens": in_tok, "outputTokens": out_tok,
                            "cachedReadTokens": cache_r, "cachedWriteTokens": 0,
                            "thoughtTokens": 0,
                            "totalTokens": in_tok + out_tok,
                        }}},
                        "ok",
                        None,
                    )

                self_outer.assertLessEqual(timeout_s, 300.0)
                if write_verifier_log:
                    if verifier_events is not None:
                        lines = [
                            item if isinstance(item, bytes) else (
                                item if isinstance(item, str) else json.dumps(item)
                            ).encode("utf-8")
                            for item in verifier_events
                        ]
                        ev_log.write_bytes(b"".join(line + b"\n" for line in lines))
                    else:
                        v_in, v_cr, v_out = verifier_usage or (0, 0, 0)
                        rows = [
                            {"type": "assistant.turn_start", "data": {"turnId": "0", "model": model}},
                            {"type": "assistant.message", "data": {"content": verifier_reply}},
                            {"type": "assistant.usage", "data": {
                                "turnId": "0", "model": model,
                                "inputTokens": v_in, "outputTokens": v_out,
                                "cachedReadTokens": v_cr, "cachedWriteTokens": 0,
                                "thoughtTokens": verifier_thought_tokens,
                            }},
                            {"type": "assistant.turn_end", "data": {"turnId": "0", "model": model}},
                        ]
                        ev_log.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

                if verifier_status != "ok":
                    resp = {"result": {"stopReason": verifier_status}} if verifier_cancel_ack else None
                    return resp, verifier_status, 0.2
                v_in, v_cr, v_out = verifier_usage or (0, 0, 0)
                return (
                    {"result": {"stopReason": "end_turn", "usage": {
                        "inputTokens": v_in, "outputTokens": v_out,
                        "cachedReadTokens": v_cr, "cachedWriteTokens": 0,
                        "thoughtTokens": verifier_thought_tokens,
                        "totalTokens": v_in + v_out,
                    }}},
                    "ok",
                    None,
                )

            def close(self, *, timeout_s=None):
                rc = verifier_close_rc if self._cold else 0
                self.shutdown_clean = rc == 0 and not (self._cold and verifier_forced_close)
                return rc

        self_outer = self
        container_exec = AcpDriverCCEvgTests()._container_exec(target)
        with (
            patch.object(acp_driver, "find_copilot_exe", return_value="copilot"),
            patch.object(acp_driver, "_resolve_helper_file", side_effect=resolve),
            patch.object(acp_driver, "get_personal_token", return_value="tok"),
            patch.object(acp_driver, "ACPClient", _CustomACPClient),
            patch.object(acp_driver, "_docker_exec_in_task", side_effect=container_exec),
            patch.object(acp_driver, "DEFAULT_SNAPSHOT_DIR", str(target.parent / "rollback")),
        ):
            receipt, legacy_ok = acp_driver._run_acp_episode(
                task_container="tc-1",
                workdir=str(ws),
                turn1_prompt=turn1_prompt,
                mode="cc_evg",
                model=model,
                effort=effort,
                verifier_effort=verifier_effort,
                task_instruction=task_instruction,
                toolbox=acp_driver.DEFAULT_TOOLBOX,
                wall_clock_cap_s=3600.0,
                sub_deadline_cap_s=sub_deadline_cap_s,
                cancel_margin_s=10.0,
                usage_accounting_mode="auto",
                gh_config_dir=None,
                out_receipt_path=None,
            )
        return receipt, legacy_ok, seen_cmds, sent_prompts

    def test_pr6_acp_raw_instruction_and_verifier_effort_separation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            ws, target = root / "work", root / "ctmp"
            ws.mkdir()
            target.mkdir()
            receipt, legacy_ok, cmds, prompts = self._run_custom_verifier_acp(
                ws, target,
                effort="high",
                verifier_effort="medium",
                verifier_reply=_result_total_verifier_payload(42),
                sub_deadline_cap_s=600.0,
            )
            self.assertTrue(legacy_ok)
            self.assertTrue(receipt["served_model_verified_chk2"])
            self.assertEqual(len(cmds), 2)
            solver_cmd, verifier_cmd = cmds
            self.assertEqual(solver_cmd[solver_cmd.index("--reasoning-effort") + 1], "high")
            self.assertEqual(verifier_cmd[verifier_cmd.index("--reasoning-effort") + 1], "medium")
            self.assertIn("--available-tools=", verifier_cmd)
            self.assertIn("SYSTEM_BASELINE_SENTINEL_99", prompts[0][1])
            self.assertNotIn("SYSTEM_BASELINE_SENTINEL_99", prompts[1][1])
            self.assertIn("RAW_TASK_INSTR_88", prompts[1][1])
            self.assertIn("6 to 12", prompts[1][1])
            self.assertIn("12,000", prompts[1][1])
            self.assertIn("150 lines", prompts[1][1])
            self.assertIn("numerical", prompts[1][1])
            self.assertIn("Read the actual workspace files at runtime", prompts[1][1])
            self.assertEqual(receipt["cc_evg"]["verifier_reasoning_effort"], "medium")
            self.assertEqual(receipt["cc_evg"]["verifier_route_status"], "verified")

            # CLI parser forwards --verifier-reasoning-effort (default low) and --task-instruction-file.
            prompt_file = root / "p.txt"
            instr_file = root / "i.txt"
            prompt_file.write_text("SOLVER_PROMPT", encoding="utf-8")
            instr_file.write_text("RAW_INSTR", encoding="utf-8")
            parsed_default = acp_driver._parse_args([
                "--task-container", "tc-1", "--prompt-file", str(prompt_file),
            ])
            self.assertEqual(parsed_default.verifier_reasoning_effort, "low")
            self.assertIsNone(parsed_default.task_instruction_file)
            with patch.object(acp_driver, "_run_acp_episode", return_value=(receipt, True)) as mocked, \
                    patch.object(sys, "stdout", new_callable=io.StringIO):
                rc = acp_driver.main([
                    "--task-container", "tc-1",
                    "--prompt-file", str(prompt_file),
                    "--task-instruction-file", str(instr_file),
                    "--verifier-reasoning-effort", "medium",
                ])
            self.assertEqual(rc, 0)
            self.assertEqual(mocked.call_args.kwargs["verifier_effort"], "medium")
            self.assertEqual(mocked.call_args.kwargs["task_instruction"], "RAW_INSTR")

            # Invalid verifier_effort rejected fast.
            with self.assertRaises(ValueError):
                acp_driver.run_acp_episode(
                    task_container="tc-1",
                    workdir=str(ws),
                    turn1_prompt="x",
                    verifier_effort="bogus",
                )

    def test_pr6_chk2_fail_closed_on_cancelled_cold_verifier(self) -> None:
        # 1. Clean cancellation with readable log and zero foreign models keeps Turn-1 CHK-2 valid.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            ws, target = root / "work", root / "ctmp"
            ws.mkdir()
            target.mkdir()
            receipt, legacy_ok, _, _ = self._run_custom_verifier_acp(
                ws, target,
                verifier_status="cancelled",
                verifier_events=[
                    {"type": "session.start", "data": {"selectedModel": "gemini-4-neon"}},
                    {"type": "session.tool_baseline", "data": {"model": "gemini-4-neon"}},
                    {"type": "session.usage_record", "data": {
                        "modelMetrics": {"gemini-4-neon": {}},
                    }},
                    {"type": "assistant.turn_start", "data": {"turnId": "0", "model": "gemini-4-neon"}},
                ],
            )
            self.assertTrue(legacy_ok)
            self.assertTrue(receipt["served_model_verified_chk2"])
            self.assertEqual(receipt["served_models"], ["gemini-4-neon"])
            self.assertEqual(receipt["cc_evg"]["status"], "INCONCLUSIVE")
            self.assertEqual(receipt["cc_evg"]["reason"], "verifier_status_cancelled")
            self.assertEqual(receipt["cc_evg"]["verifier_route_status"], "route_unobserved")
            self.assertFalse(receipt["turn2"]["executed"])

        # 2. Foreign model anywhere in cancelled raw verifier events MUST FAIL CHK-2.
        foreign_cases = (
            ("assistant_turn_start", [{"type": "assistant.turn_start", "data": {"turnId": "0", "model": "wrong-model"}}]),
            ("tool_baseline", [{"type": "session.tool_baseline", "data": {"model": "wrong-model"}}]),
            ("model_metrics", [{"type": "session.usage_record", "data": {"modelMetrics": {"wrong-model": {}}}}]),
            ("selected_model", [{"type": "session.start", "data": {"selectedModel": "wrong-model"}}]),
        )
        for label, events in foreign_cases:
            with self.subTest(foreign=label), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                ws, target = root / "work", root / "ctmp"
                ws.mkdir()
                target.mkdir()
                receipt, legacy_ok, _, _ = self._run_custom_verifier_acp(
                    ws, target, verifier_status="cancelled", verifier_events=events,
                )
                self.assertFalse(legacy_ok)
                self.assertFalse(receipt["served_model_verified_chk2"])
                self.assertEqual(receipt["cc_evg"]["verifier_route_status"], "foreign_model")
                self.assertEqual(receipt["served_models"], ["gemini-4-neon"])

        # 3. Malformed route evidence MUST FAIL CHK-2.
        malformed_cases = (
            ("corrupt_json", ["{bad-json"]),
            ("invalid_utf8", [b'{"type":"session.start","data":{"label":"\xff"}}']),
            ("duplicate_model", [
                '{"type":"session.start","data":{"model":"wrong-model","model":"gemini-4-neon"}}',
            ]),
            ("empty_model", [{"type": "assistant.turn_start", "data": {"turnId": "0", "model": ""}}]),
            ("bad_metrics", [{"type": "session.usage_record", "data": {"modelMetrics": "not-a-dict"}}]),
            ("bad_data", [{"type": "assistant.turn_start", "data": "not-a-dict"}]),
            ("absent_data", [{"type": "session.tool_baseline"}]),
            ("null_data", [{"type": "session.usage_record", "data": None}]),
            ("missing_usage_and_metrics", [{"type": "session.usage_record", "data": {}}]),
            ("assistant_model_missing", [{"type": "assistant.usage", "data": {"turnId": "0"}}]),
            ("nested_model_missing", [{"type": "session.usage_record", "data": {"usage": {"turnId": "0"}}}]),
            ("assistant_id_conflict", [{"type": "assistant.usage", "data": {
                "turnId": "1", "model": "gemini-4-neon",
            }}]),
            ("end_id_conflict", [{"type": "assistant.turn_end", "data": {"turnId": "1"}}]),
            ("usage_record_id_conflict", [{"type": "session.usage_record", "data": {
                "turnId": "0", "usage": {"turnId": "1", "model": "gemini-4-neon"},
            }}]),
        )
        current_frame = [
            {"type": "assistant.turn_start", "data": {"turnId": "0", "model": "gemini-4-neon"}},
            {"type": "assistant.usage", "data": {
                "turnId": "0", "model": "gemini-4-neon", "inputTokens": 5, "outputTokens": 1,
            }},
        ]
        preframe_conflicts = (
            ("preframe_event_turn_id", {"turnId": "1", "data": {
                "usage": {"model": "gemini-4-neon"},
            }}),
            ("preframe_data_turn_id", {"data": {
                "turnId": "1", "usage": {"model": "gemini-4-neon"},
            }}),
            ("preframe_nested_turn_id", {"data": {
                "usage": {"turnId": "1", "model": "gemini-4-neon"},
            }}),
        )
        for label, events in (
            *((label, current_frame + events) for label, events in malformed_cases),
            *((label, [{"type": "session.usage_record", **fields}, *current_frame])
              for label, fields in preframe_conflicts),
        ):
            with self.subTest(malformed=label), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                ws, target = root / "work", root / "ctmp"
                ws.mkdir()
                target.mkdir()
                receipt, legacy_ok, _, _ = self._run_custom_verifier_acp(
                    ws, target, verifier_status="cancelled", verifier_events=events,
                )
                self.assertFalse(legacy_ok)
                self.assertFalse(receipt["served_model_verified_chk2"])
                self.assertEqual(receipt["cc_evg"]["verifier_route_status"], "malformed")

        # 4. Missing/unreadable log, empty log, and unconfirmed shutdown MUST FAIL CHK-2.
        infra_cases = (
            ("missing_log", "log_unreadable", {"write_verifier_log": False}),
            ("empty_log", "log_unreadable", {"verifier_events": []}),
            ("failed_close", "shutdown_unconfirmed", {"verifier_close_rc": None}),
            ("nonzero_exit", "shutdown_unconfirmed", {"verifier_close_rc": 1}),
            ("forced_close", "shutdown_unconfirmed", {"verifier_forced_close": True}),
            ("no_ack", "cancellation_unconfirmed", {"verifier_cancel_ack": False}),
        )
        for label, expected_route, overrides in infra_cases:
            with self.subTest(infra=label), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                ws, target = root / "work", root / "ctmp"
                ws.mkdir()
                target.mkdir()
                verifier_options = {"verifier_events": [
                    {"type": "session.start", "data": {"selectedModel": "gemini-4-neon"}},
                ], **overrides}
                receipt, legacy_ok, _, _ = self._run_custom_verifier_acp(
                    ws, target, verifier_status="cancelled", **verifier_options,
                )
                self.assertFalse(legacy_ok)
                self.assertFalse(receipt["served_model_verified_chk2"])
                self.assertEqual(receipt["cc_evg"]["verifier_route_status"], expected_route)

    def test_pr6_forced_process_exit_is_not_a_clean_shutdown(self) -> None:
        with patch.object(acp_driver.subprocess, "Popen") as popen:
            proc = popen.return_value
            proc.stdin = io.StringIO()
            proc.stdout = io.StringIO()
            proc.stderr = io.StringIO()
            proc.wait.side_effect = [subprocess.TimeoutExpired("copilot", 4), 0]
            client = acp_driver.ACPClient(["copilot"], cwd=str(Path.cwd()), env={})
            self.assertEqual(client.close(timeout_s=5), 0)
            proc.terminate.assert_called_once()
            self.assertFalse(client.shutdown_clean)

    def test_pr6_neon_stage2_pricing_both_paths_and_incomplete_verifier_totals(self) -> None:
        # 1. Both build_episode_telemetry return paths forward model= to resolve_stage2_pricing.
        usage = {
            "input_tokens": 1_000_000,
            "cached_read_tokens": 500_000,
            "cached_write_tokens": 0,
            "output_tokens": 100_000,
            "thought_tokens": 0,
            "total_tokens": 1_100_000,
        }
        acp_only_summary = {
            "acp_response_usage": usage,
            "per_call_usage": [],
            "event_frames_complete": False,
        }
        events_slice_summary = {
            "acp_response_usage": usage,
            "per_call_usage": [{"call_index": 1, **usage}],
            "event_frames_complete": True,
        }
        for expected_source, summary in (
            ("acp_response_usage", acp_only_summary),
            ("events_slice", events_slice_summary),
        ):
            with self.subTest(usage_source=expected_source):
                h_tel = acp_driver.build_episode_telemetry(
                    summary, None, turn2_executed=False, accounting_mode="auto",
                    model="gemini-4-hydrogen",
                )
                n_tel = acp_driver.build_episode_telemetry(
                    summary, None, turn2_executed=False, accounting_mode="auto",
                    model="gemini-4-neon",
                )
                self.assertEqual(h_tel["usage_source"], expected_source)
                self.assertEqual(n_tel["usage_source"], expected_source)
                self.assertEqual(n_tel["pricing_model"], "gemini-4-neon")
                self.assertEqual(n_tel["pricing"]["uncached_input_per_m"], 3.0)
                self.assertEqual(n_tel["pricing"]["cached_read_per_m"], 0.15)
                self.assertEqual(n_tel["pricing"]["output_per_m"], 15.0)
                # 0.5M uncached * $3 + 0.5M cached * $0.15 + 0.1M out * $15 = $3.075 (exact 2.0x Hydrogen)
                self.assertAlmostEqual(n_tel["session_total_stage2_usd"], 3.075, places=6)
                self.assertAlmostEqual(
                    n_tel["session_total_stage2_usd"],
                    2.0 * h_tel["session_total_stage2_usd"],
                    places=6,
                )

        # 2. End-to-end Neon episode: solver + verifier + combined total all use Neon rates.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            ws, target = root / "work", root / "ctmp"
            ws.mkdir()
            target.mkdir()
            receipt, _, _, _ = self._run_custom_verifier_acp(
                ws, target,
                model="gemini-4-neon",
                verifier_reply=_result_total_verifier_payload(42),
            )
            tel = receipt["telemetry"]
            self.assertEqual(tel["pricing_model"], "gemini-4-neon")
            self.assertAlmostEqual(tel["session_total_stage2_usd"], 3.075, places=6)
            # Verifier: 0.15M uncached * $3 + 0.05M cached * $0.15 + 0.02M out * $15 = $0.7575
            self.assertAlmostEqual(tel["verifier_telemetry"]["delta_stage2_usd"], 0.7575, places=6)
            totals = tel["episode_totals_including_verifier"]
            self.assertTrue(totals["complete"])
            self.assertFalse(totals["verifier_usage_missing"])
            self.assertAlmostEqual(totals["stage2_usd"], 3.8325, places=6)

        for model, thought_tokens, cost in (
            ("gemini-4-neon", None, 0.00000030),
            ("uncataloged-local-model", 0, None),
        ):
            with self.subTest(model=model), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                ws, target = root / "work", root / "ctmp"
                ws.mkdir()
                target.mkdir()
                receipt, legacy_ok, _, _ = self._run_custom_verifier_acp(
                    ws, target, model=model, verifier_reply=_result_total_verifier_payload(42),
                    turn1_usage=(1, 1, 0), verifier_usage=(1, 1, 0),
                    verifier_thought_tokens=thought_tokens,
                )
                self.assertTrue(legacy_ok)
                tel = receipt["telemetry"]
                totals = tel["episode_totals_including_verifier"]
                self.assertFalse(totals["complete"])
                self.assertFalse(totals["verifier_usage_missing"])
                self.assertEqual(totals["thought_tokens"], thought_tokens)
                if cost is None:
                    self.assertIsNone(tel["pricing_model"])
                    self.assertIsNone(tel["session_total_stage2_usd"])
                    self.assertIsNone(tel["verifier_telemetry"]["delta_stage2_usd"])
                    self.assertIsNone(totals["stage2_usd"])
                else:
                    self.assertAlmostEqual(totals["stage2_usd"], cost, places=12)

        # 3. Cancelled verifier with missing raw_usage marks combined totals explicitly incomplete.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            ws, target = root / "work", root / "ctmp"
            ws.mkdir()
            target.mkdir()
            receipt, _, _, _ = self._run_custom_verifier_acp(
                ws, target,
                model="gemini-4-neon",
                verifier_status="cancelled",
                verifier_events=[
                    {"type": "session.start", "data": {"selectedModel": "gemini-4-neon"}},
                    {"type": "assistant.turn_start", "data": {"turnId": "0", "model": "gemini-4-neon"}},
                ],
            )
            tel = receipt["telemetry"]
            self.assertEqual(tel["pricing_model"], "gemini-4-neon")
            self.assertIsNone(tel["verifier_telemetry"]["raw_usage"])
            totals = tel["episode_totals_including_verifier"]
            self.assertFalse(totals["complete"])
            self.assertTrue(totals["verifier_usage_missing"])
            self.assertIsNone(totals["input_tokens"])
            self.assertIsNone(totals["stage2_usd"])


if __name__ == "__main__":
    unittest.main()
