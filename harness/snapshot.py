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

PRUNE_DIRS = frozenset({
    ".git",
    "__pycache__",
    ".venv",
    "venv",
    "node_modules",
    ".pytest_cache",
    ".mypy_cache",
})

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

_UNLINK_NEW_FILES_SCRIPT = """
import json, os, stat, sys
paths = json.loads(sys.argv[1])
deleted, failed = [], []
for fp in paths:
    try:
        st = os.lstat(fp)
    except FileNotFoundError:
        continue
    except OSError:
        failed.append(fp)
        continue
    if stat.S_ISDIR(st.st_mode):
        failed.append(fp)
        continue
    try:
        os.unlink(fp)
        deleted.append(fp)
    except OSError:
        failed.append(fp)
print(json.dumps({"deleted": deleted, "failed": failed}))
"""


def _entry_kind(path: Path) -> str:
    st = path.lstat()
    if stat.S_ISLNK(st.st_mode):
        return "link"
    if getattr(st, "st_file_attributes", 0) & getattr(
        stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0
    ):
        return "junction" if stat.S_ISDIR(st.st_mode) else "link"
    if stat.S_ISDIR(st.st_mode):
        return "directory"
    return "file" if stat.S_ISREG(st.st_mode) else "special"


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
        p = Path(raw)
        if not os.path.lexists(p):
            continue
        if _entry_kind(p) != "directory":
            raise ValueError(f"Root is not a regular directory: {raw}")
        resolved = p.resolve(strict=True)
        key = str(resolved)
        if key not in seen:
            seen.add(key)
            canonical.append(resolved)
    canonical.sort(key=str)
    return canonical


def _validate_snapshot_dir(
    roots: Sequence[Path], snapshot_dir: str | Path | None
) -> Path:
    if snapshot_dir is None:
        return Path(tempfile.mkdtemp(prefix="ple_devg_snap_")).resolve()
    raw_str = str(snapshot_dir)
    if not raw_str or "\0" in raw_str:
        raise ValueError("Invalid snapshot_dir")
    location = Path(os.path.abspath(raw_str))
    snap_root = location.parent.resolve() / location.name
    if os.path.lexists(snap_root) and _entry_kind(snap_root) != "directory":
        raise ValueError("snapshot_dir must be a regular directory")
    for root in roots:
        if (
            snap_root == root
            or snap_root in root.parents
            or root in snap_root.parents
        ):
            raise ValueError(
                f"snapshot_dir {snap_root} must be outside root {root}"
            )
    snap_root.mkdir(parents=True, exist_ok=True)
    return snap_root


def _validate_relative_posix(relpath: Any) -> Path:
    if not isinstance(relpath, str) or not relpath or "\0" in relpath:
        raise ValueError(f"Invalid relative snapshot path: {relpath!r}")
    if "\\" in relpath or (os.name == "nt" and ":" in relpath):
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

    # Verify every intermediate directory and the leaf without following symlinks.
    current = matched_root
    for part in rel.parts[:-1]:
        current = current / part
        if _entry_kind(current) != "directory":
            raise ValueError(f"Symlink or non-directory component rejected: {current}")
    leaf = current / rel.parts[-1]
    if _entry_kind(leaf) != "file":
        raise ValueError(f"Candidate is not a regular file: {leaf}")

    return matched_root, rel, leaf


