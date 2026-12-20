"""Read-only task-container view for the frozen gate, evaluated in a bounded worker."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import inspect
import json
from pathlib import Path
import posixpath
import shlex
import sys
from typing import Any
import zlib

from harness import VENDOR_DIR  # noqa: F401
from harness import cc_evg, d_evg, pre_exit_gate
from harness.snapshot import (
    MAX_SNAPSHOT_FILE_BYTES,
    RELAY_MAX_ARG_BYTES,
    _PATH_SCRIPT,
    _inventory_children,
    _is_directory_record,
    _with_directory_access,
)
import protocol
import taskbridge

PRE_EXIT_GATE_PATH = Path(__file__).resolve().parent / "pre_exit_gate.py"
D_EVG_PATH = Path(__file__).resolve().parent / "d_evg.py"
PRE_EXIT_GATE_SHA256 = (
    "5df53d3958ecc6cf26c0940f35da91d2c672bf96b1f4a8fde0f3ad50d1e658a7"
)
METADATA_PAGE_BYTES = 64_000
MAX_METADATA_PAGES = 256
CHUNK_RAW_BYTES = 72_000
CHUNK_SOURCE_BYTES = 2 * 1024 * 1024
MAX_FILE_READ_BYTES = 64 * 1024 * 1024
MAX_TOTAL_GATE_BYTES = 128 * 1024 * 1024
MAX_DECOMPRESSED_BYTES = 64 * 1024 * 1024
WORKER_MEMORY_BYTES = 512 * 1024 * 1024
WORKER_CLEANUP_TIMEOUT_S = 1.0


class _WorkspaceReadError(RuntimeError):
    """Raised when one workspace file cannot be transferred for inspection."""


_PROBE = _PATH_SCRIPT + "\n" + "\n".join(
    inspect.getsource(fn) for fn in (_inventory_children, _with_directory_access)
) + """
import json, os, stat, sys
req = json.loads(sys.argv[1])
offset = req["offset"]
limit = req["limit"]
prune = set(req["prune"])
strict = req.get("strict", False)
full = req.get("full", False)
rollback = req.get("rollback", False)
def fail(exc):
    raise exc
def stat_entry(fp):
    try:
        if strict:
            path = Path(fp)
            _check_parents(path)
            if full:
                st, kind = _entry_metadata(path)
                return [st.st_size, st.st_mtime_ns, str(path), kind, _file_version(st)]
            st = path.lstat()
            return [st.st_size, st.st_mtime_ns, str(path), _stat_kind(st) == "file"]
        st = os.stat(fp)
    except (FileNotFoundError, ValueError):
        if full:
            raise
        return None
    except OSError:
        if strict:
            raise
        return None
    return [
        st.st_size, st.st_mtime_ns, os.path.realpath(fp),
        stat.S_ISREG(st.st_mode),
    ]
def stream():
    active_roots = 0
    for root in req["roots"]:
        try:
            if strict:
                _check_parents(Path(root))
            root_st = os.lstat(root) if strict else os.stat(root)
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            if not rollback:
                raise
            yield ("e", root)
            continue
        if strict and _stat_kind(root_st) != "directory":
            if not rollback:
                raise ValueError("invalid workspace root")
            yield ("w", root)
            continue
        if not stat.S_ISDIR(root_st.st_mode):
            continue
        active_roots += 1
        if full:
            yield ("w", root)
            pending = [Path(root)]
            while pending:
                directory = pending.pop()
                try:
                    children = (_with_directory_access(directory, _inventory_children, directory)
                                if rollback else _inventory_children(directory))
                except OSError:
                    if not rollback:
                        raise
                    yield ("e", str(directory))
                    continue
                subdirs = []
                for child in children:
                    try:
                        is_directory = _entry_kind(child) == "directory"
                    except OSError:
                        if not rollback:
                            raise
                        yield ("e", str(child))
                        continue
                    if is_directory:
                        subdirs.append(child)
                    yield ("w", str(child))
                pending.extend(reversed(subdirs))
            continue
        for dp, dns, fns in os.walk(root, onerror=fail):
            if strict:
                _check_parents(Path(dp))
                if _entry_kind(Path(dp)) != "directory":
                    raise ValueError("invalid workspace directory")
            dns[:] = sorted(d for d in dns if d not in prune and not d.startswith(".")
                            and (not strict or _entry_kind(Path(dp) / d) == "directory"))
            for fn in sorted(fns):
                if not fn.startswith("."):
                    yield ("w", os.path.join(dp, fn))
    if strict and not active_roots and not rollback:
        raise ValueError("workspace roots are unavailable")
    for fp in req["cited"]:
        if strict and (".git" in Path(fp).parts
                       or not any(Path(root) in Path(fp).parents for root in req["roots"])):
            continue
        yield ("c", fp)
entries = []
size = 64
idx = 0
done = True
for kind, fp in stream():
    if idx < offset:
        idx += 1
        continue
    try:
        item = [kind, fp, None if kind == "e" else stat_entry(fp)]
    except (OSError, ValueError):
        if not rollback:
            raise
        item = ["e", fp, None]
    item_bytes = len(json.dumps(item).encode("utf-8")) + 2
    if size + item_bytes > limit:
        if not entries:
            raise RuntimeError("workspace metadata entry exceeds page limit")
        done = False
        break
    entries.append(item)
    size += item_bytes
    idx += 1
print(json.dumps({"entries": entries, "done": done, "next_offset": idx}))
"""

_READ_CHUNK = _PATH_SCRIPT + """
import base64, json, os, sys, zlib
req = json.loads(sys.argv[1])
with (_open_regular(Path(req["path"])) if req.get("strict") else open(req["path"], "rb")) as fh:
    st = os.fstat(fh.fileno())
    if st.st_size != req["size"] or st.st_mtime_ns != req["mtime_ns"]:
        raise RuntimeError("file changed during read")
    fh.seek(req["offset"])
    chunk = fh.read(req["source_length"])
comp = zlib.compress(chunk, 1)
if len(comp) <= req["max_encoded_bytes"]:
    payload = comp
    encoding = "zlib"
    raw_len = len(chunk)
