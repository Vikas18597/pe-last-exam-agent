"""Official ``copilot --acp`` Single-Session Warm-Cache Driver (Default-OFF Turn-2).

Zero unofficial proxies, Rs 0 paid spend (personal GitHub Copilot CLI via GH_CONFIG_DIR).
Turn 2 is opt-in; see the mode guide in the adjacent README.

Reconciles both session-cumulative ACP ``session/prompt`` usage payloads (as emitted by
``copilot --acp`` 1.0.127) and per-turn payloads via ``tools.acp.telemetry``.
"""

from __future__ import annotations

import argparse
import base64
from collections.abc import Sequence
import datetime
import hashlib
import json
import math
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any
import uuid

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parent.parent

try:
    from . import telemetry
    from . import workspace_manifest as wm
except ImportError:  # pragma: no cover - direct script execution
    if str(HERE) not in sys.path:
        sys.path.insert(0, str(HERE))
    import telemetry  # type: ignore[no-redef]
    import workspace_manifest as wm  # type: ignore[no-redef]

try:
    from harness import cc_evg
    from harness import d_evg
except ImportError:  # pragma: no cover - direct script execution
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))
    from harness import cc_evg
    from harness import d_evg

DEFAULT_MODE = "control"
VALID_MODES = ("control", "verify", "ic_w16_v", "d_evg", "cc_evg", "cc_evg_shadow")
DEFAULT_USAGE_ACCOUNTING_MODE = "auto"
STOP_REASON_STATUS = {
    "end_turn": "ok",
    "cancelled": "cancelled",
    "max_tokens": "max_tokens",
    "max_turn_requests": "max_turn_requests",
    "refusal": "refusal",
}

DEFAULT_GH_CONFIG_DIR = str(Path.home() / ".config" / "gh-personal")
DEFAULT_TOOLBOX = "ple-practice"
DEFAULT_MODEL = "gemini-4-hydrogen"
DEFAULT_EFFORT = "high"
DEFAULT_VERIFIER_EFFORT = "low"
VERIFIER_SESSION_CAP_S = 300.0
VALID_VERIFIER_EFFORTS = ("low", "medium", "high", "xhigh", "max")
DEFAULT_WALL_CLOCK_CAP_S = 5400.0
DEFAULT_SUB_DEADLINE_CAP_S = 300.0
DEFAULT_CANCEL_MARGIN_S = 60.0
CANCEL_ACK_GRACE_S = 15.0
DEFAULT_SNAPSHOT_DIR = wm.DEFAULT_SNAPSHOT_DIR
_T1_EXPORT_TIMEOUT_S = 120.0
_EXPORT_EXIT_RESERVE_S = 10.0
_CONTAINER_CHECK_TIMEOUT_S = 30.0
_CC_EVG_EXEC_OVERHEAD_S = 15.0
_TURN2_ATTRIBUTION_RESERVE_S = 5.0
_T1_EXPORT_PATH_RE = re.compile(r"/work(?:/[A-Za-z0-9._-]+)+")
_T1_EXPORT_PUBLISHER_ERRORS = frozenset({
    "t1_export_invalid_container",
    "t1_export_invalid_path", "t1_export_path_escape", "t1_export_target_exists",
    "t1_export_timeout", "t1_export_source_failed", "t1_export_invalid_archive",
    "t1_export_size_mismatch", "t1_export_os_error", "t1_export_unexpected_error",
})

FROZEN_PRE_EXIT_GATE_SHA256 = (
    "5df53d3958ecc6cf26c0940f35da91d2c672bf96b1f4a8fde0f3ad50d1e658a7"
)
_BACKUP_NAMES = {
    "pre_exit_gate.py", "readiness_check_v15a.py", "workspace_manifest.py",
    ".fm_boot_manifest.json", ".fm_w16_initial_snapshot.json",
}
_D_EVG_BACKUP_NAMES = {
    "pre_exit_gate.py", "workspace_manifest.py", "d_evg.py", "snapshot.py",
    ".fm_d_evg_initial_snapshot.json",
}
_CC_EVG_BACKUP_NAMES = _D_EVG_BACKUP_NAMES | {"cc_evg.py"}


def utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _resolve_helper_file(filename: str) -> Path:
    if filename in ("cc_evg.py", "d_evg.py", "snapshot.py"):
        candidates = [REPO_ROOT / "harness" / filename]
    else:
        candidates = [HERE / filename]
        if filename == "pre_exit_gate.py":
            candidates.insert(0, REPO_ROOT / "harness" / filename)
        helper_dir = os.environ.get("PLE_ACP_HELPER_DIR")
        if helper_dir:
            candidates.append(Path(helper_dir) / filename)
    for cand in candidates:
        if cand.is_file():
            return cand
    searched = ", ".join(str(c) for c in candidates)
    raise FileNotFoundError(f"Required helper {filename} not found in: {searched}")


def find_copilot_exe() -> str:
    override = os.environ.get("COPILOT_CLI_PATH")
    if override and os.path.isfile(override):
        return override
    found = shutil.which("copilot")
    if found and os.path.isfile(found):
        return found
    raise RuntimeError("copilot binary not found on PATH")


def get_personal_token(gh_config_dir: str | None = None) -> str:
    gh_dir = gh_config_dir or os.environ.get("GH_CONFIG_DIR") or DEFAULT_GH_CONFIG_DIR
    if not os.path.isdir(gh_dir):
        raise RuntimeError(f"Personal GH_CONFIG_DIR missing: {gh_dir}")
    env = dict(os.environ)
    env["GH_CONFIG_DIR"] = gh_dir
    for key in ("GH_TOKEN", "GITHUB_TOKEN"):
        env.pop(key, None)
    proc = subprocess.run(
        ["gh", "auth", "token"],
        capture_output=True,
        text=True,
        env=env,
        check=True,
        timeout=30,
    )
    token = proc.stdout.strip()
    if not token:
        raise RuntimeError("gh auth token returned empty string")
    return token


def clean_docker_env() -> dict[str, str]:
    drop = {
        "COPILOT_GITHUB_TOKEN",
        "GH_TOKEN",
        "GITHUB_TOKEN",
        "HF_TOKEN",
        "HUGGING_FACE_HUB_TOKEN",
    }
    return {k: v for k, v in os.environ.items() if k not in drop}


def sanitized_copilot_env(
    token: str,
    copilot_home: str,
    gh_config_dir: str | None = None,
) -> dict[str, str]:
    drop = {
        "COPILOT_AGENT_SESSION_ID",
        "COPILOT_CLI",
        "COPILOT_CLI_BINARY_VERSION",
        "COPILOT_CLI_RESOLVED_DIST_DIR",
        "COPILOT_LOADER_PID",
        "COPILOT_MODEL",
        "GH_TOKEN",
        "GITHUB_TOKEN",
        "HF_TOKEN",
        "HUGGING_FACE_HUB_TOKEN",
    }
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("HERDR_") and k not in drop
    }
    env["GH_CONFIG_DIR"] = gh_config_dir or os.environ.get("GH_CONFIG_DIR") or DEFAULT_GH_CONFIG_DIR
    env["COPILOT_GITHUB_TOKEN"] = token
    env["COPILOT_HOME"] = copilot_home
    env["COPILOT_AUTO_UPDATE"] = "false"
    env["COPILOT_DISABLE_DESKTOP_NOTIFICATIONS"] = "1"
    return env


def _docker_exec_in_toolbox(
    toolbox: str,
    inner_argv: list[str],
    *,
    stdin_text: str,
    timeout_s: float,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", "exec", "-i", toolbox, *inner_argv],
        input=stdin_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout_s,
        env=clean_docker_env(),
    )


def validate_t1_export_path(path: str) -> str:
    """Validate that a Turn-1 archive path is a safe POSIX path strictly under /work/."""
    if not isinstance(path, str) or not path:
        raise ValueError("Turn-1 export archive path must be a non-empty POSIX path under /work/")
    if not _T1_EXPORT_PATH_RE.fullmatch(path):
        raise ValueError(
            f"Invalid Turn-1 export archive path {path!r}: must be an absolute POSIX path "
            "strictly under /work/ without traversal, whitespace, or shell metacharacters"
        )
    parts = path.split("/")[1:]
    if parts[0] != "work" or len(parts) < 2 or any(part in (".", "..") for part in parts):
        raise ValueError(
            f"Invalid Turn-1 export archive path {path!r}: must be strictly under /work/ without traversal"
        )
    return path


_EXPORT_T1_SOURCE_SCRIPT = f"snapshot_dir = {DEFAULT_SNAPSHOT_DIR!r}\n" + r"""
import json, os, re, signal, subprocess, sys, time

workdir, *archive_args = sys.argv[1:]
if archive_args:
    expected, deadline_arg = archive_args
    deadline = float(deadline_arg)
    remaining = deadline - time.time()
    if remaining <= 0:
        sys.exit(1)
    signal.signal(signal.SIGALRM, lambda *_: sys.exit(1))
    signal.setitimer(signal.ITIMER_REAL, remaining)
if not os.path.isabs(workdir) or os.path.normpath(workdir) != workdir.rstrip(os.sep):
    sys.exit(1)
workdir = os.path.normpath(workdir)
snapshot_dir = os.path.abspath(snapshot_dir)
if (os.path.dirname(workdir) == workdir or
        os.path.commonpath([workdir, snapshot_dir]) in (workdir, snapshot_dir) or
        os.path.realpath(workdir, strict=True) != workdir):
    sys.exit(1)
os.chdir(workdir)

def workspace_id():
    current = os.stat('.')
    if os.getcwd() != workdir or not os.path.samestat(current, os.lstat(workdir)):
        sys.exit(1)
    return [current.st_dev, current.st_ino]

identity = workspace_id()
if not archive_args:
    print(json.dumps(identity))
    sys.exit(0)
if identity != json.loads(expected):
    sys.exit(1)

def inventory():
    root = os.fsencode(workdir) + b'/'
    with open('/proc/self/mountinfo', 'rb') as mounts:
        for line in mounts:
            mount = re.sub(rb'\\([0-7]{3})', lambda m: bytes([int(m[1], 8)]), line.split()[4])
            if mount.startswith(root):
                sys.exit(1)
    entries = {}
    def raise_error(error):
        raise error
    for path, dirs, files, fd in os.fwalk('.', onerror=raise_error):
        for name in ('.', *dirs, *files):
            st = os.stat(name, dir_fd=fd, follow_symlinks=False)
            entries[os.path.normpath(os.path.join(path, name))] = (
                st.st_dev, st.st_ino, st.st_mode, st.st_size, st.st_mtime_ns, st.st_ctime_ns,
            )
    return entries

before = inventory()
remaining = deadline - time.time()
if remaining <= 0:
    sys.exit(1)
env = dict(os.environ)
env.pop('TAR_OPTIONS', None)
result = subprocess.run(
    ['tar', '--format=pax', '--one-file-system', '--warning=all', '-cf', '-', '.'],
    stderr=subprocess.PIPE, timeout=remaining, env=env,
)
if result.returncode or result.stderr or inventory() != before or workspace_id() != identity:
    sys.exit(1)
"""


_EXPORT_T1_ARCHIVE_SCRIPT = r"""
import gzip, hashlib, json, os, signal, subprocess, sys, tarfile, time, uuid

d = json.load(sys.stdin)
task_container = d['task_container']
workdir = d['workdir']
archive_path = d['archive_path']
deadline = d['deadline']

def fail(code):
    print(json.dumps({'ok': False, 'error': code}))
    sys.exit(1)

def timed_out(*_):
    fail('t1_export_timeout')

def mount_id(fd):
    with open(f'/proc/self/fdinfo/{fd}', encoding='ascii') as info:
        for line in info:
            if line.startswith('mnt_id:'):
                return int(line.split()[1])
    fail('t1_export_path_escape')

if (not isinstance(task_container, str) or not task_container
        or task_container.startswith('-')
        or any(ch.isspace() or ord(ch) < 32 for ch in task_container)):
    fail('t1_export_invalid_container')

parts = archive_path.split('/')[1:]
if (not archive_path.startswith('/work/') or len(parts) < 2
        or parts[0] != 'work' or any(not p or p in ('.', '..') for p in parts)):
    fail('t1_export_invalid_path')

dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
fd_cur = None
tmp_leaf = None
proc = None
try:
    remaining = deadline - time.time()
    if remaining <= 0:
        timed_out()
    signal.signal(signal.SIGALRM, timed_out)
    signal.setitimer(signal.ITIMER_REAL, remaining)
    fd_cur = os.open('/', dir_flags)
    root_mount = mount_id(fd_cur)
    root_dev = os.fstat(fd_cur).st_dev
    for index, part in enumerate(parts[:-1]):
        try:
            fd_next = os.open(part, dir_flags, dir_fd=fd_cur)
        except FileNotFoundError:
            if index == 0:
                raise
            try:
                os.mkdir(part, 0o700, dir_fd=fd_cur)
            except FileExistsError:
                pass
            fd_next = os.open(part, dir_flags, dir_fd=fd_cur)
        os.close(fd_cur)
        fd_cur = fd_next
        if os.fstat(fd_cur).st_dev != root_dev or mount_id(fd_cur) != root_mount:
            fail('t1_export_path_escape')
    target_leaf = parts[-1]
    try:
        os.stat(target_leaf, dir_fd=fd_cur, follow_symlinks=False)
    except FileNotFoundError:
        pass
    else:
        fail('t1_export_target_exists')

    class _HashWriter:
        def __init__(self, fh):
            self.fh = fh
            self.hasher = hashlib.sha256()
            self.total = 0

        def write(self, data):
            written = self.fh.write(data)
            self.hasher.update(memoryview(data)[:written])
            self.total += written
            return written

        def flush(self):
            self.fh.flush()

    temp_name = f'.t1_export_{uuid.uuid4().hex}.tmp'
    open_flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    tmp_fd = os.open(temp_name, open_flags, 0o600, dir_fd=fd_cur)
    tmp_leaf = temp_name
    with os.fdopen(tmp_fd, 'w+b') as raw_fh:
        writer = _HashWriter(raw_fh)
        proc = subprocess.Popen(
            ['docker', 'exec', '-w', '/', task_container, 'python3', '-I', '-c',
             d['source_script'], workdir, json.dumps(d['workspace_id']), str(deadline)],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        assert proc.stdout is not None
        with gzip.GzipFile(filename='', mode='wb', fileobj=writer) as gz_fh:
            while True:
                chunk = proc.stdout.read(65536)
                if not chunk:
                    break
                gz_fh.write(chunk)
        rc = proc.wait()
        if rc != 0:
            fail('t1_export_source_failed')
        raw_fh.flush()
        os.fsync(raw_fh.fileno())
        if os.fstat(raw_fh.fileno()).st_size != writer.total:
            fail('t1_export_size_mismatch')
        raw_fh.seek(0)
        try:
            with gzip.GzipFile(fileobj=raw_fh, mode='rb') as gz_fh:
                with tarfile.open(fileobj=gz_fh, mode='r:') as tar:
                    for _ in tar:
                        pass
                    gz_fh.seek(tar.offset)
                trailing_bytes = 0
                while chunk := gz_fh.read(65536):
                    if chunk.strip(b'\0'):
                        fail('t1_export_invalid_archive')
                    trailing_bytes += len(chunk)
                if trailing_bytes < 1024 or trailing_bytes % 512:
                    fail('t1_export_invalid_archive')
        except (tarfile.TarError, EOFError, gzip.BadGzipFile):
            fail('t1_export_invalid_archive')
    signal.signal(signal.SIGALRM, signal.SIG_IGN)
    signal.setitimer(signal.ITIMER_REAL, 0)
    if time.time() >= deadline:
        timed_out()
    try:
        os.link(tmp_leaf, target_leaf, src_dir_fd=fd_cur, dst_dir_fd=fd_cur, follow_symlinks=False)
    except FileExistsError:
        fail('t1_export_target_exists')
    print(json.dumps({
        'ok': True,
        'toolbox_path': archive_path,
        'sha256': writer.hasher.hexdigest(),
        'bytes': writer.total,
    }))
except SystemExit:
    raise
except OSError:
    fail('t1_export_os_error')
except Exception:
    fail('t1_export_unexpected_error')
finally:
    signal.setitimer(signal.ITIMER_REAL, 0)
    if proc is not None and proc.poll() is None:
        try:
            proc.kill()
            proc.wait(timeout=5)
        except Exception:
            pass
    if proc is not None and proc.stdout is not None:
        proc.stdout.close()
    if tmp_leaf is not None and fd_cur is not None:
        try:
            os.unlink(tmp_leaf, dir_fd=fd_cur)
        except OSError:
            pass
    if fd_cur is not None:
        try:
            os.close(fd_cur)
        except OSError:
            pass
"""