def _walk_inventory(root: Path) -> dict[str, str]:
    """Returns {rel_posix: kind} for visible entries under root without following links."""
    records: dict[str, str] = {}
    stack: list[Path] = [root]
    while stack:
        current = stack.pop()
        for child in sorted(current.iterdir(), key=lambda p: p.name):
            if child.name.startswith("."):
                continue
            kind = _entry_kind(child)
            if kind in ("directory", "junction") and os.path.normcase(child.name) in PRUNE_DIRS:
                continue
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

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(src, flags)
    hasher = hashlib.sha256()
    copied = 0
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        with os.fdopen(fd, "rb") as in_fh:
            cur = os.fstat(in_fh.fileno())
            if not stat.S_ISREG(cur.st_mode) or not os.path.samestat(before, cur):
                raise ValueError(f"File changed or replaced during snapshot: {src}")
            with open(dst, "wb") as out_fh:
                while True:
                    chunk = in_fh.read(HASH_CHUNK_BYTES)
                    if not chunk:
                        break
                    copied += len(chunk)
                    if copied > max_bytes:
                        raise ValueError(
                            f"File exceeded snapshot limit during read: {src}"
                        )
                    hasher.update(chunk)
                    out_fh.write(chunk)
        mode = stat.S_IMODE(cur.st_mode)
    except BaseException:
        try:
            dst.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return hasher.hexdigest(), copied, mode


