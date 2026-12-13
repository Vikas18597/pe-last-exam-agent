"""Shared stdlib-only primitives for v1 PLE Garage intake tools (v2.2.1)."""

from __future__ import annotations

import contextlib
import difflib
import hashlib
import json
import math
import os
import re
import tempfile
import time
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator, Sequence

SCHEMA_VERSION = "2.2.1"


class GarageError(Exception):
    """Structured fail-closed error carrying a stable protocol reason code."""

    def __init__(self, code: str, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.details = details or {}


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 Z format."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def utc_compact() -> str:
    """Return compact UTC timestamp suitable for IDs."""
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_text(text: str) -> str:
    return sha256_bytes(text.encode("utf-8"))


def sha256_file(path: str | Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for k, v in pairs:
        if k in obj:
            raise GarageError("INVALID_JSON_DUPLICATE_KEY", f"Duplicate JSON object key: {k!r}")
        obj[k] = v
    return obj


def _reject_non_finite_constant(val: str) -> Any:
    raise GarageError("INVALID_JSON_NON_FINITE", f"Non-finite JSON constant not allowed: {val}")


def strict_json_loads(raw: str | bytes) -> Any:
    """Parse JSON strictly: rejects duplicate keys and NaN/Infinity constants."""
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8")
    try:
        return json.loads(
            raw,
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=_reject_non_finite_constant,
        )
    except GarageError:
        raise
    except Exception as exc:
        raise GarageError("INVALID_JSON", f"Failed to parse JSON: {exc}") from exc


def strict_json_load_file(path: str | Path) -> Any:
    return strict_json_loads(Path(path).read_bytes())


def _format_jcs_number(val: int | float) -> str:
    """Serialize an integer or finite float using RFC 8785 / ES6 shortest representation."""
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, int):
        return str(val)
    if not math.isfinite(val):
        raise GarageError("INVALID_JSON_NON_FINITE", f"Non-finite float not allowed in JCS: {val!r}")
    if val == 0.0:
        return "0"
    if val.is_integer() and abs(val) < 1e21:
        return str(int(val))
    # Python 3 repr(float) uses shortest round-trip decimal representation.
    s = repr(val)
    if "e" in s or "E" in s:
        mantissa, exp_str = s.lower().split("e")
        exp = int(exp_str)
        if mantissa.endswith(".0"):
            mantissa = mantissa[:-2]
        sign = "+" if exp >= 0 else "-"
        return f"{mantissa}e{sign}{abs(exp)}"
    return s


def _encode_jcs_string(s: str) -> str:
    return json.dumps(s, ensure_ascii=False, separators=(",", ":"))


def _serialize_jcs(obj: Any) -> str:
    if obj is None:
        return "null"
    if isinstance(obj, bool):
        return "true" if obj else "false"
    if isinstance(obj, (int, float)):
        return _format_jcs_number(obj)
    if isinstance(obj, str):
        return _encode_jcs_string(obj)
    if isinstance(obj, (list, tuple)):
        return "[" + ",".join(_serialize_jcs(item) for item in obj) + "]"
    if isinstance(obj, dict):
        items = sorted(obj.items(), key=lambda kv: kv[0].encode("utf-16-be"))
        parts = []
        for k, v in items:
            if not isinstance(k, str):
                raise GarageError("INVALID_JSON_KEY", f"JSON keys must be strings, got {type(k).__name__}")
            parts.append(f"{_encode_jcs_string(k)}:{_serialize_jcs(v)}")
        return "{" + ",".join(parts) + "}"
    raise GarageError("UNSERIALIZABLE_TYPE", f"Cannot JCS-serialize type {type(obj).__name__}")


def canonical_json_str(obj: Any, exclude_keys: Iterable[str] = ()) -> str:
    """Serialize object to RFC 8785 canonical JSON string."""
    excl = set(exclude_keys)
    if excl and isinstance(obj, dict):
        obj = {k: v for k, v in obj.items() if k not in excl}
    return _serialize_jcs(obj)


def canonical_json_bytes(obj: Any, exclude_keys: Iterable[str] = ()) -> bytes:
    return canonical_json_str(obj, exclude_keys=exclude_keys).encode("utf-8")


def canonical_sha256(obj: Any, exclude_keys: Iterable[str] = ()) -> str:
    return sha256_bytes(canonical_json_bytes(obj, exclude_keys=exclude_keys))


def fsync_dir_best_effort(directory: str | Path) -> None:
    """Sync parent directory metadata on POSIX; best-effort no-op on Windows."""
    if os.name == "nt":
        return
    dir_fd = os.open(str(directory), os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def atomic_write_bytes(path: str | Path, data: bytes) -> str:
    """Write bytes via temp file + fsync + atomic replace + dir sync; returns SHA-256."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, target)
        fsync_dir_best_effort(target.parent)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise
    return sha256_bytes(data)


def atomic_write_json(path: str | Path, obj: Any, *, indent: int | None = 2) -> str:
    """Atomically write JSON (pretty or canonical) and return exact file-byte SHA-256."""
    if indent is None:
        raw = canonical_json_bytes(obj) + b"\n"
    else:
        raw = (json.dumps(obj, indent=indent, sort_keys=True, ensure_ascii=False, allow_nan=False) + "\n").encode(
            "utf-8"
        )
    return atomic_write_bytes(path, raw)


def atomic_publish_no_replace(staged_path: str | Path, dest_path: str | Path, expected_file_sha256: str) -> str:
    """Atomically publish a staged file without overwriting an existing mismatched file.

    Returns "PUBLISHED" or "IDEMPOTENT_MATCH".
    Raises GarageError("DESTINATION_HASH_MISMATCH", ...) without modifying dest_path if
    dest_path already exists with different bytes.
    """
    src = Path(staged_path)
    dst = Path(dest_path)
    if not src.exists():
        raise GarageError("STAGED_ARTIFACT_MISSING", f"Staged artifact not found: {src}")
    actual_staged_sha = sha256_file(src)
    if actual_staged_sha != expected_file_sha256:
        raise GarageError(
            "STAGED_ARTIFACT_HASH_MISMATCH",
            f"Staged artifact digest {actual_staged_sha} != expected {expected_file_sha256}",
        )
    dst.parent.mkdir(parents=True, exist_ok=True)

    # Write a fresh synced temp file in dst.parent, then hardlink (atomic no-clobber).
    data = src.read_bytes()
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dst.name}.", suffix=".pub", dir=str(dst.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        try:
            os.link(tmp_name, dst)
            fsync_dir_best_effort(dst.parent)
            return "PUBLISHED"
        except FileExistsError:
            existing_sha = sha256_file(dst)
            if existing_sha == expected_file_sha256:
                fsync_dir_best_effort(dst.parent)
                return "IDEMPOTENT_MATCH"
            raise GarageError(
                "DESTINATION_HASH_MISMATCH",
                f"Existing file {dst} has SHA-256 {existing_sha}, expected {expected_file_sha256}",
                details={"dest": str(dst), "actual_sha256": existing_sha, "expected_sha256": expected_file_sha256},
            )
    finally:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        handle = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong()
            if ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return exit_code.value == STILL_ACTIVE
            return False
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


class FileLock:
    """Single-machine exclusive lock file using O_CREAT | O_EXCL with stale-PID recovery."""

    def __init__(self, lock_path: str | Path, timeout_sec: float = 15.0, poll_sec: float = 0.05) -> None:
        self.lock_path = Path(lock_path)
        self.timeout_sec = timeout_sec
        self.poll_sec = poll_sec
        self._acquired = False

    def acquire(self) -> None:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + self.timeout_sec
        payload = json.dumps({"pid": os.getpid(), "acquired_utc": utc_now_iso()}).encode("utf-8")
        while True:
            try:
                fd = os.open(str(self.lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                try:
                    os.write(fd, payload)
                    os.fsync(fd)
                finally:
                    os.close(fd)
                self._acquired = True
                return
            except FileExistsError:
                # Check for stale lock owned by a dead local PID.
                try:
                    meta = json.loads(self.lock_path.read_text(encoding="utf-8"))
                    owner_pid = int(meta.get("pid", -1))
                    if owner_pid > 0 and owner_pid != os.getpid() and not _pid_is_alive(owner_pid):
                        with contextlib.suppress(OSError):
                            self.lock_path.unlink()
                        continue
                except Exception:
                    pass
                if time.monotonic() >= deadline:
                    raise GarageError("LOCK_TIMEOUT", f"Timed out acquiring lock: {self.lock_path}")
                time.sleep(self.poll_sec)

    def release(self) -> None:
        if self._acquired:
            with contextlib.suppress(OSError):
                self.lock_path.unlink()
            self._acquired = False

    def __enter__(self) -> "FileLock":
        self.acquire()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.release()


def read_jsonl(path: str | Path) -> list[dict[str, Any]]:
    """Read all JSON objects from a JSONL file (empty list if missing)."""
    p = Path(path)
    if not p.exists():
        return []
    rows: list[dict[str, Any]] = []
    with open(p, "r", encoding="utf-8") as fh:
        for line_no, raw_line in enumerate(fh, start=1):
            stripped = raw_line.strip()
            if not stripped:
                continue
            obj = strict_json_loads(stripped)
            if not isinstance(obj, dict):
                raise GarageError("INVALID_JSONL_ROW", f"{p}:{line_no} is not a JSON object")
            rows.append(obj)
    return rows


def append_jsonl_chained(
    path: str | Path,
    record: dict[str, Any],
    *,
    seq_field: str | None = "seq",
) -> dict[str, Any]:
    """Append a hash-chained canonical JSONL record with fsync and return the persisted record.

    Caller should hold the relevant FileLock when concurrent writers are possible.
    """
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    prev_hash = "0" * 64
    next_seq = 1
    if p.exists():
        raw_lines = [ln for ln in p.read_bytes().splitlines() if ln.strip()]
        if raw_lines:
            last_line = raw_lines[-1]
            prev_hash = sha256_bytes(last_line)
            last_obj = strict_json_loads(last_line)
            if seq_field and isinstance(last_obj, dict) and isinstance(last_obj.get(seq_field), int):
                next_seq = int(last_obj[seq_field]) + 1
            else:
                next_seq = len(raw_lines) + 1

    out = dict(record)
    if seq_field and seq_field not in out:
        out[seq_field] = next_seq
    out["prev_row_sha256"] = prev_hash
    line_bytes = canonical_json_bytes(out) + b"\n"
    with open(p, "ab") as fh:
        fh.write(line_bytes)
        fh.flush()
        os.fsync(fh.fileno())
    fsync_dir_best_effort(p.parent)
    return out


def verify_jsonl_chain(path: str | Path) -> tuple[bool, list[str]]:
    """Verify hash-chain continuity of a JSONL ledger file."""
    p = Path(path)
    if not p.exists():
        return True, []
    errors: list[str] = []
    expected_prev = "0" * 64
    for idx, raw_line in enumerate(p.read_bytes().splitlines(), start=1):
        if not raw_line.strip():
            continue
        try:
            obj = strict_json_loads(raw_line)
        except GarageError as exc:
            errors.append(f"line {idx}: {exc}")
            continue
        actual_prev = obj.get("prev_row_sha256")
        if actual_prev != expected_prev:
            errors.append(f"line {idx}: prev_row_sha256={actual_prev!r} != expected {expected_prev!r}")
        expected_prev = sha256_bytes(raw_line)
    return len(errors) == 0, errors


def normalize_payload_bytes(raw: bytes | str) -> bytes:
    """Normalize text per v2.2.1 §7.3 (NFKC, LF, strip trailing spaces, collapse spaces/tabs)."""
    text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
    text = unicodedata.normalize("NFKC", text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = []
    for line in text.split("\n"):
        collapsed = re.sub(r"[ \t]+", " ", line.rstrip(" \t"))
        lines.append(collapsed)
    return "\n".join(lines).encode("utf-8")


def unified_diff_text(base_text: str, cand_text: str, fromfile: str = "control", tofile: str = "candidate") -> str:
    base_lines = base_text.splitlines(keepends=True)
    cand_lines = cand_text.splitlines(keepends=True)
    return "".join(difflib.unified_diff(base_lines, cand_lines, fromfile=fromfile, tofile=tofile, n=0))


def diff_added_deleted_lines(base_text: str, cand_text: str) -> tuple[str, int]:
    """Return changed-line diff text (excluding headers) and exact UTF-8 churn bytes."""
    diff = unified_diff_text(base_text, cand_text)
    changed: list[str] = []
    churn_bytes = 0
    for line in diff.splitlines():
        if line.startswith(("---", "+++", "@@")):
            continue
        if line.startswith(("+", "-")):
            payload = line[1:]
            changed.append(line)
            churn_bytes += len(payload.encode("utf-8"))
    return "\n".join(changed), churn_bytes


_TOKEN_RE = re.compile(r"[a-z0-9]+")


def diff_tokens(diff_text: str) -> set[str]:
    """Extract lowercased alphanumeric tokens for CHK-10b Jaccard near-duplicate check."""
    norm = unicodedata.normalize("NFKC", diff_text).lower()
    return set(_TOKEN_RE.findall(norm))


def jaccard_similarity(tokens_a: set[str], tokens_b: set[str]) -> float:
    if not tokens_a and not tokens_b:
        return 1.0
    union = tokens_a | tokens_b
    if not union:
        return 0.0
    return len(tokens_a & tokens_b) / len(union)


def normalized_levenshtein(a: str, b: str) -> float:
    """Compute normalized Levenshtein edit distance in [0.0, 1.0]."""
    if a == b:
        return 0.0
    max_len = max(len(a), len(b))
    if max_len == 0:
        return 0.0
    if len(a) < len(b):
        a, b = b, a
    prev = list(range(len(b) + 1))
    for i, ch_a in enumerate(a, start=1):
        curr = [i] + [0] * len(b)
        for j, ch_b in enumerate(b, start=1):
            cost = 0 if ch_a == ch_b else 1
            curr[j] = min(prev[j] + 1, curr[j - 1] + 1, prev[j - 1] + cost)
        prev = curr
    return prev[-1] / max_len


def format_cell_id(cell: Sequence[str] | str) -> str:
    if isinstance(cell, str):
        return cell
    if len(cell) != 2:
        raise GarageError("INVALID_CELL", f"Cell must be [model_id, task_id], got {cell!r}")
    return f"{cell[0]}::{cell[1]}"


def parse_cell_id(cell: Sequence[str] | str) -> tuple[str, str]:
    if isinstance(cell, str):
        if "::" not in cell:
            raise GarageError("INVALID_CELL", f"Cell string must be 'model::task', got {cell!r}")
        model_id, task_id = cell.split("::", 1)
        return model_id, task_id
    if len(cell) != 2:
        raise GarageError("INVALID_CELL", f"Cell must be [model_id, task_id], got {cell!r}")
    return str(cell[0]), str(cell[1])


def median(values: Sequence[float]) -> float:
    if not values:
        raise GarageError("EMPTY_MEDIAN", "Cannot compute median of empty sequence")
    s = sorted(float(v) for v in values)
    n = len(s)
    mid = n // 2
    if n % 2 == 1:
        return s[mid]
    return 0.5 * (s[mid - 1] + s[mid])