def _identify_t1_export_workspace(
    toolbox: str, task_container: str, workdir: str,
) -> list[int] | None:
    if toolbox != DEFAULT_TOOLBOX:
        return None
    try:
        proc = _docker_exec_in_task(
            toolbox, task_container, "/",
            ["python3", "-I", "-c", _EXPORT_T1_SOURCE_SCRIPT, workdir],
        )
        identity = json.loads(proc.stdout) if proc.returncode == 0 else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    if isinstance(identity, list) and len(identity) == 2 and all(type(n) is int for n in identity):
        return identity
    return None


def export_turn1_workspace_archive(
    toolbox: str,
    task_container: str,
    workdir: str,
    archive_path: str,
    *,
    workspace_id: list[int] | None,
    timeout_s: float = _T1_EXPORT_TIMEOUT_S + _EXPORT_EXIT_RESERVE_S,
) -> dict[str, Any]:
    """Publish a compressed Turn-1 workspace archive without overwriting a destination."""
    validated_path = validate_t1_export_path(archive_path)
    base_receipt: dict[str, Any] = {
        "requested": True,
        "ok": False,
        "toolbox_path": validated_path,
        "sha256": None,
        "bytes": None,
        "error": None,
    }
    if toolbox != DEFAULT_TOOLBOX:
        return {**base_receipt, "error": "t1_export_invalid_toolbox"}
    if workspace_id is None:
        return {**base_receipt, "error": "t1_export_invalid_workdir"}
    try:
        proc = _docker_exec_in_toolbox(
            toolbox,
            ["python3", "-I", "-c", _EXPORT_T1_ARCHIVE_SCRIPT],
            stdin_text=json.dumps({
                "task_container": task_container,
                "workdir": workdir,
                "archive_path": validated_path,
                "workspace_id": workspace_id,
                "source_script": _EXPORT_T1_SOURCE_SCRIPT,
                "deadline": time.time() + timeout_s - _EXPORT_EXIT_RESERVE_S,
            }),
            timeout_s=timeout_s,
        )
    except subprocess.TimeoutExpired:
        return {**base_receipt, "error": "t1_export_publication_unconfirmed"}
    except (OSError, subprocess.SubprocessError):
        return {**base_receipt, "error": "t1_export_exec_failed"}

    try:
        candidate = json.loads(proc.stdout)
    except ValueError:
        candidate = None
    payload = candidate if isinstance(candidate, dict) else None

    if proc.returncode != 0 or payload is None or payload.get("ok") is not True:
        raw_err = payload.get("error") if isinstance(payload, dict) else None
        err = "t1_export_invalid_receipt"
        if (proc.returncode == 1 and payload is not None and payload.get("ok") is False
                and isinstance(raw_err, str) and raw_err in _T1_EXPORT_PUBLISHER_ERRORS):
            err = raw_err
        return {**base_receipt, "error": err}

    sha256 = payload.get("sha256")
    size_bytes = payload.get("bytes")
    if (
        payload.get("toolbox_path") != validated_path
        or not isinstance(sha256, str)
        or len(sha256) != 64
        or any(ch not in "0123456789abcdef" for ch in sha256)
        or type(size_bytes) is not int
        or size_bytes <= 0
    ):
        return {**base_receipt, "error": "t1_export_invalid_receipt"}

    return {
        "requested": True,
        "ok": True,
        "toolbox_path": validated_path,
        "sha256": sha256,
        "bytes": size_bytes,
        "error": None,
    }


def _docker_exec_in_task(
    toolbox: str,
    task_container: str,
    workdir: str,
    inner_argv: list[str],
    *,
    stdin_text: str | None = None,
    timeout_s: float = 45,
) -> subprocess.CompletedProcess[str]:
    use_stdin = stdin_text is not None
    cmd = ["docker", "exec"]
    if use_stdin:
        cmd.append("-i")
    cmd.extend([toolbox, "docker", "exec"])
    if use_stdin:
        cmd.append("-i")
    cmd.extend(["-w", workdir, task_container, *inner_argv])
    return subprocess.run(
        cmd,
        input=stdin_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout_s,
        env=clean_docker_env(),
    )


_INSTALL_HELPERS = """\
import base64, json, os, pathlib, stat, sys, tempfile

def matches(path, content):
    try:
        before = path.lstat()
        if not stat.S_ISREG(before.st_mode):
            return False
        fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0)
                     | getattr(os, 'O_NONBLOCK', 0) | getattr(os, 'O_BINARY', 0))
        with os.fdopen(fd, 'rb') as handle:
            current = os.fstat(handle.fileno())
            return (stat.S_ISREG(current.st_mode) and os.path.samestat(before, current)
                    and handle.read(len(content) + 1) == content
                    and os.path.samestat(current, path.lstat()))
    except OSError:
        return False

def install(stage, path, content):
    pending = stage / 'pending'
    pending.write_bytes(content)
    os.replace(pending, path)
"""


def inject_container_helpers(
    toolbox: str,
    task_container: str,
    workdir: str,
    *,
    readiness_path: Path | None = None,
    started_epoch: float,
    budget_sec: float,
    include_d_evg: bool = False,
    include_cc_evg: bool = False,
) -> dict[str, Any]:
    """Prepare the selected verifier and capture its initial workspace snapshot."""
    if include_cc_evg:
        include_d_evg = True
    peg_path = _resolve_helper_file("pre_exit_gate.py")
    wm_path = HERE / "workspace_manifest.py"

    peg_bytes = peg_path.read_bytes()
    peg_sha = hashlib.sha256(peg_bytes).hexdigest()
    if peg_sha != FROZEN_PRE_EXIT_GATE_SHA256:
        raise RuntimeError(
            f"Frozen pre_exit_gate.py SHA mismatch: {peg_sha} != {FROZEN_PRE_EXIT_GATE_SHA256}"
        )
    wm_bytes = wm_path.read_bytes()

    helpers = {
        "pre_exit_gate.py": base64.b64encode(peg_bytes).decode("ascii"),
        "workspace_manifest.py": base64.b64encode(wm_bytes).decode("ascii"),
    }
    if include_d_evg:
        extra_names = ("d_evg.py", "snapshot.py", "cc_evg.py") if include_cc_evg else ("d_evg.py", "snapshot.py")
        for name in extra_names:
            helpers[name] = base64.b64encode(_resolve_helper_file(name).read_bytes()).decode("ascii")
        snapshot_script = _INSTALL_HELPERS + r"""
d = json.load(sys.stdin)
target = pathlib.Path('/tmp')
with tempfile.TemporaryDirectory(dir=target) as tmp:
    stage = pathlib.Path(tmp)
    install(stage, target / '.fm_tool_calls', b'0\n')
    for name, encoded in d['helpers'].items():
        (stage / name).write_bytes(base64.b64decode(encoded))
    sys.path.insert(0, tmp)
    import d_evg
    print(json.dumps(d_evg.snapshot_workspace([d['workdir']])))
"""
        initial = None
        try:
            proc = _docker_exec_in_task(
                toolbox,
                task_container,
                workdir,
                ["python3", "-I", "-c", snapshot_script],
                stdin_text=json.dumps({
                    "helpers": {name: helpers[name] for name in ("pre_exit_gate.py", "d_evg.py", "snapshot.py")},
                    "workdir": workdir,
                }),
                timeout_s=45,
            )
            if proc.returncode == 0:
                candidate = json.loads(proc.stdout)
                if isinstance(candidate, dict):
                    initial = candidate
        except (OSError, ValueError, subprocess.SubprocessError):
            initial = None
        helpers[".fm_d_evg_initial_snapshot.json"] = base64.b64encode(
            (json.dumps(initial) + "\n").encode("utf-8")
        ).decode("ascii")
        return {
            "ok": initial is not None,
            "pre_exit_gate_sha256": peg_sha,
            "workspace_manifest_sha256": hashlib.sha256(wm_bytes).hexdigest(),
            "_host_backup": helpers,
        }

    if readiness_path is None:
        raise ValueError("Legacy verifier requires a readiness helper")
    helpers["readiness_check_v15a.py"] = base64.b64encode(readiness_path.read_bytes()).decode("ascii")
    boot_script = _INSTALL_HELPERS + r"""
import hashlib

d = json.load(sys.stdin)
target = pathlib.Path('/tmp')
with tempfile.TemporaryDirectory(dir=target) as tmp:
    stage = pathlib.Path(tmp)
    helpers = {name: base64.b64decode(encoded) for name, encoded in d['helpers'].items()}
    for name, content in helpers.items():
        (stage / name).write_bytes(content)
        install(stage, target / name, content)
    install(stage, target / '.fm_tool_calls', b'0\n')
    sys.path.insert(0, tmp)
    import readiness_check_v15a as rc_mod

    boot_path = stage / '.fm_boot_manifest.json'
    rc_mod.build_boot_manifest(
        d['workdir'], out_path=str(boot_path),
        started_epoch=float(d['started_epoch']), budget_sec=float(d['budget_sec']),
        pre_exit_gate_path=str(stage / 'pre_exit_gate.py'),
    )
    boot = boot_path.read_bytes()
    install(stage, target / boot_path.name, boot)
    out = {
        'ok': True,
        'pre_exit_gate_sha256': hashlib.sha256(helpers['pre_exit_gate.py']).hexdigest(),
        'readiness_sha256': hashlib.sha256(helpers['readiness_check_v15a.py']).hexdigest(),
        'workspace_manifest_sha256': hashlib.sha256(helpers['workspace_manifest.py']).hexdigest(),
        'boot_manifest_b64': base64.b64encode(boot).decode('ascii'),
    }
    import workspace_manifest as wm_mod
    initial = wm_mod.capture_initial_snapshot(d['workdir'])
    initial_bytes = (json.dumps(initial, sort_keys=True) + '\n').encode('utf-8')
    install(stage, target / '.fm_w16_initial_snapshot.json', initial_bytes)
    out.update({
        'initial_inventory_complete': initial['inventory_complete'],
        'initial_files_count': len(initial['files']) if initial['inventory_complete'] else None,
        'initial_snapshot_b64': base64.b64encode(initial_bytes).decode('ascii'),
    })
    print(json.dumps(out))
"""
    envelope = json.dumps({
        "helpers": helpers,
        "workdir": workdir,
        "started_epoch": started_epoch,
        "budget_sec": budget_sec,
    })
    proc = _docker_exec_in_task(
        toolbox,
        task_container,
        workdir,
        ["python3", "-I", "-c", boot_script],
        stdin_text=envelope,
        timeout_s=45,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"Container boot injection failed rc={proc.returncode}: {proc.stderr[:400]}")
    boot_info = json.loads(proc.stdout.strip().splitlines()[-1])
    boot_info["_host_backup"] = {
        **helpers,
        ".fm_boot_manifest.json": boot_info.pop("boot_manifest_b64"),
        ".fm_w16_initial_snapshot.json": boot_info.pop("initial_snapshot_b64"),
    }
    return boot_info


_RUN_CONTAINER_CHECK = _INSTALL_HELPERS + r"""
import runpy, time

d = json.load(sys.stdin)
action, workdir, *args = sys.argv[1:]
target = pathlib.Path('/tmp')
with tempfile.TemporaryDirectory(dir=target) as tmp:
    stage = pathlib.Path(tmp)
    for name, encoded in d['helpers'].items():
        expected = base64.b64decode(encoded)
        (stage / name).write_bytes(expected)
        if (action != 'cleanup' and not d['d_evg_mode']
                and not matches(target / name, expected)):
            install(stage, target / name, expected)
    sys.path.insert(0, tmp)
    if action == 'readiness':
        script = str(stage / 'readiness_check_v15a.py')
        sys.argv = [script, '--workdir', workdir, '--boot-manifest',
                    str(stage / '.fm_boot_manifest.json'), '--tool-calls', args[0], '--json']
        runpy.run_path(script, run_name='__main__')
    elif action == 'd_evg':
        import d_evg as d_evg_mod
        import snapshot
        import workspace_manifest as wm
        d_evg_init = json.loads((stage / '.fm_d_evg_initial_snapshot.json').read_text(encoding='utf-8'))
        if d_evg_init is not None:
            try:
                root, = snapshot._normalize_roots([workdir])
            except (OSError, ValueError):
                d_evg_init = None
        if d_evg_init is None:
            print(json.dumps({'findings': [], 'total_findings': 0, 'gate_error': None,
                              'file_sizes': {}, 'defective_files': [],
                              'inspection_incomplete': True, 'skipped': 'snapshot_unavailable'}))
            sys.exit(0)
        if not isinstance(d_evg_init, dict):
            raise ValueError('D-EVG initial snapshot must be an object')
        expected = d.get('expected_generation')
        if expected is not None:
            import cc_evg
            generation = cc_evg.workspace_generation([root])
            if generation != expected:
                print(json.dumps({'generation_matches': False, 'gate_error': 'inspection_failed'}))
                sys.exit(0)
        elif 'protected_inputs' in d:
            inventory_failures = []
            generation = snapshot._walk_inventory(root, failures=inventory_failures)
        receipt = d_evg_mod.inspect_deliverables_extended(
            [str(root)], d_evg_init, d['final_reply'],
        )
        receipt['deliverables'] = [
            pathlib.Path(path).relative_to(root).as_posix() for path in receipt['checked_files']
        ]
        if 'protected_inputs' in d:
            receipt['inputs_unchanged'] = True
            for record in d['protected_inputs']:
                try:
                    rel = wm._relative_path(record['relpath'], full_workspace=True)
                    if 'entry' in record:
                        same = snapshot._entry_record(root / rel) == record['entry']
                    else:
                        same = snapshot._regular_matches(
                            root / rel, record['sha256'], record['size_bytes'], record['mode'],
                        )
                except (OSError, ValueError):
                    same = False
                if not same:
                    receipt['inputs_unchanged'] = False
                    break
            if receipt['inputs_unchanged'] and expected is None:
                receipt['generation_matches'] = (
                    not inventory_failures
                    and generation == snapshot._walk_inventory(root, failures=inventory_failures)
                    and not inventory_failures
                )
        if expected is not None:
            receipt['generation_matches'] = expected == cc_evg.workspace_generation([root])
        print(json.dumps(receipt))
    elif action == 'cc_evg_context':
        import cc_evg as cc_evg_mod
        print(json.dumps(cc_evg_mod.collect_cold_workspace_context([workdir])))
    elif action == 'cc_evg_run':
        import cc_evg as cc_evg_mod
        res = cc_evg_mod.run_verification_script(
            d['script'],
            d['checklist'],
            [workdir],
            workdir=workdir,
            timeout_s=d['timeout_s'],
            deadline=time.monotonic() + d['run_budget_s'],
        )
        print(json.dumps(res))
    else:
        import workspace_manifest as wm

        if action == 'cleanup':
            print(json.dumps({'removed': wm.cleanup_episode_snapshot(args[0], d['owner'])}))
        elif action == 'rollback':
            receipt = wm.rollback_outputs(workdir, args[0], expected_snapshot=d['expected_snapshot'])
            print(json.dumps(receipt))
            sys.exit(0 if receipt['rollback_complete'] else 1)
        else:
            initial = None
            if not d['d_evg_mode']:
                initial = json.loads((stage / '.fm_w16_initial_snapshot.json').read_text(encoding='utf-8'))
                if not isinstance(initial, dict):
                    raise ValueError('Initial snapshot must be an object')
            if action == 'snapshot':
                expected = d.get('expected_generation')
                if expected is not None:
                    import cc_evg
                    if cc_evg.workspace_generation([workdir]) != expected:
                        raise ValueError('Workspace generation changed before snapshot')
                receipt = wm.snapshot_episode_outputs(
                    workdir, args[0], owner=d['owner'], initial_snapshot=initial,
                    full_workspace=d['d_evg_mode'],
                )
                if expected is not None and cc_evg.workspace_generation([workdir]) != expected:
                    raise ValueError('Workspace generation changed during snapshot')
            else:
                receipt = wm.build_workspace_manifest(workdir, initial_snapshot=initial)
            print(json.dumps(receipt))
"""


def _time_budget(deadline: float, limit: float) -> float:
    remaining = min(limit, deadline - time.monotonic())
    if remaining < 0.1:
        raise TimeoutError("CC-EVG deadline expired")
    return remaining


