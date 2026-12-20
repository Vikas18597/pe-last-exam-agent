"""Deterministic, symlink-safe, root-bounded workspace snapshot and rollback.

Shared filesystem primitives for ACP and the Stage-2 Session rollback API.
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Callable, Sequence
from contextlib import contextmanager
import hashlib
import inspect
import json
import os
from pathlib import Path, PurePosixPath
import posixpath
import shlex
import stat
from typing import Any
import uuid

MAX_SNAPSHOT_FILE_BYTES = 64 * 1024 * 1024
MAX_SNAPSHOT_TOTAL_BYTES = 128 * 1024 * 1024
MAX_SESSION_SNAPSHOT_FILE_BYTES = 10_000_000  # Matches protocol.MAX_READ_BYTES
MAX_SESSION_SNAPSHOT_TOTAL_BYTES = 64 * 1024 * 1024
HASH_CHUNK_BYTES = 65536
RELAY_MAX_ARG_BYTES = 100_000

_SESSION_CHUNK_BYTES = 24_000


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


def _workspace_root_path(raw_root: str | Path) -> Path:
    raw = Path(raw_root)
    if not raw.is_absolute() or ".." in raw.parts:
        raise ValueError("invalid absolute workspace root")
    root = Path(os.path.abspath(raw))
    if root == Path(root.anchor):
        raise ValueError("filesystem root cannot be restored")
    _check_parents(root.parent)
    return root


def _prepare_workspace_root(raw_root: str | Path) -> Path:
    root = _workspace_root_path(raw_root)
    with _parent_directory(root) as (name, fd):
        try:
            st = os.lstat(root) if fd is None else os.stat(name, dir_fd=fd, follow_symlinks=False)
            kind = _stat_kind(st)
        except FileNotFoundError:
            kind = None
        if kind == "directory":
            return root
        if kind is not None:
            if kind not in ("file", "link"):
                raise ValueError("workspace root is not a regular directory")
            if fd is None:
                _clear_readonly_file(name)
                root.unlink()
            else:
                os.unlink(name, dir_fd=fd)
        if fd is None:
            root.mkdir(mode=0o700)
            st = os.lstat(root)
        else:
            os.mkdir(name, mode=0o700, dir_fd=fd)
            st = os.stat(name, dir_fd=fd, follow_symlinks=False)
        if _stat_kind(st) != "directory":
            raise ValueError("workspace root could not be restored")
    return root


def _check_regular(path: Path) -> os.stat_result:
    _check_parents(path)
    st = path.lstat()
    if _stat_kind(st) != "file":
        raise ValueError("workspace entry is not a regular file")
    return st


@contextmanager
def _parent_directory(path: Path, anchor_fd=None):
    if ".." in path.parts or (anchor_fd is None) != path.is_absolute() or not path.name:
        raise ValueError("invalid workspace path")
    if os.name == "nt":
        _check_parents(path)
        yield path, None
        return
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(path.anchor, flags) if anchor_fd is None else os.dup(anchor_fd)
    try:
        for part in path.parent.parts[int(anchor_fd is None):]:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield path.name, fd
    finally:
        os.close(fd)


def _open_leaf(name, fd, *, writable=False):
    before = os.stat(name, dir_fd=fd, follow_symlinks=False)
    if _stat_kind(before) != "file" or (writable and before.st_nlink != 1):
        raise ValueError("workspace entry is not a regular file")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    flags |= getattr(os, "O_NONBLOCK", 0)
    if writable:
        flags |= os.O_WRONLY
    handle = os.fdopen(os.open(name, flags, dir_fd=fd), "wb" if writable else "rb")
    current = os.fstat(handle.fileno())
    if (_stat_kind(current) != "file" or not os.path.samestat(before, current)
            or (writable and current.st_nlink != 1)):
        handle.close()
        raise ValueError("workspace file changed during open")
    return handle


def _open_regular(path: Path, anchor_fd=None):
    with _parent_directory(path, anchor_fd) as (name, fd):
        return _open_leaf(name, fd)


def _file_version(st: os.stat_result) -> tuple[int, ...]:
    changed = getattr(st, "st_birthtime_ns", st.st_ctime_ns) if os.name == "nt" else st.st_ctime_ns
    return (st.st_size, st.st_mtime_ns, changed, st.st_dev,
            st.st_ino, stat.S_IMODE(st.st_mode))


def _read_regular_bounded(path: Path, limit: int, anchor_fd=None) -> bytes:
    return _capture_regular(path, limit, anchor_fd)[0]


def _capture_regular(path: Path, limit: int, anchor_fd=None) -> tuple[bytes, tuple[int, ...]]:
    with _open_regular(path, anchor_fd) as handle:
        st = os.fstat(handle.fileno())
        if st.st_size > limit:
            raise ValueError("file exceeds read bound")
        raw = handle.read(st.st_size + 1)
        if len(raw) != st.st_size or _file_version(st) != _file_version(os.fstat(handle.fileno())):
            raise OSError("file changed during read")
        return raw, _file_version(st)


def _entry_metadata(path: Path) -> tuple[os.stat_result, str]:
    with _parent_directory(path) as (name, fd):
        st = os.stat(name, dir_fd=fd, follow_symlinks=False)
        if not stat.S_ISLNK(st.st_mode):
            kind = _stat_kind(st)
            return st, f"directory:{stat.S_IMODE(st.st_mode):04o}" if kind == "directory" else kind
        is_dir = bool(getattr(st, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_DIRECTORY", 0))
        return st, f"link:{int(is_dir)}:{os.readlink(name, dir_fd=fd)}"


def _entry_record(path: Path) -> str:
    return _entry_metadata(path)[1]


def _set_directory_mode(path: Path, mode: int | None = None):
    with _parent_directory(path) as (name, fd):
        st = os.stat(name, dir_fd=fd, follow_symlinks=False)
        if _stat_kind(st) != "directory":
            raise ValueError("invalid restore directory")
        current = stat.S_IMODE(st.st_mode)
        desired = (current | 0o700) if mode is None else mode
        if current != desired:
            if os.name != "nt":
                os.chmod(name, desired, dir_fd=fd, follow_symlinks=False)
            elif mode is not None:
                os.chmod(name, desired)


def _with_directory_access(directory, operation, *args, **kwargs):
    try:
        return operation(*args, **kwargs)
    except PermissionError:
        _set_directory_mode(directory)
        return operation(*args, **kwargs)


def _inventory_children(directory, include_git=False):
    with _parent_directory(directory / ".inventory") as (_, fd):
        if fd is not None:
            os.stat(".", dir_fd=fd)
        names = os.listdir(directory if fd is None else fd)
    return [directory / name for name in sorted(names)
            if include_git or os.path.normcase(name) != ".git"]


def _is_directory_record(entry: str) -> bool:
    if not isinstance(entry, str):
        return False
    mode = entry.removeprefix("directory:")
    return mode != entry and len(mode) == 4 and all(c in "01234567" for c in mode)


def _restore_link(path: Path, record: str):
    _, is_dir, target = record.split(":", 2)
    with _parent_directory(path) as (name, fd):
        pending = _pending_name(path, uuid.uuid4().hex, fd)
        os.symlink(target, pending, target_is_directory=is_dir == "1", dir_fd=fd)
        try:
            os.replace(pending, name, src_dir_fd=fd, dst_dir_fd=fd)
        finally:
            try:
                os.unlink(pending, dir_fd=fd)
            except FileNotFoundError:
                pass


def _ensure_directory(path: Path, anchor_fd=None):
    with _parent_directory(path, anchor_fd) as (name, fd):
        try:
            os.mkdir(name, dir_fd=fd)
        except FileExistsError:
            if _stat_kind(os.stat(name, dir_fd=fd, follow_symlinks=False)) != "directory":
                raise ValueError("invalid restore directory")


def _clear_readonly_file(name):
    try:
        st = os.stat(name, follow_symlinks=False)
    except FileNotFoundError:
        return
    if _stat_kind(st) == "file" and not st.st_mode & stat.S_IWRITE:
        os.chmod(name, stat.S_IWRITE | stat.S_IREAD)


def _remove_entry(path: Path, kind: str):
    with _parent_directory(path) as (name, fd):
        try:
            kind = kind.partition(":")[0]
            if _stat_kind(os.stat(name, dir_fd=fd, follow_symlinks=False)) != kind:
                raise ValueError("workspace entry kind changed")
            if kind in ("directory", "junction"):
                os.rmdir(name, dir_fd=fd)
            else:
                if os.name == "nt" and kind == "file":
                    _clear_readonly_file(name)
                os.unlink(name, dir_fd=fd)
        except FileNotFoundError:
            pass


def _create_regular(name, fd):
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    return os.fdopen(os.open(name, flags, 0o600, dir_fd=fd), "wb")


def _replace_leaf(pending, name, fd, expected_sha, expected_size, mode, identity=None):
    with _open_leaf(pending, fd) as handle:
        st = os.fstat(handle.fileno())
        if identity is not None and identity != [st.st_dev, st.st_ino]:
            raise ValueError("restore staging file changed")
        if st.st_size != expected_size or hashlib.file_digest(handle, "sha256").hexdigest() != expected_sha:
            raise ValueError("restore bytes do not match snapshot")
        if _file_version(st) != _file_version(os.fstat(handle.fileno())):
            raise ValueError("restore staging file changed")
        if os.name != "nt":
            os.fchmod(handle.fileno(), mode)
    if not os.path.samestat(st, os.stat(pending, dir_fd=fd, follow_symlinks=False)):
        raise ValueError("restore staging file changed")
    if os.name == "nt":
        _clear_readonly_file(name)
    os.replace(pending, name, src_dir_fd=fd, dst_dir_fd=fd)
    if os.name == "nt" and stat.S_IMODE(st.st_mode) != mode:
        os.chmod(name, mode)
    with _open_leaf(name, fd) as handle:
        st = os.fstat(handle.fileno())
        if st.st_size != expected_size or stat.S_IMODE(st.st_mode) != mode:
            raise ValueError("restored file size or mode changed")
        digest = hashlib.file_digest(handle, "sha256").hexdigest()
        if _file_version(st) != _file_version(os.fstat(handle.fileno())):
            raise ValueError("restored file changed during verification")
        return digest


def _pending_name(path: Path, token: str, fd):
    name = ".devg-restore-" + uuid.UUID(hex=token).hex
    return name if fd is not None else path.with_name(name)


def _regular_matches(path: Path, expected_sha: str, size: int, mode: int) -> bool:
    try:
        with _open_regular(path) as handle:
            st = os.fstat(handle.fileno())
            if st.st_size != size or stat.S_IMODE(st.st_mode) != mode:
                return False
            digest = hashlib.sha256()
            remaining = size
            while chunk := handle.read(min(65536, remaining + 1)):
                remaining -= len(chunk)
                if remaining < 0:
                    return False
                digest.update(chunk)
            return (remaining == 0 and digest.hexdigest() == expected_sha
                    and _file_version(st) == _file_version(os.fstat(handle.fileno())))
    except (FileNotFoundError, PermissionError, ValueError):
        return False


def _restore_regular(path: Path, data: bytes, expected_sha: str, mode: int) -> str:
    with _parent_directory(path) as (name, fd):
        pending = _pending_name(path, uuid.uuid4().hex, fd)
        handle = _create_regular(pending, fd)
        try:
            with handle:
                handle.write(data)
            return _replace_leaf(pending, name, fd, expected_sha, len(data), mode)
        finally:
            try:
                os.unlink(pending, dir_fd=fd)
            except FileNotFoundError:
                pass


_PATH_SCRIPT = "import os, stat\nfrom pathlib import Path\nfrom contextlib import contextmanager\n" + "\n".join(
    inspect.getsource(fn)
    for fn in (_stat_kind, _entry_kind, _check_parents, _parent_directory, _open_leaf,
               _open_regular, _entry_metadata, _entry_record, _set_directory_mode, _file_version)
)


def _is_within_root(root_real: str, candidate: str) -> bool:
    try:
        return os.path.commonpath([root_real, candidate]) == root_real
    except ValueError:
        return False


def _normalize_roots(roots: Sequence[str | Path], *, keep_missing: bool = False) -> list[Path]:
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
            if not keep_missing:
                continue
        else:
            if kind != "directory":
                raise ValueError(f"Root is not a regular directory: {raw}")
        key = str(p)
        if key not in seen:
            seen.add(key)
            canonical.append(p)
    canonical.sort(key=str)
    return canonical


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


def _walk_inventory(
    root: Path, *, failures: list[str] | None = None, recover: bool = False,
    include_git: bool = False,
) -> dict[str, tuple[str, tuple[int, ...]]]:
    """Returns the workspace inventory (excluding .git) without following links."""
    root_stat, root_kind = _entry_metadata(root)
    records = {".": (root_kind, _file_version(root_stat))}
    stack: list[Path] = [root]
    while stack:
        current = stack.pop()
        try:
            _check_parents(current)
            if _entry_kind(current) != "directory":
                raise ValueError("workspace directory changed during inventory")
            children = (_with_directory_access(current, _inventory_children, current, include_git)
                        if recover else _inventory_children(current, include_git))
        except OSError:
            if failures is None:
                raise
            failures.append(current.relative_to(root).as_posix())
            continue
        for child in children:
            rel = child.relative_to(root).as_posix()
            try:
                st, kind = _entry_metadata(child)
            except OSError:
                if failures is None:
                    raise
                failures.append(rel)
                continue
            records[rel] = (kind, _file_version(st))
            if _is_directory_record(kind):
                stack.append(child)
    return dict(sorted(records.items()))


def restore_local_workspace(root: Path, entries, files) -> None:
    if entries:
        root = _prepare_workspace_root(root)
    else:
        try:
            root = _workspace_root_path(root)
            kind = _entry_record(root)
        except FileNotFoundError:
            return
        if not _is_directory_record(kind):
            _with_directory_access(root.parent, _remove_entry, root, kind)
            return
    current = _walk_inventory(root, recover=True, include_git=True)
    for rel in sorted(current, key=lambda path: len(Path(path).parts), reverse=True):
        kind = current[rel][0]
        original = entries.get(rel)
        if original is None or kind.partition(":")[0] != original[0].partition(":")[0]:
            _with_directory_access((root / rel).parent, _remove_entry, root / rel, kind)
    for rel, (kind, _) in entries.items():
        leaf = root / rel
        if _is_directory_record(kind):
            if rel != ".":
                _with_directory_access(leaf.parent, _ensure_directory, leaf)
        elif kind == "file":
            data, digest, mode = files[rel]
            if not _regular_matches(leaf, digest, len(data), mode):
                _with_directory_access(leaf.parent, _restore_regular, leaf, data, digest, mode)
        elif current.get(rel, (None,))[0] != kind:
            _with_directory_access(leaf.parent, _restore_link, leaf, kind)
    for rel in reversed(entries):
        kind = entries[rel][0]
        if _is_directory_record(kind):
            _set_directory_mode(root / rel, int(kind.split(":")[1], 8))


def _sha256_regular(path: Path, limit: int = MAX_SNAPSHOT_FILE_BYTES, anchor_fd=None) -> tuple[str, int]:
    hasher = hashlib.sha256()
    total = 0
    with _open_regular(path, anchor_fd) as fh:
        st = os.fstat(fh.fileno())
        if st.st_size > limit:
            raise ValueError("file exceeds verification limit")
        while True:
            chunk = fh.read(HASH_CHUNK_BYTES)
            if not chunk:
                break
            total += len(chunk)
            if total > limit:
                raise ValueError("file exceeds verification limit")
            hasher.update(chunk)
        if total != st.st_size or _file_version(st) != _file_version(os.fstat(fh.fileno())):
            raise ValueError("file changed during verification")
    return hasher.hexdigest(), total


def _validate_posix_session_path(path: str, allowed_roots: Sequence[str], *, allow_root=False) -> str:
    if not isinstance(path, str) or not path or "\0" in path or not path.startswith("/"):
        raise ValueError(f"Invalid container path: {path!r}")
    parts = PurePosixPath(path).parts
    if ".." in parts:
        raise ValueError(f"Path traversal rejected: {path!r}")
    normalized = posixpath.normpath(path)
    if normalized == "/":
        raise ValueError(f"Root path cannot be snapshotted: {path!r}")
    if not any((allow_root and normalized == posixpath.normpath(r))
               or normalized.startswith(posixpath.normpath(r).rstrip("/") + "/")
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
    *,
    max_file_bytes: int = MAX_SESSION_SNAPSHOT_FILE_BYTES,
    max_total_bytes: int = MAX_SESSION_SNAPSHOT_TOTAL_BYTES,
    allowed_roots: Sequence[str],
    deadline: float | None = None,
) -> dict[str, Any]:
    """Captures workspace inventory and exact regular file bytes over a PLE Session.

    Fails closed (returns ``{"ok": False, "error": ...}``) if any path is invalid,
    unreadable, or exceeds configured byte bounds.
    """
    files: dict[str, dict[str, Any]] = {}
    total_bytes = 0
    try:
        from harness.gate_bridge import PreExitGateBridge

        roots = list(dict.fromkeys(_validate_posix_session_path(root, allowed_roots, allow_root=True)
                                   for root in allowed_roots))
        bridge = PreExitGateBridge()
        entries = await bridge._workspace_inventory(session, roots=roots, deadline=deadline)
        inventory = {_validate_posix_session_path(p, allowed_roots, allow_root=_is_directory_record(kind)): kind
                     for p, (kind, _) in entries.items()}
        if any(kind != "file" and not _is_directory_record(kind) and not kind.startswith(("link:0:", "link:1:"))
               for kind in inventory.values()):
            raise ValueError("snapshot contains an unsupported workspace entry")
        for fp in sorted(p for p, kind in inventory.items() if kind == "file"):
            data, version = await _session_read(
                session, fp, min(max_file_bytes, max_total_bytes - total_bytes), deadline,
            )
            if version != entries[fp][1]:
                raise ValueError("file changed before snapshot read")
            total_bytes += len(data)
            files[fp] = {
                "data": data,
                "sha256": hashlib.sha256(data).hexdigest(),
                "size_bytes": len(data),
                "mode": version[-1],
            }
        if await bridge._workspace_inventory(session, roots=roots, deadline=deadline) != entries:
            raise ValueError("snapshot inventory changed during capture")
    except Exception as exc:
        if _is_cancelled_exc(exc):
            raise
        return {"ok": False, "error": "snapshot_unavailable"}

    return {
        "ok": True,
        "error": None,
        "files": files,
        "pre_repair_inventory": inventory,
        "total_bytes": total_bytes,
    }


_SESSION_FILES = _PATH_SCRIPT + "\nimport base64, hashlib, json, sys, uuid\n" + "\n".join(
    inspect.getsource(fn)
    for fn in (_workspace_root_path, _prepare_workspace_root, _with_directory_access,
               _clear_readonly_file,
               _ensure_directory, _remove_entry,
               _create_regular, _replace_leaf, _pending_name,
               _regular_matches, _restore_link)
) + """
def open_chunk(path, req):
    with _parent_directory(path) as (name, fd):
        pending = _pending_name(path, req["token"], fd)
        return _open_leaf(pending, fd, writable=True) if req["offset"] else _create_regular(pending, fd)

