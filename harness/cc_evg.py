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
  sanitized IDs/codes, and boolean flags — zero prompt text, zero transcripts,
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
import subprocess
import sys
import tempfile
import threading
from typing import Any

try:
    from harness import d_evg
    from harness import pre_exit_gate
    from harness import snapshot
except ImportError:  # standalone container helper alongside sibling modules
    import d_evg  # type: ignore[no-redef]
    import pre_exit_gate  # type: ignore[no-redef]
    import snapshot  # type: ignore[no-redef]

MAX_CHECKLIST_ITEMS = 25
MAX_SCRIPT_CHARS = 32_768
MAX_INVENTORY_ENTRIES = 200
MAX_EXCERPT_FILE_BYTES = 16_384
MAX_EXCERPT_CHARS_PER_FILE = 4_000
MAX_TOTAL_EXCERPT_CHARS = 24_000
MAX_EXCERPT_FILES = 16
MAX_INSTRUCTION_CHARS = 48_000
DEFAULT_SCRIPT_TIMEOUT_S = 30.0
MAX_SCRIPT_STDOUT_BYTES = 256 * 1024
MAX_SCRIPT_STDERR_BYTES = 32 * 1024
MAX_FAILED_ASSERTIONS = 25
MAX_DETAIL_CHARS = 400
MAX_REQUIREMENT_CHARS = 300
MAX_CODE_CHARS = 64
MAX_ID_CHARS = 64

TEXT_EXCERPT_EXTS = frozenset({
    ".txt", ".md", ".json", ".csv", ".tsv", ".yaml", ".yml",
    ".xml", ".html", ".py", ".sh", ".ini", ".cfg", ".toml",
    ".tex", ".log", ".dat", ".out", ".in",
})

_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_CODE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_FENCED_JSON_RE = re.compile(
    r"^```(?:json)?[ \t]*\r?\n(.*?)\r?\n```[ \t]*$",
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


def _clean_single_line(text: str, limit: int) -> str:
    collapsed = " ".join(text.replace("\x00", "").split())
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: max(0, limit - 3)] + "..."


def _sanitize_code(raw: Any, default: str) -> str:
    if isinstance(raw, str):
        cleaned = raw.strip()
        if _CODE_RE.match(cleaned):
            return cleaned
    return default


def _sanitize_id(raw: Any) -> str | None:
    if isinstance(raw, str):
        cleaned = raw.strip()
        if _ID_RE.match(cleaned):
            return cleaned
    return None


def extract_safe_text_excerpt(
    raw_bytes: bytes,
    *,
    max_chars: int = MAX_EXCERPT_CHARS_PER_FILE,
) -> str | None:
    """Returns a bounded UTF-8 text excerpt or None for binary/opaque content."""
    if not raw_bytes or b"\x00" in raw_bytes:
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
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    if len(normalized) > max_chars:
        marker = "\n...[truncated]"
        keep = max(0, max_chars - len(marker))
        return normalized[:keep] + marker
    return normalized


def collect_cold_workspace_context(
    roots: Sequence[str | Path],
    *,
    max_entries: int = MAX_INVENTORY_ENTRIES,
    max_excerpt_files: int = MAX_EXCERPT_FILES,
    max_file_bytes: int = MAX_EXCERPT_FILE_BYTES,
    max_excerpt_chars_per_file: int = MAX_EXCERPT_CHARS_PER_FILE,
    max_total_excerpt_chars: int = MAX_TOTAL_EXCERPT_CHARS,
) -> dict[str, Any]:
    """Collects deterministic, symlink-safe inventory and bounded text excerpts."""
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
            matched_root = next(
                (r for r in allowed if r in leaf.parents),
                allowed[0],
            )
            relpath = leaf.relative_to(matched_root).as_posix()
            inventory.append({
                "path": full_str,
                "relpath": relpath,
                "size_bytes": size_bytes,
                "ext": ext,
            })

        excerpts: dict[str, str] = {}
        remaining_chars = max_total_excerpt_chars
        for full_str, leaf, size_bytes, ext in file_paths[:max_entries]:
            if len(excerpts) >= max_excerpt_files or remaining_chars <= 0:
                break
            if ext not in TEXT_EXCERPT_EXTS or size_bytes <= 0 or size_bytes > max_file_bytes:
                continue
            try:
                raw, _ = snapshot._capture_regular(leaf, max_file_bytes)
            except (OSError, ValueError):
                continue
            per_file_cap = min(max_excerpt_chars_per_file, remaining_chars)
            excerpt = extract_safe_text_excerpt(raw, max_chars=per_file_cap)
            if excerpt is not None:
                excerpts[full_str] = excerpt
                remaining_chars -= len(excerpt)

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
            "path": path.strip(),
            "relpath": relpath.strip() if isinstance(relpath, str) and relpath.strip() else path.strip(),
            "size_bytes": int(size_bytes) if type(size_bytes) is int and size_bytes >= 0 else 0,
            "ext": ext.strip().lower() if isinstance(ext, str) else os.path.splitext(path)[1].lower(),
        }
        normalized.append(entry)
    normalized.sort(key=lambda e: e["path"])
    return normalized[:MAX_INVENTORY_ENTRIES]


