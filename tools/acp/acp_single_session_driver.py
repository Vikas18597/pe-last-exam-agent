"""Official ``copilot --acp`` Single-Session Warm-Cache Driver (Default-OFF Turn-2).

Zero unofficial proxies, Rs 0 paid spend (personal GitHub Copilot CLI via GH_CONFIG_DIR).
Defaults strictly to ``--mode control`` (single-turn baseline; Turn 2 NEVER runs unless
the caller explicitly opts in with ``--mode verify`` or legacy alias ``--mode ic_w16_v``).

Reconciles both session-cumulative ACP ``session/prompt`` usage payloads (as emitted by
``copilot --acp`` 1.0.127) and per-turn payloads via ``tools.acp.telemetry``.
"""

from __future__ import annotations

import argparse
import base64
import datetime
import hashlib
import json
import os
from pathlib import Path
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any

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

DEFAULT_MODE = "control"
VALID_MODES = ("control", "verify", "ic_w16_v")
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
DEFAULT_WALL_CLOCK_CAP_S = 5400.0
DEFAULT_SUB_DEADLINE_CAP_S = 300.0
DEFAULT_CANCEL_MARGIN_S = 60.0
CANCEL_ACK_GRACE_S = 15.0
DEFAULT_SNAPSHOT_DIR = wm.DEFAULT_SNAPSHOT_DIR

FROZEN_PRE_EXIT_GATE_SHA256 = (
    "5df53d3958ecc6cf26c0940f35da91d2c672bf96b1f4a8fde0f3ad50d1e658a7"
)


def utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _resolve_helper_file(filename: str) -> Path:
    candidates: list[Path] = [HERE / filename]
    if filename == "pre_exit_gate.py":
        candidates.insert(0, REPO_ROOT / "harness" / "pre_exit_gate.py")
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