req = json.loads(sys.argv[1])
if req["op"] == "unlink":
    removed = []
    for raw, kind in req["entries"].items():
        path = Path(raw)
        try:
            if raw in req["workspace_roots"]:
                _remove_entry(path, kind)
            else:
                _with_directory_access(path.parent, _remove_entry, path, kind)
        except (OSError, ValueError):
            continue
        removed.append(raw)
    print(json.dumps({"removed": removed}))
else:
    path = Path(req["path"])
    if req["op"] == "mkdir":
        _with_directory_access(path.parent, _ensure_directory, path)
        _set_directory_mode(path)
        print("{}")
    elif req["op"] == "prepare_root":
        _prepare_workspace_root(path)
        print("{}")
    elif req["op"] == "directory_mode":
        _set_directory_mode(path, req["mode"])
        print("{}")
    elif req["op"] == "entry":
        print(json.dumps({"entry": _entry_record(path)}))
    elif req["op"] == "restore_link":
        _with_directory_access(path.parent, _restore_link, path, req["entry"])
        print("{}")
    elif req["op"] == "matches":
        print(json.dumps({"matches": _regular_matches(path, req["sha256"], req["size"], req["mode"])}))
    elif req["op"] == "read":
        with _open_regular(path) as handle:
            st = os.fstat(handle.fileno())
            if st.st_size > req["limit"]:
                raise ValueError("file exceeds snapshot limit")
            handle.seek(req["offset"])
            raw = handle.read(req["length"])
            identity = _file_version(st)
            if identity != _file_version(os.fstat(handle.fileno())):
                raise ValueError("file changed during read")
            print(json.dumps({"identity": identity, "data": base64.b64encode(raw).decode("ascii")}))
    elif req["op"] == "write":
        with _with_directory_access(path.parent, open_chunk, path, req) as handle:
            offset = req["offset"]
            st = os.fstat(handle.fileno())
            identity = [st.st_dev, st.st_ino]
            if st.st_size != offset or (offset and req["identity"] != identity):
                raise ValueError("restore staging size changed")
            handle.seek(offset)
            handle.write(base64.b64decode(req["data"], validate=True))
        print(json.dumps({"identity": identity}))
    else:
        with _parent_directory(path) as (name, fd):
            pending = _pending_name(path, req["token"], fd)
            if req["op"] == "finish":
                actual = _replace_leaf(pending, name, fd, req["sha256"], req["size"], req["mode"], req["identity"])
                print(json.dumps({"sha256": actual}))
            elif req["op"] == "discard":
                try:
                    os.unlink(pending, dir_fd=fd)
                except FileNotFoundError:
                    pass
                print("{}")
            else:
                raise ValueError("invalid snapshot command")