def _normalize_excerpts(
    excerpts: Mapping[str, str] | Sequence[Mapping[str, Any]] | None,
) -> dict[str, str]:
    pairs: list[tuple[str, str]] = []
    if isinstance(excerpts, Mapping):
        for path, text in excerpts.items():
            if isinstance(path, str) and isinstance(text, str):
                pairs.append((path.strip(), text))
    elif isinstance(excerpts, Sequence) and not isinstance(excerpts, (str, bytes)):
        for item in excerpts:
            if isinstance(item, Mapping):
                path = item.get("path")
                text = item.get("excerpt", item.get("content"))
                if isinstance(path, str) and isinstance(text, str):
                    pairs.append((path.strip(), text))

    pairs.sort(key=lambda item: item[0])
    bounded: dict[str, str] = {}
    remaining = MAX_TOTAL_EXCERPT_CHARS
    for path, text in pairs:
        if len(bounded) >= MAX_EXCERPT_FILES or remaining <= 0:
            break
        if not path or "\x00" in path or "\x00" in text:
            continue
        per_cap = min(MAX_EXCERPT_CHARS_PER_FILE, remaining)
        cleaned = text.replace("\r\n", "\n").replace("\r", "\n")
        if len(cleaned) > per_cap:
            marker = "\n...[truncated]"
            cleaned = cleaned[: max(0, per_cap - len(marker))] + marker
        if not cleaned.strip():
            continue
        bounded[path] = cleaned
        remaining -= len(cleaned)
    return bounded


