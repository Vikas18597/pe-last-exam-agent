"""Read-Only Workspace Manifest, Trigger Gate, Snapshot/Rollback & Prompt Builder.

100% pure Python 3.12 stdlib, 100% task-blind, read-only host/container manifest builder:
- A 50 ms monotonic cutoff for enrichment; complete inventory is retained even
  when it consumes the budget, and metadata returned after the cutoff is discarded.
- NEVER parses PDF or DOCX content on the host (path + size_bytes only).
- Extracts .xlsx sheet names via stdlib zipfile + xml.etree.ElementTree (xl/workbook.xml only).
- Extracts .csv/.tsv header row + row count under bounded reads.
- Provides deterministic should_trigger_verification(...), byte-identical snapshot_outputs(...)
  and rollback_outputs(...), validate_post_turn2(...), and the opt-in
  3-point Turn-2 verification prompt builder build_verification_prompt(...).
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager, ExitStack
import csv
import hashlib
import io
import json
import os
from pathlib import Path, PureWindowsPath
import re
import shutil
import stat
import sys
import tempfile
import time
from typing import Any
import uuid
import xml.etree.ElementTree as ET
import zipfile

SCHEMA_VERSION = "w16v-manifest-1.0.0"

DEFAULT_BUDGET_MS = 50.0
MIN_TIME_LEFT_FOR_TURN2_S = 180.0
DEFAULT_SNAPSHOT_DIR = "/var/tmp/.fm_w16_snapshot"

PRUNE_DIRS = frozenset({
    ".git",
    "__pycache__",
    ".venv",
    "venv",
    "node_modules",
    ".pytest_cache",
    ".mypy_cache",
})
DELIV_DIR_NAMES = frozenset({
    "output",
    "outputs",
    "submission",
    "submissions",
    "deliverables",
})
SCRATCH_EXTS = frozenset({
    ".py",
    ".sh",
    ".pyc",
    ".pyo",
    ".log",
    ".tmp",
    ".bak",
    ".swp",
    ".swo",
})
STRUCTURED_INPUT_EXTS = frozenset({".pdf", ".docx", ".xlsx", ".csv", ".tsv"})
OPAQUE_DOC_EXTS = frozenset({".pdf", ".docx"})

MAX_CSV_READ_BYTES = 2 * 1024 * 1024
MAX_TEXT_READ_BYTES = 2 * 1024 * 1024
MAX_JSON_READ_BYTES = 2 * 1024 * 1024
MAX_WORKBOOK_XML_BYTES = 2 * 1024 * 1024
HASH_CHUNK_BYTES = 65536
DESTRUCTIVE_SHRINK_RATIO = 0.80


def _sha256_file(path: str | Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(HASH_CHUNK_BYTES)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _is_within_root(root_real: str, candidate_real: str) -> bool:
    try:
        common = os.path.commonpath([root_real, candidate_real])
    except ValueError:
        return False
    return common == root_real


def _rel_posix(root_real: str | Path, file_path: str | Path) -> str:
    return Path(file_path).relative_to(root_real).as_posix()


def _in_deliverable_dir(rel_posix: str) -> bool:
    parts = [p.lower() for p in rel_posix.split("/")[:-1] if p]
    return any(p in DELIV_DIR_NAMES for p in parts)


def _is_scratch(rel_posix: str) -> bool:
    ext = os.path.splitext(rel_posix)[1].lower()
    return ext in SCRATCH_EXTS and not _in_deliverable_dir(rel_posix)


def _walk_safe_files(workspace: str | Path) -> tuple[str, list[tuple[str, str, os.stat_result]], bool]:
    """Walk non-hidden regular files inside workspace, skipping symlinks, junctions, and escapes."""
    root_real = os.path.realpath(str(workspace))
    complete = True
    collected: list[tuple[str, str, os.stat_result]] = []
    stack: list[str] = [root_real]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as listing:
                entries = sorted(listing, key=lambda e: e.name)
        except OSError:
            complete = False
            continue
        subdirs: list[str] = []
        for entry in entries:
            name = entry.name
            if name.startswith("."):
                continue
            try:
                st = entry.stat(follow_symlinks=False)
                if stat.S_ISLNK(st.st_mode) or (
                    getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                ):
                    continue
                path = os.path.normpath(entry.path)
                if not _is_within_root(root_real, path):
                    continue
                if stat.S_ISDIR(st.st_mode) and os.path.normcase(name) not in PRUNE_DIRS:
                    subdirs.append(path)
                elif stat.S_ISREG(st.st_mode):
                    collected.append((path, _rel_posix(root_real, path), st))
            except OSError:
                complete = False
        for sd in reversed(subdirs):
            stack.append(sd)

    collected.sort(key=lambda item: item[1])
    return root_real, collected, complete


def capture_initial_snapshot(workspace: str | Path) -> dict[str, Any]:
    """Capture pre-Turn-1 file stats {relpath: [size_bytes, mtime_ns]} read-only."""
    root_real, entries, complete = _walk_safe_files(workspace)
    files: dict[str, list[int]] = {}
    for _abs_p, rel_p, st in entries:
        files[rel_p] = [int(st.st_size), int(st.st_mtime_ns)]
    return {
        "schema_version": SCHEMA_VERSION,
        "workspace_real": root_real,
        "inventory_complete": complete,
        "files": files,
    }


def _extract_xlsx_sheets(abs_path: str) -> dict[str, Any] | str:
    try:
        with zipfile.ZipFile(abs_path, "r") as zf:
            names = set(zf.namelist())
            wb_member = None
            for cand in ("xl/workbook.xml", "xl/Workbook.xml"):
                if cand in names:
                    wb_member = cand
                    break
            if wb_member is None:
                return {"sheets": [], "sheet_count": 0}
            info = zf.getinfo(wb_member)
            if info.file_size > MAX_WORKBOOK_XML_BYTES:
                return "unknown"
            xml_bytes = zf.read(wb_member)
        root = ET.fromstring(xml_bytes)
        sheets: list[str] = []
        for elem in root.iter():
            tag = elem.tag.rsplit("}", 1)[-1]
            if tag == "sheet":
                sname = elem.attrib.get("name")
                if sname:
                    sheets.append(sname)
        return {"sheets": sheets, "sheet_count": len(sheets)}
    except Exception:
        return "unknown"


def _extract_csv_meta(abs_path: str, size_bytes: int, delimiter: str) -> dict[str, Any] | str:
    try:
        truncated = size_bytes > MAX_CSV_READ_BYTES
        with open(abs_path, "rb") as fh:
            raw = fh.read(MAX_CSV_READ_BYTES)
        text = raw.decode("utf-8-sig", errors="replace")
        reader = csv.reader(io.StringIO(text), delimiter=delimiter)
        header: list[str] = []
        data_rows = 0
        for row in reader:
            if not any(cell.strip() for cell in row):
                continue
            if not header:
                header = [cell.strip() for cell in row]
            else:
                data_rows += 1
        meta: dict[str, Any] = {
            "header": header,
            "column_count": len(header),
            "row_count": data_rows,
        }
        if truncated:
            meta["row_count_truncated"] = True
        return meta
    except Exception:
        return "unknown"


def _extract_output_meta(abs_path: str, ext: str, size_bytes: int) -> dict[str, Any] | str:
    if ext == ".csv":
        return _extract_csv_meta(abs_path, size_bytes, ",")
    if ext == ".tsv":
        return _extract_csv_meta(abs_path, size_bytes, "\t")
    if ext == ".xlsx":
        return _extract_xlsx_sheets(abs_path)
    if ext in OPAQUE_DOC_EXTS:
        return {"size_bytes": size_bytes, "host_parsed": False}
    if ext in (".md", ".txt"):
        if size_bytes > MAX_TEXT_READ_BYTES:
            return {"size_bytes": size_bytes, "line_count": None, "truncated": True}
        try:
            with open(abs_path, "rb") as fh:
                raw = fh.read(MAX_TEXT_READ_BYTES)
            lines = raw.splitlines()
            return {"size_bytes": size_bytes, "line_count": len(lines)}
        except OSError:
            return "unknown"
    if ext == ".json":
        if size_bytes > MAX_JSON_READ_BYTES:
            return {"size_bytes": size_bytes, "parsed": False}
        try:
            with open(abs_path, "rb") as fh:
                obj = json.loads(fh.read(MAX_JSON_READ_BYTES).decode("utf-8"))
            if isinstance(obj, dict):
                return {"size_bytes": size_bytes, "top_level_type": "object", "key_count": len(obj)}
            if isinstance(obj, list):
                return {"size_bytes": size_bytes, "top_level_type": "array", "item_count": len(obj)}
            return {"size_bytes": size_bytes, "top_level_type": type(obj).__name__}
        except Exception:
            return "unknown"
    return {"size_bytes": size_bytes}


def _extract_input_meta(abs_path: str, ext: str, size_bytes: int) -> dict[str, Any] | str:
    # NEVER parse PDF or DOCX on host — path + size only.
    if ext in OPAQUE_DOC_EXTS:
        return {"size_bytes": size_bytes, "host_parsed": False}
    if ext == ".xlsx":
        return _extract_xlsx_sheets(abs_path)
    if ext == ".csv":
        return _extract_csv_meta(abs_path, size_bytes, ",")
    if ext == ".tsv":
        return _extract_csv_meta(abs_path, size_bytes, "\t")
    return {"size_bytes": size_bytes}


def build_workspace_manifest(
    workspace: str | Path,
    *,
    initial_snapshot: dict[str, Any] | None = None,
    budget_ms: float = DEFAULT_BUDGET_MS,
) -> dict[str, Any]:
    """Build a read-only manifest with a metadata enrichment cutoff of at most 50 ms.

    Inventory counts against the cutoff but is not truncated by it. An in-flight
    filesystem read cannot be preempted; late metadata is discarded.
    """
    t0 = time.monotonic()
    budget_ms = min(DEFAULT_BUDGET_MS, max(0.0, float(budget_ms)))
    deadline = t0 + budget_ms / 1000.0

    root_real, walked, complete = _walk_safe_files(workspace)
    prev_files: dict[str, list[int]] = {}
    has_initial = isinstance(initial_snapshot, dict) and isinstance(initial_snapshot.get("files"), dict)
    if has_initial:
        prev_files = initial_snapshot["files"]
    if initial_snapshot is not None:
        complete = complete and has_initial and initial_snapshot.get("inventory_complete") is True

    inputs: list[dict[str, Any]] = []
    outputs: list[dict[str, Any]] = []

    for abs_p, rel_p, st in walked:
        ext = os.path.splitext(rel_p)[1].lower()
        size_bytes = int(st.st_size)
        mtime_ns = int(st.st_mtime_ns)
        base_rec: dict[str, Any] = {
            "path": abs_p,
            "relpath": rel_p,
            "ext": ext,
            "size_bytes": size_bytes,
            "mtime_ns": mtime_ns,
            "metadata": "unknown",
        }
        unchanged = False
        if has_initial:
            prev = prev_files.get(rel_p)
            unchanged = (
                prev is not None
                and len(prev) >= 2
                and int(prev[0]) == size_bytes
                and int(prev[1]) == mtime_ns
            )
        if not _is_scratch(rel_p) and (_in_deliverable_dir(rel_p) or (has_initial and not unchanged)):
            outputs.append(base_rec)
        elif unchanged or (not has_initial and not _is_scratch(rel_p)):
            inputs.append(base_rec)

    for records, extract in ((outputs, _extract_output_meta), (inputs, _extract_input_meta)):
        for rec in records:
            if time.monotonic() >= deadline:
                break
            metadata = extract(rec["path"], rec["ext"], rec["size_bytes"])
            if time.monotonic() <= deadline:
                rec["metadata"] = metadata

    structured_inputs = [r for r in inputs if r["ext"] in STRUCTURED_INPUT_EXTS]
    finished = time.monotonic()

    return {
        "schema_version": SCHEMA_VERSION,
        "workspace": root_real,
        "budget_ms": float(budget_ms),
        "elapsed_ms": round((finished - t0) * 1000.0, 3),
        "budget_exceeded": finished >= deadline,
        "inventory_complete": complete,
        "inputs": inputs,
        "structured_inputs": structured_inputs,
        "outputs": outputs,
        "counts": {
            "inputs": len(inputs),
            "structured_inputs": len(structured_inputs),
            "outputs": len(outputs),
        },
    }


def should_trigger_verification(
    manifest: dict[str, Any],
    time_left_s: float,
    gate_turns_used: int,
) -> tuple[bool, str]:
    """Universal opt-in Turn-2 verification trigger (zero task/filename/score exemptions).

    Returns True iff:
      - gate_turns_used == 0
      - time_left_s >= 180.0
      - manifest inventory is complete
      - len(manifest["outputs"]) >= 1
      - (len(manifest["structured_inputs"]) >= 1 OR len(manifest["outputs"]) >= 2)
    """
    if int(gate_turns_used) != 0:
        return False, "gate_turns_exhausted"
    if not float(time_left_s) >= MIN_TIME_LEFT_FOR_TURN2_S:
        return False, "insufficient_time_left"
    if manifest.get("inventory_complete") is not True:
        return False, "manifest_inventory_incomplete"
    outputs = manifest.get("outputs") or []
    structured_inputs = manifest.get("structured_inputs") or []
    if len(outputs) < 1:
        return False, "no_outputs"
    if len(structured_inputs) < 1 and len(outputs) < 2:
        return False, "insufficient_inputs_and_outputs"
    return True, "triggered"


def _entry_kind(path: Path) -> str:
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode):
        return "link"
    if getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        return "junction" if stat.S_ISDIR(info.st_mode) else "link"
    if stat.S_ISDIR(info.st_mode):
        return "directory"
    return "file" if stat.S_ISREG(info.st_mode) else "special"


def _inventory(root: Path) -> dict[str, str]:
    """Inventory the visible workspace scope, skipping hidden entries and pruned directories."""
    records: dict[str, str] = {}
    pending = [root]
    while pending:
        for path in pending.pop().iterdir():
            if path.name.startswith("."):
                continue
            kind = _entry_kind(path)
            if kind in ("directory", "junction") and os.path.normcase(path.name) in PRUNE_DIRS:
                continue
            relpath = _rel_posix(root, path)
            records[relpath] = kind
            if kind == "directory":
                pending.append(path)
    return records


def _snapshot_root(workspace: Path, snapshot_dir: str | Path, *, full_workspace: bool = False) -> Path:
    location = Path(os.path.abspath(snapshot_dir))
    root = location if full_workspace else location.parent.resolve() / location.name
    if (root == workspace or root in workspace.parents or workspace in root.parents
            or (os.path.lexists(root) and _entry_kind(root) != "directory")):
        raise ValueError("Snapshot must be a separate regular directory")
    return root


def _is_default_snapshot_root(root: Path) -> bool:
    default = Path(DEFAULT_SNAPSHOT_DIR)
    return root == default.parent.resolve() / default.name


def _relative_path(value: Any, *, full_workspace: bool = False) -> Path:
    if (not isinstance(value, str) or "\0" in value
            or (os.name == "nt" and ("\\" in value or ":" in value))):
        raise ValueError("Invalid snapshot path")
    if full_workspace and value == ".":
        return Path(".")
    parts = value.split("/")
    is_reserved = getattr(os.path, "isreserved", lambda part: PureWindowsPath(part).is_reserved())
    if any(
        not part or part in (".", "..") or (not full_workspace and part.startswith("."))
        or (os.name == "nt" and (
            part.endswith((" ", ".")) or is_reserved(part)
        ))
        for part in parts
    ):
        raise ValueError("Invalid snapshot path")
    return Path(*parts)


def _regular_path(root: Path, relative: Path) -> Path:
    dest = root / relative
    for parent in reversed(dest.parents):
        if root == parent or root in parent.parents:
            if _entry_kind(parent) != "directory":
                raise ValueError("Snapshot path traverses a non-directory")
    if _entry_kind(dest) != "file":
        raise ValueError("Snapshot path is not a regular file")
    return dest


def _make_tree_readonly(path: Path) -> None:
    mode = path.lstat().st_mode
    if stat.S_ISDIR(mode):
        for child in path.iterdir():
            _make_tree_readonly(child)
        if os.name == "nt":
            return
    elif not stat.S_ISREG(mode):
        raise ValueError(f"Unexpected snapshot entry: {path.name}")
    path.chmod(stat.S_IMODE(mode) & ~0o222)


@contextmanager
def _snapshot_directory(root: Path):
    if os.name == "nt":
        if _entry_kind(root) != "directory":
            raise ValueError("Snapshot root is not a regular directory")
        yield root, root.stat(), None
    else:
        import fcntl

        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            st = os.fstat(fd)
            if not os.path.samestat(st, root.lstat()):
                raise ValueError("Snapshot root is no longer owned by this episode")
            yield Path("/proc/self/fd") / str(fd), st, fd
        finally:
            os.close(fd)


def _owner_marker(directory: Path, owner: str, st: os.stat_result) -> Path:
    return directory / f".owner-{owner}-{st.st_dev}-{st.st_ino}"


def _episode_stage(root: Path, owner: str) -> Path:
    if not re.fullmatch(r"[a-f0-9]{32}", owner):
        raise ValueError("Invalid snapshot owner")
    return root.with_name(f"{root.name}.partial-{owner}")


def _publish_snapshot(stage: Path, root: Path) -> None:
    if os.name == "nt":
        stage.rename(root)
    else:
        import ctypes

        at_fdcwd, rename_noreplace = -100, 1
        rename = ctypes.CDLL(None, use_errno=True).renameat2
        rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
        if rename(at_fdcwd, os.fsencode(stage), at_fdcwd, os.fsencode(root), rename_noreplace) != 0:
            errno = ctypes.get_errno()
            raise OSError(errno, os.strerror(errno), str(root))


def _remove_owned_snapshot(root: Path, owner: str) -> bool:
    def fail(exc):
        raise exc

    with ExitStack() as stack:
        try:
            directory, st, fd = stack.enter_context(_snapshot_directory(root))
        except FileNotFoundError:
            return False
        marker = _owner_marker(directory, owner, st)
        try:
            has_marker = _entry_kind(marker) == "file"
        except FileNotFoundError:
            has_marker = False
        if not has_marker:
            raise ValueError("Snapshot root is no longer owned by this episode")
        if fd is None:
            def unlock_file(remove, path, exc):
                entry = Path(path)
                if _entry_kind(entry) != "file":
                    raise exc[1]
                entry.chmod(stat.S_IWRITE)
                remove(path)

            shutil.rmtree(directory, onerror=unlock_file)
        else:
            for _, _, _, child_fd in os.fwalk(".", dir_fd=fd, follow_symlinks=False, onerror=fail):
                os.fchmod(child_fd, stat.S_IMODE(os.fstat(child_fd).st_mode) | stat.S_IWUSR)
            for name in os.listdir(fd):
                if name == marker.name:
                    continue
                if stat.S_ISDIR(os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode):
                    shutil.rmtree(name, dir_fd=fd)
                else:
                    os.unlink(name, dir_fd=fd)
            if not os.path.samestat(st, root.lstat()):
                raise ValueError("Snapshot root is no longer owned by this episode")
            os.unlink(marker.name, dir_fd=fd)
            root.rmdir()
    return True


def cleanup_episode_snapshot(snapshot_dir: str | Path, owner: str) -> bool:
    root = Path(snapshot_dir)
    removed_stage = _remove_owned_snapshot(_episode_stage(root, owner), owner)
    return _remove_owned_snapshot(root, owner) or removed_stage


def snapshot_episode_outputs(
    workspace: str | Path,
    snapshot_dir: str | Path,
    *,
    owner: str,
    initial_snapshot: dict[str, Any] | None = None,
    full_workspace: bool = False,
) -> dict[str, Any]:
    if full_workspace:
        import snapshot
        root, = snapshot._normalize_roots([workspace])
        snapshot._check_parents(Path(os.path.abspath(snapshot_dir)))
    else:
        root = Path(workspace).resolve(strict=True)
    snap_root = _snapshot_root(root, snapshot_dir, full_workspace=full_workspace)
    if os.path.lexists(snap_root):
        raise FileExistsError(f"Snapshot directory already exists: {snap_root}")
    snap_root.parent.mkdir(parents=True, exist_ok=True)
    stage = _episode_stage(snap_root, owner)
    stage.mkdir(mode=0o700)
    published = False
    try:
        with _snapshot_directory(stage) as (directory, st, fd):
            _owner_marker(directory, owner, st).touch(exist_ok=False)
            meta = _write_snapshot(
                root, directory, initial_snapshot,
                identity=[st.st_dev, st.st_ino], full_workspace=full_workspace, anchor_fd=fd,
            )
            if fd is None:
                _make_tree_readonly(directory)
            else:
                for child in directory.iterdir():
                    _make_tree_readonly(child)
                os.fchmod(fd, stat.S_IMODE(st.st_mode) & ~0o222)
            if not os.path.samestat(st, stage.lstat()):
                raise ValueError("Snapshot staging directory is no longer owned by this episode")
            _publish_snapshot(stage, snap_root)
            published = True
    finally:
        if not published:
            _remove_owned_snapshot(stage, owner)
    return meta


def snapshot_outputs(
    workspace: str | Path,
    snapshot_dir: str | Path,
    *,
    initial_snapshot: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Create a byte-identical pre-Turn-2 snapshot of deliverables outside the workspace."""
    root = Path(workspace).resolve(strict=True)
    snap_root = _snapshot_root(root, snapshot_dir)
    if _is_default_snapshot_root(snap_root):
        return snapshot_episode_outputs(root, snap_root, owner=uuid.uuid4().hex, initial_snapshot=initial_snapshot)
    snap_root.parent.mkdir(parents=True, exist_ok=True)
    if os.path.lexists(snap_root):
        previous_meta, previous_outputs = _load_snapshot(root, snap_root)
        if "snapshot_identity" in previous_meta:
            raise FileExistsError("Cannot refresh an episode-owned snapshot")
    else:
        previous_outputs = None
    staging = Path(tempfile.mkdtemp(dir=snap_root.parent, prefix=f"{snap_root.name}.partial-"))
    undo = ExitStack()
    try:
        meta = _write_snapshot(root, staging, initial_snapshot)
        if previous_outputs is None:
            staging.rename(snap_root)
        else:
            files = snap_root / "files"
            backup = staging / "previous"
            backup.mkdir()
            for index, (src, _) in enumerate(previous_outputs.values()):
                saved = src.rename(backup / str(index))
                undo.callback(saved.rename, src)
            for record in meta["snapshotted_outputs"]:
                relative = _relative_path(record["relpath"])
                for parent in reversed(relative.parents):
                    if not parent.parts:
                        continue
                    folder = files / parent
                    try:
                        folder.mkdir()
                    except FileExistsError:
                        if _entry_kind(folder) != "directory":
                            raise ValueError("Snapshot path traverses a non-directory") from None
                    else:
                        undo.callback(folder.rmdir)
                dest = files / relative
                try:
                    dest.lstat()
                except FileNotFoundError:
                    pass
                else:
                    raise FileExistsError(f"Snapshot output would replace an unowned entry: {relative}")
                staged = staging / "files" / relative
                staged.rename(dest)
                undo.callback(dest.rename, staged)
            (staging / "snapshot_meta.json").replace(snap_root / "snapshot_meta.json")
        undo.pop_all()
    finally:
        undo.close()
        shutil.rmtree(staging, ignore_errors=True)
    return meta