else:
    payload = chunk[:req["max_encoded_bytes"]]
    encoding = "raw"
    raw_len = len(payload)
print(json.dumps({
    "data_b64": base64.b64encode(payload).decode("ascii"),
    "encoding": encoding,
    "raw_len": raw_len,
}))
"""

_WORKER = """
import base64, io, json, mmap, posixpath, sys, types, zipfile, zlib
from types import SimpleNamespace

class _GateResourceLimitError(BaseException):
    pass

class _GateGuardLostError(BaseException):
    pass

_MEM_EXC = _GateResourceLimitError("worker memory exhausted")
_GUARD_LOST_EXC = _GateGuardLostError("worker memory guard detached")
_BALLAST_BYTES = 4 * 1024 * 1024
_BALLAST = []

def _allocate_ballast():
    if _BALLAST:
        return
    try:
        _BALLAST.append(mmap.mmap(-1, _BALLAST_BYTES))
    except OSError:
        try:
            _BALLAST.append(bytearray(_BALLAST_BYTES))
        except MemoryError:
            pass

def _release_ballast():
    while _BALLAST:
        item = _BALLAST.pop()
        close = getattr(item, "close", None)
        if close is not None:
            try:
                close()
            except Exception:
                pass

def _apply_memory_limit(limit_bytes):
    if not limit_bytes or limit_bytes <= 0:
        return
    try:
        import resource
    except ImportError:
        return
    if not hasattr(resource, "RLIMIT_AS"):
        return
    try:
        soft, hard = resource.getrlimit(resource.RLIMIT_AS)
        target = limit_bytes if hard == resource.RLIM_INFINITY else min(limit_bytes, hard)
        if soft != resource.RLIM_INFINITY:
            target = min(target, soft)
        resource.setrlimit(resource.RLIMIT_AS, (target, hard))
    except (OSError, ValueError):
        pass

class _BoundedZipFile:
    def __init__(self, raw, mode, max_bytes):
        self._zf = zipfile.ZipFile(io.BytesIO(raw), mode)
        self._max_bytes = max_bytes
        self._read_total = 0
        declared = sum(max(0, zi.file_size) for zi in self._zf.infolist())
        if declared > self._max_bytes:
            self._zf.close()
            raise _GateResourceLimitError("zip archive exceeds decompressed byte limit")

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self._zf.close()
        return False

    def infolist(self):
        return self._zf.infolist()

    def testzip(self):
        tested = 0
        for zi in self._zf.infolist():
            try:
                with self._zf.open(zi, "r") as fh:
                    while True:
                        chunk = fh.read(65536)
                        if not chunk:
                            break
                        tested += len(chunk)
                        if tested > self._max_bytes:
                            raise _GateResourceLimitError(
                                "zip archive exceeds decompressed byte limit"
                            )
            except (zipfile.BadZipFile, zlib.error, RuntimeError):
                return zi.filename
        return None

    def read(self, name):
        buf = bytearray()
        with self._zf.open(name, "r") as fh:
            while True:
                chunk = fh.read(65536)
                if not chunk:
                    break
                self._read_total += len(chunk)
                if self._read_total > self._max_bytes:
                    raise _GateResourceLimitError(
                        "zip archive exceeds decompressed byte limit"
                    )
                buf.extend(chunk)
        return bytes(buf)

def main():
    req = json.loads(sys.stdin.read())
    _allocate_ballast()
    _apply_memory_limit(req.get("worker_memory_bytes"))
    files = req["files"]
    walked = req["walked"]
    contents = {fp: base64.b64decode(b64) for fp, b64 in req["contents_b64"].items()}

    peg_mod = types.ModuleType("pre_exit_gate")
    gate = vars(peg_mod)
    exec(compile(req["gate_source"], "pre_exit_gate.py", "exec"), gate)
    if req["action"] == "inspect_d_evg":
        sys.modules["pre_exit_gate"] = peg_mod
        devg_ns = {"__name__": "d_evg_memory"}
        exec(compile(req["d_evg_source"], "d_evg.py", "exec"), devg_ns)
        limited = set(req["limited_files"])
        unverified = set(req["unverified_files"])

        def read(path):
            if path in limited:
                raise devg_ns["_BoundedReadError"]("workspace read exceeds limits")
            if path in unverified:
                raise OSError("workspace file read failed")
            return contents[path]
    else:
        max_decompressed = req["max_decompressed_bytes"]
        paths = SimpleNamespace(**vars(posixpath))
        paths.realpath = lambda fp: files[fp][2] if fp in files else posixpath.normpath(fp)
        paths.isfile = lambda fp: fp in files and bool(files[fp][3])

        def _stat(fp):
            if fp not in files:
                raise FileNotFoundError(fp)
            return SimpleNamespace(st_size=files[fp][0], st_mtime_ns=files[fp][1])

        gate["os"] = SimpleNamespace(path=paths, stat=_stat)
        gate["_walk"] = lambda _roots: iter(walked)
        gate["Path"] = lambda fp: SimpleNamespace(read_bytes=lambda: contents[fp])
        gate["zipfile"] = SimpleNamespace(
            **{**vars(zipfile), "ZipFile": lambda fp, mode="r": _BoundedZipFile(contents[fp], mode, max_decompressed)}
        )

    _mem_hit = [False]
    mon = getattr(sys, "monitoring", None)
    mon_tool_id = None

    def _on_monitoring_raise(code, offset, exc):
        if isinstance(exc, MemoryError):
            _mem_hit[0] = True
            _release_ballast()
            raise _MEM_EXC

    def _resource_guard(frame, event, arg):
        frame.f_trace_lines = False
        if event == "exception" and isinstance(arg[1], MemoryError):
            _mem_hit[0] = True
            _release_ballast()
            raise _MEM_EXC
        return _resource_guard

    if mon is not None:
        for cand in (3, 4, 5, 2, 1, 0):
            try:
                mon.use_tool_id(cand, "pre_exit_gate_guard")
                mon_tool_id = cand
                break
            except ValueError:
                continue

    if mon_tool_id is not None:
        raise_event = mon.events.RAISE
        mon.register_callback(mon_tool_id, raise_event, _on_monitoring_raise)
        mon.set_events(mon_tool_id, raise_event)
    else:
        sys.settrace(_resource_guard)

    try:
        if req["action"] == "snapshot":
            result = gate["snapshot_workspace"](req["roots"])
        elif req["action"] == "inspect_d_evg":
            result = devg_ns["inspect_workspace_view"](
                req["roots"], walked, files, read,
                req["input_snapshot"], req["final_reply"]
            )
        else:
            result = gate["inspect_workspace"](
                req["roots"], req["input_snapshot"], req["final_reply"]
            )
        if _mem_hit[0]:
            _release_ballast()
            raise _MEM_EXC
        if mon_tool_id is not None:
            events = mon.get_events(mon_tool_id)
            prev_cb = mon.register_callback(mon_tool_id, raise_event, None)
            guard_active = (
                mon.get_tool(mon_tool_id) == "pre_exit_gate_guard"
                and bool(events & raise_event)
                and prev_cb is _on_monitoring_raise
            )
        else:
            guard_active = sys.gettrace() is _resource_guard
        if not guard_active:
            raise _GUARD_LOST_EXC
    finally:
        if mon_tool_id is not None:
            mon.set_events(mon_tool_id, 0)
            mon.register_callback(mon_tool_id, raise_event, None)
            mon.free_tool_id(mon_tool_id)
        else:
            sys.settrace(None)
    sys.stdout.write(json.dumps(result))