def _sha256_regular(path: Path) -> tuple[str, int]:
    before = path.lstat()
    if not stat.S_ISREG(before.st_mode) or _entry_kind(path) != "file":
        raise ValueError(f"Not a regular file: {path}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags)
    hasher = hashlib.sha256()
    total = 0
    with os.fdopen(fd, "rb") as fh:
        cur = os.fstat(fh.fileno())
        if not stat.S_ISREG(cur.st_mode) or not os.path.samestat(before, cur):
            raise ValueError(f"File changed during verification: {path}")
        while True:
            chunk = fh.read(HASH_CHUNK_BYTES)
            if not chunk:
                break
            total += len(chunk)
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
    """Captures exact raw bytes, SHA-256, mode, and inventory for candidate files."""
    if max_file_bytes <= 0 or max_total_bytes <= 0:
        raise ValueError("Snapshot byte limits must be positive")
    canonical_roots = _normalize_roots(roots)
    if not canonical_roots:
        raise ValueError("At least one existing root directory is required")
    snap_root = _validate_snapshot_dir(canonical_roots, snapshot_dir)
    files_dir = snap_root / "files"
    if files_dir.exists():
        shutil.rmtree(files_dir)
    files_dir.mkdir(parents=True, exist_ok=True)

    root_indices = {root: idx for idx, root in enumerate(canonical_roots)}
    pre_repair_inventory = {
        str(root): _walk_inventory(root) for root in canonical_roots
    }

    # Deduplicate and sort candidates deterministically after validating every path.
    validated: list[tuple[Path, Path, Path]] = []
    seen_targets: set[tuple[str, str]] = set()
    for raw_path in candidate_paths:
        matched_root, rel, leaf = _match_root_and_check_regular(
            canonical_roots, raw_path
        )
        key = (str(matched_root), rel.as_posix())
        if key not in seen_targets:
            seen_targets.add(key)
            validated.append((matched_root, rel, leaf))
    validated.sort(key=lambda item: (str(item[0]), item[1].as_posix()))

    entries: list[dict[str, Any]] = []
    total_bytes = 0
    for matched_root, rel, leaf in validated:
        root_idx = root_indices[matched_root]
        blob_rel = f"r{root_idx}/{rel.as_posix()}"
        blob_dst = files_dir / f"r{root_idx}" / rel
        digest, size_bytes, mode = _copy_and_hash_regular(
            leaf, blob_dst, max_file_bytes
        )
        if total_bytes + size_bytes > max_total_bytes:
            blob_dst.unlink(missing_ok=True)
            raise ValueError(
                f"Total snapshot bytes exceed limit ({total_bytes + size_bytes} > {max_total_bytes})"
            )
        total_bytes += size_bytes
        entries.append(
            {
                "root": str(matched_root),
                "relpath": rel.as_posix(),
                "path": str(leaf),
                "blob_relpath": blob_rel,
                "size_bytes": size_bytes,
                "mode": mode,
                "sha256": digest,
            }
        )

    manifest: dict[str, Any] = {
        "schema_version": SNAPSHOT_SCHEMA_VERSION,
        "snapshot_dir": str(snap_root),
        "roots": [str(r) for r in canonical_roots],
        "total_bytes": total_bytes,
        "pre_repair_inventory": pre_repair_inventory,
        "files": entries,
    }
    (snap_root / "manifest.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return manifest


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
    if not files_dir.exists() or _entry_kind(files_dir) != "directory":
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
        actual_sha, actual_size = _sha256_regular(blob_path)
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
            if rel_str not in root_pre:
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
            if rel_str in root_pre:
                continue
            target = matched_root / rel
            if not os.path.lexists(target):
                continue
            key = str(target)
            if key not in seen_deletes:
                try:
                    kind = _entry_kind(target)
                except OSError:
                    failures.append(cp_str)
                    continue
                seen_deletes.add(key)
                new_targets.append((matched_root, rel_str, target, kind))

    for _root, rel_str, target, kind in new_targets:
        try:
            if kind == "directory":
                target.rmdir()
            elif kind in ("file", "link"):
                target.unlink()
                deleted_new_files.append(str(target))
            elif kind == "junction":
                target.rmdir()
                deleted_new_files.append(str(target))
        except OSError:
            if kind != "directory":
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
            shutil.copyfile(blob_path, pending)
            if os.name != "nt":
                try:
                    os.chmod(pending, mode)
                except OSError:
                    pass
            os.replace(pending, dst)
            pending = None

            post_sha, post_size = _sha256_regular(dst)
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


def _validate_posix_session_path(
    path: str, allowed_roots: Sequence[str] | None = None
) -> str:
    if not isinstance(path, str) or not path or "\0" in path or not path.startswith("/"):
        raise ValueError(f"Invalid container path: {path!r}")
    parts = PurePosixPath(path).parts
    if ".." in parts:
        raise ValueError(f"Path traversal rejected: {path!r}")
    normalized = posixpath.normpath(path)
    if normalized == "/":
        raise ValueError(f"Root path cannot be snapshotted: {path!r}")
    if allowed_roots:
        norm_roots = [posixpath.normpath(r) for r in allowed_roots if r]
        if not any(
            normalized != nr and normalized.startswith(nr.rstrip("/") + "/")
            for nr in norm_roots
        ):
            raise ValueError(f"Container path outside allowed roots: {path!r}")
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
    allowed_roots: Sequence[str] | None = None,
    pre_repair_inventory: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Captures exact raw bytes + SHA-256 of deliverable files over a PLE Session.

    Fails closed (returns ``{"ok": False, "error": ...}``) if any path is invalid,
    unreadable, or exceeds configured byte bounds.
    """
    normalized_paths: list[str] = []
    seen: set[str] = set()
    for p in paths:
        try:
            norm = _validate_posix_session_path(p, allowed_roots=allowed_roots)
        except ValueError as exc:
            return {
                "ok": False,
                "error": str(exc),
                "files": {},
                "paths": [],
                "pre_repair_inventory": [],
                "total_bytes": 0,
            }
        if norm not in seen:
            seen.add(norm)
            normalized_paths.append(norm)
    normalized_paths.sort()

    inventory_set: set[str] = set(normalized_paths)
    if pre_repair_inventory is not None:
        for p in pre_repair_inventory:
            try:
                inventory_set.add(
                    _validate_posix_session_path(p, allowed_roots=allowed_roots)
                )
            except ValueError:
                continue

    files: dict[str, dict[str, Any]] = {}
    total_bytes = 0
    for fp in normalized_paths:
        try:
            raw = await session.read_file(fp)
        except BaseException as exc:
            if _is_cancelled_exc(exc):
                raise
            return {
                "ok": False,
                "error": f"read_file failed for {fp}: {type(exc).__name__}: {exc}",
                "files": {},
                "paths": normalized_paths,
                "pre_repair_inventory": sorted(inventory_set),
                "total_bytes": total_bytes,
            }
        if not isinstance(raw, (bytes, bytearray)):
            return {
                "ok": False,
                "error": f"read_file returned non-bytes for {fp}",
                "files": {},
                "paths": normalized_paths,
                "pre_repair_inventory": sorted(inventory_set),
                "total_bytes": total_bytes,
            }
        data = bytes(raw)
        if len(data) > max_file_bytes:
            return {
                "ok": False,
                "error": (
                    f"{fp} exceeds session snapshot file limit "
                    f"({len(data)} > {max_file_bytes})"
                ),
                "files": {},
                "paths": normalized_paths,
                "pre_repair_inventory": sorted(inventory_set),
                "total_bytes": total_bytes,
            }
        if total_bytes + len(data) > max_total_bytes:
            return {
                "ok": False,
                "error": (
                    f"session snapshot total exceeds limit "
                    f"({total_bytes + len(data)} > {max_total_bytes})"
                ),
                "files": {},
                "paths": normalized_paths,
                "pre_repair_inventory": sorted(inventory_set),
                "total_bytes": total_bytes,
            }
        total_bytes += len(data)
        files[fp] = {
            "data": data,
            "sha256": hashlib.sha256(data).hexdigest(),
            "size_bytes": len(data),
        }

    return {
        "ok": True,
        "error": None,
        "files": files,
        "paths": normalized_paths,
        "pre_repair_inventory": sorted(inventory_set),
        "total_bytes": total_bytes,
    }


def _build_unlink_cmd(paths: Sequence[str]) -> str:
    cmd = (
        "PY=$(command -v python3 || command -v python) && "
        f'"$PY" -I -B -c {shlex.quote(_UNLINK_NEW_FILES_SCRIPT)} '
        f"{shlex.quote(json.dumps(list(paths)))}"
    )
    if len(shlex.quote(cmd).encode("utf-8")) >= RELAY_MAX_ARG_BYTES // 2:
        raise RuntimeError("unlink command exceeds relay argument limit")
    return cmd


async def rollback_via_session(
    session: Any,
    snapshot_record: dict[str, Any],
    post_repair_paths: Sequence[str],
    *,
    allowed_roots: Sequence[str] | None = None,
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
    pre_inventory = set(
        snapshot_record.get("pre_repair_inventory") or snap_files.keys()
    )

    failures: list[str] = []
    deleted_new_files: list[str] = []

    # Identify newly created post-repair files to remove.
    new_paths: list[str] = []
    seen_new: set[str] = set()
    for raw_p in post_repair_paths:
        try:
            norm = _validate_posix_session_path(raw_p, allowed_roots=allowed_roots)
        except ValueError:
            failures.append(str(raw_p))
            continue
        if norm not in pre_inventory and norm not in seen_new:
            seen_new.add(norm)
            new_paths.append(norm)
    new_paths.sort()

    if new_paths:
        try:
            cmd = _build_unlink_cmd(new_paths)
            res = await session.exec(cmd, timeout_sec=30)
            if res.get("timed_out") or res.get("exit_code") != 0:
                failures.extend(new_paths)
            else:
                out_text = str(res.get("output") or "").strip()
                parsed = json.loads(out_text.splitlines()[-1]) if out_text else {}
                deleted_new_files.extend(parsed.get("deleted") or [])
                failures.extend(parsed.get("failed") or [])
        except BaseException as exc:
            if _is_cancelled_exc(exc):
                raise
            failures.extend(new_paths)

    restored_files: list[dict[str, Any]] = []
    for fp in sorted(snap_files.keys()):
        entry = snap_files[fp]
        expected_sha = str(entry["sha256"])
        expected_size = int(entry["size_bytes"])
        raw_bytes = bytes(entry["data"])
        actual_sha: str | None = None
        try:
            await session.write_file(fp, raw_bytes)
            read_back = await session.read_file(fp)
            actual_sha = hashlib.sha256(read_back).hexdigest()
            if actual_sha != expected_sha or len(read_back) != expected_size:
                failures.append(fp)
        except BaseException as exc:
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