def _write_snapshot(
    root: Path, snap_root: Path, initial_snapshot: dict[str, Any] | None,
    *, identity: list[int] | None = None, full_workspace: bool = False, anchor_fd: int | None = None,
) -> dict[str, Any]:
    files_dir = snap_root / "files"
    if full_workspace:
        import snapshot
        snapshot._ensure_directory(Path("files") if anchor_fd is not None else files_dir, anchor_fd)
    else:
        files_dir.mkdir()

    if full_workspace:
        captured_entries = snapshot._walk_inventory(root)
        pre_turn2_entries = {rel: kind for rel, (kind, _) in captured_entries.items()}
    else:
        pre_turn2_entries = _inventory(root)
    for relpath in pre_turn2_entries:
        _relative_path(relpath, full_workspace=full_workspace)
    if full_workspace:
        if any(kind != "file" and not snapshot._is_directory_record(kind)
               and not kind.startswith(("link:0:", "link:1:"))
               for kind in pre_turn2_entries.values()):
            raise ValueError("Snapshot contains an unsupported workspace entry")
        remaining = snapshot.MAX_SNAPSHOT_TOTAL_BYTES
        paths = sorted(rel for rel, kind in pre_turn2_entries.items() if kind == "file")
    else:
        manifest = build_workspace_manifest(root, initial_snapshot=initial_snapshot)
        if not manifest["inventory_complete"]:
            raise ValueError("Cannot snapshot an incomplete workspace inventory")
        paths = [record["relpath"] for record in manifest["outputs"]]

    snapshotted: list[dict[str, Any]] = []
    for rel_p in paths:
        relative = _relative_path(rel_p, full_workspace=full_workspace)
        if pre_turn2_entries.get(rel_p) != "file":
            raise ValueError("Deliverable inventory changed before snapshot")
        src = _regular_path(root, relative)
        dest = files_dir / relative
        if full_workspace:
            data, version = snapshot._capture_regular(
                src, min(snapshot.MAX_SNAPSHOT_FILE_BYTES, remaining)
            )
            if version != captured_entries[rel_p][1]:
                raise ValueError("File changed before snapshot read")
            target = dest.relative_to(snap_root) if anchor_fd is not None else dest
            for parent in reversed(list(dest.parents)[:len(relative.parts) - 1]):
                snapshot._ensure_directory(parent.relative_to(snap_root) if anchor_fd is not None else parent,
                                           anchor_fd)
            with snapshot._parent_directory(target, anchor_fd) as (name, fd):
                with snapshot._create_regular(name, fd) as handle:
                    handle.write(data)
            remaining -= len(data)
            digest = hashlib.sha256(data).hexdigest()
            size = len(data)
        else:
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dest)
            digest = _sha256_file(dest)
            size = dest.stat().st_size
        record = {
            "relpath": rel_p,
            "size_bytes": size,
            "sha256": digest,
        }
        if full_workspace:
            record["mode"] = version[-1]
        snapshotted.append(record)

    if full_workspace and snapshot._walk_inventory(root) != captured_entries:
        raise ValueError("Snapshot inventory changed during capture")
    meta = {
        "schema_version": SCHEMA_VERSION,
        "workspace_real": str(root),
        "created_epoch": time.time(),
        "pre_turn2_entries": pre_turn2_entries,
        "snapshotted_outputs": snapshotted,
    }
    if identity is not None:
        meta["snapshot_identity"] = identity
    if full_workspace:
        meta["full_workspace"] = True
    meta_path = snap_root / "snapshot_meta.json"
    serialized = json.dumps(meta, indent=2, sort_keys=True) + "\n"
    if full_workspace:
        target = meta_path.relative_to(snap_root) if anchor_fd is not None else meta_path
        with snapshot._parent_directory(target, anchor_fd) as (name, fd):
            with snapshot._create_regular(name, fd) as handle:
                handle.write(serialized.encode("utf-8"))
    else:
        with meta_path.open("x", encoding="utf-8") as handle:
            handle.write(serialized)
    return meta