"""


async def _session_file_command(
    session: Any, request: dict[str, Any], *, deadline: float | None = None,
    on_dispatch: Callable[[], None] | None = None,
) -> dict[str, Any]:
    cmd = (
        "PY=$(command -v python3 || command -v python) && "
        f'"$PY" -I -B -c {shlex.quote(_SESSION_FILES)} '
        f"{shlex.quote(json.dumps(request))}"
    )
    if len(shlex.quote(cmd).encode("utf-8")) >= RELAY_MAX_ARG_BYTES // 2:
        raise RuntimeError("snapshot command exceeds relay argument limit")
    timeout = 30.0 if deadline is None else min(30.0, deadline - asyncio.get_running_loop().time())
    if timeout <= 0:
        raise TimeoutError("snapshot deadline expired")
    if on_dispatch is not None:
        on_dispatch()
    async with asyncio.timeout(timeout if deadline is not None else None):
        res = await session.exec(cmd, timeout_sec=max(1, int(timeout)))
    if deadline is not None and asyncio.get_running_loop().time() >= deadline:
        raise TimeoutError("snapshot deadline expired")
    if res.get("timed_out") or res.get("truncated") or res.get("exit_code") != 0:
        raise RuntimeError("snapshot command failed")
    result = json.loads(res["output"])
    if not isinstance(result, dict):
        raise ValueError("invalid snapshot command result")
    return result


async def _session_read(
    session: Any, path: str, limit: int, deadline: float | None,
) -> tuple[bytes, tuple[int, ...]]:
    identity = None
    data = bytearray()
    while True:
        receipt = await _session_file_command(session, {
            "op": "read", "path": path, "limit": limit, "offset": len(data),
            "length": _SESSION_CHUNK_BYTES,
        }, deadline=deadline)
        current = receipt["identity"]
        size = current[0]
        if type(size) is not int or not 0 <= size <= limit or (identity is not None and identity != current):
            raise ValueError("file changed during snapshot read")
        identity = current
        chunk = base64.b64decode(receipt["data"], validate=True)
        if len(chunk) != min(_SESSION_CHUNK_BYTES, size - len(data)):
            raise ValueError("incomplete snapshot read")
        data.extend(chunk)
        if len(data) == size:
            return bytes(data), tuple(current)


async def session_inputs_unchanged(session, snapshot_record, deliverables, *, deadline=None) -> bool:
    try:
        for path in snapshot_record["files"].keys() - set(deliverables):
            record = snapshot_record["files"][path]
            match = await _session_file_command(session, {
                "op": "matches", "path": path, "sha256": record["sha256"],
                "size": record["size_bytes"], "mode": record["mode"],
            }, deadline=deadline)
            if match["matches"] is not True:
                return False
        for path, entry in snapshot_record["pre_repair_inventory"].items():
            if entry != "file" and (
                await _session_file_command(session, {"op": "entry", "path": path}, deadline=deadline)
            )["entry"] != entry:
                return False
    except Exception as exc:
        if _is_cancelled_exc(exc):
            raise
        return False
    return True


async def rollback_via_session(
    session: Any,
    snapshot_record: dict[str, Any],
    *,
    allowed_roots: Sequence[str],
    on_mutation: Callable[[], None] | None = None,
    on_restored: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Restores exact pre-repair bytes and workspace directory shapes."""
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
    pre_inventory = snapshot_record["pre_repair_inventory"]
    roots = sorted({posixpath.normpath(root) for root in allowed_roots})

    failures: list[str] = []
    deleted_new_files: list[str] = []

    for root in roots:
        if _is_directory_record(pre_inventory.get(root, "")):
            try:
                await _session_file_command(
                    session, {"op": "prepare_root", "path": root},
                    on_dispatch=on_mutation,
                )
            except Exception as exc:
                if _is_cancelled_exc(exc):
                    raise
                failures.append("rollback_failed")

    post_inventory = {}
    try:
        from harness.gate_bridge import PreExitGateBridge

        bridge = PreExitGateBridge()
        roots = [_validate_posix_session_path(root, allowed_roots, allow_root=True) for root in roots]
        post_inventory = await bridge.list_workspace_files(
            session, roots=roots, rollback_failures=failures,
        )
    except Exception as exc:
        if _is_cancelled_exc(exc):
            raise
        failures.append("post_repair_inventory_unavailable")

    new_paths = {}
    for raw_p, kind in post_inventory.items():
        try:
            norm = _validate_posix_session_path(raw_p, allowed_roots, allow_root=True)
        except ValueError:
            failures.append(str(raw_p))
            continue
        old_kind = pre_inventory.get(norm)
        if old_kind is None or kind.partition(":")[0] != old_kind.partition(":")[0]:
            if norm in roots and old_kind is not None:
                failures.append(norm)
            else:
                new_paths[norm] = kind.partition(":")[0]

    batches: list[dict[str, str]] = []
    batch: dict[str, str] = {}
    size = 0
    for path in sorted(new_paths, reverse=True):
        encoded = len(shlex.quote(shlex.quote(json.dumps(path))).encode("utf-8")) + 28
        if size + encoded > RELAY_MAX_ARG_BYTES // 4 and batch:
            batches.append(batch)
            batch, size = {}, 0
        batch[path] = new_paths[path]
        size += encoded
    if batch:
        batches.append(batch)
    for batch in batches:
        try:
            receipt = await _session_file_command(
                session, {"op": "unlink", "entries": batch, "workspace_roots": roots},
                on_dispatch=on_mutation,
            )
            removed = receipt["removed"]
            if not isinstance(removed, list) or not set(removed) <= set(batch):
                raise ValueError("invalid cleanup receipt")
            deleted_new_files.extend(p for p in removed if new_paths[p] != "directory")
            failures.extend(set(batch) - set(removed))
        except Exception as exc:
            if _is_cancelled_exc(exc):
                raise
            failures.extend(batch)

    for path, kind in sorted(pre_inventory.items()):
        if _is_directory_record(kind) and not _is_directory_record(post_inventory.get(path, "")):
            try:
                _validate_posix_session_path(path, allowed_roots, allow_root=True)
                await _session_file_command(
                    session, {"op": "mkdir", "path": path}, on_dispatch=on_mutation,
                )
            except Exception as exc:
                if _is_cancelled_exc(exc):
                    raise
                failures.append(path)

    for path, entry in sorted(pre_inventory.items()):
        if entry.startswith("link:") and post_inventory.get(path) != entry:
            try:
                _validate_posix_session_path(path, allowed_roots)
                await _session_file_command(
                    session, {"op": "restore_link", "path": path, "entry": entry},
                    on_dispatch=on_mutation,
                )
            except Exception as exc:
                if _is_cancelled_exc(exc):
                    raise
                failures.append(path)

    restored_files: list[dict[str, Any]] = []
    for fp in sorted(snap_files.keys()):
        entry = snap_files[fp]
        expected_sha = str(entry["sha256"])
        expected_size = int(entry["size_bytes"])
        raw_bytes = bytes(entry["data"])
        actual_sha: str | None = None
        token = uuid.uuid4().hex
        request = {"path": fp, "token": token}
        pending = False

        def mark_write_dispatch():
            nonlocal pending
            if on_mutation is not None:
                on_mutation()
            pending = True

        try:
            _validate_posix_session_path(fp, allowed_roots)
            expected = {"sha256": expected_sha, "size": expected_size, "mode": entry["mode"]}
            match = await _session_file_command(session, {
                **expected, "op": "matches", "path": fp,
            })
            if match["matches"] is True:
                actual_sha = expected_sha
            else:
                for offset in range(0, max(1, len(raw_bytes)), _SESSION_CHUNK_BYTES):
                    written = await _session_file_command(session, {
                        **request, "op": "write", "offset": offset,
                        "data": base64.b64encode(raw_bytes[offset:offset + _SESSION_CHUNK_BYTES]).decode("ascii"),
                    }, on_dispatch=mark_write_dispatch)
                    request["identity"] = written["identity"]
                receipt = await _session_file_command(
                    session, {**request, **expected, "op": "finish"}, on_dispatch=on_mutation,
                )
                pending = False
                actual_sha = receipt["sha256"]
            if actual_sha != expected_sha:
                failures.append(fp)
        except Exception as exc:
            if _is_cancelled_exc(exc):
                raise
            failures.append(fp)
            if pending:
                try:
                    await _session_file_command(
                        session, {**request, "op": "discard"}, on_dispatch=on_mutation,
                    )
                except Exception as cleanup_exc:
                    if _is_cancelled_exc(cleanup_exc):
                        raise
                    failures.append("restore_staging_cleanup_failed")

        restored_files.append(
            {
                "path": fp,
                "expected_sha256": expected_sha,
                "restored_sha256": actual_sha,
                "sha256_match": actual_sha == expected_sha,
            }
        )

    for path, entry in sorted(pre_inventory.items(), reverse=True):
        if _is_directory_record(entry):
            mode = int(entry.split(":")[1], 8)
            if post_inventory.get(path) == entry and mode & 0o700 == 0o700:
                continue
            try:
                _validate_posix_session_path(path, allowed_roots, allow_root=True)
                await _session_file_command(
                    session, {"op": "directory_mode", "path": path, "mode": mode},
                    on_dispatch=on_mutation,
                )
            except Exception as exc:
                if _is_cancelled_exc(exc):
                    raise
                failures.append(path)

    all_hashes_verified = False
    if not failures:
        if on_restored is not None:
            on_restored()
        try:
            generation = await bridge._workspace_inventory(session, roots=roots)
            all_hashes_verified = (
                {path: kind for path, (kind, _) in generation.items()} == pre_inventory
                and await session_inputs_unchanged(session, snapshot_record, ())
                and generation == await bridge._workspace_inventory(session, roots=roots)
            )
            if not all_hashes_verified:
                failures.append("post_rollback_inventory_changed")
        except Exception as exc:
            if _is_cancelled_exc(exc):
                raise
            failures.append("post_rollback_inventory_unavailable")
    unique_failures = sorted(set(failures))
    return {
        "rollback_complete": all_hashes_verified and not unique_failures,
        "all_hashes_verified": all_hashes_verified,
        "restored_files": restored_files,
        "deleted_new_files": sorted(set(deleted_new_files)),
        "failures": unique_failures,
    }
