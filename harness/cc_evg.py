"""Shared Cold-Context Executable Verification Gate (CC-EVG), pure Python 3.12 stdlib.

Provides an independent, fresh-eyes executable Python verifier wired into both
Stage-2 (``serve.py`` / ``harness/agent.py``) and ``tools/acp/``.

Hard invariants:
- Cold context ONLY: accepts solely the raw task instruction, a bounded
  deterministic workspace deliverable inventory, and bounded read-only excerpts
  of small text/structured files. Never accepts solver transcripts, CoT,
  messages, summaries, or tool history.
- Executable assertions ONLY: prose verdicts, malformed JSON, invalid Python,
  timeouts, runtime crashes, missing/unknown checklist IDs, or any workspace
  mutation during verification fail closed to ``INCONCLUSIVE`` (0 repairs).
- Frozen post-repair re-check: repairs are evaluated by re-running the EXACT
  same frozen ``verification_script`` with strict monotonic reduction in failed
  assertions, zero assertion regressions, and optional D-EVG regression guard.
- Privacy-safe receipts: logs and receipts emit only status, reason, counts,
  positional references, and boolean flags — zero prompt text, zero transcripts,
  and zero deliverable file contents.
"""

from __future__ import annotations

import ast
from collections.abc import Mapping, Sequence
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any

try:
    from harness import snapshot
except ImportError:  # standalone container helper alongside sibling modules
    import snapshot  # type: ignore[no-redef]

MAX_CHECKLIST_ITEMS = 25
MAX_SCRIPT_CHARS = 32_768
MAX_INVENTORY_ENTRIES = 200
MAX_EXCERPT_FILE_BYTES = 16_384
MAX_EXCERPT_BYTES_PER_FILE = 4_000
MAX_TOTAL_EXCERPT_BYTES = 24_000
MAX_EXCERPT_FILES = 16
DEFAULT_SCRIPT_TIMEOUT_S = 30.0
SCRIPT_CLEANUP_S = 10.0
MAX_SCRIPT_STDOUT_BYTES = 256 * 1024
MAX_SCRIPT_STDERR_BYTES = 32 * 1024
MAX_FAILED_ASSERTIONS = 25
MAX_DETAIL_CHARS = 400
MAX_REQUIREMENT_CHARS = 300

TEXT_EXCERPT_EXTS = frozenset({
    ".txt", ".md", ".json", ".csv", ".tsv", ".yaml", ".yml",
    ".xml", ".html", ".py", ".sh", ".ini", ".cfg", ".toml",
    ".tex", ".log", ".dat", ".out", ".in",
})

_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_FENCED_JSON_RE = re.compile(
    r"^```json[ \t]*\r?\n(.*?)\r?\n```[ \t]*$",
    re.DOTALL | re.IGNORECASE,
)

_SENSITIVE_ENV_TOKENS = (
    "TOKEN", "KEY", "SECRET", "PASS", "AUTH", "CREDENTIAL", "COOKIE",
    "SESSION", "COPILOT", "GITHUB", "OPENAI", "ANTHROPIC", "GOOGLE",
    "GEMINI", "AZURE", "VERTEX", "HUGGING", "HF_", "AWS_", "HERDR_",
)
_SAFE_ENV_KEYS = (
    "PATH", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR", "TMP", "TEMP", "HOME",
    "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "NUMBER_OF_PROCESSORS",
)

_COLD_SYSTEM_PROMPT = (
    "You are an independent cold-context executable verifier for physical "
    "engineering deliverables.\n"
    "You receive ONLY the raw task instruction, the final workspace deliverable "
    "inventory, and strictly bounded read-only excerpts of small text/structured "
    "files.\n"
    "Your job is to derive a concise checklist of concrete, objective, "
    "machine-checkable requirements from the task instruction and write ONE "
    "standalone Python 3.12 script that checks those requirements strictly "
    "read-only against the workspace files.\n\n"
    "STRICT OUTPUT CONTRACT:\n"
    "- Return STRICT JSON ONLY: a single JSON object (optionally inside one "
    "```json ... ``` block) with NO prose before or after.\n"
    "- Required JSON schema:\n"
    '  {"checklist": [{"id": "<short_slug>", "requirement": "<concise requirement>"}], '
    '"verification_script": "<standalone Python 3.12 script>"}\n'
    f"- checklist: 1 to {MAX_CHECKLIST_ITEMS} items. Each id must match "
    "^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$ and be unique.\n"
    f"- verification_script: <= {MAX_SCRIPT_CHARS} characters of valid Python 3.12.\n"
    "- The script MUST be strictly read-only: NEVER create, modify, rename, "
    "chmod, or delete any file or directory in the workspace.\n"
    "- The script MUST print a single JSON object to stdout:\n"
    '  {"results": [{"id": "<checklist_id>", "passed": true|false, '
    '"code": "<short_code>", "detail": "<short factual detail>"}]}\n'
    "- Every checklist id MUST appear exactly once in results.\n"
    "- Do NOT invent requirements absent from the task instruction; only fail "
    "an assertion when objective evidence proves a requirement is violated."
)


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"non-finite JSON constant rejected: {token}")