try:
    main()
except (MemoryError, _GateResourceLimitError) as exc:
    _release_ballast()
    msg = str(exc) or "worker memory exhausted"
    sys.stderr.write("\\nRESOURCE_LIMIT: " + msg + "\\n")
    sys.exit(2)
except _GateGuardLostError as exc:
    _release_ballast()
    msg = str(exc) or "worker memory guard detached"
    sys.stderr.write("\\nGUARD_LOST: " + msg + "\\n")
    sys.exit(3)
"""


_CC_EVG_EXEC = """
import base64, hashlib, json, os, stat, subprocess, sys, tempfile, threading, zlib

req = json.loads(sys.argv[1])
roots = [os.path.realpath(r) for r in req["roots"] if os.path.isdir(r)]
max_hash = int(req["max_hash_bytes"])
max_out = int(req["max_stdout_bytes"])
max_err = int(req["max_stderr_bytes"])
timeout_s = max(0.1, float(req["timeout_s"]))
safe_keys = tuple(req["safe_env_keys"])
sensitive = tuple(req["sensitive_env_tokens"])

def _fp(root_list):
    entries = {}
    hashes = {}
    for root in root_list:
        r_entries = {}
        stack = [root]
        while stack:
            cur = stack.pop()
            try:
                it = os.scandir(cur)
            except OSError:
                return None
            with it:
                for ent in it:
                    p = ent.path
                    rel = os.path.relpath(p, root).replace(os.sep, "/")
                    try:
                        st = os.lstat(p)
                    except OSError:
                        return None
                    mode = st.st_mode
                    if stat.S_ISLNK(mode):
                        try:
                            tgt = os.readlink(p)
                        except OSError:
                            return None
                        r_entries[rel] = ("symlink", tgt)
                    elif stat.S_ISDIR(mode):
                        r_entries[rel] = ("dir", None)
                        stack.append(p)
                    elif stat.S_ISREG(mode):
                        r_entries[rel] = ("file", (st.st_size, st.st_mtime_ns))
                        if st.st_size <= max_hash:
                            h = hashlib.sha256()
                            try:
                                with open(p, "rb") as fh:
                                    while True:
                                        chunk = fh.read(65536)
                                        if not chunk:
                                            break
                                        h.update(chunk)
                            except OSError:
                                return None
                            hashes[root + "::" + rel] = h.hexdigest()
                    else:
                        r_entries[rel] = ("special", mode)
        entries[root] = r_entries
    return (entries, hashes)

def _drain(stream, limit, box):
    buf = bytearray()
    trunc = False
    try:
        while True:
            chunk = stream.read(8192)
            if not chunk:
                break
            if len(buf) < limit:
                take = min(len(chunk), limit - len(buf))
                buf.extend(chunk[:take])
                if take < len(chunk):
                    trunc = True
            else:
                trunc = True
    finally:
        try:
            stream.close()
        except OSError:
            pass
    box.append(bytes(buf))
    box.append(trunc)

before_fp = _fp(roots)
if before_fp is None:
    print(json.dumps({"fp_error": True}))
    sys.exit(0)

script = zlib.decompress(base64.b64decode(req["script_zlib_b64"])).decode("utf-8")
cwd = req.get("workdir")
if not cwd or not os.path.isdir(cwd):
    cwd = roots[0] if roots else os.getcwd()

timed_out = False
exit_code = None
out_bytes = b""
out_trunc = False
err_bytes = b""