def _run_container_check(
    toolbox: str,
    task_container: str,
    workdir: str,
    host_backup: dict[str, str],
    action: str,
    *args: str,
    deadline: float | None = None,
    **payload: Any,
) -> subprocess.CompletedProcess[str]:
    if action in ("readiness", "manifest"):
        valid_backup = host_backup.keys() == _BACKUP_NAMES
    elif action == "d_evg":
        valid_backup = host_backup.keys() in (_D_EVG_BACKUP_NAMES, _CC_EVG_BACKUP_NAMES)
    elif action in ("cc_evg_context", "cc_evg_run"):
        valid_backup = host_backup.keys() == _CC_EVG_BACKUP_NAMES
    elif action in ("snapshot", "rollback", "cleanup"):
        valid_backup = host_backup.keys() in (
            _BACKUP_NAMES, _D_EVG_BACKUP_NAMES, _CC_EVG_BACKUP_NAMES
        )
    else:
        raise ValueError(f"Unsupported container check: {action}")
    if not valid_backup:
        raise ValueError("Container helper backup is incomplete")
    d_evg_mode = host_backup.keys() in (_D_EVG_BACKUP_NAMES, _CC_EVG_BACKUP_NAMES)
    helper_names = _BACKUP_NAMES
    if d_evg_mode:
        helper_names = {"workspace_manifest.py"}
        if action != "cleanup":
            helper_names.add("snapshot.py")
        if action == "d_evg":
            helper_names.update(("pre_exit_gate.py", "d_evg.py", ".fm_d_evg_initial_snapshot.json"))
        elif action in ("cc_evg_context", "cc_evg_run"):
            helper_names.update(("pre_exit_gate.py", "d_evg.py", "cc_evg.py"))
        if payload.get("expected_generation") is not None:
            helper_names.add("cc_evg.py")
    helpers = {name: encoded for name, encoded in host_backup.items() if name in helper_names}
    timeout_s = (
        float(payload["timeout_s"]) + _CC_EVG_EXEC_OVERHEAD_S
        if action == "cc_evg_run" else _CONTAINER_CHECK_TIMEOUT_S
    )
    if deadline is not None:
        timeout_s = _time_budget(deadline, timeout_s)
    if action == "cc_evg_run":
        payload["run_budget_s"] = timeout_s - cc_evg.SCRIPT_EXEC_RESERVE_S
        if payload["run_budget_s"] <= 0:
            raise TimeoutError("Verifier cleanup would exceed the deadline")
    return _docker_exec_in_task(
        toolbox,
        task_container,
        "/" if d_evg_mode and action in ("snapshot", "rollback", "cleanup") else workdir,
        ["python3", "-I", "-c", _RUN_CONTAINER_CHECK, action, workdir, *args],
        stdin_text=json.dumps({**payload, "helpers": helpers, "d_evg_mode": d_evg_mode}),
        timeout_s=timeout_s,
    )


def run_container_cc_evg_context(
    toolbox: str,
    task_container: str,
    workdir: str,
    *,
    host_backup: dict[str, str],
    deadline: float | None = None,
) -> dict[str, Any]:
    try:
        proc = _run_container_check(
            toolbox, task_container, workdir, host_backup, "cc_evg_context", deadline=deadline,
        )
    except (TimeoutError, subprocess.TimeoutExpired):
        proc = None
    out = proc.stdout.strip() if proc is not None else ""
    if proc is None or proc.returncode != 0 or not out:
        return {
            "ok": False,
            "error": "cold_context_unavailable",
            "roots": [],
            "inventory": [],
            "excerpts": {},
        }
    return json.loads(out.splitlines()[-1])


def run_container_cc_evg_script(
    toolbox: str,
    task_container: str,
    workdir: str,
    *,
    host_backup: dict[str, str],
    script: str,
    checklist: list[dict[str, str]],
    timeout_s: float | None = None,
    deadline: float | None = None,
) -> dict[str, Any]:
    script_sha = hashlib.sha256(script.encode("utf-8")).hexdigest()
    timeout_s = cc_evg.DEFAULT_SCRIPT_TIMEOUT_S if timeout_s is None else timeout_s
    try:
        proc = _run_container_check(
            toolbox,
            task_container,
            workdir,
            host_backup,
            "cc_evg_run",
            script=script,
            checklist=checklist,
            timeout_s=timeout_s,
            deadline=deadline,
        )
    except (TimeoutError, subprocess.TimeoutExpired):
        return cc_evg.evaluate_script_execution(
            checklist=checklist,
            script_sha256=script_sha,
            timed_out=True,
            exit_code=None,
            stdout_text="",
            stdout_truncated=False,
            workspace_mutated=False,
        )
    out = proc.stdout.strip()
    if proc.returncode != 0 or not out:
        return cc_evg.evaluate_script_execution(
            checklist=checklist,
            script_sha256=script_sha,
            timed_out=False,
            exit_code=None,
            stdout_text="",
            stdout_truncated=False,
            workspace_mutated=False,
        )
    return json.loads(out.splitlines()[-1])


def should_trigger_cc_evg(
    cc_evg_result: dict[str, Any],
    time_left_s: float,
    *,
    shadow: bool = False,
    d_evg_baseline: dict[str, Any] | None = None,
) -> tuple[bool, str]:
    """Trigger the single bounded CC-EVG repair turn only on executable FAIL assertions."""
    if shadow:
        return False, "cc_evg_shadow"
    if math.isnan(time_left_s) or time_left_s < wm.MIN_TIME_LEFT_FOR_TURN2_S:
        return False, f"insufficient_time_left:{time_left_s:.1f}s"
    if cc_evg_result.get("status") != "FAIL":
        return False, str(cc_evg_result.get("reason") or "cc_evg_not_failed")
    if d_evg_baseline is None:
        return False, "d_evg_baseline_unavailable"
    if d_evg_baseline.get("generation_matches") is False:
        return False, "verdict_generation_mismatch"
    if not cc_evg.d_evg_available(d_evg_baseline):
        return False, "d_evg_baseline_unavailable"
    if not cc_evg_result.get("workspace_generation") or d_evg_baseline.get("generation_matches") is not True:
        return False, "verdict_generation_mismatch"
    failed = cc_evg_result.get("failed_assertions") or []
    if not failed:
        return False, "no_cc_evg_failures"
    return True, f"cc_evg_failures:{len(failed)}"


def run_container_d_evg(
    toolbox: str,
    task_container: str,
    workdir: str,
    *,
    host_backup: dict[str, str],
    final_reply: str = "",
    protected_inputs: list[dict[str, Any]] | None = None,
    expected_generation: str | None = None,
    deadline: float | None = None,
) -> dict[str, Any]:
    protection = {} if protected_inputs is None else {"protected_inputs": protected_inputs}
    if expected_generation is not None:
        protection["expected_generation"] = expected_generation
    try:
        proc = _run_container_check(
            toolbox, task_container, workdir, host_backup, "d_evg",
            final_reply=final_reply, deadline=deadline, **protection,
        )
    except (TimeoutError, subprocess.TimeoutExpired):
        proc = None
    out = proc.stdout.strip() if proc is not None else ""
    if proc is None or proc.returncode != 0 or not out:
        return {
            "findings": [],
            "total_findings": 0,
            "checked_files": [],
            "file_sizes": {},
            "defective_files": [],
            "gate_error": "inspection_failed",
        }
    return json.loads(out.splitlines()[-1])


def _assistant_summary(
    events: list[dict[str, Any] | None], *, require_closed_frames: bool = False,
) -> str | None:
    reply = ""
    seen_ids: set[str] = set()
    active_id: str | None = None
    for event in events:
        if not isinstance(event, dict) or not _valid_turn_evidence(event):
            return None
        kind = event.get("type")
        if kind == "assistant.turn_start":
            turn_id = event["data"].get("turnId")
            if require_closed_frames and (active_id is not None or turn_id is None):
                return None
            active_id = turn_id
            if active_id is not None:
                seen_ids.add(active_id)
        elif kind == "assistant.turn_end":
            if require_closed_frames and (active_id is None or event["data"].get("turnId") != active_id):
                return None
            active_id = None
        elif kind == "assistant.message":
            turn_id = next(iter(_explicit_turn_ids(event)), None)
            if turn_id is not None and (
                turn_id not in seen_ids or (active_id is not None and turn_id != active_id)
            ):
                return None
            content = event["data"].get("content", "")
            if not isinstance(content, str):
                return None
            if content.strip():
                reply = content
    return None if require_closed_frames and active_id is not None else reply


def should_trigger_d_evg(
    d_evg_result: dict[str, Any],
    time_left_s: float,
) -> tuple[bool, str]:
    """Trigger the single bounded D-EVG repair turn only on concrete defects with enough budget."""
    if time_left_s < wm.MIN_TIME_LEFT_FOR_TURN2_S:
        return False, f"insufficient_time_left:{time_left_s:.1f}s"
    if d_evg_result.get("gate_error"):
        return False, "d_evg_gate_error"
    if d_evg_result.get("skipped"):
        return False, d_evg_result["skipped"]
    findings = d_evg_result["repair_findings"]
    if not findings:
        return False, "no_d_evg_defects"
    return True, f"d_evg_defects:{len(findings)}"


def run_container_readiness(
    toolbox: str,
    task_container: str,
    workdir: str,
    tool_calls: int,
    *,
    host_backup: dict[str, str],
) -> dict[str, Any]:
    proc = _run_container_check(
        toolbox, task_container, workdir, host_backup, "readiness", str(int(tool_calls)),
    )
    out = proc.stdout.strip()
    if proc.returncode != 0 or not out:
        return {
            "passed": False,
            "status": "ERROR",
            "findings": [f"readiness_check_rc_{proc.returncode}"],
            "telemetry": {"check_wall_ms": None},
        }
    return json.loads(out.splitlines()[-1])


def run_container_manifest(
    toolbox: str,
    task_container: str,
    workdir: str,
    *,
    host_backup: dict[str, str],
) -> dict[str, Any]:
    proc = _run_container_check(toolbox, task_container, workdir, host_backup, "manifest")
    if proc.returncode != 0:
        raise RuntimeError(f"Container manifest failed rc={proc.returncode}: {proc.stderr[:300]}")
    return json.loads(proc.stdout.strip().splitlines()[-1])


def run_container_snapshot(
    toolbox: str,
    task_container: str,
    workdir: str,
    *,
    host_backup: dict[str, str],
    owner: str,
    expected_generation: str | None = None,
    deadline: float | None = None,
) -> dict[str, Any]:
    proc = _run_container_check(
        toolbox, task_container, workdir, host_backup, "snapshot", DEFAULT_SNAPSHOT_DIR,
        owner=owner, expected_generation=expected_generation, deadline=deadline,
    )
    if proc.returncode != 0:
        if "d_evg.py" in host_backup:
            raise RuntimeError("D-EVG snapshot unavailable")
        raise RuntimeError(f"Container snapshot failed rc={proc.returncode}: {proc.stderr[:300]}")
    receipt = json.loads(proc.stdout.strip())
    identity = receipt.get("snapshot_identity") if isinstance(receipt, dict) else None
    if not isinstance(identity, list) or len(identity) != 2 or any(
        type(part) is not int or part < 0 for part in identity
    ):
        raise ValueError("Container snapshot did not return its directory identity")
    if "d_evg.py" in host_backup and receipt.get("full_workspace") is not True:
        raise ValueError("D-EVG snapshot did not capture the full inventory")
    return receipt


def run_container_rollback(
    toolbox: str,
    task_container: str,
    workdir: str,
    *,
    expected_snapshot: dict[str, Any],
    host_backup: dict[str, str],
) -> dict[str, Any]:
    proc = _run_container_check(
        toolbox, task_container, workdir, host_backup, "rollback", DEFAULT_SNAPSHOT_DIR,
        expected_snapshot=expected_snapshot,
    )
    if proc.returncode not in (0, 1) or not proc.stdout.strip():
        raise RuntimeError(f"Container rollback failed rc={proc.returncode}: {proc.stderr[:300]}")
    receipt = json.loads(proc.stdout.strip().splitlines()[-1])
    if not isinstance(receipt, dict) or receipt.get("rollback_complete") is not (proc.returncode == 0):
        raise ValueError("Container rollback verdict disagrees with its exit status")
    return receipt


def cleanup_container_snapshot(
    toolbox: str,
    task_container: str,
    workdir: str,
    *,
    owner: str,
    host_backup: dict[str, str],
) -> bool:
    proc = _run_container_check(
        toolbox, task_container, workdir, host_backup, "cleanup", DEFAULT_SNAPSHOT_DIR, owner=owner,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"Container snapshot cleanup failed rc={proc.returncode}: {proc.stderr[-300:].strip()}")
    receipt = json.loads(proc.stdout.strip())
    if not isinstance(receipt, dict) or type(receipt.get("removed")) is not bool:
        raise ValueError("Invalid container snapshot cleanup receipt")
    return receipt["removed"]


