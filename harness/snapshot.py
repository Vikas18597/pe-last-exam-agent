"""Deterministic, symlink-safe, root-bounded deliverable snapshot and rollback.

Pure Python 3.12 stdlib module providing:
- Filesystem API (``capture_snapshot`` / ``restore_snapshot``) for local tests,
  container scripts, and ACP workflows.
- Protocol/Session API (``snapshot_via_session`` / ``rollback_via_session``) for
  Stage-2 ``serve.py`` / ``harness/agent.py`` over ``taskbridge.Session``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
import hashlib
import inspect
import json
import os
from pathlib import Path, PurePosixPath
import posixpath
import re
import shlex
import shutil
import stat
import tempfile
from typing import Any

SNAPSHOT_SCHEMA_VERSION = "devg-snapshot-1.0.0"

MAX_SNAPSHOT_FILE_BYTES = 64 * 1024 * 1024
MAX_SNAPSHOT_TOTAL_BYTES = 128 * 1024 * 1024
MAX_SESSION_SNAPSHOT_FILE_BYTES = 10_000_000  # Matches protocol.MAX_READ_BYTES
MAX_SESSION_SNAPSHOT_TOTAL_BYTES = 64 * 1024 * 1024
HASH_CHUNK_BYTES = 65536
RELAY_MAX_ARG_BYTES = 100_000

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def _stat_kind(st: os.stat_result) -> str:
    if stat.S_ISLNK(st.st_mode):
        return "link"
    if getattr(st, "st_file_attributes", 0) & getattr(
        stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0
    ):
        return "junction" if stat.S_ISDIR(st.st_mode) else "link"
    if stat.S_ISDIR(st.st_mode):
        return "directory"
    return "file" if stat.S_ISREG(st.st_mode) else "special"


def _entry_kind(path: Path) -> str:
    return _stat_kind(path.lstat())


def _check_parents(path: Path) -> None:
    if ".." in path.parts or not path.is_absolute():
        raise ValueError("invalid absolute workspace path")
    for parent in reversed(path.parents):
        if _entry_kind(parent) != "directory":
            raise ValueError("workspace path has a non-directory parent")


def _check_regular(path: Path) -> os.stat_result:
    _check_parents(path)
    st = path.lstat()
    if _stat_kind(st) != "file":
        raise ValueError("workspace entry is not a regular file")
    return st


def _open_regular(path: Path):
    before = _check_regular(path)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    flags |= getattr(os, "O_NONBLOCK", 0)
    handle = os.fdopen(os.open(path, flags), "rb")
    current = os.fstat(handle.fileno())
    if not stat.S_ISREG(current.st_mode) or not os.path.samestat(before, current):
        handle.close()
        raise ValueError("workspace file changed during open")
    return handle


def _read_regular_bounded(path: Path, limit: int) -> bytes:
    with _open_regular(path) as handle:
        if os.fstat(handle.fileno()).st_size > limit:
            raise ValueError("file exceeds read bound")
        raw = handle.read(limit + 1)
        if len(raw) > limit:
            raise ValueError("file exceeds read bound")
        return raw


_PATH_SCRIPT = "import os, stat\nfrom pathlib import Path\n" + "\n".join(
    inspect.getsource(fn)
    for fn in (_stat_kind, _entry_kind, _check_parents, _check_regular, _open_regular)
)


def _is_within_root(root_real: str, candidate: str) -> bool:
    try:
        return os.path.commonpath([root_real, candidate]) == root_real
    except ValueError:
        return False


def _normalize_roots(roots: Sequence[str | Path]) -> list[Path]:
    canonical: list[Path] = []
    seen: set[str] = set()
    for raw in roots:
        if not raw:
            continue
        raw_path = Path(raw)
        if ".." in raw_path.parts:
            raise ValueError("workspace root contains traversal")
        p = Path(os.path.abspath(raw_path))
        try:
            _check_parents(p)
            kind = _entry_kind(p)
        except FileNotFoundError:
            continue
        if kind != "directory":
            raise ValueError(f"Root is not a regular directory: {raw}")
        key = str(p)
        if key not in seen:
            seen.add(key)
            canonical.append(p)
    canonical.sort(key=str)
    return canonical


def _validate_snapshot_dir(
    roots: Sequence[Path], snapshot_dir: str | Path
) -> Path:
    raw_str = str(snapshot_dir)
    if not raw_str or "\0" in raw_str:
        raise ValueError("Invalid snapshot_dir")
    location = Path(os.path.abspath(raw_str))
    snap_root = location
    for root in roots:
        if (
            snap_root == root
            or snap_root in root.parents
            or root in snap_root.parents
        ):
            raise ValueError(
                f"snapshot_dir {snap_root} must be outside root {root}"
            )
    _check_parents(snap_root)
    return snap_root


def _validate_relative_posix(relpath: Any) -> Path:
    if not isinstance(relpath, str) or not relpath or "\0" in relpath:
        raise ValueError(f"Invalid relative snapshot path: {relpath!r}")
    if os.name == "nt" and ("\\" in relpath or ":" in relpath):
        raise ValueError(f"Invalid relative snapshot path: {relpath!r}")
    parts = relpath.split("/")
    if any(not part or part in (".", "..") for part in parts):
        raise ValueError(f"Path traversal in snapshot path: {relpath!r}")
    return Path(*parts)


def _match_root_and_check_regular(
    roots: Sequence[Path], raw_path: str | Path
) -> tuple[Path, Path, Path]:
    """Resolves raw_path strictly inside one of roots without following symlinks."""
    path_str = str(raw_path)
    if not path_str or "\0" in path_str:
        raise ValueError(f"Invalid candidate path: {raw_path!r}")
    p = Path(path_str)
    if ".." in p.parts:
        raise ValueError(f"Path traversal rejected: {raw_path!r}")

    abs_str = os.path.abspath(path_str)
    matched_root: Path | None = None
    for root in roots:
        root_str = str(root)
        if abs_str != root_str and _is_within_root(root_str, abs_str):
            if matched_root is None or len(root_str) > len(str(matched_root)):
                matched_root = root
    if matched_root is None:
        raise ValueError(f"Path escapes allowed roots: {raw_path!r}")

    rel = Path(abs_str).relative_to(matched_root)
    if not rel.parts or any(part in ("", ".", "..") for part in rel.parts):
        raise ValueError(f"Invalid path inside root: {raw_path!r}")

    leaf = matched_root / rel
    _check_regular(leaf)
    return matched_root, rel, leaf


def _walk_inventory(root: Path) -> dict[str, str]:
    """Returns the workspace inventory (excluding .git) without following links."""
    records: dict[str, str] = {}
    stack: list[Path] = [root]
    while stack:
        current = stack.pop()
        _check_parents(current)
        if _entry_kind(current) != "directory":
            raise ValueError("workspace directory changed during inventory")
        for child in sorted(current.iterdir(), key=lambda p: p.name):
            if os.path.normcase(child.name) == ".git":
                continue
            kind = _entry_kind(child)
            rel = child.relative_to(root).as_posix()
            records[rel] = kind
            if kind == "directory":
                stack.append(child)
    return dict(sorted(records.items()))


def _copy_and_hash_regular(src: Path, dst: Path, max_bytes: int) -> tuple[str, int, int]:
    """Copies regular file bytes without following symlinks, returning (sha256, size, mode)."""
    before = src.lstat()
    if not stat.S_ISREG(before.st_mode):
        raise ValueError(f"Not a regular file: {src}")
    if before.st_size > max_bytes:
        raise ValueError(
            f"File exceeds per-file snapshot limit ({before.st_size} > {max_bytes}): {src}"
        )

    hasher = hashlib.sha256()
    copied = 0
    dst.parent.mkdir(parents=True, exist_ok=True)
    with _open_regular(src) as in_fh:
        cur = os.fstat(in_fh.fileno())
        if not os.path.samestat(before, cur):
            raise ValueError(f"File changed or replaced during snapshot: {src}")
        _check_parents(dst)
        with dst.open("xb") as out_fh:
            while chunk := in_fh.read(HASH_CHUNK_BYTES):
                copied += len(chunk)
                if copied > max_bytes:
                    raise ValueError(f"File exceeded snapshot limit during read: {src}")
                hasher.update(chunk)
                out_fh.write(chunk)
        final = os.fstat(in_fh.fileno())
        if (cur.st_size, cur.st_mtime_ns) != (copied, final.st_mtime_ns):
            raise ValueError(f"File changed during snapshot: {src}")
    return hasher.hexdigest(), copied, stat.S_IMODE(cur.st_mode)


def _sha256_regular(path: Path, limit: int = MAX_SNAPSHOT_FILE_BYTES) -> tuple[str, int]:
    hasher = hashlib.sha256()
    total = 0
    with _open_regular(path) as fh:
        if os.fstat(fh.fileno()).st_size > limit:
            raise ValueError("file exceeds verification limit")
        while True:
            chunk = fh.read(HASH_CHUNK_BYTES)
            if not chunk:
                break
            total += len(chunk)
            if total > limit:
                raise ValueError("file exceeds verification limit")
            hasher.update(chunk)
    return hasher.hexdigest(), total


def capture_snapshot(
    roots: Sequence[str | Path],
    candidate_paths: Sequence[str | Path],
    snapshot_dir: str | Path | None = None,
    *,
    max_file_bytes: int = MAX_SNAPSHOT_FILE_BYTES,
    max_total_bytes: int = MAX_SNAPSHOT_TOTAL_BYTES,
) -> dict[str, Any]:
    """Validates nominated deliverables and captures the entire regular-file inventory."""
    if max_file_bytes <= 0 or max_total_bytes <= 0:
        raise ValueError("Snapshot byte limits must be positive")
    canonical_roots = _normalize_roots(roots)
    if not canonical_roots:
        raise ValueError("At least one existing root directory is required")
    root_indices = {root: idx for idx, root in enumerate(canonical_roots)}
    pre_repair_inventory = {
        str(root): _walk_inventory(root) for root in canonical_roots
    }

    for raw_path in candidate_paths:
        root, rel, _ = _match_root_and_check_regular(canonical_roots, raw_path)
        if pre_repair_inventory[str(root)].get(rel.as_posix()) != "file":
            raise ValueError("candidate is outside the snapshot inventory")
    validated = sorted({
        _match_root_and_check_regular(canonical_roots, root / _validate_relative_posix(rel))
        for root in canonical_roots
        for rel, kind in pre_repair_inventory[str(root)].items()
        if kind == "file"
    })
    if snapshot_dir is None:
        parent = Path(tempfile.gettempdir()).resolve(strict=True)
        _validate_snapshot_dir(canonical_roots, parent / "ple_devg_snapshot")
        snap_root = Path(tempfile.mkdtemp(prefix="ple_devg_snap_", dir=parent))
    else:
        snap_root = _validate_snapshot_dir(canonical_roots, snapshot_dir)
        snap_root.mkdir(mode=0o700)
    identity = snap_root.lstat()
    try:
        files_dir = snap_root / "files"
        files_dir.mkdir()
        entries: list[dict[str, Any]] = []
        total_bytes = 0
        for matched_root, rel, leaf in validated:
            root_idx = root_indices[matched_root]
            blob_rel = f"r{root_idx}/{rel.as_posix()}"
            blob_dst = files_dir / f"r{root_idx}" / rel
            digest, size_bytes, mode = _copy_and_hash_regular(
                leaf, blob_dst, min(max_file_bytes, max_total_bytes - total_bytes)
            )
            total_bytes += size_bytes
            entries.append({
                "root": str(matched_root),
                "relpath": rel.as_posix(),
                "path": str(leaf),
                "blob_relpath": blob_rel,
                "size_bytes": size_bytes,
                "mode": mode,
                "sha256": digest,
            })
        manifest: dict[str, Any] = {
            "schema_version": SNAPSHOT_SCHEMA_VERSION,
            "snapshot_dir": str(snap_root),
            "roots": [str(r) for r in canonical_roots],
            "total_bytes": total_bytes,
            "pre_repair_inventory": pre_repair_inventory,
            "files": entries,
        }
        manifest_path = snap_root / "manifest.json"
        _check_parents(manifest_path)
        with manifest_path.open("x", encoding="utf-8") as file:
            file.write(json.dumps(manifest, indent=2, sort_keys=True) + "\n")
        return manifest
    except Exception:
        _check_parents(snap_root)
        if os.path.samestat(identity, snap_root.lstat()):
            shutil.rmtree(snap_root)
        raise


def restore_snapshot(
    manifest: dict[str, Any],
    roots: Sequence[str | Path],
    current_paths: Sequence[str | Path] | None = None,
) -> dict[str, Any]:
    """Restores exact pre-repair bytes, deletes new regular files, and verifies SHA-256."""
    if (
        not isinstance(manifest, dict)
        or manifest.get("schema_version") != SNAPSHOT_SCHEMA_VERSION
    ):
        raise ValueError("Invalid snapshot manifest schema")

    canonical_roots = _normalize_roots(roots)
    canonical_root_map = {str(r): r for r in canonical_roots}
    manifest_roots = manifest.get("roots")
    if (
        not isinstance(manifest_roots, list)
        or not manifest_roots
        or set(manifest_roots) != set(canonical_root_map.keys())
    ):
        raise ValueError("Snapshot roots do not match target roots")

    snap_dir_raw = manifest.get("snapshot_dir")
    if not isinstance(snap_dir_raw, str) or not snap_dir_raw:
        raise ValueError("Missing snapshot_dir in manifest")
    snap_root = _validate_snapshot_dir(canonical_roots, snap_dir_raw)
    files_dir = snap_root / "files"
    if _entry_kind(snap_root) != "directory" or _entry_kind(files_dir) != "directory":
        raise ValueError("Snapshot files directory is missing or invalid")

    pre_inv = manifest.get("pre_repair_inventory")
    raw_entries = manifest.get("files")
    if not isinstance(pre_inv, dict) or not isinstance(raw_entries, list):
        raise ValueError("Invalid snapshot manifest structure")

    # Verify all snapshot blobs before mutating any workspace file.
    verified_blobs: list[tuple[Path, Path, Path, str, int, int]] = []
    for item in raw_entries:
        if not isinstance(item, dict):
            raise ValueError("Invalid snapshot file entry")
        root_key = item.get("root")
        rel_str = item.get("relpath")
        blob_rel_str = item.get("blob_relpath")
        expected_sha = item.get("sha256")
        expected_size = item.get("size_bytes")
        mode = item.get("mode", 0o644)
        if (
            root_key not in canonical_root_map
            or not isinstance(expected_sha, str)
            or not _SHA256_RE.match(expected_sha)
            or type(expected_size) is not int
            or expected_size < 0
            or type(mode) is not int
        ):
            raise ValueError("Invalid snapshot file metadata")
        rel = _validate_relative_posix(rel_str)
        blob_rel = _validate_relative_posix(blob_rel_str)
        blob_path = files_dir / blob_rel
        # Ensure no symlink along blob path.
        cur = files_dir
        for part in blob_rel.parts[:-1]:
            cur = cur / part
            if _entry_kind(cur) != "directory":
                raise ValueError("Snapshot blob path traverses non-directory")
        actual_sha, actual_size = _sha256_regular(blob_path, expected_size)
        if actual_sha != expected_sha or actual_size != expected_size:
            raise ValueError(f"Snapshot blob integrity mismatch for {rel_str}")
        verified_blobs.append(
            (canonical_root_map[root_key], rel, blob_path, expected_sha, expected_size, mode)
        )

    failures: list[str] = []
    deleted_new_files: list[str] = []

    # Collect newly created files under allowed roots (walk + explicit current_paths).
    new_targets: list[tuple[Path, str, Path, str]] = []
    seen_deletes: set[str] = set()
    for root_str, root in sorted(canonical_root_map.items()):
        root_pre = pre_inv.get(root_str)
        if not isinstance(root_pre, dict):
            raise ValueError(f"Missing pre_repair_inventory for root {root_str}")
        now_inv = _walk_inventory(root)
        # Reverse order so files inside newly created directories unlink before dirs.
        for rel_str, kind in sorted(now_inv.items(), reverse=True):
            if rel_str not in root_pre or (root_pre[rel_str] == "directory" and kind != "directory"):
                rel = _validate_relative_posix(rel_str)
                target = root / rel
                key = str(target)
                if key not in seen_deletes:
                    seen_deletes.add(key)
                    new_targets.append((root, rel_str, target, kind))

    if current_paths:
        for raw_cp in current_paths:
            cp_str = str(raw_cp)
            if not cp_str or "\0" in cp_str or ".." in Path(cp_str).parts:
                failures.append(cp_str)
                continue
            abs_cp = os.path.abspath(cp_str)
            matched_root: Path | None = None
            for root in canonical_roots:
                rs = str(root)
                if abs_cp != rs and _is_within_root(rs, abs_cp):
                    if matched_root is None or len(rs) > len(str(matched_root)):
                        matched_root = root
            if matched_root is None:
                failures.append(cp_str)
                continue
            rel = Path(abs_cp).relative_to(matched_root)
            rel_str = rel.as_posix()
            root_pre = pre_inv.get(str(matched_root), {})
            if rel_str in root_pre or any(os.path.normcase(p) == ".git" for p in rel.parts):
                continue
            target = matched_root / rel
            key = str(target)
            if key not in seen_deletes:
                try:
                    _check_parents(target)
                    kind = _entry_kind(target)
                except FileNotFoundError:
                    continue
                except (OSError, ValueError):
                    failures.append(cp_str)
                    continue
                seen_deletes.add(key)
                new_targets.append((matched_root, rel_str, target, kind))

    for _root, _rel_str, target, kind in new_targets:
        try:
            _check_parents(target)
            if _entry_kind(target) in ("directory", "junction"):
                target.rmdir()
            else:
                target.unlink()
            if os.path.lexists(target):
                raise ValueError("workspace entry survived rollback")
            if kind != "directory":
                deleted_new_files.append(str(target))
        except (OSError, ValueError):
            failures.append(str(target))

    # Atomically restore every snapshotted regular file and verify post-restore SHA-256.
    restored_files: list[dict[str, Any]] = []
    for root, rel, blob_path, expected_sha, expected_size, mode in verified_blobs:
        dst = root / rel
        pending: Path | None = None
        actual_sha: str | None = None
        try:
            # Verify parent chain has no symlinks/non-directories.
            cur = root
            _check_parents(root)
            if _entry_kind(root) != "directory":
                raise ValueError("workspace root replaced")
            for part in rel.parts[:-1]:
                cur = cur / part
                if os.path.lexists(cur):
                    if _entry_kind(cur) != "directory":
                        raise ValueError(f"Non-directory parent blocks restore: {cur}")
                else:
                    cur.mkdir()

            if os.path.lexists(dst) and _entry_kind(dst) in ("directory", "junction"):
                dst.rmdir()

            with tempfile.NamedTemporaryFile(dir=dst.parent, delete=False) as tmp_fh:
                pending = Path(tmp_fh.name)
            with _open_regular(blob_path) as source, pending.open("wb") as dest:
                shutil.copyfileobj(source, dest, length=HASH_CHUNK_BYTES)
            if os.name != "nt":
                try:
                    os.chmod(pending, mode)
                except OSError:
                    pass
            os.replace(pending, dst)
            pending = None

            post_sha, post_size = _sha256_regular(dst, expected_size)
            if post_sha == expected_sha and post_size == expected_size:
                actual_sha = post_sha
            else:
                actual_sha = post_sha
                failures.append(str(dst))
        except (OSError, ValueError):
            failures.append(str(dst))
        finally:
            if pending is not None:
                try:
                    pending.unlink(missing_ok=True)
                except OSError:
                    failures.append(str(dst))

        restored_files.append(
            {
                "path": str(dst),
                "relpath": rel.as_posix(),
                "expected_sha256": expected_sha,
                "restored_sha256": actual_sha,
                "sha256_match": actual_sha == expected_sha,
            }
        )

    for root in canonical_roots:
        try:
            before = pre_inv[str(root)]
            final = _walk_inventory(root)
            failures.extend(str(root / rel) for rel in before.keys() | final.keys()
                            if before.get(rel) != final.get(rel))
        except (OSError, ValueError):
            failures.append("post_rollback_inventory_unavailable")
    all_hashes_verified = all(item["sha256_match"] for item in restored_files)
    unique_failures = sorted(set(failures))
    return {
        "schema_version": SNAPSHOT_SCHEMA_VERSION,
        "restored_files": restored_files,
        "deleted_new_files": sorted(set(deleted_new_files)),
        "failures": unique_failures,
        "all_hashes_verified": all_hashes_verified,
        "rollback_complete": all_hashes_verified and not unique_failures,
    }


def _validate_posix_session_path(path: str, allowed_roots: Sequence[str]) -> str:
    if not isinstance(path, str) or not path or "\0" in path or not path.startswith("/"):
        raise ValueError(f"Invalid container path: {path!r}")
    parts = PurePosixPath(path).parts
    if ".." in parts:
        raise ValueError(f"Path traversal rejected: {path!r}")
    normalized = posixpath.normpath(path)
    if normalized == "/":
        raise ValueError(f"Root path cannot be snapshotted: {path!r}")
    if not any(normalized.startswith(posixpath.normpath(r).rstrip("/") + "/")
               for r in allowed_roots if r.startswith("/") and r != "/"
               and ".." not in PurePosixPath(r).parts):
        raise ValueError(f"Container path outside allowed roots: {path!r}")
    if ".git" in parts:
        raise ValueError("metadata path is outside snapshot scope")
    return normalized


def _is_cancelled_exc(exc: BaseException) -> bool:
    return isinstance(exc, asyncio.CancelledError) or (
        type(exc).__name__ == "Cancelled"
        and getattr(type(exc), "__module__", "") == "taskbridge"
    )


async def snapshot_via_session(
    session: Any,
    paths: Sequence[str],
    *,
    max_file_bytes: int = MAX_SESSION_SNAPSHOT_FILE_BYTES,
    max_total_bytes: int = MAX_SESSION_SNAPSHOT_TOTAL_BYTES,
    allowed_roots: Sequence[str],
    pre_repair_inventory: Sequence[str],
) -> dict[str, Any]:
    """Captures exact raw bytes + SHA-256 of deliverable files over a PLE Session.

    Fails closed (returns ``{"ok": False, "error": ...}``) if any path is invalid,
    unreadable, or exceeds configured byte bounds.
    """
    files: dict[str, dict[str, Any]] = {}
    total_bytes = 0
    try:
        normalized_paths = {_validate_posix_session_path(p, allowed_roots) for p in paths}
        inventory = {_validate_posix_session_path(p, allowed_roots) for p in pre_repair_inventory}
        if not normalized_paths <= inventory:
            raise ValueError("snapshot inventory is incomplete")
        for fp in sorted(normalized_paths):
            data = await _session_read(session, fp, min(max_file_bytes, max_total_bytes - total_bytes))
            total_bytes += len(data)
            files[fp] = {
                "data": data,
                "sha256": hashlib.sha256(data).hexdigest(),
                "size_bytes": len(data),
            }
    except Exception as exc:
        if _is_cancelled_exc(exc):
            raise
        return {"ok": False, "error": "snapshot_unavailable"}

    return {
        "ok": True,
        "error": None,
        "files": files,
        "pre_repair_inventory": sorted(inventory),
        "total_bytes": total_bytes,
    }


_SESSION_FILES = _PATH_SCRIPT + """
import json, sys
req = json.loads(sys.argv[1])
if req["op"] == "unlink":
    removed = []
    for raw in req["paths"]:
        path = Path(raw)
        try:
            _check_parents(path)
            if _entry_kind(path) == "directory":
                continue
            path.unlink()
            path.lstat()
        except FileNotFoundError:
            removed.append(raw)
        except (OSError, ValueError):
            continue
    print(json.dumps({"removed": removed}))