def build_cold_verifier_messages(
    raw_instruction: str,
    inventory: Sequence[Mapping[str, Any]],
    excerpts: Mapping[str, str] | Sequence[Mapping[str, Any]] | None = None,
) -> list[dict[str, str]]:
    """Builds strictly cold-context verifier messages (zero solver history/summary)."""
    if not isinstance(raw_instruction, str):
        raise TypeError("raw_instruction must be a string")
    bounded_instruction = raw_instruction.replace("\x00", "")
    if len(bounded_instruction) > MAX_INSTRUCTION_CHARS:
        bounded_instruction = (
            bounded_instruction[: MAX_INSTRUCTION_CHARS - 16] + "\n...[truncated]"
        )
    norm_inventory = _normalize_inventory(inventory)
    norm_excerpts = _normalize_excerpts(excerpts)

    payload = {
        "task_instruction": bounded_instruction,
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
    excerpts: Mapping[str, str] | Sequence[Mapping[str, Any]] | None = None,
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
        parsed = json.loads(json_text, parse_constant=_reject_json_constant)
    except ValueError:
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
        tree = ast.parse(script)
    except (SyntaxError, ValueError, TypeError):
        return _inconclusive_parse("invalid_script_syntax")
    if not tree.body:
        return _inconclusive_parse("invalid_script_syntax")

    return {
        "status": "READY",
        "reason": "ok",
        "checklist": checklist,
        "verification_script": script,
        "script_sha256": hashlib.sha256(script.encode("utf-8")).hexdigest(),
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
        env["TMPDIR"] = temp_dir
        env["TMP"] = temp_dir
        env["TEMP"] = temp_dir
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONNOUSERSITE"] = "1"
    return env


def workspace_fingerprint(roots: Sequence[str | Path]) -> dict[str, Any] | None:
    """Computes symlink-safe workspace inventory + regular-file SHA-256 fingerprint."""
    try:
        allowed = snapshot._normalize_roots(roots)
        if not allowed:
            return None
        entries: dict[str, Any] = {}
        hashes: dict[str, str] = {}
        for root in allowed:
            root_key = str(root)
            inv = snapshot._walk_inventory(root)
            entries[root_key] = {
                rel: (kind, version)
                for rel, (kind, version) in inv.items()
            }
            for rel, (kind, version) in inv.items():
                if rel == "." or kind != "file":
                    continue
                size_bytes = version[0]
                if size_bytes <= snapshot.MAX_SNAPSHOT_FILE_BYTES:
                    sha, _ = snapshot._sha256_regular(root / Path(rel))
                    hashes[f"{root_key}::{rel}"] = sha
        return {"entries": entries, "hashes": hashes}
    except (OSError, ValueError):
        return None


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
    if not expected_ids:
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
        parsed = json.loads(stripped, parse_constant=_reject_json_constant)
    except ValueError:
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
        default_code = "PASS" if passed else "ASSERTION_FAILED"
        code = _sanitize_code(row.get("code"), default_code)
        raw_detail = row.get("detail")
        detail = (
            _clean_single_line(raw_detail, MAX_DETAIL_CHARS)
            if isinstance(raw_detail, str)
            else ""
        )
        by_id[cid] = {
            "id": cid,
            "passed": passed,
            "code": code,
            "detail": detail,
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
    if not failed_list and passed_list:
        status, reason = "PASS", "all_assertions_passed"
    elif failed_list:
        status, reason = "FAIL", "assertions_failed"
    else:
        status, reason = "INCONCLUSIVE", "empty_results"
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
    stderr_has_traceback: bool,
    workspace_mutated: bool,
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

    if workspace_mutated:
        return _inconclusive("workspace_mutated_by_verifier")
    if timed_out:
        return _inconclusive("script_timeout")
    if stdout_truncated:
        return _inconclusive("script_stdout_truncated")
    if exit_code is None:
        return _inconclusive("script_execution_failed")

    if exit_code != 0:
        if stderr_has_traceback:
            return _inconclusive("script_runtime_error")
        parsed = parse_script_results(stdout_text, checklist)
        if parsed["status"] != "FAIL":
            return _inconclusive("script_runtime_error")
        return {
            **parsed,
            "checklist_count": checklist_count,
            "workspace_mutated": False,
            "exit_code": exit_code,
            "script_sha256": script_sha256,
        }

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


def run_verification_script(
    script: str,
    checklist: Sequence[Mapping[str, Any]],
    roots: Sequence[str | Path],
    *,
    workdir: str | Path | None = None,
    timeout_s: float = DEFAULT_SCRIPT_TIMEOUT_S,
    python_executable: str | None = None,
) -> dict[str, Any]:
    """Executes the frozen verification script read-only in a clean bounded subprocess."""
    if not isinstance(script, str) or not script.strip() or "\x00" in script or len(script) > MAX_SCRIPT_CHARS:
        return evaluate_script_execution(
            checklist=checklist,
            script_sha256=None,
            timed_out=False,
            exit_code=None,
            stdout_text="",
            stdout_truncated=False,
            stderr_has_traceback=False,
            workspace_mutated=False,
        )
    try:
        tree = ast.parse(script)
        if not tree.body:
            raise ValueError("empty script")
    except (SyntaxError, ValueError, TypeError):
        return evaluate_script_execution(
            checklist=checklist,
            script_sha256=None,
            timed_out=False,
            exit_code=None,
            stdout_text="",
            stdout_truncated=False,
            stderr_has_traceback=False,
            workspace_mutated=False,
        )

    script_sha = hashlib.sha256(script.encode("utf-8")).hexdigest()
    before_fp = workspace_fingerprint(roots)
    if before_fp is None:
        return {
            "status": "INCONCLUSIVE",
            "reason": "workspace_fingerprint_failed",
            "checklist_count": len(checklist),
            "results": [],
            "passed_assertions": [],
            "failed_assertions": [],
            "passed_count": 0,
            "failed_count": 0,
            "workspace_mutated": False,
            "exit_code": None,
            "script_sha256": script_sha,
        }

    allowed = snapshot._normalize_roots(roots)
    cwd = str(workdir) if workdir is not None else str(allowed[0])
    py = python_executable or sys.executable
    timed_out = False
    exit_code: int | None = None
    stdout_bytes = b""
    stdout_truncated = False
    stderr_bytes = b""

    with tempfile.TemporaryDirectory(prefix="cc_evg_") as tmp_dir:
        tmp_path = Path(tmp_dir)
        script_path = tmp_path / "verify_cc_evg.py"
        isolated_tmp = tmp_path / "tmp"
        isolated_tmp.mkdir(mode=0o700, exist_ok=True)
        script_path.write_text(script, encoding="utf-8", newline="\n")

        env = sanitized_script_env(temp_dir=str(isolated_tmp))
        proc = subprocess.Popen(
            [py, "-I", "-B", str(script_path)],
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        stdout_box: list[Any] = []
        stderr_box: list[Any] = []
        t_out = threading.Thread(
            target=_read_stream_bounded,
            args=(proc.stdout, MAX_SCRIPT_STDOUT_BYTES, stdout_box),
            daemon=True,
        )
        t_err = threading.Thread(
            target=_read_stream_bounded,
            args=(proc.stderr, MAX_SCRIPT_STDERR_BYTES, stderr_box),
            daemon=True,
        )
        t_out.start()
        t_err.start()
        try:
            exit_code = proc.wait(timeout=max(0.1, float(timeout_s)))
        except subprocess.TimeoutExpired:
            timed_out = True
            proc.kill()
            try:
                proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                pass
        t_out.join(timeout=2.0)
        t_err.join(timeout=2.0)
        if len(stdout_box) >= 2:
            stdout_bytes, stdout_truncated = stdout_box[0], stdout_box[1]
        if len(stderr_box) >= 1:
            stderr_bytes = stderr_box[0]

    after_fp = workspace_fingerprint(roots)
    workspace_mutated = after_fp is None or after_fp != before_fp
    stderr_text = stderr_bytes.decode("utf-8", errors="replace")
    return evaluate_script_execution(
        checklist=checklist,
        script_sha256=script_sha,
        timed_out=timed_out,
        exit_code=exit_code,
        stdout_text=stdout_bytes.decode("utf-8", errors="replace"),
        stdout_truncated=stdout_truncated,
        stderr_has_traceback="Traceback (most recent call last):" in stderr_text,
        workspace_mutated=workspace_mutated,
    )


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
    if before_sha is not None and after_sha is not None and before_sha != after_sha:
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
        if (
            d_evg_before is None
            or d_evg_after is None
            or d_evg_before.get("gate_error")
            or d_evg_after.get("gate_error")
            or d_evg_before.get("skipped")
            or d_evg_after.get("skipped")
        ):
            return _result(False, "d_evg_post_repair_error")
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
        code = _sanitize_code(item.get("code"), "ASSERTION_FAILED")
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


def format_cc_evg_receipt(
    *,
    status: str,
    reason: str,
    checklist_count: int = 0,
    passed_count: int = 0,
    failed_count: int = 0,
    failed_assertions: Sequence[Mapping[str, Any]] = (),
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
    safe_ids: list[str] = []
    safe_codes: list[str] = []
    for item in failed_assertions:
        if len(safe_ids) >= MAX_FAILED_ASSERTIONS:
            break
        if not isinstance(item, Mapping):
            continue
        cid = _sanitize_id(item.get("id"))
        if cid is not None:
            safe_ids.append(cid)
        code = _sanitize_code(item.get("code"), "ASSERTION_FAILED")
        if code not in safe_codes:
            safe_codes.append(code)
    safe_codes.sort()

    safe_reason = _sanitize_code(reason, "unknown")
    safe_status = status if status in ("PASS", "FAIL", "INCONCLUSIVE", "SKIPPED") else "INCONCLUSIVE"
    safe_after_status = (
        after_status
        if after_status in ("PASS", "FAIL", "INCONCLUSIVE", None)
        else "INCONCLUSIVE"
    )
    safe_sha = (
        script_sha256[:16]
        if isinstance(script_sha256, str) and len(script_sha256) >= 16
        else None
    )

    return {
        "status": safe_status,
        "reason": safe_reason,
        "checklist_count": int(checklist_count),
        "passed_count": int(passed_count),
        "failed_count": int(failed_count),
        "failed_assertion_ids": safe_ids,
        "failed_assertion_codes": safe_codes,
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