class ACPClient:
    """Thread-safe JSON-RPC 2.0 over stdio client for ``copilot --acp``."""

    def __init__(
        self,
        cmd: list[str],
        *,
        cwd: str,
        env: dict[str, str],
        allow_permissions: bool = True,
    ) -> None:
        popen_kwargs: dict[str, Any] = {}
        if os.name == "nt":
            popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        self.proc = subprocess.Popen(
            cmd,
            cwd=cwd,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            **popen_kwargs,
        )
        self._lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._next_id = 1
        self._pending: dict[int, queue.Queue[dict[str, Any]]] = {}
        self.stderr_lines: list[str] = []
        self.permission_requests: list[dict[str, Any]] = []
        self.allow_permissions = allow_permissions
        self.last_cancel_reason: str | None = None
        self._stdin_closed = False
        self._shutdown_exit_code: int | None = None
        self.shutdown_clean = False
        self._transport_error: str | None = None

        self._stdout_thread = threading.Thread(target=self._read_stdout, daemon=True)
        self._stderr_thread = threading.Thread(target=self._read_stderr, daemon=True)
        self._stdout_thread.start()
        self._stderr_thread.start()

    def _read_stderr(self) -> None:
        assert self.proc.stderr is not None
        for line in self.proc.stderr:
            if len(self.stderr_lines) < 500:
                self.stderr_lines.append(line.rstrip("\r\n"))

    def _read_stdout(self) -> None:
        assert self.proc.stdout is not None
        try:
            for raw in self.proc.stdout:
                try:
                    msg = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(msg, dict):
                    continue
                if "id" in msg and "method" not in msg:
                    with self._lock:
                        q = self._pending.pop(msg["id"], None)
                    if q is not None:
                        q.put(msg)
                elif "id" in msg and "method" in msg:
                    self._handle_server_request(msg)
        except OSError:
            self._fail_transport("ACP stdout read or server reply failed")
        finally:
            self._fail_transport("ACP stdout closed (EOF)")

    def _fail_transport(self, message: str) -> None:
        with self._lock:
            if self._transport_error is not None:
                return
            self._transport_error = message
            pending = list(self._pending.values())
            self._pending.clear()
        for q in pending:
            q.put({"error": {"code": -32000, "message": message}})

    def _handle_server_request(self, msg: dict[str, Any]) -> None:
        rid = msg["id"]
        method = str(msg.get("method") or "")
        params = msg.get("params") or {}
        if method == "session/request_permission":
            self.permission_requests.append(msg)
            options = (params.get("options") or []) if self.allow_permissions else []
            chosen = None
            for opt in options:
                if isinstance(opt, dict) and str(opt.get("kind", "")).startswith("allow"):
                    chosen = opt.get("optionId")
                    break
            if chosen is not None:
                self._send_raw({
                    "jsonrpc": "2.0",
                    "id": rid,
                    "result": {"outcome": {"outcome": "selected", "optionId": chosen}},
                })
            else:
                self._send_raw({
                    "jsonrpc": "2.0",
                    "id": rid,
                    "result": {"outcome": {"outcome": "cancelled"}},
                })
        elif method == "elicitation/create":
            self._send_raw({
                "jsonrpc": "2.0",
                "id": rid,
                "result": {"action": "decline"},
            })
        else:
            self._send_raw({
                "jsonrpc": "2.0",
                "id": rid,
                "error": {"code": -32601, "message": f"Unsupported client method: {method}"},
            })

    def _send_raw(self, obj: dict[str, Any]) -> None:
        assert self.proc.stdin is not None
        payload = json.dumps(obj, separators=(",", ":")) + "\n"
        with self._write_lock:
            with self._lock:
                if self._transport_error is not None:
                    raise ConnectionError(self._transport_error)
            try:
                self.proc.stdin.write(payload)
                self.proc.stdin.flush()
            except OSError as exc:
                self._fail_transport("ACP stdin write failed")
                raise ConnectionError(self._transport_error) from exc

    def notify(self, method: str, params: dict[str, Any]) -> None:
        self._send_raw({"jsonrpc": "2.0", "method": method, "params": params})

    def _start_request(
        self, method: str, params: dict[str, Any],
    ) -> tuple[int, queue.Queue[dict[str, Any]]]:
        with self._lock:
            if self._transport_error is not None:
                raise ConnectionError(self._transport_error)
            rid = self._next_id
            self._next_id += 1
            q: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=1)
            self._pending[rid] = q
        self._send_raw({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        return rid, q

    def request(
        self,
        method: str,
        params: dict[str, Any],
        *,
        timeout_s: float,
    ) -> dict[str, Any]:
        rid, q = self._start_request(method, params)
        try:
            return q.get(timeout=max(0.1, float(timeout_s)))
        except queue.Empty:
            raise TimeoutError(f"ACP request {method} (id={rid}) timed out after {timeout_s:.2f}s")
        finally:
            with self._lock:
                self._pending.pop(rid, None)

    def cancel_and_await_prompt(
        self,
        session_id: str,
        prompt_id_queue: queue.Queue[dict[str, Any]],
        *,
        grace_s: float = CANCEL_ACK_GRACE_S,
    ) -> tuple[dict[str, Any] | None, float]:
        t0 = time.monotonic()
        self.notify("session/cancel", {"sessionId": session_id})
        try:
            resp = prompt_id_queue.get(timeout=max(0.5, float(grace_s)))
            return resp, round(time.monotonic() - t0, 3)
        except queue.Empty:
            return None, round(time.monotonic() - t0, 3)

    def send_prompt(
        self,
        session_id: str,
        text: str,
        *,
        timeout_s: float,
        cancel_grace_s: float = CANCEL_ACK_GRACE_S,
    ) -> tuple[dict[str, Any] | None, str, float | None]:
        """Send session/prompt; on timeout sends session/cancel and returns (resp, status, cancel_latency_s)."""
        self.last_cancel_reason = None
        rid, q = self._start_request(
            "session/prompt",
            {
                "sessionId": session_id,
                "prompt": [{"type": "text", "text": text}],
            },
        )
        try:
            resp = q.get(timeout=max(0.1, float(timeout_s)))
            if "error" in resp or not isinstance(resp.get("result"), dict):
                return resp, "error", None
            stop_reason = str((resp.get("result") or {}).get("stopReason") or "")
            status = STOP_REASON_STATUS.get(stop_reason, "error")
            return resp, status, 0.0 if status == "cancelled" else None
        except queue.Empty:
            resp, cancel_lat = self.cancel_and_await_prompt(session_id, q, grace_s=cancel_grace_s)
            status = "error" if resp is not None and "error" in resp else "cancelled"
            if status == "cancelled":
                self.last_cancel_reason = "solver_timeout"
            return resp, status, cancel_lat
        finally:
            with self._lock:
                self._pending.pop(rid, None)

    def close(self, *, timeout_s: float | None = None) -> int | None:
        deadline = None if timeout_s is None else time.monotonic() + max(0, timeout_s)

        def remaining(cap):
            return cap if deadline is None else min(cap, max(0, deadline - time.monotonic()))

        with self._write_lock:
            if self._stdin_closed:
                return self.proc.poll() if deadline is None else self._shutdown_exit_code
            self._stdin_closed = True
            self._fail_transport("ACP client closed")
            stdin_closed = True
            try:
                if self.proc.stdin and not self.proc.stdin.closed:
                    self.proc.stdin.close()
            except OSError:
                stdin_closed = False
        rc: int | None = None
        graceful = False
        try:
            rc = self.proc.wait(timeout=remaining(8) if deadline is None else max(0, remaining(8) - 1))
            graceful = stdin_closed and rc == 0
        except subprocess.TimeoutExpired:
            try:
                self.proc.terminate()
                rc = self.proc.wait(timeout=remaining(5) if deadline is None else 0)
            except Exception:
                try:
                    if os.name == "nt":
                        subprocess.run(
                            ["taskkill", "/F", "/T", "/PID", str(self.proc.pid)],
                            capture_output=True,
                            timeout=remaining(10),
                        )
                    if (deadline is None and os.name != "nt") or (
                        deadline is not None and self.proc.poll() is None
                    ):
                        self.proc.kill()
                    rc = self.proc.wait(timeout=remaining(5))
                except Exception:
                    rc = self.proc.poll()
        if rc is None:
            return None
        self._stdout_thread.join(timeout=remaining(2.0))
        self._stderr_thread.join(timeout=remaining(2.0))
        drained = not (self._stdout_thread.is_alive() or self._stderr_thread.is_alive())
        if deadline is not None and not drained:
            return None
        for stream in (self.proc.stdout, self.proc.stderr):
            try:
                if stream and not stream.closed:
                    stream.close()
            except OSError:
                pass
        self._shutdown_exit_code = rc
        self.shutdown_clean = graceful and drained
        return rc


def _unique_event_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate event key: {key}")
        result[key] = value
    return result


def _reject_event_constant(token: str) -> Any:
    raise ValueError(f"Invalid event JSON constant: {token}")


def _read_session_events(
    copilot_home: str, session_id: str, *, strict: bool = False,
) -> list[dict[str, Any] | None]:
    ev_path = Path(copilot_home) / "session-state" / session_id / "events.jsonl"
    if not strict and not ev_path.is_file():
        return []
    events: list[dict[str, Any] | None] = []
    with ev_path.open("rb") as event_file:
        for raw in event_file:
            try:
                line = raw.decode("utf-8", errors="strict" if strict else "replace").strip()
                if not line:
                    continue
                obj = (
                    json.loads(
                        line, object_pairs_hook=_unique_event_object,
                        parse_constant=_reject_event_constant,
                    )
                    if strict else json.loads(line)
                )
            except ValueError:
                obj = None
            except RecursionError:
                if not strict:
                    raise
                obj = None
            events.append(obj if isinstance(obj, dict) else None)
    return events


def _stop_reason(resp: dict[str, Any] | None) -> str | None:
    if resp is None or "error" in resp:
        return None
    result = resp.get("result")
    reason = result.get("stopReason") if isinstance(result, dict) else None
    return reason if isinstance(reason, str) and reason in STOP_REASON_STATUS else None


def _split_followup_events(
    turn1_events: list[dict[str, Any] | None],
    events: list[dict[str, Any] | None],
) -> tuple[
    list[dict[str, Any] | None],
    list[dict[str, Any] | None] | None,
]:
    boundary = len(turn1_events)
    if events[:boundary] == turn1_events:
        turn2_events = events[boundary:]
        return turn2_events, turn2_events
    parsed_prefix = [ev for ev in turn1_events if ev is not None]
    parsed_events = [ev for ev in events if ev is not None]
    parsed_boundary = len(parsed_prefix)
    if parsed_events[:parsed_boundary] != parsed_prefix:
        return [], None
    legacy_turn2_events = parsed_events[parsed_boundary:]
    if (
        len(events) >= boundary
        and turn1_events[-1] is None
        and events[:boundary - 1] == turn1_events[:-1]
    ):
        return events[boundary - 1:], legacy_turn2_events
    return [], legacy_turn2_events


def _is_late_turn1_usage(ev: dict[str, Any] | None, turn1_ids: list[Any]) -> bool:
    if not isinstance(ev, dict) or ev.get("type") not in _USAGE_EVENT_TYPES or not _valid_turn_evidence(ev):
        return False
    data = ev["data"]
    if ev["type"] == "assistant.usage":
        model_data = data
    else:
        model_data = data.get("usage")
        if not isinstance(model_data, dict):
            return False
        _, malformed = _scan_raw_event_models([ev], nested_session_usage_models=True)
        if malformed:
            return False
    explicit_ids = _explicit_turn_ids(ev)
    models, malformed = _inspect_event_models(model_data, strict=True)
    return (
        bool(explicit_ids)
        and explicit_ids[0] in turn1_ids
        and bool(models)
        and not malformed
    )


def _turn_start_ids(events: list[dict[str, Any] | None]) -> list[Any]:
    return [
        ev["data"]["turnId"]
        for ev in events
        if isinstance(ev, dict) and ev.get("type") == "assistant.turn_start"
        and isinstance(ev.get("data"), dict) and ev["data"].get("turnId") is not None
    ]


_USAGE_EVENT_TYPES = ("assistant.usage", "session.usage_record")


def _explicit_turn_ids(event: dict[str, Any]) -> list[Any]:
    data = event["data"]
    return [
        record["turnId"]
        for record in (event, data, data.get("usage"))
        if isinstance(record, dict) and "turnId" in record
    ]


def _valid_turn_evidence(event: dict[str, Any]) -> bool:
    if not isinstance(event.get("data"), dict):
        return False
    ids = _explicit_turn_ids(event)
    return all(isinstance(value, str) and value.strip() and value == ids[0] for value in ids)


def _is_late_turn1_reply(ev: dict[str, Any], turn1_ids: list[Any]) -> bool:
    return (
        ev.get("type") == "assistant.message"
        and _valid_turn_evidence(ev)
        and any(turn_id in turn1_ids for turn_id in _explicit_turn_ids(ev))
    )


def _d_evg_followup_reply(
    turn1_events: list[dict[str, Any] | None],
    route_events: list[dict[str, Any] | None],
    turn1_reply: str,
    workspace: str,
) -> tuple[str, str | None]:
    ambiguous = "turn_attribution_unverified"
    if not route_events or _assistant_summary(turn1_events, require_closed_frames=True) is None:
        return "", ambiguous

    turn1_ids = set(_turn_start_ids(turn1_events))
    roots = [workspace]
    citations = d_evg._citations(turn1_reply, roots)
    in_turn2_prompt = False
    saw_pre_boundary_turn = False
    active: str | None = None
    reply = ""
    for event in route_events:
        if not isinstance(event, dict) or not _valid_turn_evidence(event):
            return "", ambiguous
        kind = event.get("type")
        if kind == "user.message":
            if active is not None or in_turn2_prompt or saw_pre_boundary_turn:
                return "", ambiguous
            in_turn2_prompt = True
            continue
        if kind not in ("assistant.turn_start", "assistant.turn_end", "assistant.message"):
            continue
        data = event["data"]
        turn_id = data.get("turnId")
        if kind == "assistant.turn_start":
            if (
                active is not None
                or turn_id is None
                or (not in_turn2_prompt and turn_id in turn1_ids)
            ):
                return "", ambiguous
            active = turn_id
            if not in_turn2_prompt:
                saw_pre_boundary_turn = True
            reply = ""
        elif kind == "assistant.turn_end":
            if active is None or turn_id != active:
                return "", ambiguous
            active = None
        else:
            turn_id = next(iter(_explicit_turn_ids(event)), None)
            content = data.get("content", "")
            if not isinstance(content, str):
                return "", ambiguous
            if not in_turn2_prompt and turn_id in turn1_ids:
                if content.strip() and d_evg._citations(content, roots) != citations:
                    return "", "turn1_reply_changed"
            elif active is None or turn_id not in (None, active):
                return "", ambiguous
            elif content.strip():
                reply = content
    if active is not None:
        return "", ambiguous
    if not reply:
        return "", "turn2_reply_missing"
    return reply, None


def _attribute_late_turn1_usage(
    turn1_events: list[dict[str, Any] | None],
    route_events: list[dict[str, Any] | None],
) -> tuple[list[dict[str, Any] | None], list[dict[str, Any] | None], list[dict[str, Any]]]:
    turn1_ids = _turn_start_ids(turn1_events)
    boundary_indices = [
        idx
        for idx, ev in enumerate(route_events)
        if isinstance(ev, dict) and ev.get("type") == "user.message"
    ]
    if boundary_indices:
        boundary = boundary_indices[0]
        boundary_ev = route_events[boundary]
        if (
            len(boundary_indices) > 1
            or not isinstance(boundary_ev, dict)
            or not isinstance(boundary_ev.get("data"), dict)
            or any(
                isinstance(ev, dict)
                and ev.get("type") in ("assistant.turn_start", "assistant.turn_end")
                for ev in route_events[:boundary]
            )
        ):
            return [], [], []
        late_usage: list[dict[str, Any] | None] = []
        followup_events: list[dict[str, Any] | None] = []
        excluded_events: list[dict[str, Any]] = []
        for ev in route_events[:boundary]:
            if _is_late_turn1_usage(ev, turn1_ids):
                late_usage.append(ev)
            elif isinstance(ev, dict) and (
                ev.get("type") in _USAGE_EVENT_TYPES or _is_late_turn1_reply(ev, turn1_ids)
            ):
                excluded_events.append(ev)
            else:
                followup_events.append(ev)
        followup_events.extend(route_events[boundary:])
        return late_usage, followup_events, excluded_events

    reused_ids = {
        turn_id for turn_id in _turn_start_ids(route_events)
        if isinstance(turn_id, str) and turn_id in turn1_ids
    }
    distinct_turn1_ids = [turn_id for turn_id in turn1_ids if turn_id not in reused_ids]
    late_usage = []
    followup_events = []
    excluded_events = []
    active_frame: dict[str, Any] | None = None
    for ev in route_events:
        if _is_late_turn1_usage(ev, distinct_turn1_ids):
            late_usage.append(ev)
            continue
        data = ev.get("data") if isinstance(ev, dict) else None
        if not isinstance(data, dict):
            followup_events.append(ev)
            continue
        if ev.get("type") == "assistant.turn_start":
            active_frame = data
        frame_id = active_frame.get("turnId") if active_frame is not None else None
        if ev.get("type") == "assistant.turn_end":
            active_frame = None
        if (active_frame is None and _is_late_turn1_reply(ev, distinct_turn1_ids)) or any(
            isinstance(turn_id, str) and turn_id in reused_ids
            for turn_id in (frame_id, *_explicit_turn_ids(ev))
        ):
            excluded_events.append(ev)
        else:
            followup_events.append(ev)
    return late_usage, followup_events, excluded_events


def _with_late_turn1_usage(
    turn1_events: list[dict[str, Any] | None],
    late_usage: list[dict[str, Any] | None],
) -> list[dict[str, Any] | None]:
    turn1_ids = _turn_start_ids(turn1_events)
    remaining = list(late_usage)
    events = []
    for event in turn1_events:
        if isinstance(event, dict) and event.get("type") == "assistant.turn_end":
            data = event.get("data")
            turn_id = data.get("turnId") if isinstance(data, dict) else None
            if turn1_ids.count(turn_id) == 1:
                attributed = [ev for ev in remaining if _is_late_turn1_usage(ev, [turn_id])]
                events.extend(attributed)
                remaining = [ev for ev in remaining if ev not in attributed]
        events.append(event)
    return events + remaining


def _is_valid_model_name(value: Any) -> bool:
    return (
        isinstance(value, str)
        and bool(value)
        and value == value.strip()
        and not any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in value)
    )


def _inspect_event_models(data: dict[str, Any], *, strict: bool) -> tuple[set[str], bool]:
    models: set[str] = set()
    malformed = False
    for key in ("model", "modelId"):
        if key not in data:
            continue
        value = data[key]
        if strict and not _is_valid_model_name(value):
            malformed = True
        elif isinstance(value, str) and value:
            models.add(value)
    return models, malformed


def _scan_raw_event_models(
    events: Sequence[dict[str, Any] | None],
    *,
    nested_session_usage_models: bool = False,
) -> tuple[set[str], bool]:
    """Scan every raw ACP event for model identifiers or malformed route evidence.

    Runs independently of turn completion or ``route_attributed`` so partial or
    cancelled cold-verifier sessions still fail closed on any foreign model or
    corrupted route record (assistant frames, ``session.usage_record``,
    ``modelMetrics``, ``session.tool_baseline``, ``session.start``, etc.).
    """
    observed: set[str] = set()
    malformed = False
    route_events = (
        "assistant.turn_start", "assistant.usage", "assistant.turn_end",
        "session.usage_record", "session.start", "session.tool_baseline",
    )
    for ev in events:
        if not isinstance(ev, dict):
            malformed = True
            continue
        kind = ev.get("type")
        if not isinstance(kind, str) or not kind:
            malformed = True
        raw_data = ev.get("data")
        if not isinstance(raw_data, dict) and (raw_data is not None or kind in route_events):
            malformed = True
        data = raw_data if isinstance(raw_data, dict) else {}
        usage = data.get("usage")
        nested = usage if isinstance(usage, dict) else {}
        required_model = data if kind == "assistant.usage" else (
            nested if kind == "session.usage_record" and isinstance(usage, dict) else None
        )
        for record in (ev, data, nested):
            if not (nested_session_usage_models and kind == "session.usage_record" and record is not nested):
                names, invalid = _inspect_event_models(record, strict=True)
                observed.update(names)
                malformed |= invalid or (record is required_model and not names)
                for key in ("selectedModel", "newModel", "previousModel"):
                    if key not in record or (key == "previousModel" and record[key] is None):
                        continue
                    name = record[key]
                    if _is_valid_model_name(name):
                        observed.add(name)
                    else:
                        malformed = True
            if "modelMetrics" in record:
                metrics = record["modelMetrics"]
                if not isinstance(metrics, dict):
                    malformed = True
                else:
                    for name, values in metrics.items():
                        if _is_valid_model_name(name):
                            observed.add(name)
                        else:
                            malformed = True
                        malformed |= not isinstance(values, dict)
        if "usage" in data and not isinstance(usage, dict):
            malformed = True
        if kind == "session.usage_record" and "usage" not in data:
            malformed |= "modelMetrics" not in data
    return observed, malformed


def _normalize_session_usage_record(u_obj: dict[str, Any]) -> dict[str, int | None] | None:
    """Normalize a Copilot CLI >=1.0.127 session.usage_record data.usage payload."""
    usage = telemetry.normalize_usage_payload(u_obj)
    if usage is None:
        return None
    if (
        usage["total_tokens"] is None
        and usage["input_tokens"] is not None
        and usage["output_tokens"] is not None
    ):
        copilot_usage = u_obj.get("copilotUsage")
        token_details = (
            copilot_usage.get("tokenDetails") if isinstance(copilot_usage, dict) else None
        )
        if isinstance(token_details, list):
            by_type: dict[str, int] = {}
            valid_details = True
            for item in token_details:
                if not isinstance(item, dict):
                    valid_details = False
                    break
                ttype = item.get("tokenType")
                tcount = item.get("tokenCount")
                if not isinstance(ttype, str) or type(tcount) is not int or tcount < 0 or ttype in by_type:
                    valid_details = False
                    break
                by_type[ttype] = tcount
            expected_total = usage["input_tokens"] + usage["output_tokens"]
            if (
                valid_details
                and "input" in by_type
                and "cache_read" in by_type
                and by_type["cache_read"] == usage["cached_read_tokens"]
                and by_type["input"] + by_type["cache_read"] == usage["input_tokens"]
                and sum(by_type.values()) == expected_total
            ):
                usage["token_details_total_tokens"] = expected_total
    return usage


def _summarize_events_slice(
    events: Sequence[dict[str, Any] | None],
    acp_resp: dict[str, Any] | None,
    *,
    followup: bool = False,
    turn_status: str | None = None,
    requested_model: str | None = None,
    shutdown_confirmed: bool = True,
    strict_route: bool = False,
) -> dict[str, Any]:
    """Extract raw per-turn served models, token/cache usage, tool calls, and Python execution flag."""
    is_cancelled = turn_status == "cancelled"
    stop_reason = _stop_reason(acp_resp) if is_cancelled else None
    models: set[str] = set()
    record_models: set[str] = set()
    unframed_models: set[str] = set()
    active = False
    complete = True
    route_complete = True
    closed = False
    closed_frames = 0
    completed_verified_frames = 0
    unattributed_frames = 0
    last_frame_has_usage = False
    unverified_usage_observed = False
    unbound_usage_outside_frame = False
    malformed_evidence_observed = False
    turn_id = None
    frame_has_usage = False
    frame_saw_usage_event = False
    frame_has_unbound_usage = False
    frame_has_model = False
    per_call_usage: list[dict[str, Any]] = []
    tool_call_count = 0
    python_executed = False

    for ev in events:
        if not isinstance(ev, dict):
            malformed_evidence_observed = True
            continue
        etype = str(ev.get("type") or "")
        raw_data = ev.get("data")
        data = raw_data if isinstance(raw_data, dict) else {}
        u_obj = data.get("usage")

        if (
            etype in ("assistant.turn_start", "assistant.turn_end", *_USAGE_EVENT_TYPES)
            or ((followup or is_cancelled) and etype == "assistant.message")
        ) and not _valid_turn_evidence(ev):
            malformed_evidence_observed = True
            complete = route_complete = False
            continue
        turn_event = etype in ("assistant.turn_start", "assistant.turn_end", *_USAGE_EVENT_TYPES)
        ids = _explicit_turn_ids(ev) if turn_event or (is_cancelled and etype == "assistant.message") else []
        if ((strict_route or is_cancelled) and turn_event) or (is_cancelled and etype == "assistant.message"):
            expected_turn_id = data.get("turnId") if etype == "assistant.turn_start" else turn_id
            malformed_evidence_observed |= any(value != expected_turn_id for value in ids)
        if is_cancelled and etype in _USAGE_EVENT_TYPES:
            if active:
                frame_saw_usage_event = True
            if (etype == "assistant.usage" or isinstance(u_obj, dict)) and not ids:
                if active:
                    frame_has_unbound_usage |= turn_id is not None
                else:
                    unbound_usage_outside_frame |= not (
                        etype == "session.usage_record" and closed and stop_reason == "end_turn"
                    )
        if etype in ("assistant.turn_start", "assistant.usage", "assistant.turn_end"):
            ev_models, _ = _inspect_event_models(data, strict=False)
            models |= ev_models
        if etype == "assistant.turn_start":
            malformed_evidence_observed |= strict_route and active
            complete = complete and not active
            route_complete = route_complete and not active
            active = True
            turn_id = data.get("turnId")
            frame_has_usage = False
            frame_saw_usage_event = False
            frame_has_unbound_usage = False
            last_frame_has_usage = False
            frame_has_model = bool(ev_models)
        elif etype in ("assistant.usage", "assistant.turn_end"):
            malformed_evidence_observed |= strict_route and not active and (
                etype == "assistant.turn_end" or not closed
            )
            event_turn_id = next(iter(ids), None) if is_cancelled else data.get("turnId")
            conflicting_id = event_turn_id not in (None, turn_id)
            if (
                not active
                or (conflicting_id and turn_id is not None)
                or (followup and event_turn_id != turn_id)
            ):
                complete = False
                if etype == "assistant.turn_end":
                    route_complete = False
                else:
                    unverified_usage_observed |= active or not closed or conflicting_id or not ev_models
                continue
            if etype == "assistant.usage" and followup and turn_id is None:
                complete = False
                unverified_usage_observed = True
                continue
            frame_has_model = frame_has_model or bool(ev_models)
            if etype == "assistant.turn_end":
                complete = complete and frame_has_usage
                unattributed_frames += not frame_has_model
                closed_frames += 1
                if frame_has_usage and last_frame_has_usage and frame_has_model and not frame_has_unbound_usage:
                    completed_verified_frames += 1
                active = False
                closed = True
                continue
            last_frame_has_usage = True
            unverified_usage_observed |= not ev_models
            usage = telemetry.normalize_usage_payload(data)
            if usage is None or any(value is None for key, value in usage.items() if key != "total_tokens"):
                complete = False
                continue
            frame_has_usage = True
            per_call_usage.append({
                "call_index": len(per_call_usage) + 1,
                **usage,
            })
        elif etype == "session.usage_record":
            metrics = data.get("modelMetrics")
            if isinstance(metrics, dict):
                record_models |= {key for key in metrics if isinstance(key, str) and key}
            if isinstance(u_obj, dict):
                u_models, _ = _inspect_event_models(u_obj, strict=False)
                models |= u_models
                event_turn_ids = ids if is_cancelled else (data.get("turnId"), u_obj.get("turnId"))
                conflicting_id = any(value not in (None, turn_id) for value in event_turn_ids)
                unverified_usage_observed |= not u_models
                if not active or conflicting_id or (followup and turn_id is None):
                    if not active and not closed and not conflicting_id:
                        unframed_models |= u_models
                    unverified_usage_observed |= active or conflicting_id
                    complete = False
                    continue
                frame_has_model = frame_has_model or bool(u_models)
                last_frame_has_usage |= not (
                    is_cancelled and followup and turn_id not in event_turn_ids
                )
                usage = _normalize_session_usage_record(u_obj)
                if usage is None or any(
                    value is None for key, value in usage.items() if key != "total_tokens"
                ):
                    complete = False
                    continue
                frame_has_usage = True
                per_call_usage.append({
                    "call_index": len(per_call_usage) + 1,
                    **usage,
                })
        elif etype == "tool.execution_start":
            tool_call_count += 1
            targs = data.get("arguments") if isinstance(data.get("arguments"), dict) else {}
            cmd_s = str(targs.get("command") or "")
            if "python" in cmd_s.lower():
                python_executed = True

    models |= record_models
    if is_cancelled:
        models, raw_malformed = _scan_raw_event_models(events, nested_session_usage_models=True)
        valid_open_with_usage = (
            active
            and last_frame_has_usage
            and (acp_resp is None or stop_reason in ("end_turn", "cancelled"))
        )
        valid_closed = (
            closed
            and not active
            and stop_reason in ("end_turn", "cancelled")
            and completed_verified_frames >= 1
            and last_frame_has_usage
        )
        valid_open_tail = (
            active
            and stop_reason == "cancelled"
            and completed_verified_frames >= 1
            and not frame_saw_usage_event
        )
        route_attributed = (
            shutdown_confirmed
            and route_complete
            and closed_frames == completed_verified_frames
            and (valid_open_with_usage or (not unbound_usage_outside_frame and (valid_closed or valid_open_tail)))
            and not unverified_usage_observed
            and unattributed_frames == 0
            and not malformed_evidence_observed
            and not raw_malformed
            and _is_valid_model_name(requested_model)
            and models == {requested_model}
        )
    else:
        route_attributed = route_complete and not active and (
            (closed and unattributed_frames == 0)
            or (not followup and (bool(record_models) or (not closed and bool(unframed_models))))
        )
    served_models = sorted(models) if route_attributed else []
    result = (acp_resp or {}).get("result")
    response_usage = result.get("usage") if isinstance(result, dict) else None
    return {
        **({"malformed_route": malformed_evidence_observed} if strict_route else {}),
        "served_models": served_models,
        "route_verified": served_models == [requested_model],
        "usage_event_count": len(per_call_usage),
        "per_call_usage": per_call_usage,
        "event_frames_complete": bool(complete and closed and not active and per_call_usage),
        "acp_response_usage": telemetry.normalize_usage_payload(
            response_usage if isinstance(response_usage, dict) else None
        ),
        "tool_call_count": tool_call_count,
        "python_executed": python_executed,
    }


def _summarize_followup(
    turn1_summary: dict[str, Any],
    turn1_events: list[dict[str, Any] | None],
    route_events: list[dict[str, Any] | None],
    legacy_events: list[dict[str, Any] | None] | None,
    turn1_resp: dict[str, Any] | None,
    turn2_resp: dict[str, Any] | None,
    *,
    turn2_status: str,
    model: str,
    shutdown_confirmed: bool,
) -> tuple[dict[str, Any], dict[str, Any], bool, bool]:
    events = route_events or legacy_events or []
    late_usage, turn2_events, excluded_events = _attribute_late_turn1_usage(
        turn1_events, events,
    )
    if shutdown_confirmed:
        if legacy_events is None:
            turn1_summary = _summarize_events_slice([], turn1_resp, requested_model=model)
        elif late_usage:
            turn1_summary = _summarize_events_slice(
                _with_late_turn1_usage(turn1_events, late_usage), turn1_resp, requested_model=model,
            )
    cancelled = turn2_status == "cancelled"
    if cancelled and any(
        ev.get("type") in ("assistant.turn_start", "assistant.turn_end") for ev in excluded_events
    ):
        turn2_events = []
    turn2_summary = _summarize_events_slice(
        turn2_events, turn2_resp, followup=True, turn_status=turn2_status,
        requested_model=model, shutdown_confirmed=shutdown_confirmed and bool(route_events),
    )
    legacy_turn2_summary = turn2_summary
    if cancelled:
        has_boundary = any(isinstance(ev, dict) and ev.get("type") == "user.message" for ev in events)
        legacy_turn2_summary = _summarize_events_slice(
            turn2_events if has_boundary else legacy_events or [],
            turn2_resp, followup=True, requested_model=model,
        )
    unassigned_route_ok = True
    if excluded_events:
        models, malformed = _scan_raw_event_models(excluded_events)
        unassigned_route_ok = (
            not malformed and not (models - {model})
            and all(_valid_turn_evidence(ev) for ev in excluded_events)
        )
    legacy_verified = (
        shutdown_confirmed and legacy_events is not None
        and turn1_summary["route_verified"] and legacy_turn2_summary["route_verified"]
    )
    return turn1_summary, turn2_summary, legacy_verified, unassigned_route_ok


def _apply_turn_delta_to_summary(summary: dict[str, Any], turn_rec: dict[str, Any]) -> None:
    """Write exact incremental delta fields onto a turn summary while keeping raw_usage untouched."""
    summary["input_tokens"] = turn_rec["delta_input_tokens"]
    summary["cache_read_tokens"] = turn_rec["delta_cached_read_tokens"]
    summary["cache_write_tokens"] = turn_rec["delta_cached_write_tokens"]
    summary["output_tokens"] = turn_rec["delta_output_tokens"]
    summary["thought_tokens"] = turn_rec["delta_thought_tokens"]
    summary["total_tokens"] = turn_rec["delta_total_tokens"]
    summary["total_prompt_input_tokens"] = turn_rec["delta_total_prompt_input_tokens"]
    summary["cache_read_ratio"] = turn_rec["delta_cache_read_ratio"]
    summary["raw_usage"] = turn_rec["raw_usage"]
    summary.update((key, value) for key, value in turn_rec.items() if key.startswith("delta_"))


def build_episode_telemetry(
    turn1_summary: dict[str, Any],
    turn2_summary: dict[str, Any] | None,
    *,
    turn2_executed: bool,
    accounting_mode: str = DEFAULT_USAGE_ACCOUNTING_MODE,
    model: str | None = None,
) -> dict[str, Any]:
    """Reconcile Turn 1 and optional Turn 2 summaries into exact incremental session telemetry.

    Uses per-turn event slices only when ACP checkpoints confirm their coverage.
    Otherwise reconciles ACP ``session/prompt`` payloads on one basis across the episode.
    """
    if accounting_mode not in telemetry.VALID_ACCOUNTING_MODES:
        raise ValueError(f"Unsupported accounting_mode: {accounting_mode!r}")
    summaries = [turn1_summary, turn2_summary or {}]
    executed_flags = [True, turn2_executed]
    executed_summaries = summaries if turn2_executed else summaries[:1]
    checkpoints = [s.get("acp_response_usage") if ran else None for s, ran in zip(summaries, executed_flags)]
    calls_by_turn = [s.get("per_call_usage", []) for s in executed_summaries]
    exact_calls_by_turn = [
        [
            {
                **call,
                "total_tokens": call["total_tokens"] if call["total_tokens"] is not None
                else call.get("token_details_total_tokens"),
            }
            for call in turn
        ]
        for turn in calls_by_turn
    ]
    has_exact_total = any(call["total_tokens"] is not None for turn in exact_calls_by_turn for call in turn)
    needs_total_checkpoint = [
        has_exact_total and any(call["total_tokens"] is None for call in turn)
        for turn in exact_calls_by_turn
    ]
    derived_checkpoints = iter(telemetry._with_derived_counters([u for u in checkpoints if u is not None]))
    checkpoint_usage = [next(derived_checkpoints) if u is not None else None for u in checkpoints]
    for raw, derived, needs_total in zip(checkpoints, checkpoint_usage, needs_total_checkpoint):
        if needs_total and raw is not None and derived is not None and raw["total_tokens"] is None:
            derived["total_tokens"] = None
    receipt = telemetry._reconcile_usage(
        checkpoints, checkpoint_usage, executed_flags, accounting_mode, model=model,
        allow_unpriced_model=True,
    )
    receipt["usage_source"] = "acp_response_usage" if receipt["reconciliation_verified"] else "incomplete"
    if accounting_mode == "cumulative" or not all(s.get("event_frames_complete") for s in executed_summaries):
        return receipt

    calls = [call for turn in exact_calls_by_turn for call in turn]
    derived_calls = iter(telemetry._with_derived_counters(calls, complete_missing_totals=True))
    reported_events: list[dict[str, int | None] | None] = []
    event_usage: list[dict[str, int | None] | None] = []
    for turn in calls_by_turn:
        rows = [next(derived_calls) for _ in turn]
        totals = {}
        for field in telemetry.COUNTERS:
            values = [row[field] for row in rows]
            if None in values:
                return receipt
            totals[field] = sum(values)
        event_usage.append(totals)
        reported_events.append({
            field: totals[field] if all(call[field] is not None for call in turn) else None
            for field in turn[0] if field not in ("call_index", "token_details_total_tokens")
        })

    compare_as_cumulative = accounting_mode == "auto" and not receipt["non_monotonic_fallback"]
    comparable = (
        "total_prompt_input_tokens", "cached_read_tokens", "cached_write_tokens",
        "output_tokens", "thought_tokens", "total_tokens",
    )
    running = dict.fromkeys(comparable, 0)
    for totals, checkpoint, observed, needs_total in zip(
        event_usage, checkpoints, checkpoint_usage, needs_total_checkpoint,
    ):
        assert totals is not None
        if checkpoint is None or observed is None:
            return receipt
        checkpoint_total = checkpoint["total_tokens"]
        if checkpoint_total is None and (
            needs_total or observed["total_prompt_input_tokens"] is None or observed["output_tokens"] is None
        ):
            return receipt
        for field in comparable:
            expected = totals[field] + (running[field] if compare_as_cumulative else 0)
            running[field] = expected
            actual = checkpoint_total if field == "total_tokens" else observed[field]
            if actual is not None and actual != expected:
                return receipt

    if not turn2_executed:
        reported_events.append(None)
        event_usage.append(None)
    receipt = telemetry._reconcile_usage(
        reported_events, event_usage, executed_flags, "per_turn", model=model,
        allow_unpriced_model=True,
    )
    receipt["requested_usage_accounting_mode"] = accounting_mode
    receipt["usage_source"] = "events_slice" if receipt["reconciliation_verified"] else "incomplete"
    return receipt


def _validate_positive_finite_float(name: str, value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite positive number, got {value!r}")
    numeric = float(value)
    if not math.isfinite(numeric) or numeric <= 0:
        raise ValueError(f"{name} must be a finite positive number, got {value!r}")
    return numeric


def _positive_finite_float_arg(raw: str) -> float:
    try:
        return _validate_positive_finite_float("cap", float(raw))
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"must be a finite positive number, got {raw!r}"
        ) from exc


def run_acp_episode(
    *,
    task_container: str,
    workdir: str,
    turn1_prompt: str,
    mode: str = DEFAULT_MODE,
    model: str = DEFAULT_MODEL,
    effort: str = DEFAULT_EFFORT,
    verifier_effort: str = DEFAULT_VERIFIER_EFFORT,
    task_instruction: str | None = None,
    toolbox: str = DEFAULT_TOOLBOX,
    wall_clock_cap_s: float = DEFAULT_WALL_CLOCK_CAP_S,
    sub_deadline_cap_s: float = DEFAULT_SUB_DEADLINE_CAP_S,
    turn2_sub_deadline_cap_s: float | None = None,
    cancel_margin_s: float = DEFAULT_CANCEL_MARGIN_S,
    usage_accounting_mode: str = DEFAULT_USAGE_ACCOUNTING_MODE,
    gh_config_dir: str | None = None,
    out_receipt_path: Path | None = None,
    export_t1_archive: str | None = None,
    export_t2_candidate_archive: str | None = None,
) -> dict[str, Any]:
    """Run one complete single-session ACP episode (default-OFF Turn-2 control baseline)."""
    receipt, _ = _run_acp_episode(
        task_container=task_container,
        workdir=workdir,
        turn1_prompt=turn1_prompt,
        mode=mode,
        model=model,
        effort=effort,
        verifier_effort=verifier_effort,
        task_instruction=task_instruction,
        toolbox=toolbox,
        wall_clock_cap_s=wall_clock_cap_s,
        sub_deadline_cap_s=sub_deadline_cap_s,
        turn2_sub_deadline_cap_s=turn2_sub_deadline_cap_s,
        cancel_margin_s=cancel_margin_s,
        usage_accounting_mode=usage_accounting_mode,
        gh_config_dir=gh_config_dir,
        out_receipt_path=out_receipt_path,
        export_t1_archive=export_t1_archive,
        export_t2_candidate_archive=export_t2_candidate_archive,
    )
    return receipt


def _run_cold_verifier(
    cmd: list[str], cwd: str, env: dict[str, str], init: dict[str, Any],
    prompt: str, *, solver_session: str, model: str, deadline: float, prompt_cap: float,
) -> tuple[str, dict[str, Any], str, str]:
    deadline = min(deadline, time.monotonic() + VERIFIER_SESSION_CAP_S)
    close_reserve = 5.0
    dispatch_deadline = deadline - close_reserve
    _time_budget(dispatch_deadline, 30)
    client = ACPClient(cmd, cwd=cwd, env=env, allow_permissions=False)
    session_id, status, resp = "", "error", None
    try:
        initialized = client.request("initialize", init, timeout_s=_time_budget(dispatch_deadline, 30))
        if "error" in initialized:
            return "", {}, "cold_session_unavailable", ""
        response = client.request(
            "session/new", {"cwd": cwd, "mcpServers": []},
            timeout_s=_time_budget(dispatch_deadline, 45),
        )
        candidate = str((response.get("result") or {}).get("sessionId") or "")
        if "error" in response or not candidate or candidate == solver_session:
            return "", {}, "cold_session_unavailable", ""
        session_id = candidate
        resp, status, _ = client.send_prompt(
            session_id, prompt, timeout_s=_time_budget(dispatch_deadline - 1, prompt_cap),
            cancel_grace_s=1,
        )
    except TimeoutError:
        status = "cancelled"
    except (ConnectionError, OSError):
        status = "error"
    finally:
        client.close(timeout_s=min(close_reserve, deadline - time.monotonic()))
        closed = client.shutdown_clean
    if not session_id:
        return "", {}, "cold_session_unavailable", ""
    try:
        events = _read_session_events(env["COPILOT_HOME"], session_id, strict=True)
        log_readable = True
    except OSError:
        events, log_readable = [], False
    summary = _summarize_events_slice(
        events, resp, turn_status=status, requested_model=model, shutdown_confirmed=closed,
        strict_route=True,
    )
    raw_models, raw_malformed = _scan_raw_event_models(events)
    reply = _assistant_summary(events)
    malformed_route = summary.pop("malformed_route") or raw_malformed or reply is None
    stop_reason = _stop_reason(resp)
    if not closed:
        summary["verifier_route_status"] = "shutdown_unconfirmed"
        summary["verifier_chk2_ok"] = False
    elif status == "cancelled" and stop_reason not in ("cancelled", "end_turn"):
        summary["verifier_route_status"] = "cancellation_unconfirmed"
        summary["verifier_chk2_ok"] = False
    elif not log_readable or not events:
        summary["verifier_route_status"] = "log_unreadable"
        summary["verifier_chk2_ok"] = False
    elif malformed_route:
        summary["verifier_route_status"] = "malformed"
        summary["verifier_chk2_ok"] = False
    elif raw_models - {model}:
        summary["verifier_route_status"] = "foreign_model"
        summary["verifier_chk2_ok"] = False
    elif summary["served_models"] == [model]:
        summary["verifier_route_status"] = "verified"
        summary["verifier_chk2_ok"] = True
    elif status == "cancelled" and stop_reason == "cancelled":
        summary["verifier_route_status"] = "route_unobserved"
        summary["verifier_chk2_ok"] = True
    else:
        summary["verifier_route_status"] = "unverified"
        summary["verifier_chk2_ok"] = False

    if not closed:
        reason = "verifier_shutdown_unconfirmed"
    elif status != "ok":
        reason = f"verifier_status_{status}"
    elif summary["tool_call_count"] != 0 or client.permission_requests:
        reason = "verifier_tool_call"
    elif reply is None:
        reason = "turn_attribution_unverified"
    elif not summary["verifier_chk2_ok"] or summary["served_models"] != [model]:
        reason = "verifier_model_unverified"
    else:
        return session_id, summary, "ok", reply
    return session_id, summary, reason, ""


def _run_acp_episode(
    *,
    task_container: str,
    workdir: str,
    turn1_prompt: str,
    mode: str,
    model: str,
    effort: str,
    toolbox: str,
    wall_clock_cap_s: float,
    sub_deadline_cap_s: float,
    cancel_margin_s: float,
    usage_accounting_mode: str,
    gh_config_dir: str | None,
    out_receipt_path: Path | None,
    export_t1_archive: str | None = None,
    export_t2_candidate_archive: str | None = None,
    verifier_effort: str = DEFAULT_VERIFIER_EFFORT,
    task_instruction: str | None = None,
    turn2_sub_deadline_cap_s: float | None = None,
) -> tuple[dict[str, Any], bool]:
    if mode not in VALID_MODES:
        raise ValueError(f"Unsupported mode: {mode!r} (expected one of {VALID_MODES})")
    if usage_accounting_mode not in telemetry.VALID_ACCOUNTING_MODES:
        raise ValueError(
            f"Unsupported usage_accounting_mode: {usage_accounting_mode!r} "
            f"(expected one of {telemetry.VALID_ACCOUNTING_MODES})"
        )
    resolved_verifier_effort = verifier_effort.strip().lower()
    if resolved_verifier_effort not in VALID_VERIFIER_EFFORTS:
        raise ValueError(
            f"Unsupported verifier_effort: {verifier_effort!r} "
            f"(expected one of {VALID_VERIFIER_EFFORTS})"
        )
    effective_turn2_cap_s = (
        _validate_positive_finite_float("sub_deadline_cap_s", sub_deadline_cap_s)
        if turn2_sub_deadline_cap_s is None else _validate_positive_finite_float(
            "turn2_sub_deadline_cap_s", turn2_sub_deadline_cap_s
        )
    )
    validated_export_path = (
        validate_t1_export_path(export_t1_archive)
        if export_t1_archive is not None
        else None
    )
    validated_t2_export_path = (
        validate_t1_export_path(export_t2_candidate_archive)
        if export_t2_candidate_archive is not None
        else None
    )
    if (
        validated_export_path is not None
        and validated_t2_export_path == validated_export_path
    ):
        raise ValueError(
            "Turn-1 and Turn-2 candidate export archive paths must be distinct"
        )
    verify_opt_in = mode != DEFAULT_MODE
    d_evg_mode = mode == "d_evg"
    cc_evg_mode = mode in ("cc_evg", "cc_evg_shadow")
    cc_evg_shadow = mode == "cc_evg_shadow"
    full_workspace_mode = d_evg_mode or cc_evg_mode

    copilot_exe = find_copilot_exe()
    mcp_script = _resolve_helper_file("task_container_mcp_v5.py").resolve()
    readiness_path = None if full_workspace_mode else _resolve_helper_file("readiness_check_v15a.py")
    token = get_personal_token(gh_config_dir)

    episode_t0 = time.monotonic()
    export_workspace_id = (
        _identify_t1_export_workspace(toolbox, task_container, workdir)
        if (validated_export_path is not None or validated_t2_export_path is not None)
        else None
    )
    t_end = time.monotonic() + float(wall_clock_cap_s)
    episode_started_epoch = time.time()
    cc_deadline = t_end - max(cancel_margin_s, 30.0)

    inject_kwargs: dict[str, Any] = {
        "started_epoch": episode_started_epoch,
        "budget_sec": float(wall_clock_cap_s),
    }
    if cc_evg_mode:
        inject_kwargs["include_cc_evg"] = True
    elif d_evg_mode:
        inject_kwargs["include_d_evg"] = True
    else:
        inject_kwargs["readiness_path"] = readiness_path
    boot_info = inject_container_helpers(
        toolbox,
        task_container,
        workdir,
        **inject_kwargs,
    )
    host_backup = boot_info.pop("_host_backup", None)
    if cc_evg_mode:
        expected_backup = _CC_EVG_BACKUP_NAMES
    elif d_evg_mode:
        expected_backup = _D_EVG_BACKUP_NAMES
    else:
        expected_backup = _BACKUP_NAMES
    if not isinstance(host_backup, dict) or host_backup.keys() != expected_backup:
        raise ValueError("Container helper backup is incomplete")

    with tempfile.TemporaryDirectory(prefix="ple_acp_") as tmp_root:
        blind_cwd = os.path.join(tmp_root, "blind_cwd")
        cop_home = os.path.join(tmp_root, "copilot_home")
        mcp_cfg_path = os.path.join(tmp_root, "mcp.json")
        os.makedirs(blind_cwd, exist_ok=True)
        os.makedirs(cop_home, exist_ok=True)

        mcp_env = {
            "PLE_TOOLBOX_CONTAINER": toolbox,
            "PLE_TASK_CONTAINER": task_container,
            "PLE_TASK_WORKDIR": workdir,
            "PLE_TOOL_CALLS_FILE": "/tmp/.fm_tool_calls",
        }
        mcp_cfg = {
            "mcpServers": {
                "taskbox": {
                    "type": "local",
                    "command": sys.executable,
                    "args": [str(mcp_script)],
                    "env": mcp_env,
                    "tools": ["*"],
                }
            }
        }
        Path(mcp_cfg_path).write_text(json.dumps(mcp_cfg), encoding="utf-8")

        cmd_prefix = [copilot_exe, "--acp", "--model", model]
        cmd_suffix = [
            "--disable-builtin-mcps",
            "--secret-env-vars",
            "COPILOT_GITHUB_TOKEN",
            "--no-ask-user",
            "--no-custom-instructions",
            "--no-auto-update",
            "--disallow-temp-dir",
            "--sync-session=off",
        ]
        cmd = [
            *cmd_prefix,
            "--reasoning-effort",
            effort,
            *cmd_suffix,
            "--allow-all", "--available-tools", "taskbox",
            "--allow-tool", "taskbox", "--additional-mcp-config", f"@{mcp_cfg_path}",
        ]
        verifier_cmd = [
            *cmd_prefix,
            "--reasoning-effort",
            resolved_verifier_effort,
            *cmd_suffix,
            "--available-tools=",
        ]

        client = ACPClient(
            cmd,
            cwd=blind_cwd,
            env=sanitized_copilot_env(token, cop_home, gh_config_dir),
        )
        acp_exit_code: int | None = None
        session_id = ""
        init_resp: dict[str, Any] = {}
        new_resp: dict[str, Any] = {}
        turn1_resp: dict[str, Any] | None = None
        turn1_status = "not_started"
        turn1_cancel_lat: float | None = None
        turn1_cancel_reason: str | None = None
        turn1_elapsed_s = 0.0
        turn1_summary: dict[str, Any] = {}
        t1_export: dict[str, Any] = {
            "requested": validated_export_path is not None,
            "ok": False,
            "toolbox_path": validated_export_path,
            "sha256": None,
            "bytes": None,
            "error": None,
        }
        t2_candidate_export: dict[str, Any] | None = (
            {
                "ok": False,
                "path": validated_t2_export_path,
                "sha256": None,
                "bytes": None,
                "error": "turn2_not_executed",
            }
            if validated_t2_export_path is not None
            else None
        )

        post_repair_reserve_s = (
            _TURN2_ATTRIBUTION_RESERVE_S + cc_evg.DEFAULT_SCRIPT_TIMEOUT_S
            + _CC_EVG_EXEC_OVERHEAD_S + _CONTAINER_CHECK_TIMEOUT_S
        )

        def capture_t2_candidate(*, before_post_checks: bool = False) -> None:
            nonlocal t2_candidate_export
            if t2_candidate_export is None or t2_candidate_export["error"] != "acp_shutdown_unconfirmed":
                return
            assert validated_t2_export_path is not None
            export_deadline = t_end - 2 * _CONTAINER_CHECK_TIMEOUT_S
            if before_post_checks and turn2_status == "ok":
                if cc_evg_mode:
                    export_deadline = post_repair_deadline - post_repair_reserve_s
                else:
                    export_deadline -= (1 if d_evg_mode else 2) * _CONTAINER_CHECK_TIMEOUT_S
            export_timeout = min(
                _T1_EXPORT_TIMEOUT_S + _EXPORT_EXIT_RESERVE_S,
                export_deadline - time.monotonic(),
            )
            if export_timeout <= _EXPORT_EXIT_RESERVE_S:
                t2_candidate_export["error"] = "t2_export_insufficient_budget"
                return
            try:
                exported = export_turn1_workspace_archive(
                    toolbox, task_container, workdir, validated_t2_export_path,
                    workspace_id=export_workspace_id, timeout_s=export_timeout,
                )
                t2_candidate_export = {
                    "ok": bool(exported["ok"]),
                    "path": exported["toolbox_path"],
                    "sha256": exported["sha256"],
                    "bytes": exported["bytes"],
                    "error": exported["error"],
                }
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
                t2_candidate_export["error"] = "t2_export_unexpected_error"

        interlude_readiness: dict[str, Any] = {}
        interlude_manifest: dict[str, Any] = {}
        interlude_d_evg: dict[str, Any] | None = None
        interlude_elapsed_ms = 0.0
        trigger_bool = False
        trigger_reason = "control_mode"
        gate_turns_used = 0
        snapshot_meta: dict[str, Any] | None = None
        snapshot_owner: str | None = None
        snapshot_cleanup = "not_needed"

        turn2_executed = False
        turn2_session_id = ""
        turn2_resp: dict[str, Any] | None = None
        turn2_status = "skipped"
        turn2_cancel_lat: float | None = None
        turn2_cancel_reason: str | None = None
        turn2_elapsed_s = 0.0
        turn2_sub_deadline_s: int | None = None
        turn2_margin_at_cancel_s: float | None = None
        turn2_summary: dict[str, Any] = {}
        followup_events: list[dict[str, Any] | None] | None = None
        legacy_route_verified = False
        unassigned_route_ok = True

        after_readiness: dict[str, Any] | None = None
        after_d_evg: dict[str, Any] | None = None
        d_evg_verdict: dict[str, Any] | None = None
        cc_evg_verifier_session_id = ""
        cc_evg_verifier_summary: dict[str, Any] = {}
        cc_evg_before: dict[str, Any] | None = None
        cc_evg_after: dict[str, Any] | None = None
        cc_evg_frozen_script: str | None = None
        cc_evg_frozen_checklist: list[dict[str, str]] = []
        cc_evg_status = "SKIPPED"
        cc_evg_reason = "not_run"
        post_valid = True
        post_valid_reason = "not_applicable"
        rollback_applied = False
        rollback_attempted = False
        rollback_receipt: dict[str, Any] | None = None

        try:
            init_params = {
                "protocolVersion": 1,
                "clientInfo": {"name": "pele-acp-driver", "version": "1.1.0"},
                "clientCapabilities": {
                    "_meta": {
                        "github.com/copilot": {
                            "interactive": False,
                            "events": [
                                "assistant.turn_start",
                                "assistant.turn_end",
                                "assistant.message",
                                "assistant.idle",
                                "session.idle",
                                "session.usage_checkpoint",
                            ],
                        }
                    }
                },
            }
            init_resp = client.request("initialize", init_params, timeout_s=30.0)
            if "error" in init_resp:
                stderr_hint = " | ".join(client.stderr_lines[-5:])
                raise RuntimeError(f"ACP initialize error: {init_resp['error']} stderr={stderr_hint!r}")

            new_resp = client.request(
                "session/new",
                {"cwd": blind_cwd, "mcpServers": []},
                timeout_s=45.0,
            )
            if "error" in new_resp:
                raise RuntimeError(f"ACP session/new error: {new_resp['error']}")
            new_res = new_resp.get("result") or {}
            session_id = str(new_res.get("sessionId") or "")
            if not session_id:
                raise RuntimeError(f"ACP session/new returned empty sessionId: {new_resp}")

            t1_timeout = max(5.0, t_end - time.monotonic())
            t1_start = time.monotonic()
            turn1_resp, turn1_status, turn1_cancel_lat = client.send_prompt(
                session_id,
                turn1_prompt,
                timeout_s=t1_timeout,
            )
            turn1_elapsed_s = round(time.monotonic() - t1_start, 3)
            if turn1_status == "cancelled":
                turn1_cancel_reason = client.last_cancel_reason

            if turn1_status == "ok":
                turn1_events = _read_session_events(cop_home, session_id)
                turn1_summary = _summarize_events_slice(
                    turn1_events,
                    turn1_resp,
                    turn_status=turn1_status,
                    requested_model=model,
                )

            t1_export_failed = False
            turn1_verified = turn1_status == "ok" and turn1_summary["route_verified"]
            if turn1_verified and validated_export_path is not None:
                export_t0 = time.monotonic()
                t1_export = export_turn1_workspace_archive(
                    toolbox,
                    task_container,
                    workdir,
                    validated_export_path,
                    workspace_id=export_workspace_id,
                )
                export_elapsed_s = time.monotonic() - export_t0
                t_end += export_elapsed_s
                cc_deadline += export_elapsed_s
                t1_export_failed = not t1_export["ok"]
                if not t1_export_failed:
                    turn1_events = _read_session_events(cop_home, session_id)
                    turn1_summary = _summarize_events_slice(
                        turn1_events,
                        turn1_resp,
                        turn_status=turn1_status,
                        requested_model=model,
                    )
                    turn1_verified = turn1_summary["route_verified"]

            post_repair_deadline = min(cc_deadline, t_end - 2 * _CONTAINER_CHECK_TIMEOUT_S)
            turn1_reply = _assistant_summary(turn1_events) if turn1_verified and full_workspace_mode else ""
            if t1_export_failed:
                trigger_bool = False
                trigger_reason = "t1_export_failed"
            elif turn1_reply is None:
                trigger_reason = "turn_attribution_unverified"
                if cc_evg_mode:
                    cc_evg_status = "INCONCLUSIVE"
                    cc_evg_reason = trigger_reason
            elif turn1_verified:
                inter_t0 = time.monotonic()
                if cc_evg_mode:
                    verifier_deadline = cc_deadline - cc_evg.SCRIPT_EXEC_RESERVE_S
                    cold_ctx = run_container_cc_evg_context(
                        toolbox, task_container, workdir, host_backup=host_backup, deadline=verifier_deadline,
                    )
                    if not cold_ctx.get("ok"):
                        cc_evg_status = "INCONCLUSIVE"
                        cc_evg_reason = str(cold_ctx.get("error") or "cold_context_unavailable")
                    else:
                        cold_home = os.path.join(tmp_root, "cold_home")
                        cold_cwd = os.path.join(tmp_root, "cold_cwd")
                        os.makedirs(cold_home)
                        os.makedirs(cold_cwd)
                        cold_prompt = cc_evg.build_cold_verifier_prompt(
                            task_instruction if task_instruction is not None else turn1_prompt,
                            cold_ctx["inventory"],
                            cold_ctx["excerpts"],
                        )
                        try:
                            (cc_evg_verifier_session_id, cc_evg_verifier_summary,
                             cc_evg_reason, v_reply) = _run_cold_verifier(
                                verifier_cmd, cold_cwd,
                                sanitized_copilot_env(token, cold_home, gh_config_dir),
                                init_params, cold_prompt, solver_session=session_id, model=model,
                                deadline=verifier_deadline, prompt_cap=sub_deadline_cap_s,
                            )
                        except TimeoutError:
                            cc_evg_reason = "verifier_timeout"
                        except (ConnectionError, OSError):
                            cc_evg_reason = "cold_session_unavailable"
                        if cc_evg_reason != "ok":
                            cc_evg_status = "INCONCLUSIVE"
                        else:
                            parsed_v = cc_evg.parse_verifier_response(v_reply)
                            if parsed_v["status"] != "READY":
                                cc_evg_status = "INCONCLUSIVE"
                                cc_evg_reason = parsed_v["reason"]
                            else:
                                cc_evg_frozen_script = parsed_v["verification_script"]
                                cc_evg_frozen_checklist = parsed_v["checklist"]
                                cc_evg_before = run_container_cc_evg_script(
                                    toolbox, task_container, workdir, host_backup=host_backup,
                                    script=cc_evg_frozen_script, checklist=cc_evg_frozen_checklist,
                                    deadline=cc_deadline,
                                )
                                cc_evg_status = str(cc_evg_before["status"])
                                cc_evg_reason = str(cc_evg_before["reason"])
                                if cc_evg_status == "FAIL" and not cc_evg_shadow:
                                    interlude_d_evg = run_container_d_evg(
                                        toolbox, task_container, workdir,
                                        host_backup=host_backup, final_reply=turn1_reply,
                                        expected_generation=cc_evg_before["workspace_generation"],
                                        deadline=cc_deadline,
                                    )
                elif d_evg_mode:
                    interlude_d_evg = run_container_d_evg(
                        toolbox, task_container, workdir, host_backup=host_backup,
                        final_reply=turn1_reply,
                    )
                else:
                    interlude_readiness = run_container_readiness(
                        toolbox,
                        task_container,
                        workdir,
                        tool_calls=int(turn1_summary.get("tool_call_count") or 0),
                        host_backup=host_backup,
                    )
                    interlude_manifest = run_container_manifest(
                        toolbox, task_container, workdir, host_backup=host_backup,
                    )
                interlude_elapsed_ms = round((time.monotonic() - inter_t0) * 1000.0, 2)

                def _check_turn2_trigger(time_left_s: float) -> tuple[bool, str]:
                    if cc_evg_mode:
                        if cc_evg_before is None:
                            return False, cc_evg_reason
                        return should_trigger_cc_evg(
                            cc_evg_before,
                            time_left_s,
                            shadow=cc_evg_shadow,
                            d_evg_baseline=interlude_d_evg,
                        )
                    if d_evg_mode:
                        assert interlude_d_evg is not None
                        return should_trigger_d_evg(
                            interlude_d_evg,
                            time_left_s,
                        )
                    return wm.should_trigger_verification(
                        interlude_manifest,
                        time_left_s,
                        gate_turns_used,
                    )

                if verify_opt_in:
                    trigger_bool, trigger_reason = _check_turn2_trigger(
                        t_end - time.monotonic()
                    )

                if trigger_bool:
                    snapshot_owner = uuid.uuid4().hex
                    try:
                        snapshot_options = {}
                        if cc_evg_before is not None:
                            snapshot_options = {
                                "expected_generation": cc_evg_before["workspace_generation"],
                                "deadline": cc_deadline,
                            }
                        snapshot_meta = run_container_snapshot(
                            toolbox, task_container, workdir, host_backup=host_backup, owner=snapshot_owner,
                            **snapshot_options,
                        )
                        if full_workspace_mode:
                            assert interlude_d_evg is not None
                            deliverables = set(interlude_d_evg["deliverables"])
                            workspace = snapshot_meta["workspace_real"]
                            root = (PurePosixPath if workspace.startswith("/") else PureWindowsPath)(workspace)
                            covered = d_evg.captured_generation_matches(
                                interlude_d_evg,
                                {
                                    str(root / record["relpath"]): record
                                    for record in snapshot_meta["snapshotted_outputs"]
                                },
                            )
                            protected_inputs = [
                                record for record in snapshot_meta["snapshotted_outputs"]
                                if record["relpath"] not in deliverables
                            ]
                            protected_inputs.extend(
                                {"relpath": path, "entry": entry}
                                for path, entry in snapshot_meta["pre_turn2_entries"].items()
                                if entry != "file"
                            )
                        else:
                            captured = {item["relpath"] for item in snapshot_meta["snapshotted_outputs"]}
                            required = {item["relpath"] for item in interlude_manifest["outputs"]}
                            covered = required == captured
                        if not covered:
                            raise ValueError("Snapshot does not cover the interlude deliverables")
                    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
                        if not full_workspace_mode:
                            raise
                        trigger_bool, trigger_reason = False, "snapshot_unavailable"
                if trigger_bool:
                    turn1_events = _read_session_events(cop_home, session_id)
                    turn1_summary = _summarize_events_slice(
                        turn1_events,
                        turn1_resp,
                        turn_status=turn1_status,
                        requested_model=model,
                    )
                    trigger_bool, trigger_reason = _check_turn2_trigger(t_end - time.monotonic())
                    if not turn1_summary["route_verified"]:
                        trigger_bool, trigger_reason = False, "turn1_model_unverified"
                    elif full_workspace_mode:
                        refreshed_reply = _assistant_summary(turn1_events)
                        if refreshed_reply is None:
                            trigger_bool, trigger_reason = False, "turn_attribution_unverified"
                        elif refreshed_reply != turn1_reply:
                            trigger_bool, trigger_reason = False, "turn1_reply_changed"
                if trigger_bool:
                    if cc_evg_mode:
                        assert cc_evg_before is not None
                        t2_prompt = cc_evg.build_cc_evg_repair_prompt(
                            cc_evg_before["failed_assertions"]
                        )
                    elif d_evg_mode:
                        assert interlude_d_evg is not None
                        t2_prompt = d_evg.build_d_evg_repair_prompt(
                            interlude_d_evg["repair_findings"]
                        )
                    else:
                        manifest_block = wm._format_manifest_section(interlude_manifest)
                    t2_start = time.monotonic()
                    time_left = t_end - t2_start
                    trigger_bool, trigger_reason = _check_turn2_trigger(time_left)
                    remaining = min(effective_turn2_cap_s, time_left - cancel_margin_s)
                    if cc_evg_mode:
                        after_verifier_reserve_s = (
                            1.0  # cancel_grace_s
                            + 5.0  # ACP client.close timeout
                            + post_repair_reserve_s
                            + (
                                _T1_EXPORT_TIMEOUT_S + _EXPORT_EXIT_RESERVE_S
                                if validated_t2_export_path is not None
                                else 0.0
                            )
                        )
                        remaining = min(
                            remaining,
                            post_repair_deadline - t2_start - after_verifier_reserve_s,
                        )
                    if trigger_bool and remaining < 1:
                        trigger_bool, trigger_reason = False, "insufficient_verification_budget"
                if trigger_bool:
                    turn2_sub_deadline_s = int(remaining)
                    if not full_workspace_mode:
                        t2_prompt = wm.build_verification_prompt(
                            manifest_block, turn2_sub_deadline_s
                        )
                    turn2_executed = True
                    gate_turns_used += 1
                    turn2_session_id = session_id
                    post_valid, post_valid_reason = False, "post_validation_error"
                    turn2_status = "error"
                    try:
                        prompt_options = {"cancel_grace_s": 1.0} if cc_evg_mode else {}
                        turn2_resp, turn2_status, turn2_cancel_lat = client.send_prompt(
                            session_id, t2_prompt, timeout_s=turn2_sub_deadline_s, **prompt_options,
                        )
                        if t2_candidate_export is not None:
                            t2_candidate_export["error"] = "acp_shutdown_unconfirmed"
                        turn2_elapsed_s = round(time.monotonic() - t2_start, 3)
                        if turn2_status == "cancelled":
                            turn2_cancel_reason = client.last_cancel_reason
                            turn2_margin_at_cancel_s = round(t_end - time.monotonic(), 3)
                        shutdown_confirmed = (
                            client.close(timeout_s=min(5, cc_deadline - time.monotonic()))
                            if cc_evg_mode else client.close()
                        ) is not None
                        if shutdown_confirmed:
                            capture_t2_candidate(before_post_checks=True)
                        reply_error = None
                        if shutdown_confirmed:
                            followup_events = _read_session_events(cop_home, session_id)
                            route_events, legacy_events = _split_followup_events(turn1_events, followup_events)
                            if turn2_status != "cancelled":
                                (turn1_summary, turn2_summary, legacy_route_verified,
                                 unassigned_route_ok) = _summarize_followup(
                                    turn1_summary, turn1_events, route_events, legacy_events,
                                    turn1_resp, turn2_resp, turn2_status=turn2_status, model=model,
                                    shutdown_confirmed=shutdown_confirmed,
                                )
                            if full_workspace_mode and turn2_status == "ok":
                                assert snapshot_meta is not None
                                turn2_reply, reply_error = _d_evg_followup_reply(
                                    turn1_events, route_events, turn1_reply, snapshot_meta["workspace_real"],
                                )
                        if not shutdown_confirmed:
                            post_valid_reason = "acp_shutdown_unconfirmed"
                        elif turn2_status != "ok":
                            post_valid_reason = f"turn2_status_{turn2_status}"
                        elif reply_error is not None:
                            post_valid_reason = reply_error
                        elif turn2_summary["served_models"] != [model]:
                            post_valid_reason = "turn2_model_unverified"
                        else:
                            if cc_evg_mode:
                                assert cc_evg_before is not None
                                assert cc_evg_frozen_script is not None
                                assert interlude_d_evg is not None
                                cc_evg_after = run_container_cc_evg_script(
                                    toolbox,
                                    task_container,
                                    workdir,
                                    host_backup=host_backup,
                                    script=cc_evg_frozen_script,
                                    checklist=cc_evg_frozen_checklist,
                                    deadline=post_repair_deadline - _CONTAINER_CHECK_TIMEOUT_S,
                                )
                                if cc_evg_after["status"] in ("PASS", "FAIL"):
                                    after_d_evg = run_container_d_evg(
                                        toolbox, task_container, workdir, host_backup=host_backup,
                                        final_reply="\n".join((turn1_reply, turn2_reply)),
                                        protected_inputs=protected_inputs,
                                        expected_generation=cc_evg_after["workspace_generation"],
                                        deadline=post_repair_deadline,
                                    )
                                cc_evg_verdict = cc_evg.compare_cc_evg_repair(
                                    cc_evg_before,
                                    cc_evg_after,
                                    d_evg_before=interlude_d_evg,
                                    d_evg_after=after_d_evg,
                                )
                                if after_d_evg is not None and after_d_evg.get("generation_matches") is False:
                                    post_valid_reason = "verdict_generation_mismatch"
                                elif cc_evg_verdict["should_rollback"]:
                                    post_valid_reason = cc_evg_verdict["reason"]
                                elif after_d_evg is None or after_d_evg.get("inputs_unchanged") is not True:
                                    post_valid_reason = "pre_existing_input_changed"
                                elif after_d_evg.get("generation_matches") is not True:
                                    post_valid_reason = "verdict_generation_mismatch"
                                else:
                                    post_valid = True
                                    post_valid_reason = cc_evg_verdict["reason"]
                            elif d_evg_mode:
                                assert interlude_d_evg is not None
                                after_d_evg = run_container_d_evg(
                                    toolbox, task_container, workdir, host_backup=host_backup,
                                    final_reply="\n".join((turn1_reply, turn2_reply)),
                                    protected_inputs=protected_inputs,
                                )
                                d_evg_verdict = d_evg.compare_repair_outcome(
                                    interlude_d_evg, after_d_evg
                                )
                                if d_evg_verdict["should_rollback"]:
                                    post_valid_reason = f"d_evg_{d_evg_verdict['reason']}"
                                elif after_d_evg.get("inputs_unchanged") is not True:
                                    post_valid_reason = "pre_existing_input_changed"
                                elif after_d_evg.get("generation_matches") is not True:
                                    post_valid_reason = "verdict_generation_mismatch"
                                else:
                                    post_valid = True
                                    post_valid_reason = d_evg_verdict["reason"]
                            else:
                                total_tc = turn1_summary["tool_call_count"] + turn2_summary["tool_call_count"]
                                after_readiness = run_container_readiness(
                                    toolbox, task_container, workdir, tool_calls=total_tc,
                                    host_backup=host_backup,
                                )
                                after_manifest = run_container_manifest(
                                    toolbox, task_container, workdir, host_backup=host_backup,
                                )
                                post_valid, reason = wm.validate_post_turn2(
                                    interlude_manifest, after_manifest, after_readiness,
                                    turn2_status=turn2_status,
                                )
                                post_valid_reason = reason.partition(":")[0]
                    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
                        post_valid_reason = "post_validation_error"
            else:
                turn1_skip_reason = (
                    "turn1_model_unverified" if turn1_status == "ok" else f"turn1_status_{turn1_status}"
                )
                if validated_export_path is not None and not t1_export["ok"]:
                    t1_export["error"] = turn1_skip_reason
                if verify_opt_in:
                    trigger_reason = turn1_skip_reason
        finally:
            try:
                acp_exit_code = (
                    client.close(timeout_s=min(5, t_end - time.monotonic()))
                    if cc_evg_mode else client.close()
                )
                if turn2_executed and not post_valid and acp_exit_code is not None:
                    capture_t2_candidate()
                    rollback_attempted = True
                    try:
                        assert snapshot_meta is not None
                        rollback = run_container_rollback(
                            toolbox, task_container, workdir, expected_snapshot=snapshot_meta,
                            host_backup=host_backup,
                        )
                        rollback_applied = rollback.get("rollback_complete") is True
                        rollback_receipt = {
                            "restored_files_count": len(rollback["restored_files"]),
                            "deleted_new_files_count": len(rollback["deleted_new_files"]),
                            "failure_count": len(rollback["failures"]),
                        }
                    except (OSError, RuntimeError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
                        rollback_applied = False
                        rollback_receipt = {"error": "rollback_command_failed"}
            finally:
                if snapshot_owner is not None:
                    episode_error = sys.exception()
                    try:
                        removed = cleanup_container_snapshot(
                            toolbox, task_container, workdir, owner=snapshot_owner, host_backup=host_backup,
                        )
                        snapshot_cleanup = "removed" if removed else "already_absent"
                    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
                        snapshot_cleanup = "failed"
                        if episode_error is not None:
                            episode_error.add_note("Episode snapshot cleanup failed")

        if not turn2_executed:
            turn1_summary = _summarize_events_slice(
                _read_session_events(cop_home, session_id),
                turn1_resp,
                turn_status=turn1_status,
                requested_model=model,
                shutdown_confirmed=acp_exit_code is not None,
            )
            legacy_route_verified = (
                turn1_summary["route_verified"] and trigger_reason != "turn_attribution_unverified"
            )
        elif turn2_status == "cancelled":
            read_after_initial_close = followup_events is not None
            if not read_after_initial_close:
                try:
                    followup_events = _read_session_events(cop_home, session_id)
                except OSError:
                    print("Could not read final ACP follow-up events", file=sys.stderr)
            route_events, legacy_events = (
                _split_followup_events(turn1_events, followup_events)
                if followup_events is not None else ([], [])
            )
            (turn1_summary, turn2_summary, legacy_route_verified,
             unassigned_route_ok) = _summarize_followup(
                turn1_summary, turn1_events, route_events, legacy_events,
                turn1_resp, turn2_resp, turn2_status=turn2_status, model=model,
                shutdown_confirmed=acp_exit_code is not None,
            )
            legacy_route_verified &= read_after_initial_close
        episode_telemetry = build_episode_telemetry(
            turn1_summary,
            turn2_summary if turn2_executed else None,
            turn2_executed=turn2_executed,
            accounting_mode=usage_accounting_mode,
            model=model,
        )
        turn1_tel = episode_telemetry["turns"][0]
        turn2_tel = episode_telemetry["turns"][1]
        if turn1_summary:
            _apply_turn_delta_to_summary(turn1_summary, turn1_tel)
        if turn2_executed and turn2_summary:
            _apply_turn_delta_to_summary(turn2_summary, turn2_tel)

        verifier_turn_tel: dict[str, Any] | None = None
        if cc_evg_verifier_session_id:
            verifier_ep_tel = build_episode_telemetry(
                cc_evg_verifier_summary,
                None,
                turn2_executed=False,
                accounting_mode=usage_accounting_mode,
                model=model,
            )
            verifier_turn_tel = verifier_ep_tel["turns"][0]
            _apply_turn_delta_to_summary(cc_evg_verifier_summary, verifier_turn_tel)
            episode_telemetry["verifier_telemetry"] = verifier_turn_tel
            verifier_usage_missing = verifier_turn_tel.get("raw_usage") is None
            episode_totals_with_verifier: dict[str, Any] = {}
            for field in telemetry.COUNTERS:
                s_key = (
                    "session_total_tokens"
                    if field == "total_tokens"
                    else f"session_total_{field}"
                )
                s_val = episode_telemetry.get(s_key)
                v_val = verifier_turn_tel.get(f"delta_{field}")
                episode_totals_with_verifier[field] = (
                    s_val + v_val
                    if (not verifier_usage_missing)
                    and type(s_val) is int
                    and type(v_val) is int
                    else None
                )
            s_usd = episode_telemetry.get("session_total_stage2_usd")
            v_usd = verifier_turn_tel.get("delta_stage2_usd")
            episode_totals_with_verifier["stage2_usd"] = (
                s_usd + v_usd
                if (not verifier_usage_missing)
                and isinstance(s_usd, (int, float))
                and isinstance(v_usd, (int, float))
                else None
            )
            episode_totals_with_verifier["complete"] = all(
                value is not None for value in episode_totals_with_verifier.values()
            )
            episode_totals_with_verifier["verifier_usage_missing"] = verifier_usage_missing
            episode_telemetry["episode_totals_including_verifier"] = episode_totals_with_verifier

        v_models = cc_evg_verifier_summary.get("served_models") or []
        verifier_route_status = str(
            cc_evg_verifier_summary.get("verifier_route_status")
            or ("unverified" if cc_evg_verifier_session_id else "not_run")
        )
        all_served_models = sorted(
            set(turn1_summary.get("served_models") or [])
            | set(turn2_summary.get("served_models") or [])
            | set(v_models)
        )
        t1_models = turn1_summary.get("served_models") or []
        t2_models = turn2_summary.get("served_models") or []
        verifier_cancelled_unobserved_ok = (
            verifier_route_status == "route_unobserved"
            and bool(cc_evg_verifier_summary.get("verifier_chk2_ok"))
            and cc_evg_status == "INCONCLUSIVE"
            and not turn2_executed
        )
        verifier_chk2_ok = (
            (not cc_evg_verifier_session_id)
            or (
                v_models == [model]
                and bool(cc_evg_verifier_summary.get("verifier_chk2_ok"))
            )
            or verifier_cancelled_unobserved_ok
        )
        chk2_ok = (
            (t1_models == [model])
            and ((not turn2_executed) or (t2_models == [model]))
            and verifier_chk2_ok
            and unassigned_route_ok
        )
        if not unassigned_route_ok or (cc_evg_verifier_session_id and not verifier_chk2_ok):
            legacy_route_verified = False

        receipt: dict[str, Any] = {
            "schema_version": "acp-receipt-1.1.0",
            "timestamp_utc": utc_now(),
            "mode": mode,
            "turn2_opt_in": verify_opt_in,
            "requested_model": model,
            "requested_effort": effort,
            "agent_info": (init_resp.get("result") or {}).get("agentInfo"),
            "session_id": session_id,
            "turn1_session_id": session_id,
            "turn2_session_id": turn2_session_id if turn2_executed else None,
            "same_session_verified": (not turn2_executed) or (
                session_id == turn2_session_id and bool(session_id)
            ),
            "boot_info": boot_info,
            "served_models": all_served_models,
            "served_model_verified_chk2": chk2_ok,
            "permission_requests_count": len(client.permission_requests),
            "acp_exit_code": acp_exit_code,
            "total_elapsed_s": round(time.monotonic() - episode_t0, 3),
            "wall_clock_cap_s": float(wall_clock_cap_s),
            "usage_accounting_mode": episode_telemetry["usage_accounting_mode"],
            "telemetry": episode_telemetry,
            "turn1": {
                "status": turn1_status,
                "turn_incomplete": turn1_status == "cancelled",
                "cancel_reason": turn1_cancel_reason,
                "elapsed_s": turn1_elapsed_s,
                "cancel_latency_s": turn1_cancel_lat,
                "stop_reason": _stop_reason(turn1_resp),
                "summary": turn1_summary,
                "telemetry": turn1_tel,
            },
            "t1_export": t1_export,
            "t2_candidate_export": t2_candidate_export,
            "interlude": {
                "host_roundtrip_ms": interlude_elapsed_ms,
                "trigger_fired": trigger_bool,
                "trigger_reason": trigger_reason,
                "gate_turns_used": gate_turns_used,
                "snapshot_outputs_count": len((snapshot_meta or {}).get("snapshotted_outputs") or []),
                "snapshot_cleanup": snapshot_cleanup,
            },
            "turn2": {
                "executed": turn2_executed,
                "status": turn2_status,
                "turn_incomplete": turn2_status == "cancelled",
                "cancel_reason": turn2_cancel_reason,
                "turn2_sub_deadline_cap_s": effective_turn2_cap_s,
                "sub_deadline_s": turn2_sub_deadline_s,
                "elapsed_s": turn2_elapsed_s,
                "cancel_latency_s": turn2_cancel_lat,
                "margin_before_wall_cap_s": turn2_margin_at_cancel_s,
                "stop_reason": _stop_reason(turn2_resp),
                "summary": turn2_summary,
                "telemetry": turn2_tel,
            },
            "post_turn2": {
                "validated": post_valid,
                "reason": post_valid_reason,
                "rollback_attempted": rollback_attempted,
                "rollback_applied": rollback_applied,
                "rollback_receipt": rollback_receipt,
            },
        }
        if not full_workspace_mode:
            receipt["interlude"].update({
                "readiness_passed": interlude_readiness.get("passed"),
                "readiness_wall_ms": (interlude_readiness.get("telemetry") or {}).get("check_wall_ms"),
            })
            receipt["post_turn2"]["after_readiness_passed"] = (
                (after_readiness or {}).get("passed") if after_readiness else None
            )
            receipt["interlude"].update({
                "manifest_elapsed_ms": interlude_manifest.get("elapsed_ms"),
                "manifest_budget_exceeded": interlude_manifest.get("budget_exceeded"),
                "manifest_inventory_complete": interlude_manifest.get("inventory_complete"),
                "manifest_counts": (
                    interlude_manifest["counts"] if interlude_manifest.get("inventory_complete") is True else None
                ),
            })
        if d_evg_mode:
            receipt["d_evg"] = {
                "before_findings_count": (
                    interlude_d_evg.get("total_findings")
                    if interlude_d_evg is not None
                    else None
                ),
                "before_gate_error": bool(interlude_d_evg and interlude_d_evg.get("gate_error")),
                "before_skipped": interlude_d_evg.get("skipped") if interlude_d_evg else None,
                "after_findings_count": (
                    after_d_evg.get("total_findings")
                    if after_d_evg is not None
                    else None
                ),
                "after_gate_error": bool(after_d_evg and after_d_evg.get("gate_error")),
                "verdict": ({
                    "accepted": post_valid,
                    "reason": d_evg_verdict["reason"] if post_valid else post_valid_reason,
                } if d_evg_verdict is not None else None),
            }
        if cc_evg_mode:
            raw_cc_reason = (
                post_valid_reason
                if turn2_executed
                else (
                    trigger_reason.partition(":")[0]
                    if cc_evg_status == "FAIL" and not trigger_bool
                    else cc_evg_reason
                )
            )
            cc_receipt = cc_evg.format_cc_evg_receipt(
                status=cc_evg_status,
                reason=raw_cc_reason,
                checklist_count=len(cc_evg_frozen_checklist),
                passed_count=int((cc_evg_before or {}).get("passed_count", 0)),
                failed_count=int((cc_evg_before or {}).get("failed_count", 0)),
                results=(cc_evg_before or {}).get("results") or (),
                shadow=cc_evg_shadow,
                repair_attempted=turn2_executed,
                repair_skipped=(cc_evg_status == "FAIL" and not turn2_executed),
                accepted=post_valid if turn2_executed else None,
                rollback=rollback_attempted,
                rollback_complete=rollback_applied if rollback_attempted else None,
                after_status=(cc_evg_after or {}).get("status") if cc_evg_after is not None else None,
                after_passed_count=(cc_evg_after or {}).get("passed_count") if cc_evg_after is not None else None,
                after_failed_count=(cc_evg_after or {}).get("failed_count") if cc_evg_after is not None else None,
                script_sha256=(cc_evg_before or {}).get("script_sha256"),
                before_reason=(cc_evg_before or {}).get("reason") if cc_evg_before is not None else None,
                after_reason=(cc_evg_after or {}).get("reason") if cc_evg_after is not None else None,
            )
            cc_receipt["verifier_session_id"] = cc_evg_verifier_session_id or None
            cc_receipt["cold_session_distinct"] = bool(
                cc_evg_verifier_session_id and cc_evg_verifier_session_id != session_id
            )
            cc_receipt["verifier_reasoning_effort"] = resolved_verifier_effort
            cc_receipt["verifier_route_status"] = verifier_route_status
            cc_receipt["verifier_telemetry"] = verifier_turn_tel
            receipt["cc_evg"] = cc_receipt

        if out_receipt_path is not None:
            out_receipt_path.parent.mkdir(parents=True, exist_ok=True)
            out_receipt_path.write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")

        return receipt, legacy_route_verified


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        description="Official copilot --acp single-session driver (default-OFF Turn-2)"
    )
    ap.add_argument("--mode", choices=VALID_MODES, default=DEFAULT_MODE)
    ap.add_argument("--task-container", required=True)
    ap.add_argument("--workdir", default="/app")
    ap.add_argument("--toolbox", default=DEFAULT_TOOLBOX)
    ap.add_argument("--model", default=DEFAULT_MODEL)
    ap.add_argument("--effort", default=DEFAULT_EFFORT)
    ap.add_argument(
        "--verifier-reasoning-effort",
        choices=VALID_VERIFIER_EFFORTS,
        default=DEFAULT_VERIFIER_EFFORT,
    )
    ap.add_argument("--prompt-file", required=True)
    ap.add_argument("--task-instruction-file", default=None)
    ap.add_argument("--wall-clock-cap-s", type=float, default=DEFAULT_WALL_CLOCK_CAP_S)
    ap.add_argument("--sub-deadline-cap-s", type=float, default=DEFAULT_SUB_DEADLINE_CAP_S)
    ap.add_argument(
        "--turn2-sub-deadline-cap-s",
        type=_positive_finite_float_arg,
        default=None,
    )
    ap.add_argument("--cancel-margin-s", type=float, default=DEFAULT_CANCEL_MARGIN_S)
    ap.add_argument(
        "--usage-accounting-mode",
        choices=telemetry.VALID_ACCOUNTING_MODES,
        default=DEFAULT_USAGE_ACCOUNTING_MODE,
    )
    ap.add_argument("--gh-config-dir", default=None)
    ap.add_argument("--out-receipt", default=None)
    ap.add_argument("--export-t1-archive", default=None)
    ap.add_argument("--export-t2-candidate-archive", default=None)
    args = ap.parse_args(argv)
    if args.turn2_sub_deadline_cap_s is None:
        try:
            _validate_positive_finite_float("--sub-deadline-cap-s", args.sub_deadline_cap_s)
        except ValueError as exc:
            ap.error(str(exc))
    return args


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    prompt_text = Path(args.prompt_file).read_text(encoding="utf-8")
    task_instruction = (
        Path(args.task_instruction_file).read_text(encoding="utf-8")
        if args.task_instruction_file
        else None
    )
    receipt, legacy_route_verified = _run_acp_episode(
        task_container=args.task_container,
        workdir=args.workdir,
        turn1_prompt=prompt_text,
        mode=args.mode,
        model=args.model,
        effort=args.effort,
        verifier_effort=args.verifier_reasoning_effort,
        task_instruction=task_instruction,
        toolbox=args.toolbox,
        wall_clock_cap_s=args.wall_clock_cap_s,
        sub_deadline_cap_s=args.sub_deadline_cap_s,
        turn2_sub_deadline_cap_s=args.turn2_sub_deadline_cap_s,
        cancel_margin_s=args.cancel_margin_s,
        usage_accounting_mode=args.usage_accounting_mode,
        gh_config_dir=args.gh_config_dir,
        out_receipt_path=Path(args.out_receipt) if args.out_receipt else None,
        export_t1_archive=args.export_t1_archive,
        export_t2_candidate_archive=args.export_t2_candidate_archive,
    )
    turn1, turn2 = receipt["turn1"], receipt["turn2"]
    post = receipt["post_turn2"]
    t1_export = receipt["t1_export"]
    print(json.dumps({
        "session_id": receipt["session_id"],
        "mode": receipt["mode"],
        "usage_accounting_mode": receipt["usage_accounting_mode"],
        "served_models": receipt["served_models"],
        "served_model_verified_chk2": receipt["served_model_verified_chk2"],
        "turn_incomplete": turn1["turn_incomplete"] or turn2["turn_incomplete"],
        "cancel_reason": turn1["cancel_reason"] if turn1["turn_incomplete"] else turn2["cancel_reason"],
        "turn1_status": turn1["status"],
        "turn2_executed": turn2["executed"],
        "turn2_status": turn2["status"],
        "added_token_cost_pct": receipt["telemetry"]["added_token_cost_pct"],
        "rollback_attempted": post["rollback_attempted"],
        "rollback_applied": post["rollback_applied"],
        "t1_export": t1_export,
    }, indent=2))
    ok = legacy_route_verified and turn1["status"] == "ok"
    export_ok = not t1_export["requested"] or t1_export["ok"]
    return 0 if ok and export_ok and (post["validated"] or post["rollback_applied"]) else 1


if __name__ == "__main__":
    raise SystemExit(main())