else:
    path = Path(req["path"])
    if req["op"] == "prepare":
        root = Path(req["root"])
        _check_parents(root)
        if _entry_kind(root) != "directory" or root not in path.parents:
            raise ValueError("invalid restore root")
        for parent in (p for p in reversed(path.parents) if root in p.parents):
            try:
                kind = _entry_kind(parent)
            except FileNotFoundError:
                parent.mkdir()
            else:
                if kind != "directory":
                    raise ValueError("invalid restore parent")
        _check_parents(path)
        try:
            kind = _entry_kind(path)
        except FileNotFoundError:
            pass
        else:
            if kind in ("directory", "junction"):
                path.rmdir()
            elif kind != "file" or path.lstat().st_nlink != 1:
                path.unlink()
        print(json.dumps({"prepared": True}))
    else:
        st = _check_regular(path)
        print(json.dumps({"size": st.st_size, "mtime_ns": st.st_mtime_ns,
                          "identity": [st.st_dev, st.st_ino]}))
"""


async def _session_file_command(session: Any, request: dict[str, Any]) -> dict[str, Any]:
    cmd = (
        "PY=$(command -v python3 || command -v python) && "
        f'"$PY" -I -B -c {shlex.quote(_SESSION_FILES)} '
        f"{shlex.quote(json.dumps(request))}"
    )
    if len(shlex.quote(cmd).encode("utf-8")) >= RELAY_MAX_ARG_BYTES // 2:
        raise RuntimeError("snapshot command exceeds relay argument limit")
    res = await session.exec(cmd, timeout_sec=30)
    if res.get("timed_out") or res.get("truncated") or res.get("exit_code") != 0:
        raise RuntimeError("snapshot command failed")
    result = json.loads(res["output"])
    if not isinstance(result, dict):
        raise ValueError("invalid snapshot command result")
    return result


async def _session_read(session: Any, path: str, limit: int) -> bytes:
    request = {"op": "stat", "path": path}
    before = await _session_file_command(session, request)
    size = before["size"]
    if type(size) is not int or not 0 <= size <= limit:
        raise ValueError("file exceeds snapshot limit")
    data = await session.read_file(path)
    if (not isinstance(data, bytes) or len(data) != size
            or await _session_file_command(session, request) != before):
        raise ValueError("file changed during snapshot read")
    return data


async def session_inputs_unchanged(session, snapshot_record, deliverables) -> bool:
    try:
        for path in snapshot_record["files"].keys() - set(deliverables):
            record = snapshot_record["files"][path]
            if await _session_read(session, path, record["size_bytes"]) != record["data"]:
                return False
    except Exception as exc:
        if _is_cancelled_exc(exc):
            raise
        return False
    return True


async def rollback_via_session(
    session: Any,
    snapshot_record: dict[str, Any],
    post_repair_paths: Sequence[str] | None,
    *,
    allowed_roots: Sequence[str],
) -> dict[str, Any]:
    """Restores exact pre-repair bytes via session.write_file and deletes new files."""
    if (
        not isinstance(snapshot_record, dict)
        or snapshot_record.get("ok") is not True
        or not isinstance(snapshot_record.get("files"), dict)
    ):
        return {
            "rollback_complete": False,
            "all_hashes_verified": False,
            "restored_files": [],
            "deleted_new_files": [],
            "failures": ["invalid_snapshot_record"],
        }

    snap_files: dict[str, dict[str, Any]] = snapshot_record["files"]
    pre_inventory = set(snapshot_record["pre_repair_inventory"])

    failures: list[str] = []
    if post_repair_paths is None:
        failures.append("post_repair_inventory_unavailable")
    deleted_new_files: list[str] = []

    # Identify newly created post-repair files to remove.
    new_paths: list[str] = []
    seen_new: set[str] = set()
    for raw_p in post_repair_paths or ():
        try:
            norm = _validate_posix_session_path(raw_p, allowed_roots=allowed_roots)
        except ValueError:
            failures.append(str(raw_p))
            continue
        if norm not in pre_inventory and norm not in seen_new:
            seen_new.add(norm)
            new_paths.append(norm)
    new_paths.sort()

    batches: list[list[str]] = []
    batch: list[str] = []
    size = 0
    for path in new_paths:
        encoded = len(shlex.quote(shlex.quote(json.dumps(path))).encode("utf-8")) + 2
        if size + encoded > RELAY_MAX_ARG_BYTES // 4 and batch:
            batches.append(batch)
            batch, size = [], 0
        batch.append(path)
        size += encoded
    if batch:
        batches.append(batch)
    for batch in batches:
        try:
            receipt = await _session_file_command(session, {"op": "unlink", "paths": batch})
            removed = receipt["removed"]
            if not isinstance(removed, list) or not set(removed) <= set(batch):
                raise ValueError("invalid cleanup receipt")
            deleted_new_files.extend(removed)
            failures.extend(set(batch) - set(removed))
        except Exception as exc:
            if _is_cancelled_exc(exc):
                raise
            failures.extend(batch)

    restored_files: list[dict[str, Any]] = []
    for fp in sorted(snap_files.keys()):
        entry = snap_files[fp]
        expected_sha = str(entry["sha256"])
        expected_size = int(entry["size_bytes"])
        raw_bytes = bytes(entry["data"])
        actual_sha: str | None = None
        try:
            _validate_posix_session_path(fp, allowed_roots)
            root = max((r for r in allowed_roots if fp.startswith(r.rstrip("/") + "/")), key=len)
            if await _session_file_command(
                session, {"op": "prepare", "path": fp, "root": root}
            ) != {"prepared": True}:
                raise ValueError("restore path was not prepared")
            await session.write_file(fp, raw_bytes)
            read_back = await _session_read(session, fp, expected_size)
            actual_sha = hashlib.sha256(read_back).hexdigest()
            if actual_sha != expected_sha or len(read_back) != expected_size:
                failures.append(fp)
        except Exception as exc:
            if _is_cancelled_exc(exc):
                raise
            failures.append(fp)

        restored_files.append(
            {
                "path": fp,
                "expected_sha256": expected_sha,
                "restored_sha256": actual_sha,
                "sha256_match": actual_sha == expected_sha,
            }
        )

    all_hashes_verified = all(item["sha256_match"] for item in restored_files)
    unique_failures = sorted(set(failures))
    return {
        "rollback_complete": all_hashes_verified and not unique_failures,
        "all_hashes_verified": all_hashes_verified,
        "restored_files": restored_files,
        "deleted_new_files": sorted(set(deleted_new_files)),
        "failures": unique_failures,
    }