def _load_snapshot(
    root: Path, snap_root: Path, expected_snapshot: dict[str, Any] | None = None,
    *, anchor_fd: int | None = None,
) -> tuple[dict[str, Any], dict[Path, tuple[Path, str]]]:
    meta_path = snap_root / "snapshot_meta.json"
    full_workspace = expected_snapshot is not None and expected_snapshot.get("full_workspace") is True
    if full_workspace:
        import snapshot
        meta = json.loads(snapshot._read_regular_bounded(
            meta_path.relative_to(snap_root) if anchor_fd is not None else meta_path,
            snapshot.MAX_SNAPSHOT_FILE_BYTES, anchor_fd,
        ))
    else:
        if _entry_kind(meta_path) != "file":
            raise ValueError("Snapshot metadata is not a regular file")
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    if (not isinstance(meta, dict) or meta.get("workspace_real") != str(root)
            or meta.get("schema_version") != SCHEMA_VERSION
            or (expected_snapshot is not None and meta != expected_snapshot)):
        raise ValueError("Snapshot does not match the selected workspace or episode")
    if "snapshot_identity" in meta:
        st = snap_root.stat()
        if meta["snapshot_identity"] != [st.st_dev, st.st_ino]:
            raise ValueError("Snapshot directory no longer matches the episode")
    files_dir = snap_root / "files"
    if _entry_kind(files_dir) != "directory":
        raise ValueError("Snapshot files must be a regular directory")
    pre = meta.get("pre_turn2_entries")
    outputs = meta.get("snapshotted_outputs")
    if not isinstance(pre, dict) or not isinstance(outputs, list):
        raise ValueError("Missing snapshot inventory")
    if full_workspace != (meta.get("full_workspace") is True):
        raise ValueError("Full workspace rollback requires the episode snapshot receipt")
    paths = {_relative_path(rel, full_workspace=full_workspace): kind for rel, kind in pre.items()}
    is_directory = snapshot._is_directory_record if full_workspace else lambda kind: kind == "directory"
    if (full_workspace and not snapshot._is_directory_record(pre.get(".", ""))) or len(paths) != len(pre) or any(
        (not isinstance(kind, str) or not (
            kind == "file" or is_directory(kind)
            or (kind.startswith(("link:0:", "link:1:")) if full_workspace
                else kind in ("link", "junction", "special"))
        ))
        or (not full_workspace and kind in ("directory", "junction")
            and os.path.normcase(path.name) in PRUNE_DIRS)
        or (not path.parts and not is_directory(kind))
        or any((parent.parts or full_workspace) and not is_directory(paths.get(parent, ""))
               for parent in path.parents)
        for path, kind in paths.items()
    ):
        raise ValueError("Invalid snapshot inventory")
    restore: dict[Path, tuple[Path, str]] = {}
    for item in outputs:
        if not isinstance(item, dict):
            raise ValueError("Invalid snapshot output")
        relative = _relative_path(item.get("relpath"), full_workspace=full_workspace)
        expected = item.get("sha256")
        if (paths.get(relative) != "file" or relative in restore
                or not isinstance(expected, str) or not re.fullmatch(r"[0-9a-f]{64}", expected)
                or type(item.get("size_bytes")) is not int):
            raise ValueError("Invalid snapshot output")
        if full_workspace:
            if type(item.get("mode")) is not int or not 0 <= item["mode"] <= 0o7777:
                raise ValueError("Invalid snapshot file mode")
            src = files_dir / relative
            digest, size = snapshot._sha256_regular(
                src.relative_to(snap_root) if anchor_fd is not None else src,
                min(item["size_bytes"], snapshot.MAX_SNAPSHOT_FILE_BYTES), anchor_fd,
            )
        else:
            src = _regular_path(files_dir, relative)
            digest, size = _sha256_file(src), src.stat().st_size
        if size != item["size_bytes"] or digest != expected:
            raise ValueError("Snapshot output does not match its saved digest")
        restore[relative] = (src, expected)
    if full_workspace and set(restore) != {path for path, kind in paths.items() if kind == "file"}:
        raise ValueError("Snapshot does not cover the regular-file inventory")
    return meta, restore