def _unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _clean_single_line(text: str, limit: int) -> str:
    collapsed = " ".join(text.replace("\x00", "").split())
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: max(0, limit - 3)] + "..."


def _sanitize_id(raw: Any) -> str | None:
    return raw if isinstance(raw, str) and _SLUG_RE.fullmatch(raw) else None


def extract_safe_text_excerpt(
    raw_bytes: bytes,
    *,
    max_bytes: int = MAX_EXCERPT_BYTES_PER_FILE,
) -> str | None:
    """Returns a bounded UTF-8 text excerpt or None for binary/opaque content."""
    if max_bytes <= 0 or not raw_bytes or b"\x00" in raw_bytes:
        return None
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return None
    if not text.strip():
        return None
    non_printable = sum(
        1 for ch in text if ord(ch) < 32 and ch not in ("\n", "\r", "\t")
    )
    if non_printable > max(2, len(text) // 10):
        return None
    normalized = text.replace("\r\n", "\n").replace("\r", "\n").encode("utf-8")
    if len(normalized) <= max_bytes:
        return normalized.decode("utf-8")
    marker = b"\n...[truncated]"
    if len(marker) >= max_bytes:
        marker = b""
    prefix = normalized[:max_bytes - len(marker)].decode("utf-8", errors="ignore")
    return prefix + marker.decode("ascii") if prefix.strip() else None


def collect_cold_workspace_context(
    roots: Sequence[str | Path],
    *,
    max_entries: int = MAX_INVENTORY_ENTRIES,
    max_excerpt_files: int = MAX_EXCERPT_FILES,
    max_file_bytes: int = MAX_EXCERPT_FILE_BYTES,
    max_excerpt_bytes_per_file: int = MAX_EXCERPT_BYTES_PER_FILE,
    max_total_excerpt_bytes: int = MAX_TOTAL_EXCERPT_BYTES,
) -> dict[str, Any]:
    """Collects deterministic, symlink-safe inventory and bounded text excerpts."""
    if __package__:
        from harness import d_evg, pre_exit_gate
    else:
        import d_evg
        import pre_exit_gate

    try:
        allowed = snapshot._normalize_roots(roots)
        if not allowed:
            return {
                "ok": False,
                "error": "cold_context_unavailable",
                "roots": [],
                "inventory": [],
                "excerpts": {},
            }
        root_strs = [str(root) for root in allowed]
        inventory: list[dict[str, Any]] = []
        file_paths: list[tuple[str, Path, int, str]] = []

        for root in allowed:
            records = snapshot._walk_inventory(root)
            for rel, (kind, version) in records.items():
                if rel == "." or kind != "file":
                    continue
                leaf = root / Path(rel)
                full_str = str(leaf)
                if (
                    pre_exit_gate._is_scratch(full_str)
                    or not d_evg.workspace_path_visible(full_str, root_strs)
                ):
                    continue
                size_bytes = int(version[0])
                ext = leaf.suffix.lower()
                file_paths.append((full_str, leaf, size_bytes, ext))

        file_paths.sort(key=lambda item: item[0])
        for full_str, leaf, size_bytes, ext in file_paths[:max_entries]:
            matched_root = next(r for r in allowed if r in leaf.parents)
            relpath = leaf.relative_to(matched_root).as_posix()
            inventory.append({
                "path": full_str,
                "relpath": relpath,
                "size_bytes": size_bytes,
                "ext": ext,
            })

        excerpts: dict[str, str] = {}
        remaining_bytes = max_total_excerpt_bytes
        for full_str, leaf, size_bytes, ext in file_paths[:max_entries]:
            if len(excerpts) >= max_excerpt_files or remaining_bytes <= 0:
                break
            if ext not in TEXT_EXCERPT_EXTS or size_bytes <= 0 or size_bytes > max_file_bytes:
                continue
            try:
                raw, _ = snapshot._capture_regular(leaf, max_file_bytes)
            except (OSError, ValueError):
                continue
            per_file_cap = min(max_excerpt_bytes_per_file, remaining_bytes)
            excerpt = extract_safe_text_excerpt(raw, max_bytes=per_file_cap)
            if excerpt is not None:
                excerpts[full_str] = excerpt
                remaining_bytes -= len(excerpt.encode("utf-8"))

        return {
            "ok": True,
            "error": None,
            "roots": root_strs,
            "inventory": inventory,
            "excerpts": excerpts,
        }
    except (OSError, ValueError):
        return {
            "ok": False,
            "error": "cold_context_unavailable",
            "roots": [],
            "inventory": [],
            "excerpts": {},
        }


def _normalize_inventory(
    inventory: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    for item in inventory:
        if not isinstance(item, Mapping):
            continue
        path = item.get("path")
        if not isinstance(path, str) or not path.strip() or "\x00" in path:
            continue
        relpath = item.get("relpath")
        size_bytes = item.get("size_bytes")
        ext = item.get("ext")
        entry: dict[str, Any] = {
            "path": path,
            "relpath": relpath if isinstance(relpath, str) and relpath else path,
            "size_bytes": int(size_bytes) if type(size_bytes) is int and size_bytes >= 0 else 0,
            "ext": ext.strip().lower() if isinstance(ext, str) else os.path.splitext(path)[1].lower(),
        }
        normalized.append(entry)
    normalized.sort(key=lambda e: e["path"])
    return normalized[:MAX_INVENTORY_ENTRIES]


def _normalize_excerpts(
    excerpts: Mapping[str, str] | None,
) -> dict[str, str]:
    pairs: list[tuple[str, str]] = []
    if isinstance(excerpts, Mapping):
        for path, text in excerpts.items():
            if isinstance(path, str) and isinstance(text, str):
                pairs.append((path, text))

    pairs.sort(key=lambda item: item[0])
    bounded: dict[str, str] = {}
    remaining = MAX_TOTAL_EXCERPT_BYTES
    for path, text in pairs:
        if len(bounded) >= MAX_EXCERPT_FILES or remaining <= 0:
            break
        if not path or "\x00" in path:
            continue
        per_cap = min(MAX_EXCERPT_BYTES_PER_FILE, remaining)
        cleaned = extract_safe_text_excerpt(text.encode("utf-8"), max_bytes=per_cap)
        if cleaned is None:
            continue
        bounded[path] = cleaned
        remaining -= len(cleaned.encode("utf-8"))
    return bounded


def build_cold_verifier_messages(
    raw_instruction: str,
    inventory: Sequence[Mapping[str, Any]],
    excerpts: Mapping[str, str] | None = None,
) -> list[dict[str, str]]:
    """Builds strictly cold-context verifier messages (zero solver history/summary)."""
    if not isinstance(raw_instruction, str):
        raise TypeError("raw_instruction must be a string")
    norm_inventory = _normalize_inventory(inventory)
    norm_excerpts = _normalize_excerpts(excerpts)

    payload = {
        "task_instruction": raw_instruction,
        "workspace_inventory": norm_inventory,
        "readonly_excerpts": norm_excerpts,
    }
    user_content = (
        "Inspect the following cold-context task specification, workspace "
        "deliverable inventory, and bounded read-only file excerpts.\n"
        "Return ONLY the strict JSON object containing `checklist` and "
        "`verification_script`.\n\n"
        + json.dumps(payload, indent=2, ensure_ascii=False)
    )
    return [
        {"role": "system", "content": _COLD_SYSTEM_PROMPT},
        {"role": "user", "content": user_content},
    ]


def build_cold_verifier_prompt(
    raw_instruction: str,
    inventory: Sequence[Mapping[str, Any]],
    excerpts: Mapping[str, str] | None = None,
) -> str:
    """Composes a single-turn cold verifier prompt for fresh ACP sessions."""
    msgs = build_cold_verifier_messages(raw_instruction, inventory, excerpts)
    return (
        msgs[0]["content"]
        + "\n- Do NOT call any tools. Respond directly with ONLY the strict JSON object.\n\n"
        + msgs[1]["content"]
    )


def _inconclusive_parse(reason: str) -> dict[str, Any]:
    return {
        "status": "INCONCLUSIVE",
        "reason": reason,
        "checklist": [],
        "verification_script": None,
        "script_sha256": None,
    }


def parse_verifier_response(raw_text: Any) -> dict[str, Any]:
    """Strictly parses verifier output; fails closed to INCONCLUSIVE on any non-JSON/prose/invalid Python."""
    if not isinstance(raw_text, str) or not raw_text.strip():
        return _inconclusive_parse("empty_verifier_response")

    stripped = raw_text.strip()
    if stripped.startswith("{") and stripped.endswith("}"):
        json_text = stripped
    else:
        match = _FENCED_JSON_RE.match(stripped)
        if match is None:
            return _inconclusive_parse("malformed_or_prose_response")
        json_text = match.group(1).strip()
        if not (json_text.startswith("{") and json_text.endswith("}")):
            return _inconclusive_parse("malformed_or_prose_response")

    try:
        parsed = json.loads(json_text, object_pairs_hook=_unique_json_object,
                            parse_constant=_reject_json_constant)
    except (ValueError, RecursionError):
        return _inconclusive_parse("invalid_json")
    if not isinstance(parsed, dict):
        return _inconclusive_parse("invalid_json_root")

    raw_checklist = parsed.get("checklist")
    if (
        not isinstance(raw_checklist, list)
        or not raw_checklist
        or len(raw_checklist) > MAX_CHECKLIST_ITEMS
    ):
        return _inconclusive_parse("invalid_checklist")

    checklist: list[dict[str, str]] = []
    seen_ids: set[str] = set()
    for item in raw_checklist:
        if not isinstance(item, dict):
            return _inconclusive_parse("invalid_checklist")
        cid = _sanitize_id(item.get("id"))
        req = item.get("requirement")
        if cid is None or cid in seen_ids or not isinstance(req, str) or not req.strip():
            return _inconclusive_parse("invalid_checklist")
        seen_ids.add(cid)
        checklist.append({
            "id": cid,
            "requirement": _clean_single_line(req, MAX_REQUIREMENT_CHARS),
        })

    script = parsed.get("verification_script")
    if not isinstance(script, str) or not script.strip():
        return _inconclusive_parse("missing_verification_script")
    if "\x00" in script:
        return _inconclusive_parse("invalid_script_syntax")
    if len(script) > MAX_SCRIPT_CHARS:
        return _inconclusive_parse("script_too_large")
    try:
        tree = ast.parse(script, feature_version=(3, 12))
        digest = hashlib.sha256(script.encode("utf-8")).hexdigest()
    except (SyntaxError, ValueError, TypeError, RecursionError):
        return _inconclusive_parse("invalid_script_syntax")
    if not tree.body:
        return _inconclusive_parse("invalid_script_syntax")

    return {
        "status": "READY",
        "reason": "ok",
        "checklist": checklist,
        "verification_script": script,
        "script_sha256": digest,
    }


def sanitized_script_env(
    base_env: Mapping[str, str] | None = None,
    *,
    temp_dir: str | None = None,
) -> dict[str, str]:
    """Returns a credential-stripped subprocess environment for read-only verification."""
    source = os.environ if base_env is None else base_env
    env: dict[str, str] = {}
    for key in _SAFE_ENV_KEYS:
        val = source.get(key)
        if val is not None:
            env[key] = val
    # Defensive sweep against any sensitive substring even in whitelisted names.
    for key in list(env):
        upper = key.upper()
        if any(tok in upper for tok in _SENSITIVE_ENV_TOKENS):
            env.pop(key, None)
    if temp_dir is not None:
        env["HOME"] = temp_dir
        env["TMPDIR"] = temp_dir
        env["TMP"] = temp_dir
        env["TEMP"] = temp_dir
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONNOUSERSITE"] = "1"
    return env


def _scan_workspace(roots, *, capture=False, deadline=None):
    remaining = snapshot.MAX_SNAPSHOT_TOTAL_BYTES
    inventories, captured = {}, {}
    hashes = []
    for root in roots:
        snapshot._workspace_root_path(root)
        entries = snapshot._walk_inventory(root, include_git=True)
        inventories[root] = entries
        files = captured[root] = {}
        for rel, (kind, version) in entries.items():
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError("workspace capture deadline expired")
            if kind == "file":
                limit = min(remaining, snapshot.MAX_SNAPSHOT_FILE_BYTES)
                data, current = snapshot._capture_regular(root / rel, limit)
                if current != version:
                    raise ValueError("workspace changed during capture")
                remaining -= len(data)
                digest = hashlib.sha256(data).hexdigest()
                hashes.append((str(root), rel, digest))
                if capture:
                    files[rel] = (data, digest, version[-1])
            elif not snapshot._is_directory_record(kind) and not kind.startswith(("link:0:", "link:1:")):
                raise ValueError("unsupported workspace entry")
    if not inventories or any(
        snapshot._walk_inventory(root, include_git=True) != entries
        for root, entries in inventories.items()
    ):
        raise ValueError("workspace inventory changed during capture")
    generation = hashlib.sha256(json.dumps(
        ([(str(root), entries) for root, entries in inventories.items()], hashes),
        sort_keys=True,
    ).encode()).hexdigest()
    return generation, inventories, captured


def workspace_generation(roots: Sequence[str | Path]) -> str:
    return _scan_workspace(snapshot._normalize_roots(roots))[0]


def parse_script_results(
    stdout_text: str,
    checklist: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Parses structured JSON stdout from the executable verification script."""
    expected_ids: list[str] = []
    for item in checklist:
        cid = _sanitize_id(item.get("id")) if isinstance(item, Mapping) else None
        if cid is None or cid in expected_ids:
            return {
                "status": "INCONCLUSIVE",
                "reason": "invalid_checklist",
                "results": [],
                "passed_assertions": [],
                "failed_assertions": [],
                "passed_count": 0,
                "failed_count": 0,
            }
        expected_ids.append(cid)
    if not expected_ids or len(expected_ids) > MAX_CHECKLIST_ITEMS:
        return {
            "status": "INCONCLUSIVE",
            "reason": "invalid_checklist",
            "results": [],
            "passed_assertions": [],
            "failed_assertions": [],
            "passed_count": 0,
            "failed_count": 0,
        }

    stripped = (stdout_text or "").strip()
    if not stripped:
        return {
            "status": "INCONCLUSIVE",
            "reason": "empty_script_output",
            "results": [],
            "passed_assertions": [],
            "failed_assertions": [],
            "passed_count": 0,
            "failed_count": 0,
        }
    try:
        parsed = json.loads(stripped, object_pairs_hook=_unique_json_object,
                            parse_constant=_reject_json_constant)
    except (ValueError, RecursionError):
        return {
            "status": "INCONCLUSIVE",
            "reason": "malformed_script_output",
            "results": [],
            "passed_assertions": [],
            "failed_assertions": [],
            "passed_count": 0,
            "failed_count": 0,
        }
    if not isinstance(parsed, dict) or not isinstance(parsed.get("results"), list):
        return {
            "status": "INCONCLUSIVE",
            "reason": "malformed_script_output",
            "results": [],
            "passed_assertions": [],
            "failed_assertions": [],
            "passed_count": 0,
            "failed_count": 0,
        }

    expected_set = set(expected_ids)
    by_id: dict[str, dict[str, Any]] = {}
    for row in parsed["results"]:
        if not isinstance(row, dict):
            return {
                "status": "INCONCLUSIVE",
                "reason": "malformed_script_output",
                "results": [],
                "passed_assertions": [],
                "failed_assertions": [],
                "passed_count": 0,
                "failed_count": 0,
            }
        cid = _sanitize_id(row.get("id"))
        passed = row.get("passed")
        if cid is None or cid not in expected_set or cid in by_id or type(passed) is not bool:
            return {
                "status": "INCONCLUSIVE",
                "reason": "invalid_result_ids",
                "results": [],
                "passed_assertions": [],
                "failed_assertions": [],
                "passed_count": 0,
                "failed_count": 0,
            }
        code = row.get("code")
        raw_detail = row.get("detail")
        if not isinstance(code, str) or not _SLUG_RE.fullmatch(code) or not isinstance(raw_detail, str):
            return {
                "status": "INCONCLUSIVE",
                "reason": "malformed_script_output",
                "results": [],
                "passed_assertions": [],
                "failed_assertions": [],
                "passed_count": 0,
                "failed_count": 0,
            }
        by_id[cid] = {
            "id": cid,
            "passed": passed,
            "code": code,
            "detail": _clean_single_line(raw_detail, MAX_DETAIL_CHARS),
        }

    if set(by_id) != expected_set:
        return {
            "status": "INCONCLUSIVE",
            "reason": "missing_checklist_results",
            "results": [],
            "passed_assertions": [],
            "failed_assertions": [],
            "passed_count": 0,
            "failed_count": 0,
        }

    ordered = [by_id[cid] for cid in expected_ids]
    passed_list = [r for r in ordered if r["passed"]]
    failed_list = [r for r in ordered if not r["passed"]]
    status, reason = ("FAIL", "assertions_failed") if failed_list else ("PASS", "all_assertions_passed")
    return {
        "status": status,
        "reason": reason,
        "results": ordered,
        "passed_assertions": passed_list,
        "failed_assertions": failed_list[:MAX_FAILED_ASSERTIONS],
        "passed_count": len(passed_list),
        "failed_count": len(failed_list),
    }


def evaluate_script_execution(
    *,
    checklist: Sequence[Mapping[str, Any]],
    script_sha256: str | None,
    timed_out: bool,
    exit_code: int | None,
    stdout_text: str,
    stdout_truncated: bool,
    workspace_mutated: bool,
    failure_reason: str | None = None,
) -> dict[str, Any]:
    """Fail-closed evaluator shared by local and Stage-2 container script runners."""
    checklist_count = len(checklist)

    def _inconclusive(reason: str) -> dict[str, Any]:
        return {
            "status": "INCONCLUSIVE",
            "reason": reason,
            "checklist_count": checklist_count,
            "results": [],
            "passed_assertions": [],
            "failed_assertions": [],
            "passed_count": 0,
            "failed_count": 0,
            "workspace_mutated": bool(workspace_mutated),
            "exit_code": exit_code,
            "script_sha256": script_sha256,
        }

    if failure_reason is not None:
        return _inconclusive(failure_reason)
    if workspace_mutated:
        return _inconclusive("workspace_mutated_by_verifier")
    if timed_out:
        return _inconclusive("script_timeout")
    if stdout_truncated:
        return _inconclusive("script_stdout_truncated")
    if exit_code is None:
        return _inconclusive("script_execution_failed")

    if exit_code != 0:
        return _inconclusive("script_runtime_error")

    parsed = parse_script_results(stdout_text, checklist)
    return {
        **parsed,
        "checklist_count": checklist_count,
        "workspace_mutated": False,
        "exit_code": exit_code,
        "script_sha256": script_sha256,
    }


def _read_stream_bounded(stream: Any, limit: int, out: list[Any]) -> None:
    buf = bytearray()
    truncated = False
    try:
        while True:
            chunk = stream.read(8192)
            if not chunk:
                break
            if len(buf) < limit:
                take = min(len(chunk), limit - len(buf))
                buf.extend(chunk[:take])
                if take < len(chunk):
                    truncated = True
            else:
                truncated = True
    finally:
        try:
            stream.close()
        except OSError:
            pass
    out.append(bytes(buf))
    out.append(truncated)


def _attach_windows_job(proc):
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    kernel.CreateJobObjectW.restype = wintypes.HANDLE
    kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    job = kernel.CreateJobObjectW(None, None)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    if not kernel.AssignProcessToJobObject(job, proc._handle):
        error = ctypes.WinError(ctypes.get_last_error())
        kernel.CloseHandle(job)
        raise error

    def terminate():
        try:
            if not kernel.TerminateJobObject(job, 1):
                raise ctypes.WinError(ctypes.get_last_error())
        finally:
            kernel.CloseHandle(job)

    return terminate


def _execute_script(py, script_path, cwd, env, timeout_s):
    windows = os.name == "nt"
    args = [py, "-I", "-B", "-X", "utf8"]
    if windows:
        args += ["-c", "import runpy,sys; go=sys.stdin.buffer.read(1); "
                 "sys.argv.pop(0); go == b'1' and runpy.run_path(sys.argv[0],run_name='__main__')"]
    proc = subprocess.Popen(
        [*args, str(script_path)], cwd=cwd, env=env,
        stdin=subprocess.PIPE if windows else subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=not windows,
    )
    out, err = [], []
    readers = [
        threading.Thread(target=_read_stream_bounded, args=(stream, limit, box), daemon=True)
        for stream, limit, box in (
            (proc.stdout, MAX_SCRIPT_STDOUT_BYTES, out),
            (proc.stderr, MAX_SCRIPT_STDERR_BYTES, err),
        )
    ]
    terminate_job = None
    exit_code, timed_out = None, False
    try:
        for reader in readers:
            reader.start()
        if windows:
            terminate_job = _attach_windows_job(proc)
            proc.stdin.write(b"1")
            proc.stdin.close()
        exit_code = proc.wait(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        timed_out = True
    finally:
        if windows:
            if terminate_job is not None:
                terminate_job()
            elif proc.poll() is None:
                proc.kill()
            if not proc.stdin.closed:
                proc.stdin.close()
        else:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        proc.wait(timeout=2)
        for reader in readers:
            if reader.ident is not None:
                reader.join(timeout=1)
        if any(reader.is_alive() for reader in readers):
            raise OSError("verifier output streams did not close")
    return exit_code, timed_out, out[0], out[1]


def run_verification_script(
    script: str,
    checklist: Sequence[Mapping[str, Any]],
    roots: Sequence[str | Path],
    *,
    workdir: str | Path | None = None,
    timeout_s: float | None = None,
    deadline: float | None = None,
    python_executable: str | None = None,
) -> dict[str, Any]:
    """Executes the frozen verification script read-only in a clean bounded subprocess."""
    script_sha = None
    exit_code, timed_out, stdout, truncated, mutated = None, False, "", False, False

    def result(failure_reason=None):
        return evaluate_script_execution(
            checklist=checklist, script_sha256=script_sha, timed_out=timed_out,
            exit_code=exit_code, stdout_text=stdout, stdout_truncated=truncated,
            workspace_mutated=mutated, failure_reason=failure_reason,
        )

    try:
        if len(script) > MAX_SCRIPT_CHARS or not ast.parse(script, feature_version=(3, 12)).body:
            raise ValueError("empty script")
        script_sha = hashlib.sha256(script.encode("utf-8")).hexdigest()
    except (SyntaxError, ValueError, TypeError, RecursionError):
        return result("invalid_script_syntax")
    try:
        allowed = snapshot._normalize_roots(roots)
        generation, inventories, captured = _scan_workspace(allowed, capture=True, deadline=deadline)
        cwd = Path(os.path.abspath(workdir)) if workdir is not None else allowed[0]
        snapshot._check_parents(cwd)
        if not any(cwd.is_relative_to(root) for root in allowed) or snapshot._entry_kind(cwd) != "directory":
            raise ValueError("verifier cwd is outside the workspace snapshot")
    except TimeoutError:
        return result("script_timeout")
    except (OSError, ValueError):
        return result("workspace_snapshot_unavailable")

    timeout_s = DEFAULT_SCRIPT_TIMEOUT_S if timeout_s is None else timeout_s
    failure = None
    try:
        with tempfile.TemporaryDirectory(prefix="cc_evg_") as tmp_dir:
            script_path = Path(tmp_dir) / "verify_cc_evg.py"
            script_path.write_text(script, encoding="utf-8", newline="\n")
            if deadline is not None:
                timeout_s = min(timeout_s, deadline - time.monotonic())
            if timeout_s <= 0:
                timed_out = True
            else:
                exit_code, timed_out, raw_stdout, truncated = _execute_script(
                    python_executable or sys.executable, script_path, cwd,
                    sanitized_script_env(temp_dir=tmp_dir), timeout_s,
                )
                if exit_code == 0 and not timed_out and not truncated:
                    stdout = raw_stdout.decode("utf-8")
    except UnicodeDecodeError:
        failure = "malformed_script_output"
    except (OSError, subprocess.SubprocessError, IndexError):
        failure = "script_execution_failed"
    finally:
        try:
            mutated = _scan_workspace(allowed)[0] != generation
        except (OSError, ValueError):
            mutated = True
        if mutated:
            try:
                for root in allowed:
                    snapshot.restore_local_workspace(root, inventories[root], captured[root])
                for root, entries in inventories.items():
                    if {p: k for p, (k, _) in snapshot._walk_inventory(root, include_git=True).items()} != {
                        p: k for p, (k, _) in entries.items()
                    } or not all(
                        snapshot._regular_matches(root / p, sha, len(data), mode)
                        for p, (data, sha, mode) in captured[root].items()
                    ):
                        raise ValueError("workspace restore verification failed")
            except (OSError, ValueError):
                failure = "verifier_rollback_incomplete"
    verdict = result(failure)
    if verdict["status"] in ("PASS", "FAIL"):
        verdict["workspace_generation"] = generation
    return verdict


def d_evg_available(result: Mapping[str, Any] | None) -> bool:
    return bool(result) and not any(
        result.get(key) for key in ("gate_error", "skipped", "inspection_incomplete")
    )


def _is_sha256(value: Any) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value) is not None


def compare_cc_evg_repair(
    before: Mapping[str, Any],
    after: Mapping[str, Any],
    *,
    d_evg_before: Mapping[str, Any] | None = None,
    d_evg_after: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Strict monotonic comparator over pre- and post-repair runs of the SAME frozen script."""
    before_results = list(before.get("results") or [])
    after_results = list(after.get("results") or [])
    before_failed = int(before.get("failed_count", len(before.get("failed_assertions") or [])))
    after_failed = int(after.get("failed_count", len(after.get("failed_assertions") or [])))
    before_passed = int(before.get("passed_count", len(before.get("passed_assertions") or [])))
    after_passed = int(after.get("passed_count", len(after.get("passed_assertions") or [])))

    def _result(
        accepted: bool,
        reason: str,
        *,
        regressed: list[str] | None = None,
        d_evg_reason: str | None = None,
    ) -> dict[str, Any]:
        return {
            "accepted": accepted,
            "should_rollback": not accepted,
            "reason": reason,
            "before_failed_count": before_failed,
            "after_failed_count": after_failed,
            "before_passed_count": before_passed,
            "after_passed_count": after_passed,
            "regressed_assertions": regressed or [],
            "d_evg_reason": d_evg_reason,
        }

    if before.get("status") != "FAIL" or not before_results or before_failed <= 0:
        return _result(False, "invalid_before_state")

    before_sha = before.get("script_sha256")
    after_sha = after.get("script_sha256")
    if not _is_sha256(before_sha) or not _is_sha256(after_sha) or before_sha != after_sha:
        return _result(False, "script_hash_mismatch")

    if after.get("status") not in ("PASS", "FAIL"):
        return _result(False, "post_repair_inconclusive")

    before_ids = {r["id"] for r in before_results if isinstance(r, Mapping) and "id" in r}
    after_ids = {r["id"] for r in after_results if isinstance(r, Mapping) and "id" in r}
    if not before_ids or before_ids != after_ids:
        return _result(False, "checklist_mismatch")

    before_passed_ids = {r["id"] for r in before_results if r.get("passed") is True}
    after_failed_ids = {r["id"] for r in after_results if r.get("passed") is False}
    regressed = sorted(before_passed_ids & after_failed_ids)
    if regressed:
        return _result(False, "assertion_regression", regressed=regressed)

    if after_failed >= before_failed:
        return _result(False, "zero_progress")

    d_evg_reason: str | None = None
    if d_evg_before is not None or d_evg_after is not None:
        if (d_evg_before is None or d_evg_after is None
                or not d_evg_available(d_evg_before) or not d_evg_available(d_evg_after)):
            return _result(False, "d_evg_post_repair_error")
        if __package__:
            from harness import d_evg
        else:
            import d_evg
        d_verdict = d_evg.compare_repair_outcome(dict(d_evg_before), dict(d_evg_after))
        d_evg_reason = str(d_verdict["reason"])
        if not d_verdict["accepted"] and d_evg_reason != "zero_progress":
            return _result(False, f"d_evg_{d_evg_reason}", d_evg_reason=d_evg_reason)

    final_reason = (
        "all_assertions_passed" if after.get("status") == "PASS" else "strict_improvement"
    )
    return _result(True, final_reason, d_evg_reason=d_evg_reason)


def build_cc_evg_repair_prompt(
    failed_assertions: Sequence[Mapping[str, Any]],
) -> str:
    """Builds a concise, bounded surgical repair prompt listing ONLY failed assertions."""
    lines: list[str] = []
    for item in failed_assertions:
        if len(lines) >= MAX_FAILED_ASSERTIONS:
            break
        if not isinstance(item, Mapping):
            continue
        cid = _sanitize_id(item.get("id")) or "check"
        raw_code = item.get("code")
        code = raw_code if isinstance(raw_code, str) and _SLUG_RE.fullmatch(raw_code) else "ASSERTION_FAILED"
        raw_detail = item.get("detail")
        detail = (
            _clean_single_line(raw_detail, MAX_DETAIL_CHARS)
            if isinstance(raw_detail, str) and raw_detail.strip()
            else "executable assertion returned passed=false"
        )
        lines.append(f"- [{cid}] ({code}): {detail}")
    if not lines:
        lines.append("- [check] (ASSERTION_FAILED): executable assertion failed")
    bullets = "\n".join(lines)
    return (
        "Automated cold-context executable verification (CC-EVG) ran read-only "
        "Python assertions against your workspace deliverables and detected "
        "these concrete failures:\n"
        f"{bullets}\n\n"
        "Fix ONLY these listed failures and re-verify the affected deliverable(s). "
        "Do not alter, delete, or break already-passing deliverables or "
        "pre-existing input files. Then provide your concise final summary "
        "reply without calling a tool."
    )


_RECEIPT_REASONS = frozenset({
    "not_run", "repair_budget_exhausted", "repair_budget_unavailable",
    "cold_context_unavailable", "cold_session_unavailable", "verifier_timeout",
    "verifier_model_error", "verifier_incomplete_output", "verifier_model_unverified",
    "verifier_tool_call", "verifier_shutdown_unconfirmed", "verifier_status_error",
    "verifier_status_cancelled", "verifier_status_skipped",
    "empty_verifier_response", "malformed_or_prose_response", "invalid_json",
    "invalid_json_root", "invalid_checklist", "missing_verification_script",
    "invalid_script_syntax", "script_too_large", "empty_script_output",
    "malformed_script_output", "invalid_result_ids", "missing_checklist_results",
    "workspace_snapshot_unavailable", "workspace_mutated_by_verifier",
    "verifier_rollback_incomplete", "script_timeout", "script_stdout_truncated",
    "script_execution_failed", "script_runtime_error", "all_assertions_passed", "assertions_failed",
    "snapshot_unavailable", "d_evg_baseline_unavailable", "pre_existing_input_changed",
    "verdict_generation_mismatch", "repair_error", "post_validation_error",
    "acp_shutdown_unconfirmed", "turn1_model_unverified", "turn1_reply_changed",
    "turn2_status_cancelled", "turn2_status_error", "turn2_model_unverified",
    "cc_evg_shadow", "insufficient_time_left", "no_cc_evg_failures",
    "insufficient_verification_budget", "invalid_before_state", "script_hash_mismatch",
    "post_repair_inconclusive", "checklist_mismatch", "assertion_regression",
    "zero_progress", "strict_improvement", "d_evg_post_repair_error",
    "d_evg_post_repair_inspection_incomplete", "d_evg_missing_deliverables",
    "d_evg_emptied_deliverables", "d_evg_regression_on_clean_file",
    "d_evg_deliverable_integrity_regression", "d_evg_new_defects_introduced",
    "turn2_reply_missing", "turn_attribution_unverified",
})


def format_cc_evg_receipt(
    *,
    status: str,
    reason: str,
    checklist_count: int = 0,
    passed_count: int = 0,
    failed_count: int = 0,
    results: Sequence[Mapping[str, Any]] = (),
    shadow: bool = False,
    repair_attempted: bool = False,
    repair_skipped: bool = False,
    accepted: bool | None = None,
    rollback: bool = False,
    rollback_complete: bool | None = None,
    after_status: str | None = None,
    after_passed_count: int | None = None,
    after_failed_count: int | None = None,
    script_sha256: str | None = None,
) -> dict[str, Any]:
    """Formats a strictly privacy-safe CC-EVG receipt (zero prompt/transcript/file contents)."""
    safe_ids = [
        f"item_{i}" for i, item in enumerate(results[:MAX_CHECKLIST_ITEMS], 1)
        if item.get("passed") is False
    ]
    safe_reason = reason if isinstance(reason, str) and reason in _RECEIPT_REASONS else "unknown"
    safe_status = status if status in ("PASS", "FAIL", "INCONCLUSIVE", "SKIPPED") else "INCONCLUSIVE"
    safe_after_status = (
        after_status
        if after_status in ("PASS", "FAIL", "INCONCLUSIVE", None)
        else "INCONCLUSIVE"
    )
    safe_sha = script_sha256[:16] if script_sha256 is not None and _is_sha256(script_sha256) else None

    return {
        "status": safe_status,
        "reason": safe_reason,
        "checklist_count": int(checklist_count),
        "passed_count": int(passed_count),
        "failed_count": int(failed_count),
        "failed_assertion_ids": safe_ids,
        "failed_assertion_codes": ["ASSERTION_FAILED"] if safe_ids else [],
        "shadow": bool(shadow),
        "repair_attempted": bool(repair_attempted),
        "repair_skipped": bool(repair_skipped),
        "accepted": accepted if isinstance(accepted, bool) else None,
        "rollback": bool(rollback),
        "rollback_complete": rollback_complete if isinstance(rollback_complete, bool) else None,
        "after_status": safe_after_status,
        "after_passed_count": int(after_passed_count) if after_passed_count is not None else None,
        "after_failed_count": int(after_failed_count) if after_failed_count is not None else None,
        "script_sha256_prefix": safe_sha,
    }


def format_cc_evg_log_line(receipt: Mapping[str, Any]) -> str:
    """Renders a privacy-safe single-line log string from a CC-EVG receipt."""
    parts = [
        f"status={receipt.get('status', 'INCONCLUSIVE')}",
        f"reason={receipt.get('reason', 'unknown')}",
        f"checklist={receipt.get('checklist_count', 0)}",
        f"passed={receipt.get('passed_count', 0)}",
        f"failed={receipt.get('failed_count', 0)}",
        f"failed_ids={','.join(receipt.get('failed_assertion_ids') or ()) or 'none'}",
        f"codes={','.join(receipt.get('failed_assertion_codes') or ()) or 'none'}",
        f"shadow={str(bool(receipt.get('shadow'))).lower()}",
        f"repair_attempted={str(bool(receipt.get('repair_attempted'))).lower()}",
        f"repair_skipped={str(bool(receipt.get('repair_skipped'))).lower()}",
    ]
    if receipt.get("accepted") is not None:
        parts.append(f"accepted={str(bool(receipt['accepted'])).lower()}")
    if receipt.get("after_status") is not None:
        parts.append(f"after_status={receipt['after_status']}")
    if receipt.get("after_failed_count") is not None:
        parts.append(f"after_failed={receipt['after_failed_count']}")
    parts.append(f"rollback={str(bool(receipt.get('rollback'))).lower()}")
    if receipt.get("rollback_complete") is not None:
        parts.append(f"rollback_complete={str(bool(receipt['rollback_complete'])).lower()}")
    return "cc_evg: " + " ".join(parts)