def _docker_exec_in_task(
    toolbox: str,
    task_container: str,
    workdir: str,
    inner_argv: list[str],
    *,
    stdin_text: str | None = None,
    timeout_s: int = 45,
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


def inject_container_helpers(
    toolbox: str,
    task_container: str,
    workdir: str,
    *,
    readiness_path: Path,
    started_epoch: float,
    budget_sec: float,
) -> dict[str, Any]:
    """Inject frozen pre_exit_gate.py, readiness_check_v15a.py, and workspace_manifest.py into /tmp."""
    peg_path = _resolve_helper_file("pre_exit_gate.py")
    wm_path = HERE / "workspace_manifest.py"

    peg_bytes = peg_path.read_bytes()
    peg_sha = hashlib.sha256(peg_bytes).hexdigest()
    if peg_sha != FROZEN_PRE_EXIT_GATE_SHA256:
        raise RuntimeError(
            f"Frozen pre_exit_gate.py SHA mismatch: {peg_sha} != {FROZEN_PRE_EXIT_GATE_SHA256}"
        )
    rc_bytes = readiness_path.read_bytes()
    wm_bytes = wm_path.read_bytes()

    boot_script = (
        "import base64, hashlib, json, pathlib, sys\n"
        "d = json.loads(sys.stdin.read())\n"
        "for key, dest in [('peg_b64', '/tmp/pre_exit_gate.py'), "
        "('rc_b64', '/tmp/readiness_check_v15a.py'), "
        "('wm_b64', '/tmp/workspace_manifest.py')]:\n"
        "    pathlib.Path(dest).write_bytes(base64.b64decode(d[key]))\n"
        "pathlib.Path('/tmp/.fm_tool_calls').write_text('0\\n', encoding='utf-8')\n"
        "sys.path.insert(0, '/tmp')\n"
        "import readiness_check_v15a as rc_mod\n"
        "import workspace_manifest as wm_mod\n"
        "rc_mod.build_boot_manifest(\n"
        "    d['workdir'],\n"
        "    out_path='/tmp/.fm_boot_manifest.json',\n"
        "    started_epoch=float(d['started_epoch']),\n"
        "    budget_sec=float(d['budget_sec']),\n"
        "    pre_exit_gate_path='/tmp/pre_exit_gate.py',\n"
        ")\n"
        "init_snap = wm_mod.capture_initial_snapshot(d['workdir'])\n"
        "pathlib.Path('/tmp/.fm_w16_initial_snapshot.json').write_text(\n"
        "    json.dumps(init_snap, sort_keys=True) + '\\n', encoding='utf-8'\n"
        ")\n"
        "print(json.dumps({\n"
        "    'ok': True,\n"
        "    'pre_exit_gate_sha256': hashlib.sha256(pathlib.Path('/tmp/pre_exit_gate.py').read_bytes()).hexdigest(),\n"
        "    'readiness_sha256': hashlib.sha256(pathlib.Path('/tmp/readiness_check_v15a.py').read_bytes()).hexdigest(),\n"
        "    'workspace_manifest_sha256': hashlib.sha256(pathlib.Path('/tmp/workspace_manifest.py').read_bytes()).hexdigest(),\n"
        "    'initial_inventory_complete': init_snap['inventory_complete'],\n"
        "    'initial_files_count': len(init_snap['files']) if init_snap['inventory_complete'] else None,\n"
        "    'boot_manifest_b64': base64.b64encode(pathlib.Path('/tmp/.fm_boot_manifest.json').read_bytes()).decode('ascii'),\n"
        "    'initial_snapshot_b64': base64.b64encode(pathlib.Path('/tmp/.fm_w16_initial_snapshot.json').read_bytes()).decode('ascii'),\n"
        "}))\n"
    )
    peg_b64 = base64.b64encode(peg_bytes).decode("ascii")
    rc_b64 = base64.b64encode(rc_bytes).decode("ascii")
    wm_b64 = base64.b64encode(wm_bytes).decode("ascii")
    envelope = json.dumps({
        "peg_b64": peg_b64,
        "rc_b64": rc_b64,
        "wm_b64": wm_b64,
        "workdir": workdir,
        "started_epoch": started_epoch,
        "budget_sec": budget_sec,
    })
    proc = _docker_exec_in_task(
        toolbox,
        task_container,
        workdir,
        ["python3", "-c", boot_script],
        stdin_text=envelope,
        timeout_s=45,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"Container boot injection failed rc={proc.returncode}: {proc.stderr[:400]}")
    boot_info = json.loads(proc.stdout.strip().splitlines()[-1])
    host_backup: dict[str, str] = {
        "/tmp/pre_exit_gate.py": peg_b64,
        "/tmp/readiness_check_v15a.py": rc_b64,
        "/tmp/workspace_manifest.py": wm_b64,
    }
    boot_manifest_b64 = boot_info.pop("boot_manifest_b64", None)
    if isinstance(boot_manifest_b64, str):
        host_backup["/tmp/.fm_boot_manifest.json"] = boot_manifest_b64
    initial_snapshot_b64 = boot_info.pop("initial_snapshot_b64", None)
    if isinstance(initial_snapshot_b64, str):
        host_backup["/tmp/.fm_w16_initial_snapshot.json"] = initial_snapshot_b64
    boot_info["_host_backup"] = host_backup
    return boot_info


def ensure_container_helpers(
    toolbox: str,
    task_container: str,
    workdir: str,
    host_backup: dict[str, str],
) -> dict[str, Any]:
    """Idempotently restore any deleted or altered /tmp helper scripts and boot state."""
    if not host_backup:
        return {"restored": [], "present": []}
    restore_script = (
        "import base64, json, os, pathlib, shutil, stat, sys\n"
        "files = json.loads(sys.stdin.read())\n"
        "restored, present = [], []\n"
        "for dest, b64 in files.items():\n"
        "    p = pathlib.Path(dest)\n"
        "    expected = base64.b64decode(b64)\n"
        "    try:\n"
        "        st = p.lstat()\n"
        "        ok = stat.S_ISREG(st.st_mode) and p.read_bytes() == expected\n"
        "    except OSError:\n"
        "        ok = False\n"
        "    if ok:\n"
        "        present.append(dest)\n"
        "    else:\n"
        "        if os.path.lexists(p):\n"
        "            st = p.lstat()\n"
        "            if stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode):\n"
        "                shutil.rmtree(p)\n"
        "            else:\n"
        "                p.unlink()\n"
        "        p.parent.mkdir(parents=True, exist_ok=True)\n"
        "        p.write_bytes(expected)\n"
        "        restored.append(dest)\n"
        "print(json.dumps({'restored': restored, 'present': present}))\n"
    )
    proc = _docker_exec_in_task(
        toolbox,
        task_container,
        workdir,
        ["python3", "-c", restore_script],
        stdin_text=json.dumps(host_backup),
        timeout_s=30,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        raise RuntimeError(f"Container helper restore failed rc={proc.returncode}: {proc.stderr[:300]}")
    return json.loads(proc.stdout.strip().splitlines()[-1])


def run_container_readiness(
    toolbox: str,
    task_container: str,
    workdir: str,
    tool_calls: int,
) -> dict[str, Any]:
    proc = _docker_exec_in_task(
        toolbox,
        task_container,
        workdir,
        [
            "python3",
            "/tmp/readiness_check_v15a.py",
            "--workdir",
            workdir,
            "--boot-manifest",
            "/tmp/.fm_boot_manifest.json",
            "--tool-calls",
            str(int(tool_calls)),
            "--json",
        ],
        timeout_s=30,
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
) -> dict[str, Any]:
    proc = _docker_exec_in_task(
        toolbox,
        task_container,
        workdir,
        [
            "python3",
            "/tmp/workspace_manifest.py",
            "--action",
            "manifest",
            "--workspace",
            workdir,
            "--initial-snapshot-file",
            "/tmp/.fm_w16_initial_snapshot.json",
        ],
        timeout_s=30,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"Container manifest failed rc={proc.returncode}: {proc.stderr[:300]}")
    return json.loads(proc.stdout.strip().splitlines()[-1])


def run_container_snapshot(
    toolbox: str,
    task_container: str,
    workdir: str,
    snapshot_dir: str = DEFAULT_SNAPSHOT_DIR,
    *,
    read_only: bool = True,
) -> dict[str, Any]:
    cmd = [
        "python3",
        "/tmp/workspace_manifest.py",
        "--action",
        "snapshot",
        "--workspace",
        workdir,
        "--initial-snapshot-file",
        "/tmp/.fm_w16_initial_snapshot.json",
        "--snapshot-dir",
        snapshot_dir,
    ]
    if read_only:
        cmd.append("--read-only")
    proc = _docker_exec_in_task(
        toolbox,
        task_container,
        workdir,
        cmd,
        timeout_s=30,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"Container snapshot failed rc={proc.returncode}: {proc.stderr[:300]}")
    return json.loads(proc.stdout.strip().splitlines()[-1])


def run_container_rollback(
    toolbox: str,
    task_container: str,
    workdir: str,
    *,
    expected_snapshot: dict[str, Any],
    snapshot_dir: str = DEFAULT_SNAPSHOT_DIR,
) -> dict[str, Any]:
    proc = _docker_exec_in_task(
        toolbox,
        task_container,
        workdir,
        [
            "python3",
            "/tmp/workspace_manifest.py",
            "--action",
            "rollback",
            "--workspace",
            workdir,
            "--snapshot-dir",
            snapshot_dir,
            "--expect-snapshot-stdin",
        ],
        stdin_text=json.dumps(expected_snapshot),
        timeout_s=30,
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
    snapshot_dir: str = DEFAULT_SNAPSHOT_DIR,
) -> bool:
    """Best-effort removal of the container Turn-1 snapshot directory (including read-only files)."""
    cleanup_script = (
        "import json, os, pathlib, shutil, stat, sys\n"
        "p = pathlib.Path(sys.argv[1])\n"
        "if not os.path.lexists(p):\n"
        "    print(json.dumps({'removed': False}))\n"
        "    raise SystemExit(0)\n"
        "st_root = p.lstat()\n"
        "if stat.S_ISLNK(st_root.st_mode):\n"
        "    print(json.dumps({'removed': False}))\n"
        "    raise SystemExit(1)\n"
        "try:\n"
        "    os.chmod(p, stat.S_IMODE(st_root.st_mode) | 0o700)\n"
        "except OSError:\n"
        "    pass\n"
        "for dp, dirs, files in os.walk(p, topdown=True, followlinks=False):\n"
        "    root = pathlib.Path(dp)\n"
        "    for d in dirs:\n"
        "        try:\n"
        "            st = (root / d).lstat()\n"
        "            if not stat.S_ISLNK(st.st_mode):\n"
        "                os.chmod(root / d, stat.S_IMODE(st.st_mode) | 0o700)\n"
        "        except OSError:\n"
        "            pass\n"
        "    for f in files:\n"
        "        try:\n"
        "            st = (root / f).lstat()\n"
        "            if not stat.S_ISLNK(st.st_mode):\n"
        "                os.chmod(root / f, stat.S_IMODE(st.st_mode) | 0o200)\n"
        "        except OSError:\n"
        "            pass\n"
        "shutil.rmtree(p)\n"
        "print(json.dumps({'removed': True}))\n"
    )
    proc = _docker_exec_in_task(
        toolbox,
        task_container,
        workdir,
        ["python3", "-c", cleanup_script, snapshot_dir],
        timeout_s=30,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        return False
    try:
        return bool(json.loads(proc.stdout.strip().splitlines()[-1]).get("removed"))
    except (ValueError, AttributeError):
        return False


class ACPClient:
    """Thread-safe JSON-RPC 2.0 over stdio client for ``copilot --acp``."""

    def __init__(
        self,
        cmd: list[str],
        *,
        cwd: str,
        env: dict[str, str],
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
        self._closed = False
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
            options = params.get("options") or []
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
    ) -> tuple[dict[str, Any] | None, str, float | None]:
        """Send session/prompt; on timeout sends session/cancel and returns (resp, status, cancel_latency_s)."""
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
            resp, cancel_lat = self.cancel_and_await_prompt(session_id, q)
            return resp, "error" if resp is not None and "error" in resp else "cancelled", cancel_lat
        finally:
            with self._lock:
                self._pending.pop(rid, None)

    def close(self) -> int | None:
        with self._write_lock:
            if self._closed:
                return self.proc.poll()
            self._closed = True
            self._fail_transport("ACP client closed")
            try:
                if self.proc.stdin and not self.proc.stdin.closed:
                    self.proc.stdin.close()
            except OSError:
                pass
        rc: int | None = None
        try:
            rc = self.proc.wait(timeout=8)
        except subprocess.TimeoutExpired:
            try:
                self.proc.terminate()
                rc = self.proc.wait(timeout=5)
            except Exception:
                try:
                    if os.name == "nt":
                        subprocess.run(
                            ["taskkill", "/F", "/T", "/PID", str(self.proc.pid)],
                            capture_output=True,
                            timeout=10,
                        )
                    else:
                        self.proc.kill()
                    rc = self.proc.wait(timeout=5)
                except Exception:
                    rc = self.proc.poll()
        if rc is None:
            return None
        self._stdout_thread.join(timeout=2.0)
        self._stderr_thread.join(timeout=2.0)
        for stream in (self.proc.stdout, self.proc.stderr):
            try:
                if stream and not stream.closed:
                    stream.close()
            except OSError:
                pass
        return rc


def _read_session_events(copilot_home: str, session_id: str) -> list[dict[str, Any]]:
    ev_path = Path(copilot_home) / "session-state" / session_id / "events.jsonl"
    if not ev_path.is_file():
        return []
    events: list[dict[str, Any]] = []
    for raw in ev_path.read_text(encoding="utf-8", errors="replace").splitlines():
        raw = raw.strip()
        if not raw:
            continue
        try:
            obj = json.loads(raw)
        except ValueError:
            continue
        if isinstance(obj, dict):
            events.append(obj)
    return events


def _stop_reason(resp: dict[str, Any] | None) -> str | None:
    result = (resp or {}).get("result")
    reason = result.get("stopReason") if isinstance(result, dict) else None
    return reason if reason in STOP_REASON_STATUS else None


def _event_models(data: dict[str, Any]) -> set[str]:
    return {
        model for key in ("model", "modelId")
        if isinstance(model := data.get(key), str) and model
    }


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
                # tokenDetails accounts for every token and confirms inputTokens includes cacheReadTokens.
                usage["total_tokens"] = expected_total
    return usage


def _summarize_events_slice(
    events: list[dict[str, Any]], acp_resp: dict[str, Any] | None, *, followup: bool = False,
) -> dict[str, Any]:
    """Extract raw per-turn served models, token/cache usage, tool calls, and Python execution flag."""
    models: set[str] = set()
    record_models: set[str] = set()
    active = False
    complete = True
    route_complete = True
    closed = False
    unattributed_frames = 0
    turn_id = None
    frame_has_usage = False
    frame_has_model = False
    per_call_usage: list[dict[str, Any]] = []
    tool_call_count = 0
    python_executed = False

    for ev in events:
        etype = str(ev.get("type") or "")
        data = ev.get("data") if isinstance(ev.get("data"), dict) else {}

        if etype in ("assistant.turn_start", "assistant.usage", "assistant.turn_end"):
            ev_models = _event_models(data)
            models |= ev_models
        if etype == "assistant.turn_start":
            complete = complete and not active
            route_complete = route_complete and not active
            active = True
            turn_id = data.get("turnId")
            frame_has_usage = False
            frame_has_model = bool(ev_models)
        elif etype in ("assistant.usage", "assistant.turn_end"):
            event_turn_id = data.get("turnId")
            if (not active or (turn_id is not None and event_turn_id not in (None, turn_id))
                    or (followup and event_turn_id != turn_id)):
                complete = False
                if etype == "assistant.turn_end":
                    route_complete = False
                continue
            if etype == "assistant.usage" and followup and turn_id is None:
                complete = False
                continue
            frame_has_model = frame_has_model or bool(ev_models)
            if etype == "assistant.turn_end":
                complete = complete and frame_has_usage
                unattributed_frames += not frame_has_model
                active = False
                closed = True
                continue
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
            u_obj = data.get("usage")
            if isinstance(u_obj, dict):
                u_models = _event_models(u_obj)
                event_turn_id = data.get("turnId")
                if (
                    not active
                    or (event_turn_id is not None and event_turn_id != turn_id)
                    or (followup and turn_id is None)
                ):
                    record_models |= u_models
                    complete = False
                    continue
                models |= u_models
                frame_has_model = frame_has_model or bool(u_models)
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
    route_verified = route_complete and not active and (
        (closed and unattributed_frames == 0) or (not followup and bool(record_models))
    )
    result = (acp_resp or {}).get("result")
    response_usage = result.get("usage") if isinstance(result, dict) else None
    return {
        "served_models": sorted(models) if route_verified else [],
        "usage_event_count": len(per_call_usage),
        "per_call_usage": per_call_usage,
        "event_frames_complete": bool(complete and closed and not active and per_call_usage),
        "acp_response_usage": telemetry.normalize_usage_payload(
            response_usage if isinstance(response_usage, dict) else None
        ),
        "tool_call_count": tool_call_count,
        "python_executed": python_executed,
    }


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
) -> dict[str, Any]:
    """Reconcile Turn 1 and optional Turn 2 summaries into exact incremental session telemetry.

    Uses per-turn ``assistant.usage`` slices only when ACP checkpoints confirm their coverage.
    Otherwise reconciles ACP ``session/prompt`` payloads on one basis across the episode.
    """
    summaries = [turn1_summary, turn2_summary or {}]
    executed_flags = [True, turn2_executed]
    executed_summaries = summaries if turn2_executed else summaries[:1]
    receipt = telemetry.reconcile_session_usage(
        [s.get("acp_response_usage") for s in summaries],
        accounting_mode=accounting_mode,
        executed_flags=executed_flags,
    )
    receipt["usage_source"] = "acp_response_usage" if receipt["reconciliation_verified"] else "incomplete"
    if accounting_mode == "cumulative" or not all(s.get("event_frames_complete") for s in executed_summaries):
        return receipt

    calls_by_turn = [s["per_call_usage"] for s in executed_summaries]
    calls = [call for turn in calls_by_turn for call in turn]
    derived_calls = iter(telemetry._with_derived_counters(calls))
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
            field: totals[field] if turn[0][field] is not None else None
            for field in turn[0] if field != "call_index"
        })

    compare_as_cumulative = accounting_mode == "auto" and not receipt["non_monotonic_fallback"]
    checkpoints = [turn["raw_usage"] for turn in receipt["turns"]]
    derived_checkpoints = iter(telemetry._with_derived_counters([u for u in checkpoints if u is not None]))
    comparable = (
        "total_prompt_input_tokens", "cached_read_tokens", "cached_write_tokens",
        "output_tokens", "thought_tokens", "total_tokens",
    )
    running = dict.fromkeys(comparable, 0)
    for totals, checkpoint in zip(event_usage, checkpoints):
        assert totals is not None
        if checkpoint is None:
            return receipt
        observed = next(derived_checkpoints)
        if checkpoint["total_tokens"] is None and (
            observed["total_prompt_input_tokens"] is None or observed["output_tokens"] is None
        ):
            return receipt
        for field in comparable:
            expected = totals[field] + (running[field] if compare_as_cumulative else 0)
            running[field] = expected
            actual = checkpoint[field] if field == "total_tokens" else observed[field]
            if actual is not None and actual != expected:
                return receipt

    if not turn2_executed:
        reported_events.append(None)
        event_usage.append(None)
    receipt = telemetry._reconcile_usage(reported_events, event_usage, executed_flags, "per_turn")
    receipt["requested_usage_accounting_mode"] = accounting_mode
    receipt["usage_source"] = "events_slice" if receipt["reconciliation_verified"] else "incomplete"
    return receipt