def rollback_outputs(
    workspace: str | Path, snapshot_dir: str | Path, *, expected_snapshot: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Restore pre-Turn-2 deliverables byte-identically and delete newly created Turn-2 files."""
    full_workspace = expected_snapshot is not None and expected_snapshot.get("full_workspace") is True
    if full_workspace:
        if "snapshot_identity" not in expected_snapshot:
            raise ValueError("Full workspace rollback requires the episode snapshot identity")
        import snapshot
        root = snapshot._workspace_root_path(workspace)
        snapshot._check_parents(Path(os.path.abspath(snapshot_dir)))
    else:
        root = Path(workspace).resolve(strict=True)
    snap_root = _snapshot_root(root, snapshot_dir, full_workspace=full_workspace)
    if _is_default_snapshot_root(snap_root) or (
        expected_snapshot is not None and "snapshot_identity" in expected_snapshot
    ):
        with _snapshot_directory(snap_root) as (directory, _, fd):
            meta, restore = _load_snapshot(root, directory, expected_snapshot, anchor_fd=fd)
            if full_workspace:
                snapshot._prepare_workspace_root(root)
            return _restore_outputs(root, meta, restore, snapshot_dir=directory, anchor_fd=fd)
    meta, restore = _load_snapshot(root, snap_root, expected_snapshot)
    return _restore_outputs(root, meta, restore)


def _restore_outputs(
    root: Path, meta: dict[str, Any], restore: dict[Path, tuple[Path, str]],
    *, snapshot_dir: Path | None = None, anchor_fd: int | None = None,
) -> dict[str, Any]:
    pre = meta["pre_turn2_entries"]
    full_workspace = meta.get("full_workspace") is True
    if full_workspace:
        import snapshot
    paths = {_relative_path(rel, full_workspace=full_workspace) for rel in pre}

    failures: list[str] = []
    inventory = ({rel: kind for rel, (kind, _) in
                  snapshot._walk_inventory(root, failures=failures, recover=True).items()}
                 if full_workspace else _inventory(root))
    now = [(rel, _relative_path(rel, full_workspace=full_workspace), kind)
           for rel, kind in sorted(inventory.items(), reverse=True)]
    blocked: set[Path] = set()
    existing_directories: set[Path] = set()
    for relative in restore:
        if full_workspace:
            continue
        try:
            for parent in reversed(relative.parents):
                if parent.parts and (
                    _entry_kind(root / parent) != "directory"
                    or (not full_workspace and os.path.normcase(parent.name) in PRUNE_DIRS)
                ):
                    raise ValueError("Deliverable parent is not a visible regular directory")
            if _entry_kind(root / relative) in ("directory", "junction"):
                if not full_workspace and os.path.normcase(relative.name) in PRUNE_DIRS:
                    raise ValueError("Deliverable path is pruned")
                existing_directories.add(relative)
        except FileNotFoundError:
            pass
        except (OSError, ValueError):
            blocked.add(relative)
            failures.append(relative.as_posix())

    deleted_new_files: list[str] = []
    for rel_p, relative, kind in now:
        if relative not in paths or (
            full_workspace and kind.partition(":")[0] != pre[rel_p].partition(":")[0]
        ):
            path = root / relative
            try:
                if full_workspace:
                    snapshot._with_directory_access(path.parent, snapshot._remove_entry, path, kind)
                elif kind in ("directory", "junction"):
                    path.rmdir()
                else:
                    path.unlink()
                if kind.partition(":")[0] != "directory":
                    deleted_new_files.append(rel_p)
            except (OSError, ValueError):
                failures.append(rel_p)

    if full_workspace:
        for rel, kind in sorted(pre.items()):
            if snapshot._is_directory_record(kind) and not snapshot._is_directory_record(inventory.get(rel, "")):
                try:
                    folder = root / _relative_path(rel, full_workspace=True)
                    snapshot._with_directory_access(folder.parent, snapshot._ensure_directory, folder)
                    snapshot._set_directory_mode(folder)
                except (OSError, ValueError):
                    failures.append(rel)
        for rel, entry in sorted(pre.items()):
            if entry.startswith("link:") and inventory.get(rel) != entry:
                try:
                    path = root / _relative_path(rel, full_workspace=True)
                    snapshot._with_directory_access(path.parent, snapshot._restore_link, path, entry)
                except (OSError, ValueError):
                    failures.append(rel)

    records = {item["relpath"]: item for item in meta["snapshotted_outputs"]}
    restored_files: list[dict[str, Any]] = []
    for relative, (src, expected_sha) in restore.items():
        if relative in blocked:
            continue
        dst = root / relative
        pending = None
        try:
            if full_workspace:
                record = records[relative.as_posix()]
                if snapshot._regular_matches(dst, expected_sha, record["size_bytes"], record["mode"]):
                    actual_sha = expected_sha
                else:
                    data = snapshot._read_regular_bounded(
                        src.relative_to(snapshot_dir) if snapshot_dir is not None and anchor_fd is not None else src,
                        snapshot.MAX_SNAPSHOT_FILE_BYTES, anchor_fd,
                    )
                    actual_sha = snapshot._with_directory_access(
                        dst.parent, snapshot._restore_regular, dst, data, expected_sha, record["mode"],
                    )
            else:
                dst.parent.mkdir(parents=True, exist_ok=True)
                with tempfile.NamedTemporaryFile(dir=dst.parent, delete=False) as handle:
                    pending = Path(handle.name)
                shutil.copyfile(src, pending)
                if relative in existing_directories:
                    dst.rmdir()
                os.replace(pending, dst)
                pending = None
                actual_sha = _sha256_file(_regular_path(root, relative))
        except (OSError, ValueError):
            failures.append(relative.as_posix())
            actual_sha = None
        finally:
            if pending is not None:
                try:
                    pending.unlink(missing_ok=True)
                except OSError:
                    failures.append(relative.as_posix())
        restored_files.append({
            "relpath": relative.as_posix(),
            "expected_sha256": expected_sha,
            "restored_sha256": actual_sha,
            "sha256_match": actual_sha == expected_sha,
        })

    if full_workspace:
        for rel, entry in sorted(pre.items(), key=lambda item: (item[0] != ".", item[0]), reverse=True):
            if snapshot._is_directory_record(entry):
                try:
                    snapshot._set_directory_mode(root / _relative_path(rel, full_workspace=True),
                                                 int(entry.split(":")[1], 8))
                except (OSError, ValueError):
                    failures.append(rel)

    all_hashes_verified = not blocked and all(item["sha256_match"] for item in restored_files)
    if full_workspace:
        verification_failures: list[str] = []
        final_versions = snapshot._walk_inventory(root, failures=verification_failures)
        final = {rel: kind for rel, (kind, _) in final_versions.items()}
        for relative, (_, expected_sha) in restore.items():
            try:
                record = records[relative.as_posix()]
                same = snapshot._regular_matches(
                    root / relative, expected_sha, record["size_bytes"], record["mode"],
                )
            except (OSError, ValueError):
                same = False
            if not same:
                verification_failures.append(relative.as_posix())
        if final_versions != snapshot._walk_inventory(root, failures=verification_failures):
            verification_failures.append("post_rollback_inventory_changed")
        failures.extend(verification_failures)
        all_hashes_verified = all_hashes_verified and not verification_failures and final == pre
    else:
        final = _inventory(root)
    failures.extend(rel for rel in pre.keys() | final.keys() if pre.get(rel) != final.get(rel))
    return {
        "schema_version": SCHEMA_VERSION,
        "workspace_real": str(root),
        "restored_files": restored_files,
        "deleted_new_files": sorted(deleted_new_files),
        "all_hashes_verified": all_hashes_verified,
        "failures": sorted(set(failures)),
        "rollback_complete": all_hashes_verified and not failures,
    }


def validate_post_turn2(
    before_manifest: dict[str, Any],
    after_manifest: dict[str, Any],
    readiness_result: dict[str, Any] | None,
    *,
    turn2_status: str = "ok",
) -> tuple[bool, str]:
    """Validate Turn-2 outputs; returns (False, reason) to trigger auto-rollback on regression."""
    if turn2_status != "ok":
        return False, f"turn2_status_{turn2_status}"

    if any(m.get("inventory_complete") is not True for m in (before_manifest, after_manifest)):
        return False, "manifest_inventory_incomplete"

    if readiness_result is not None and readiness_result.get("passed") is not True:
        findings = readiness_result.get("findings") or []
        first = str(findings[0])[:120] if findings else "unknown"
        return False, f"readiness_failed:{first}"

    before_outputs = {
        r["relpath"]: r for r in (before_manifest.get("outputs") or []) if r.get("relpath")
    }
    after_outputs = {
        r["relpath"]: r for r in (after_manifest.get("outputs") or []) if r.get("relpath")
    }
    if not after_outputs:
        return False, "all_outputs_missing"

    for rel_p, b_rec in sorted(before_outputs.items()):
        a_rec = after_outputs.get(rel_p)
        if a_rec is None:
            return False, f"pre_existing_output_deleted:{rel_p}"
        b_size = int(b_rec.get("size_bytes") or 0)
        a_size = int(a_rec.get("size_bytes") or 0)
        if b_size > 0 and a_size == 0:
            return False, f"output_emptied:{rel_p}"
        if b_size > 0 and a_size / b_size < DESTRUCTIVE_SHRINK_RATIO:
            return False, f"destructive_byte_shrinkage:{rel_p}({b_size}->{a_size})"

        b_meta = b_rec.get("metadata")
        a_meta = a_rec.get("metadata")
        if (
            isinstance(b_meta, dict)
            and isinstance(a_meta, dict)
            and isinstance(b_meta.get("row_count"), int)
            and isinstance(a_meta.get("row_count"), int)
            and not b_meta.get("row_count_truncated")
            and not a_meta.get("row_count_truncated")
            and a_meta["row_count"] < b_meta["row_count"]
        ):
            return (
                False,
                f"destructive_row_loss:{rel_p}({b_meta['row_count']}->{a_meta['row_count']})",
            )

    return True, "validated"


def _format_manifest_section(manifest: dict[str, Any]) -> str:
    lines: list[str] = ["### Workspace Manifest (Read-Only Snapshot)"]
    inputs = manifest.get("inputs") or []
    outputs = manifest.get("outputs") or []

    lines.append(f"Participant-supplied inputs ({len(inputs)}):")
    if not inputs:
        lines.append("- (none)")
    for rec in inputs:
        rel = rec.get("relpath", "")
        sz = rec.get("size_bytes", 0)
        meta = rec.get("metadata", "unknown")
        if meta == "unknown":
            detail = "metadata=unknown"
        elif isinstance(meta, dict):
            if "sheets" in meta:
                sheets = meta.get("sheets") or []
                detail = f"sheets={sheets}"
            elif "header" in meta:
                detail = f"columns={meta.get('header')} rows={meta.get('row_count')}"
            elif meta.get("host_parsed") is False:
                detail = f"size_bytes={sz} (inspect via task-container Python parser)"
            else:
                detail = f"size_bytes={sz}"
        else:
            detail = str(meta)
        lines.append(f"- `{rel}` ({sz} bytes; {detail})")

    lines.append(f"\nCurrent deliverables ({len(outputs)}):")
    if not outputs:
        lines.append("- (none)")
    for rec in outputs:
        rel = rec.get("relpath", "")
        sz = rec.get("size_bytes", 0)
        meta = rec.get("metadata", "unknown")
        if meta == "unknown":
            detail = "metadata=unknown"
        elif isinstance(meta, dict) and "row_count" in meta:
            detail = f"rows={meta.get('row_count')} cols={meta.get('column_count')}"
        elif isinstance(meta, dict) and "line_count" in meta:
            detail = f"lines={meta.get('line_count')}"
        elif isinstance(meta, dict) and "sheets" in meta:
            detail = f"sheets={meta.get('sheets')}"
        elif isinstance(meta, dict) and "top_level_type" in meta:
            detail = f"json={meta.get('top_level_type')}"
        else:
            detail = f"size_bytes={sz}"
        lines.append(f"- `{rel}` ({sz} bytes; {detail})")

    if manifest.get("budget_exceeded"):
        lines.append(
            "\n(Note: host manifest 50 ms budget reached; items marked metadata=unknown must still be inspected inside the task container.)"
        )
    return "\n".join(lines)


def build_verification_prompt(manifest_block: str, sub_deadline_s: int) -> str:
    """Build the opt-in 3-point Turn-2 verification prompt."""
    return (
        "## Independent Post-Solve Verification Pass (IC-W16-V)\n"
        f"You have a bounded verification budget of **{sub_deadline_s} seconds**. "
        "Perform a disciplined, tool-backed audit of your saved final deliverables using Python inside the task container.\n\n"
        f"{manifest_block}\n\n"
        "### Mandatory 3-Point Verification Checklist\n"
        "1. **Prompt & Exclusion Audit (via Python inside the task container):**\n"
        "   - Verify every required output file, required section/column, citation/reference format, unit system, and explicit prohibition/exclusion stated in the task prompt.\n"
        "   - Locate any discrepancy by exact prompt clause and exact artifact location (file + section/row/cell).\n"
        "2. **Source Coverage Audit (via task-container Python parsers across EVERY listed `.xlsx` all sheets, `.csv`, `.pdf`, and `.docx`):**\n"
        "   - Inspect every listed input file (including every sheet of every `.xlsx`, every `.csv`, and every `.pdf`/`.docx` using Python parsers inside the container).\n"
        "   - Trace distinct requirements, constraints, and data items to specific output locations.\n"
        "   - Add any omitted items or split merged sibling obligations, citing each source document's own title/code and filename.\n"
        "   - If a source file or field is unreadable or ambiguous, mark the evidence `unknown`; NEVER invent IDs, values, or rows.\n"
        "3. **Independent Numerical Recomputation (via Python inside the task container against saved final artifacts):**\n"
        "   - Read the saved final deliverables back from disk and independently recompute key calculations in Python: units, rounding, cross-table/formula agreement, and geometry/spacing/capacity bounds.\n\n"
        "### Strict Edit Policy (Additive & Verified-Defect Only)\n"
        "- ONLY add genuinely missing items or fix concrete, tool-verified defects.\n"
        "- NEVER delete, rename, restructure, or reformat existing correct content.\n"
        "- If a check is inconclusive, leave the original artifact untouched.\n"
        "- After any edit, re-verify the modified file on disk with Python, then provide a concise summary of verified findings and edits."
    )


def _cli(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Workspace manifest & snapshot/rollback CLI")
    ap.add_argument(
        "--action",
        choices=("manifest", "snapshot", "rollback"),
        required=True,
    )
    ap.add_argument("--workspace", required=True)
    ap.add_argument("--initial-snapshot-file", default=None)
    ap.add_argument("--snapshot-dir", default=DEFAULT_SNAPSHOT_DIR)
    ap.add_argument("--expect-snapshot-stdin", action="store_true")
    ap.add_argument("--out", default=None)
    args = ap.parse_args(argv)

    if args.action == "rollback":
        expected = json.load(sys.stdin) if args.expect_snapshot_stdin else None
        if args.expect_snapshot_stdin and not isinstance(expected, dict):
            raise ValueError("Expected snapshot metadata must be an object")
        res = rollback_outputs(args.workspace, args.snapshot_dir, expected_snapshot=expected)
    else:
        init_snap = None
        if args.initial_snapshot_file is not None:
            init_snap = json.loads(Path(args.initial_snapshot_file).read_text(encoding="utf-8"))
            if not isinstance(init_snap, dict):
                raise ValueError("Initial snapshot must be an object")
        if args.action == "manifest":
            res = build_workspace_manifest(args.workspace, initial_snapshot=init_snap)
        else:
            res = snapshot_outputs(args.workspace, args.snapshot_dir, initial_snapshot=init_snap)

    out_text = json.dumps(res, sort_keys=True)
    if args.out:
        Path(args.out).write_text(out_text + "\n", encoding="utf-8")
    print(out_text)
    return 1 if args.action == "rollback" and not res["rollback_complete"] else 0


if __name__ == "__main__":
    raise SystemExit(_cli())