with tempfile.TemporaryDirectory(prefix="cc_evg_") as td:
    iso_tmp = os.path.join(td, "tmp")
    os.makedirs(iso_tmp, mode=0o700, exist_ok=True)
    sp = os.path.join(td, "verify_cc_evg.py")
    with open(sp, "w", encoding="utf-8", newline="\\n") as fh:
        fh.write(script)
    env = {}
    for k in safe_keys:
        v = os.environ.get(k)
        if v is not None and not any(tok in k.upper() for tok in sensitive):
            env[k] = v
    env["TMPDIR"] = iso_tmp
    env["TMP"] = iso_tmp
    env["TEMP"] = iso_tmp
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONNOUSERSITE"] = "1"
    proc = subprocess.Popen(
        [sys.executable, "-I", "-B", sp],
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    ob, eb = [], []
    t1 = threading.Thread(target=_drain, args=(proc.stdout, max_out, ob), daemon=True)
    t2 = threading.Thread(target=_drain, args=(proc.stderr, max_err, eb), daemon=True)
    t1.start(); t2.start()
    try:
        exit_code = proc.wait(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        timed_out = True
        proc.kill()
        try:
            proc.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            pass
    t1.join(timeout=2.0); t2.join(timeout=2.0)
    if len(ob) >= 2:
        out_bytes, out_trunc = ob[0], ob[1]
    if len(eb) >= 1:
        err_bytes = eb[0]

after_fp = _fp(roots)
mutated = after_fp is None or after_fp != before_fp
err_text = err_bytes.decode("utf-8", errors="replace")
print(json.dumps({
    "fp_error": False,
    "timed_out": timed_out,
    "exit_code": exit_code,
    "stdout": out_bytes.decode("utf-8", errors="replace"),
    "stdout_truncated": out_trunc,
    "stderr_has_traceback": "Traceback (most recent call last):" in err_text,
    "workspace_mutated": mutated,
}))
"""


def verify_pre_exit_gate_hash() -> bytes:
    """Returns gate bytes after asserting the frozen Wave 11 SHA-256."""
    data = PRE_EXIT_GATE_PATH.read_bytes()
    actual = hashlib.sha256(data).hexdigest()
    if actual != PRE_EXIT_GATE_SHA256:
        raise RuntimeError(
            f"pre_exit_gate.py SHA-256 mismatch: {actual} != {PRE_EXIT_GATE_SHA256}"
        )
    return data


def _roots_for(workdir: str | None, *, strict: bool = False) -> tuple[str, ...]:
    roots = list(pre_exit_gate.DEFAULT_ROOTS)
    if workdir and workdir.startswith("/") and workdir not in ("/", *roots) and (
        not strict or posixpath.normpath(workdir) != "/"
    ):
        roots.append(workdir)
    return tuple(roots)


def _canonical_workspace_roots(roots: list[str]) -> list[str]:
    if any(".." in root.split("/") for root in roots):
        raise ValueError("workspace root contains traversal")
    return list(dict.fromkeys(posixpath.normpath(root) for root in roots))


def _extract_json(output: str) -> dict[str, Any]:
    text = output.strip()
    if not text:
        raise RuntimeError("pre_exit_gate returned empty output")
    try:
        parsed = json.loads(text)
    except ValueError:
        last_line = text.splitlines()[-1].strip()
        parsed = json.loads(last_line)
    if not isinstance(parsed, dict):
        raise RuntimeError("pre_exit_gate output is not a JSON object")
    return parsed


def _is_valid_stat_info(info: Any, full: bool) -> bool:
    return (
        isinstance(info, list)
        and len(info) == (5 if full else 4)
        and type(info[0]) is int
        and info[0] >= 0
        and type(info[1]) is int
        and isinstance(info[2], str)
        and ((isinstance(info[3], str) and
              (info[3] in ("file", "link", "junction", "special")
               or _is_directory_record(info[3])
               or info[3].startswith(("link:0:", "link:1:")))
              and isinstance(info[4], list) and len(info[4]) == 6
              and all(type(value) is int for value in info[4]))
             if full else isinstance(info[3], bool))
    )


def _build_python_cmd(script: str, request: dict[str, Any]) -> str:
    cmd = (
        "PY=$(command -v python3 || command -v python) && "
        f'"$PY" -I -B -c {shlex.quote(script)} '
        f"{shlex.quote(json.dumps(request))}"
    )
    if len(shlex.quote(cmd).encode("utf-8")) >= RELAY_MAX_ARG_BYTES // 2:
        raise RuntimeError("pre_exit_gate probe exceeds relay argument limit")
    return cmd


class PreExitGateBridge:
    """Runs untouched gate rules over an isolated view inside a bounded worker."""

    def __init__(self):
        self._gate_source = verify_pre_exit_gate_hash().decode("utf-8")
        self._d_evg_source = D_EVG_PATH.read_text(encoding="utf-8")

    @staticmethod
    def _remaining(deadline: float, timeout_sec: float) -> float:
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            raise TimeoutError(f"pre_exit_gate timed out after {timeout_sec}s")
        return remaining

    async def _run_container_json(
        self,
        session: Any,
        script: str,
        request: dict[str, Any],
        deadline: float,
        timeout_sec: float,
    ) -> dict[str, Any]:
        self._remaining(deadline, timeout_sec)
        cmd = _build_python_cmd(script, request)
        remaining = self._remaining(deadline, timeout_sec)
        exec_timeout = max(1, int(remaining))
        async with asyncio.timeout(remaining):
            res = await session.exec(cmd, timeout_sec=exec_timeout)
        if res.get("timed_out"):
            raise TimeoutError(f"pre_exit_gate timed out after {timeout_sec}s")
        if res.get("truncated"):
            raise RuntimeError("pre_exit_gate output was truncated")
        if res.get("exit_code") != 0:
            raise RuntimeError(
                f"pre_exit_gate exited with status {res.get('exit_code')}"
            )
        return _extract_json(str(res.get("output", "")))

    async def _collect_metadata(
        self,
        session: Any,
        roots: list[str],
        cited: list[str],
        deadline: float,
        timeout_sec: float,
        *,
        strict: bool = False,
        full: bool = False,
        rollback_failures: list[str] | None = None,
    ) -> tuple[list[str], dict[str, list[Any]]]:
        walked: list[str] = []
        files: dict[str, list[Any]] = {}
        offset = 0
        prune = sorted(pre_exit_gate.PRUNE_DIRS)
        page_limit = min(METADATA_PAGE_BYTES, protocol.MAX_OUTPUT_BYTES - 4_000)

        for _ in range(MAX_METADATA_PAGES):
            page = await self._run_container_json(
                session,
                _PROBE,
                {
                    "roots": roots,
                    "cited": cited,
                    "prune": prune,
                    "offset": offset,
                    "limit": page_limit,
                    "strict": strict,
                    "full": full,
                    "rollback": rollback_failures is not None,
                },
                deadline,
                timeout_sec,
            )
            entries = page.get("entries")
            done = page.get("done")
            next_offset = page.get("next_offset")
            if (
                not isinstance(entries, list)
                or type(done) is not bool
                or type(next_offset) is not int
                or next_offset != offset + len(entries)
                or (not done and next_offset <= offset)
            ):
                raise RuntimeError("pre_exit_gate workspace metadata is incomplete")

            for item in entries:
                if (
                    not isinstance(item, list)
                    or len(item) != 3
                    or not isinstance(item[1], str)
                ):
                    raise RuntimeError("pre_exit_gate workspace metadata is incomplete")
                kind, fp, info = item
                if kind == "e" and rollback_failures is not None and info is None:
                    rollback_failures.append(fp)
                    continue
                if kind not in ("w", "c") or (info is not None and not _is_valid_stat_info(info, full)):
                    raise RuntimeError("pre_exit_gate workspace metadata is incomplete")
                if kind == "w":
                    walked.append(fp)
                if info is not None:
                    files[fp] = info

            if done:
                return walked, files
            offset = next_offset

        raise RuntimeError("pre_exit_gate workspace metadata exceeded page limit")

    async def _read_file_bounded(
        self,
        session: Any,
        fp: str,
        info: list[Any],
        deadline: float,
        timeout_sec: float,
        *,
        strict: bool = False,
    ) -> bytes:
        size, mtime_ns = info[0], info[1]
        if size <= protocol.MAX_READ_BYTES and not strict:
            remaining = self._remaining(deadline, timeout_sec)
            try:
                async with asyncio.timeout(remaining):
                    raw = await session.read_file(fp)
            except (taskbridge.Cancelled, asyncio.CancelledError, TimeoutError):
                raise
            except (OSError, taskbridge.TaskError) as exc:
                raise _WorkspaceReadError("workspace file read failed") from exc
            if len(raw) != size:
                raise _WorkspaceReadError("workspace file changed during read")
            return raw

        buf = bytearray()
        offset = 0
        while offset < size:
            source_length = min(CHUNK_SOURCE_BYTES, size - offset)
            max_encoded_bytes = min(CHUNK_RAW_BYTES, source_length)
            try:
                page = await self._run_container_json(
                    session,
                    _READ_CHUNK,
                    {
                        "path": fp,
                        "offset": offset,
                        "source_length": source_length,
                        "max_encoded_bytes": max_encoded_bytes,
                        "size": size,
                        "mtime_ns": mtime_ns,
                        "strict": strict,
                    },
                    deadline,
                    timeout_sec,
                )
            except (taskbridge.Cancelled, asyncio.CancelledError, TimeoutError):
                raise
            except (RuntimeError, OSError, taskbridge.TaskError) as exc:
                raise _WorkspaceReadError("workspace file read failed") from exc
            data_b64 = page.get("data_b64")
            encoding = page.get("encoding")
            raw_len = page.get("raw_len")
            if (
                not isinstance(data_b64, str)
                or encoding not in ("zlib", "raw")
                or type(raw_len) is not int
                or raw_len <= 0
                or raw_len > source_length
            ):
                raise RuntimeError("pre_exit_gate chunk payload is invalid")
            decoded = base64.b64decode(data_b64, validate=True)
            if len(decoded) > max_encoded_bytes:
                raise RuntimeError("pre_exit_gate chunk payload is invalid")
            if encoding == "zlib":
                decompressor = zlib.decompressobj()
                try:
                    chunk = decompressor.decompress(decoded, raw_len)
                    tail = decompressor.flush()
                except zlib.error as exc:
                    raise RuntimeError("pre_exit_gate chunk payload is invalid") from exc
                if (
                    tail
                    or decompressor.unconsumed_tail
                    or not decompressor.eof
                    or len(chunk) != raw_len
                ):
                    raise RuntimeError("pre_exit_gate chunk payload is invalid")
            else:
                if len(decoded) != raw_len:
                    raise RuntimeError("pre_exit_gate file changed during read")
                chunk = decoded
            buf.extend(chunk)
            offset += len(chunk)
        if len(buf) != size:
            raise RuntimeError("pre_exit_gate file changed during read")
        return bytes(buf)

    async def _run_worker(
        self,
        session: Any,
        worker_request: dict[str, Any],
        deadline: float,
        timeout_sec: float,
    ) -> dict[str, Any]:
        cancel_event = getattr(session, "cancelled", None)
        if cancel_event is not None and cancel_event.is_set():
            raise taskbridge.Cancelled()
        self._remaining(deadline, timeout_sec)
        stdin_bytes = json.dumps(worker_request).encode("utf-8")
        if cancel_event is not None and cancel_event.is_set():
            raise taskbridge.Cancelled()
        async with asyncio.timeout_at(deadline):
            self._remaining(deadline, timeout_sec)
            proc = await asyncio.create_subprocess_exec(
                sys.executable,
                "-I",
                "-B",
                "-c",
                _WORKER,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        comm_task = asyncio.create_task(proc.communicate(stdin_bytes))
        cancel_task = (
            asyncio.create_task(cancel_event.wait())
            if cancel_event is not None
            else None
        )
        try:
            if cancel_event is not None and cancel_event.is_set():
                raise taskbridge.Cancelled()
            self._remaining(deadline, timeout_sec)
            wait_set = {comm_task} | ({cancel_task} if cancel_task is not None else set())
            while not comm_task.done():
                rem = self._remaining(deadline, timeout_sec)
                done, _ = await asyncio.wait(
                    wait_set,
                    timeout=rem,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if not done:
                    raise TimeoutError(
                        f"pre_exit_gate worker timed out after {timeout_sec}s"
                    )
                if comm_task in done:
                    break
                if cancel_event is not None and cancel_event.is_set():
                    raise taskbridge.Cancelled()
                if cancel_task is not None:
                    wait_set.discard(cancel_task)
            self._remaining(deadline, timeout_sec)
            stdout, stderr = comm_task.result()
        except BaseException:
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
            try:
                await asyncio.wait_for(
                    asyncio.shield(comm_task), timeout=WORKER_CLEANUP_TIMEOUT_S
                )
            except (Exception, asyncio.CancelledError):
                proc._transport.close()
                comm_task.cancel()
                try:
                    await asyncio.wait_for(
                        asyncio.gather(
                            comm_task, proc.wait(), return_exceptions=True
                        ),
                        timeout=WORKER_CLEANUP_TIMEOUT_S,
                    )
                except (TimeoutError, asyncio.CancelledError):
                    pass
            raise
        finally:
            if cancel_task is not None:
                cancel_task.cancel()
                try:
                    await cancel_task
                except BaseException:
                    pass

        if proc.returncode != 0:
            raw_detail = stderr.decode("utf-8", "replace").strip()
            lines = [line.strip() for line in raw_detail.splitlines() if line.strip()]
            tagged = next(
                (
                    line
                    for line in reversed(lines)
                    if line.startswith(("RESOURCE_LIMIT:", "GUARD_LOST:"))
                ),
                None,
            )
            detail = tagged or raw_detail or f"exit {proc.returncode}"
            raise RuntimeError(f"pre_exit_gate worker failed: {detail[:300]}")
        result = _extract_json(stdout.decode("utf-8", "replace"))
        self._remaining(deadline, timeout_sec)
        return result

    async def exec_readonly(
        self,
        session: Any,
        payload: dict[str, Any],
        timeout_sec: float = pre_exit_gate.GATE_TIMEOUT_S,
        *,
        deadline: float | None = None,
    ) -> dict[str, Any]:
        gate_deadline = asyncio.get_running_loop().time() + timeout_sec
        deadline = gate_deadline if deadline is None else min(deadline, gate_deadline)
        self._remaining(deadline, timeout_sec)
        is_d_evg = payload["action"] == "inspect_d_evg"
        strict = is_d_evg or payload.get("strict", False)
        roots = list(payload["roots"])
        if strict:
            roots = _canonical_workspace_roots(roots)
        if is_d_evg:
            citations = d_evg._citations(payload.get("final_reply", ""), roots)
        else:
            citations = {
                (match.group(1).rstrip("."), "")
                for match in pre_exit_gate.CITED_RE.finditer(payload.get("final_reply", ""))
                if not pre_exit_gate._is_scratch(match.group(1).rstrip("."))
                and "/.../" not in match.group(1)
            }
        cited = sorted({path for path, _ in citations})
        snapshot = payload["action"] == "snapshot"
        walked, files = await self._collect_metadata(
            session,
            roots,
            cited,
            deadline,
            timeout_sec,
            strict=strict,
            full=snapshot and strict,
        )
        initial_files = None
        if snapshot and strict:
            files = {path: [*info[:3], True] for path, info in files.items() if info[3] == "file"}
            initial_files = {path: info[:3] for path, info in files.items()}
            walked = [path for path in files if d_evg.workspace_path_visible(path, roots)]
            files = {path: files[path] for path in walked}

        contents_b64: dict[str, str] = {}
        limited_files = []
        unverified_files = []
        total_read_bytes = 0
        previous = payload.get("input_snapshot", {}).get("files", {})
        archive_citations = {path for path, member in citations if member}
        total_limit = d_evg.MAX_WORKSPACE_READ_BYTES if strict else MAX_TOTAL_GATE_BYTES
        candidates = (d_evg.ordered_workspace_paths(walked, cited) if is_d_evg
                      else dict.fromkeys([*walked, *cited]))
        for fp in candidates:
            self._remaining(deadline, timeout_sec)
            info = files.get(fp)
            if info is None or not info[3] or info[0] == 0:
                continue
            ext = posixpath.splitext(fp)[1].lower()
            if snapshot:
                if ext not in d_evg.STRUCTURED_EXTS or info[0] > pre_exit_gate.MAX_TMPL_BYTES:
                    continue
                file_limit = pre_exit_gate.MAX_TMPL_BYTES if strict else MAX_FILE_READ_BYTES
            elif (
                pre_exit_gate._is_scratch(fp)
                or (info[2] in previous and (previous[info[2]][:2] == info[:2]
                    or (is_d_evg and not d_evg.workspace_path_visible(info[2], roots)))
                    and not (is_d_evg and fp in archive_citations))
            ):
                continue
            elif is_d_evg:
                file_limit = d_evg.workspace_file_read_limit(fp)
                if not file_limit:
                    continue
            else:
                if ext not in (".json", ".csv", ".tsv", ".zip"):
                    continue
                file_limit = MAX_FILE_READ_BYTES
            if info[0] > file_limit or total_read_bytes + info[0] > total_limit:
                if is_d_evg:
                    limited_files.append(fp)
                    continue
                raise RuntimeError("pre_exit_gate file exceeds server memory budget")
            try:
                raw = await self._read_file_bounded(
                    session, fp, info, deadline, timeout_sec, strict=strict,
                )
            except (taskbridge.Cancelled, asyncio.CancelledError, TimeoutError):
                raise
            except (_WorkspaceReadError, OSError):
                if is_d_evg:
                    unverified_files.append(fp)
                    continue
                raise
            self._remaining(deadline, timeout_sec)
            total_read_bytes += len(raw)
            contents_b64[fp] = base64.b64encode(raw).decode("ascii")

        self._remaining(deadline, timeout_sec)
        worker_request = {
            "gate_source": self._gate_source,
            "action": payload["action"],
            "roots": roots,
            "walked": sorted(walked) if snapshot and strict else walked,
            "files": {fp: info for fp, info in files.items() if not strict or info[3]},
            "contents_b64": contents_b64,
            "input_snapshot": payload.get("input_snapshot") or {},
            "final_reply": payload.get("final_reply") or "",
            "worker_memory_bytes": WORKER_MEMORY_BYTES,
        }
        if is_d_evg:
            worker_request["d_evg_source"] = self._d_evg_source
            worker_request["limited_files"] = limited_files
            worker_request["unverified_files"] = unverified_files
        else:
            worker_request["max_decompressed_bytes"] = MAX_DECOMPRESSED_BYTES
        result = await self._run_worker(session, worker_request, deadline, timeout_sec)
        if initial_files is not None:
            result["files"].update(initial_files)
        return result

    async def list_workspace_files(
        self,
        session: Any,
        timeout_sec: float = pre_exit_gate.GATE_TIMEOUT_S,
        *,
        deadline: float | None = None,
        roots: list[str] | None = None,
        rollback_failures: list[str] | None = None,
    ) -> dict[str, str]:
        """Returns the workspace inventory, recording skipped subtrees during rollback."""
        if roots is None:
            roots = list(_roots_for(getattr(session, "workdir", None), strict=True))
        entries = await self._workspace_inventory(
            session, roots=_canonical_workspace_roots(roots), timeout_sec=timeout_sec,
            deadline=deadline, rollback_failures=rollback_failures,
        )
        return {path: kind for path, (kind, _) in entries.items()}

    async def _workspace_inventory(
        self,
        session: Any,
        *,
        roots: list[str],
        timeout_sec: float = pre_exit_gate.GATE_TIMEOUT_S,
        deadline: float | None = None,
        rollback_failures: list[str] | None = None,
    ) -> dict[str, tuple[str, tuple[int, ...]]]:
        gate_deadline = asyncio.get_running_loop().time() + timeout_sec
        deadline = gate_deadline if deadline is None else min(deadline, gate_deadline)
        walked, files = await self._collect_metadata(
            session, roots, [], deadline, timeout_sec, strict=True, full=True,
            rollback_failures=rollback_failures,
        )
        if set(walked) != files.keys():
            raise RuntimeError("workspace inventory is incomplete")
        self._remaining(deadline, timeout_sec)
        return {path: (info[3], tuple(info[4])) for path, info in files.items()}

    async def inspect_d_evg(
        self,
        session: Any,
        input_snapshot: dict[str, Any] | None,
        final_reply: str,
        *,
        deadline: float | None = None,
    ) -> dict[str, Any]:
        """Runs shared D-EVG (frozen pre_exit_gate + .xlsx checks) in bounded worker."""
        if input_snapshot is None:
            return {
                "findings": [],
                "total_findings": 0,
                "checked_files": [],
                "file_sizes": {},
                "defective_files": [],
                "gate_error": None,
                "skipped": "snapshot_unavailable",
            }
        roots = _roots_for(getattr(session, "workdir", None), strict=True)
        try:
            return await self.exec_readonly(
                session,
                {
                    "action": "inspect_d_evg",
                    "roots": list(roots),
                    "input_snapshot": input_snapshot,
                    "final_reply": final_reply,
                },
                deadline=deadline,
            )
        except (taskbridge.Cancelled, asyncio.CancelledError):
            raise
        except Exception:  # pylint: disable=broad-exception-caught
            return {
                "findings": [],
                "total_findings": 0,
                "checked_files": [],
                "file_sizes": {},
                "defective_files": [],
                "gate_error": "inspection_failed",
            }

    async def snapshot(self, session: Any, *, strict: bool = False) -> dict[str, Any] | None:
        """Captures the initial read-only workspace snapshot before Turn 1."""
        workdir = getattr(session, "workdir", None)
        roots = _roots_for(workdir, strict=True) if strict else _roots_for(workdir)
        try:
            return await self.exec_readonly(
                session,
                {"action": "snapshot", "roots": list(roots), "strict": strict},
            )
        except (taskbridge.Cancelled, asyncio.CancelledError):
            raise
        except Exception as exc:  # pylint: disable=broad-exception-caught
            code = "snapshot_unavailable" if strict else type(exc).__name__
            await session.log(f"pre_exit_gate snapshot failed open ({code})")
            return None

    async def inspect(
        self,
        session: Any,
        input_snapshot: dict[str, Any] | None,
        final_reply: str,
        *,
        gate_turns_used: int,
    ) -> tuple[bool, list[str], str | None, dict[str, Any]]:
        """Runs inspection in a bounded worker, then formats repair results locally."""
        if input_snapshot is None:
            return True, [], None, {"skipped": "snapshot_unavailable"}
        roots = _roots_for(getattr(session, "workdir", None))
        error: Exception | None = None
        result: dict[str, Any] = {}
        if gate_turns_used < pre_exit_gate.MAX_GATE_TURNS:
            try:
                result = await self.exec_readonly(
                    session,
                    {
                        "action": "inspect",
                        "roots": list(roots),
                        "input_snapshot": input_snapshot,
                        "final_reply": final_reply,
                    },
                )
            except (taskbridge.Cancelled, asyncio.CancelledError):
                raise
            except Exception as exc:  # pylint: disable=broad-exception-caught
                error = exc

        def _sync_exec(_payload: dict[str, Any], _timeout: int) -> dict[str, Any]:
            if error is not None:
                raise error
            return result

        return pre_exit_gate.run_pre_exit_gate(
            _sync_exec,
            input_snapshot,
            final_reply,
            gate_turns_used,
            roots=roots,
        )

    async def collect_cold_context(
        self,
        session: Any,
        *,
        timeout_sec: float = pre_exit_gate.GATE_TIMEOUT_S,
        deadline: float | None = None,
    ) -> dict[str, Any]:
        """Collects cold-context workspace inventory and bounded read-only excerpts."""
        gate_deadline = asyncio.get_running_loop().time() + timeout_sec
        deadline = gate_deadline if deadline is None else min(deadline, gate_deadline)
        roots = _canonical_workspace_roots(
            list(_roots_for(getattr(session, "workdir", None), strict=True))
        )
        try:
            walked, files = await self._collect_metadata(
                session,
                roots,
                [],
                deadline,
                timeout_sec,
                strict=True,
                full=True,
            )
            candidates: list[tuple[str, list[Any], str]] = []
            for fp in sorted(set(walked) & files.keys()):
                info = files[fp]
                if info[3] != "file":
                    continue
                if (
                    pre_exit_gate._is_scratch(fp)
                    or not d_evg.workspace_path_visible(fp, roots)
                ):
                    continue
                ext = posixpath.splitext(fp)[1].lower()
                candidates.append((fp, info, ext))

            inventory: list[dict[str, Any]] = []
            for fp, info, ext in candidates[: cc_evg.MAX_INVENTORY_ENTRIES]:
                matched_root = next(
                    (
                        r for r in roots
                        if fp == r or fp.startswith(r.rstrip("/") + "/")
                    ),
                    roots[0],
                )
                relpath = posixpath.relpath(fp, matched_root)
                inventory.append({
                    "path": fp,
                    "relpath": relpath,
                    "size_bytes": int(info[0]),
                    "ext": ext,
                })

            excerpts: dict[str, str] = {}
            remaining_chars = cc_evg.MAX_TOTAL_EXCERPT_CHARS
            for fp, info, ext in candidates[: cc_evg.MAX_INVENTORY_ENTRIES]:
                if len(excerpts) >= cc_evg.MAX_EXCERPT_FILES or remaining_chars <= 0:
                    break
                size_bytes = int(info[0])
                if (
                    ext not in cc_evg.TEXT_EXCERPT_EXTS
                    or size_bytes <= 0
                    or size_bytes > cc_evg.MAX_EXCERPT_FILE_BYTES
                ):
                    continue
                try:
                    raw = await self._read_file_bounded(
                        session, fp, info, deadline, timeout_sec, strict=True,
                    )
                except (taskbridge.Cancelled, asyncio.CancelledError):
                    raise
                except Exception:
                    continue
                per_cap = min(cc_evg.MAX_EXCERPT_CHARS_PER_FILE, remaining_chars)
                excerpt = cc_evg.extract_safe_text_excerpt(raw, max_chars=per_cap)
                if excerpt is not None:
                    excerpts[fp] = excerpt
                    remaining_chars -= len(excerpt)

            return {
                "ok": True,
                "error": None,
                "roots": roots,
                "inventory": inventory,
                "excerpts": excerpts,
            }
        except (taskbridge.Cancelled, asyncio.CancelledError):
            raise
        except Exception:
            return {
                "ok": False,
                "error": "cold_context_unavailable",
                "roots": [],
                "inventory": [],
                "excerpts": {},
            }

    async def run_cc_evg_script(
        self,
        session: Any,
        script: str,
        checklist: list[dict[str, str]],
        roots: list[str],
        *,
        timeout_sec: float = cc_evg.DEFAULT_SCRIPT_TIMEOUT_S,
        deadline: float | None = None,
    ) -> dict[str, Any]:
        """Runs a frozen CC-EVG verification script read-only inside the task container."""
        script_sha = hashlib.sha256(script.encode("utf-8")).hexdigest()
        canonical_roots = _canonical_workspace_roots(list(roots))
        # Leave headroom for before/after inventory checks alongside script timeout.
        gate_deadline = asyncio.get_running_loop().time() + timeout_sec + 15.0
        deadline = gate_deadline if deadline is None else min(deadline, gate_deadline)
        try:
            before_inv = await self._workspace_inventory(
                session,
                roots=canonical_roots,
                timeout_sec=timeout_sec,
                deadline=deadline,
            )
            rem = self._remaining(deadline, timeout_sec)
            effective_timeout = max(0.5, min(float(timeout_sec), rem))
            max_out = min(
                cc_evg.MAX_SCRIPT_STDOUT_BYTES,
                max(8192, (protocol.MAX_OUTPUT_BYTES - 4096) // 2),
            )
            compressed = base64.b64encode(
                zlib.compress(script.encode("utf-8"), 9)
            ).decode("ascii")
            request = {
                "script_zlib_b64": compressed,
                "roots": canonical_roots,
                "workdir": getattr(session, "workdir", None) or canonical_roots[0],
                "timeout_s": effective_timeout,
                "max_stdout_bytes": max_out,
                "max_stderr_bytes": cc_evg.MAX_SCRIPT_STDERR_BYTES,
                "max_hash_bytes": MAX_SNAPSHOT_FILE_BYTES,
                "safe_env_keys": list(cc_evg._SAFE_ENV_KEYS),
                "sensitive_env_tokens": list(cc_evg._SENSITIVE_ENV_TOKENS),
            }
            try:
                cmd = _build_python_cmd(_CC_EVG_EXEC, request)
            except RuntimeError:
                return cc_evg.evaluate_script_execution(
                    checklist=checklist,
                    script_sha256=script_sha,
                    timed_out=False,
                    exit_code=None,
                    stdout_text="",
                    stdout_truncated=False,
                    stderr_has_traceback=False,
                    workspace_mutated=False,
                )

            exec_budget = max(1.0, effective_timeout + 5.0)
            async with asyncio.timeout(min(self._remaining(deadline, timeout_sec), exec_budget)):
                res = await session.exec(cmd, timeout_sec=max(1, int(exec_budget)))
            if res.get("timed_out"):
                return cc_evg.evaluate_script_execution(
                    checklist=checklist,
                    script_sha256=script_sha,
                    timed_out=True,
                    exit_code=None,
                    stdout_text="",
                    stdout_truncated=False,
                    stderr_has_traceback=False,
                    workspace_mutated=False,
                )
            if res.get("truncated"):
                return cc_evg.evaluate_script_execution(
                    checklist=checklist,
                    script_sha256=script_sha,
                    timed_out=False,
                    exit_code=res.get("exit_code"),
                    stdout_text="",
                    stdout_truncated=True,
                    stderr_has_traceback=False,
                    workspace_mutated=False,
                )
            if res.get("exit_code") != 0:
                return cc_evg.evaluate_script_execution(
                    checklist=checklist,
                    script_sha256=script_sha,
                    timed_out=False,
                    exit_code=None,
                    stdout_text="",
                    stdout_truncated=False,
                    stderr_has_traceback=False,
                    workspace_mutated=False,
                )
            payload = _extract_json(str(res.get("output", "")))
            if payload.get("fp_error"):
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
            after_inv = await self._workspace_inventory(
                session,
                roots=canonical_roots,
                timeout_sec=timeout_sec,
                deadline=deadline,
            )
            mutated = bool(payload.get("workspace_mutated")) or (after_inv != before_inv)
            return cc_evg.evaluate_script_execution(
                checklist=checklist,
                script_sha256=script_sha,
                timed_out=bool(payload.get("timed_out")),
                exit_code=payload.get("exit_code"),
                stdout_text=str(payload.get("stdout") or ""),
                stdout_truncated=bool(payload.get("stdout_truncated")),
                stderr_has_traceback=bool(payload.get("stderr_has_traceback")),
                workspace_mutated=mutated,
            )
        except (taskbridge.Cancelled, asyncio.CancelledError):
            raise
        except TimeoutError:
            return cc_evg.evaluate_script_execution(
                checklist=checklist,
                script_sha256=script_sha,
                timed_out=True,
                exit_code=None,
                stdout_text="",
                stdout_truncated=False,
                stderr_has_traceback=False,
                workspace_mutated=False,
            )
        except Exception:
            return cc_evg.evaluate_script_execution(
                checklist=checklist,
                script_sha256=script_sha,
                timed_out=False,
                exit_code=None,
                stdout_text="",
                stdout_truncated=False,
                stderr_has_traceback=False,
                workspace_mutated=False,
            )