def run_acp_episode(
    *,
    task_container: str,
    workdir: str,
    turn1_prompt: str,
    mode: str = DEFAULT_MODE,
    model: str = DEFAULT_MODEL,
    effort: str = DEFAULT_EFFORT,
    toolbox: str = DEFAULT_TOOLBOX,
    wall_clock_cap_s: float = DEFAULT_WALL_CLOCK_CAP_S,
    sub_deadline_cap_s: float = DEFAULT_SUB_DEADLINE_CAP_S,
    cancel_margin_s: float = DEFAULT_CANCEL_MARGIN_S,
    usage_accounting_mode: str = DEFAULT_USAGE_ACCOUNTING_MODE,
    gh_config_dir: str | None = None,
    out_receipt_path: Path | None = None,
) -> dict[str, Any]:
    """Run one complete single-session ACP episode (default-OFF Turn-2 control baseline)."""
    if mode not in VALID_MODES:
        raise ValueError(f"Unsupported mode: {mode!r} (expected one of {VALID_MODES})")
    if usage_accounting_mode not in telemetry.VALID_ACCOUNTING_MODES:
        raise ValueError(
            f"Unsupported usage_accounting_mode: {usage_accounting_mode!r} "
            f"(expected one of {telemetry.VALID_ACCOUNTING_MODES})"
        )
    verify_opt_in = mode != DEFAULT_MODE

    copilot_exe = find_copilot_exe()
    mcp_script = _resolve_helper_file("task_container_mcp_v5.py").resolve()
    readiness_path = _resolve_helper_file("readiness_check_v15a.py")
    token = get_personal_token(gh_config_dir)

    episode_t0 = time.monotonic()
    episode_started_epoch = time.time()
    t_end = episode_t0 + float(wall_clock_cap_s)

    boot_info = inject_container_helpers(
        toolbox,
        task_container,
        workdir,
        readiness_path=readiness_path,
        started_epoch=episode_started_epoch,
        budget_sec=float(wall_clock_cap_s),
    )
    host_backup = boot_info.pop("_host_backup", None)
    if not isinstance(host_backup, dict):
        host_backup = None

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

        cmd = [
            copilot_exe,
            "--acp",
            "--allow-all",
            "--model",
            model,
            "--reasoning-effort",
            effort,
            "--available-tools",
            "taskbox",
            "--allow-tool",
            "taskbox",
            "--disable-builtin-mcps",
            "--secret-env-vars",
            "COPILOT_GITHUB_TOKEN",
            "--no-ask-user",
            "--no-custom-instructions",
            "--no-auto-update",
            "--disallow-temp-dir",
            "--sync-session=off",
            "--additional-mcp-config",
            f"@{mcp_cfg_path}",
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
        turn1_elapsed_s = 0.0
        turn1_summary: dict[str, Any] = {}

        interlude_readiness: dict[str, Any] = {}
        interlude_manifest: dict[str, Any] = {}
        interlude_elapsed_ms = 0.0
        trigger_bool = False
        trigger_reason = "control_mode"
        gate_turns_used = 0
        snapshot_attempted = False
        snapshot_meta: dict[str, Any] | None = None

        turn2_executed = False
        turn2_session_id = ""
        turn2_resp: dict[str, Any] | None = None
        turn2_status = "skipped"
        turn2_cancel_lat: float | None = None
        turn2_elapsed_s = 0.0
        turn2_sub_deadline_s: int | None = None
        turn2_margin_at_cancel_s: float | None = None
        turn2_summary: dict[str, Any] = {}

        after_manifest: dict[str, Any] | None = None
        after_readiness: dict[str, Any] | None = None
        post_valid = True
        post_valid_reason = "not_applicable"
        rollback_applied = False
        rollback_attempted = False
        rollback_receipt: dict[str, Any] | None = None

        try:
            init_resp = client.request(
                "initialize",
                {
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
                },
                timeout_s=30.0,
            )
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

            events_after_t1 = _read_session_events(cop_home, session_id)
            turn1_summary = _summarize_events_slice(events_after_t1, turn1_resp)

            # Read-only host interlude (runs on both control and verify for matched telemetry)
            if turn1_status == "ok" and turn1_summary["served_models"] == [model]:
                inter_t0 = time.monotonic()
                if host_backup:
                    ensure_container_helpers(toolbox, task_container, workdir, host_backup)
                interlude_readiness = run_container_readiness(
                    toolbox,
                    task_container,
                    workdir,
                    tool_calls=int(turn1_summary.get("tool_call_count") or 0),
                )
                interlude_manifest = run_container_manifest(toolbox, task_container, workdir)
                interlude_elapsed_ms = round((time.monotonic() - inter_t0) * 1000.0, 2)

                if verify_opt_in:
                    trigger_bool, trigger_reason = wm.should_trigger_verification(
                        interlude_manifest,
                        t_end - time.monotonic(),
                        gate_turns_used,
                    )

                if trigger_bool:
                    if host_backup:
                        ensure_container_helpers(toolbox, task_container, workdir, host_backup)
                    snapshot_attempted = True
                    snapshot_meta = run_container_snapshot(toolbox, task_container, workdir)
                    if {item["relpath"] for item in snapshot_meta["snapshotted_outputs"]} != {
                        item["relpath"] for item in interlude_manifest["outputs"]
                    }:
                        raise RuntimeError("Pre-verification snapshot does not cover the interlude deliverables")
                    turn1_events = _read_session_events(cop_home, session_id)
                    turn1_summary = _summarize_events_slice(turn1_events, turn1_resp)
                    time_left = t_end - time.monotonic()
                    trigger_bool, trigger_reason = wm.should_trigger_verification(
                        interlude_manifest, time_left, gate_turns_used
                    )
                    if turn1_summary["served_models"] != [model]:
                        trigger_bool, trigger_reason = False, "turn1_model_unverified"
                if trigger_bool:
                    manifest_block = wm._format_manifest_section(interlude_manifest)
                    t2_start = time.monotonic()
                    time_left = t_end - t2_start
                    trigger_bool, trigger_reason = wm.should_trigger_verification(
                        interlude_manifest, time_left, gate_turns_used
                    )
                    remaining = min(sub_deadline_cap_s, time_left - cancel_margin_s)
                    if trigger_bool and remaining < 1:
                        trigger_bool, trigger_reason = False, "insufficient_verification_budget"
                if trigger_bool:
                    turn2_sub_deadline_s = int(remaining)
                    t2_prompt = wm.build_verification_prompt(manifest_block, turn2_sub_deadline_s)
                    turn2_executed = True
                    gate_turns_used += 1
                    turn2_session_id = session_id
                    post_valid, post_valid_reason = False, "post_validation_error"
                    turn2_status = "error"
                    try:
                        turn2_resp, turn2_status, turn2_cancel_lat = client.send_prompt(
                            session_id, t2_prompt, timeout_s=turn2_sub_deadline_s
                        )
                        turn2_elapsed_s = round(time.monotonic() - t2_start, 3)
                        if turn2_status == "cancelled":
                            turn2_margin_at_cancel_s = round(t_end - time.monotonic(), 3)
                        if client.close() is None:
                            post_valid_reason = "acp_shutdown_unconfirmed"
                        else:
                            events = _read_session_events(cop_home, session_id)
                            boundary = len(turn1_events)
                            if events[:boundary] != turn1_events:
                                turn1_summary = _summarize_events_slice([], turn1_resp)
                                events = []
                            turn2_summary = _summarize_events_slice(
                                events[boundary:], turn2_resp, followup=True
                            )
                            if turn2_status != "ok":
                                post_valid_reason = f"turn2_status_{turn2_status}"
                            elif turn2_summary["served_models"] != [model]:
                                post_valid_reason = "turn2_model_unverified"
                            else:
                                if host_backup:
                                    ensure_container_helpers(toolbox, task_container, workdir, host_backup)
                                total_tc = turn1_summary["tool_call_count"] + turn2_summary["tool_call_count"]
                                after_readiness = run_container_readiness(
                                    toolbox, task_container, workdir, tool_calls=total_tc
                                )
                                after_manifest = run_container_manifest(toolbox, task_container, workdir)
                                post_valid, reason = wm.validate_post_turn2(
                                    interlude_manifest, after_manifest, after_readiness,
                                    turn2_status=turn2_status,
                                )
                                post_valid_reason = reason.partition(":")[0]
                    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
                        post_valid_reason = "post_validation_error"
            elif verify_opt_in:
                trigger_reason = (
                    "turn1_model_unverified" if turn1_status == "ok" else f"turn1_status_{turn1_status}"
                )
        finally:
            acp_exit_code = client.close()
            try:
                if turn2_executed and not post_valid and acp_exit_code is not None:
                    rollback_attempted = True
                    try:
                        assert snapshot_meta is not None
                        if host_backup:
                            ensure_container_helpers(toolbox, task_container, workdir, host_backup)
                        rollback = run_container_rollback(
                            toolbox, task_container, workdir, expected_snapshot=snapshot_meta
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
                if (snapshot_meta is not None or snapshot_attempted) and host_backup:
                    try:
                        cleanup_container_snapshot(toolbox, task_container, workdir)
                    except (OSError, RuntimeError, subprocess.SubprocessError):
                        pass

        if not turn2_executed:
            turn1_summary = _summarize_events_slice(_read_session_events(cop_home, session_id), turn1_resp)
        episode_telemetry = build_episode_telemetry(
            turn1_summary,
            turn2_summary if turn2_executed else None,
            turn2_executed=turn2_executed,
            accounting_mode=usage_accounting_mode,
        )
        turn1_tel = episode_telemetry["turns"][0]
        turn2_tel = episode_telemetry["turns"][1]
        if turn1_summary:
            _apply_turn_delta_to_summary(turn1_summary, turn1_tel)
        if turn2_executed and turn2_summary:
            _apply_turn_delta_to_summary(turn2_summary, turn2_tel)

        all_served_models = sorted(
            set(turn1_summary.get("served_models") or [])
            | set(turn2_summary.get("served_models") or [])
        )
        t1_models = turn1_summary.get("served_models") or []
        t2_models = turn2_summary.get("served_models") or []
        chk2_ok = (t1_models == [model]) and (
            (not turn2_executed) or (t2_models == [model])
        )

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
                "elapsed_s": turn1_elapsed_s,
                "cancel_latency_s": turn1_cancel_lat,
                "stop_reason": _stop_reason(turn1_resp),
                "summary": turn1_summary,
                "telemetry": turn1_tel,
            },
            "interlude": {
                "host_roundtrip_ms": interlude_elapsed_ms,
                "manifest_elapsed_ms": interlude_manifest.get("elapsed_ms"),
                "manifest_budget_exceeded": interlude_manifest.get("budget_exceeded"),
                "manifest_inventory_complete": interlude_manifest.get("inventory_complete"),
                "manifest_counts": (
                    interlude_manifest["counts"] if interlude_manifest.get("inventory_complete") is True else None
                ),
                "readiness_passed": interlude_readiness.get("passed"),
                "readiness_wall_ms": (interlude_readiness.get("telemetry") or {}).get("check_wall_ms"),
                "trigger_fired": trigger_bool,
                "trigger_reason": trigger_reason,
                "gate_turns_used": gate_turns_used,
                "snapshot_outputs_count": len((snapshot_meta or {}).get("snapshotted_outputs") or []),
            },
            "turn2": {
                "executed": turn2_executed,
                "status": turn2_status,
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
                "after_readiness_passed": (after_readiness or {}).get("passed") if after_readiness else None,
            },
        }

        if out_receipt_path is not None:
            out_receipt_path.parent.mkdir(parents=True, exist_ok=True)
            out_receipt_path.write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")

        return receipt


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
    ap.add_argument("--prompt-file", required=True)
    ap.add_argument("--wall-clock-cap-s", type=float, default=DEFAULT_WALL_CLOCK_CAP_S)
    ap.add_argument("--sub-deadline-cap-s", type=float, default=DEFAULT_SUB_DEADLINE_CAP_S)
    ap.add_argument("--cancel-margin-s", type=float, default=DEFAULT_CANCEL_MARGIN_S)
    ap.add_argument(
        "--usage-accounting-mode",
        choices=telemetry.VALID_ACCOUNTING_MODES,
        default=DEFAULT_USAGE_ACCOUNTING_MODE,
    )
    ap.add_argument("--gh-config-dir", default=None)
    ap.add_argument("--out-receipt", default=None)
    return ap.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    prompt_text = Path(args.prompt_file).read_text(encoding="utf-8")
    receipt = run_acp_episode(
        task_container=args.task_container,
        workdir=args.workdir,
        turn1_prompt=prompt_text,
        mode=args.mode,
        model=args.model,
        effort=args.effort,
        toolbox=args.toolbox,
        wall_clock_cap_s=args.wall_clock_cap_s,
        sub_deadline_cap_s=args.sub_deadline_cap_s,
        cancel_margin_s=args.cancel_margin_s,
        usage_accounting_mode=args.usage_accounting_mode,
        gh_config_dir=args.gh_config_dir,
        out_receipt_path=Path(args.out_receipt) if args.out_receipt else None,
    )
    print(json.dumps({
        "session_id": receipt["session_id"],
        "mode": receipt["mode"],
        "usage_accounting_mode": receipt["usage_accounting_mode"],
        "served_models": receipt["served_models"],
        "served_model_verified_chk2": receipt["served_model_verified_chk2"],
        "turn1_status": receipt["turn1"]["status"],
        "turn2_executed": receipt["turn2"]["executed"],
        "turn2_status": receipt["turn2"]["status"],
        "added_token_cost_pct": receipt["telemetry"]["added_token_cost_pct"],
        "rollback_attempted": receipt["post_turn2"]["rollback_attempted"],
        "rollback_applied": receipt["post_turn2"]["rollback_applied"],
    }, indent=2))
    post = receipt["post_turn2"]
    ok = receipt["served_model_verified_chk2"] and receipt["turn1"]["status"] == "ok"
    return 0 if ok and (post["validated"] or post["rollback_applied"]) else 1


if __name__ == "__main__":
    raise SystemExit(main())
