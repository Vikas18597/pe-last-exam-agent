"""Detached owner of one official run. It outlives the controller.

Order matters. The worker takes `alive.lock`, then creates `claim.json` exactly
once, and only then starts the official command. So a controller that finds no
claim can create it itself and know that this launch can never start.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import uuid
from pathlib import Path

from tools.garage._common import utc_now_iso

from .store import OsLock, create_exclusive, write_json

# The official runner gives its own clean-up up to 120 s after an interrupt and
# then removes what is left. Killing it sooner would leave containers behind.
TERM_GRACE_SEC = 180
ERRORS = "private-errors.log"
REPO_ROOT = Path(__file__).resolve().parents[2]


def start_detached(module: str, argument: Path, log: Path | None = None) -> subprocess.Popen[bytes]:
    """Starts one of our own modules so that it outlives this process.

    `log` gets what the module prints on purpose. Its errors go to a file next to
    it, because their text could quote a private file.
    """
    flags = 0
    if os.name == "nt":
        flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    errors = log.with_name(ERRORS) if log else os.devnull
    with open(log or os.devnull, "ab") as out, open(errors, "ab") as err:
        return subprocess.Popen(
            [sys.executable, "-m", module, str(argument)],
            cwd=REPO_ROOT, stdin=subprocess.DEVNULL, stdout=out, stderr=err,
            start_new_session=True, creationflags=flags,
        )


def _stop_tree(child: subprocess.Popen[bytes]) -> None:
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/T", "/F", "/PID", str(child.pid)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            check=False,
        )
        child.wait()
        return
    # Interrupt first: the official runner removes its own containers then.
    os.killpg(child.pid, signal.SIGINT)
    try:
        child.wait(TERM_GRACE_SEC)
    except subprocess.TimeoutExpired:
        os.killpg(child.pid, signal.SIGKILL)
        child.wait()


def main(launch_dir: Path) -> int:
    request = json.loads((launch_dir / "request.json").read_text(encoding="utf-8"))
    alive = OsLock(launch_dir / "alive.lock")
    if not alive.acquire(30):
        return 3
    claim = {"by": "worker", "pid": os.getpid(), "at": utc_now_iso()}
    if not create_exclusive(launch_dir / "claim.json", json.dumps(claim).encode()):
        return 3

    with (
        open(launch_dir / "raw" / "stdout.log", "wb") as out,
        open(launch_dir / "raw" / "stderr.log", "wb") as err,
    ):
        started_at = utc_now_iso()
        try:
            child = subprocess.Popen(
                request["command"],
                cwd=request["cwd"],
                env={**os.environ, **request["env"]},
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=err,
                start_new_session=True,
            )
        except OSError as exc:
            write_json(
                launch_dir / "exit.json",
                {"rc": None, "ended_at": utc_now_iso(), "reason": f"spawn_failed:{type(exc).__name__}"},
            )
            return 1
        write_json(
            launch_dir / "job.json",
            {
                "job_id": f"{request['attempt'][:12]}-{uuid.uuid4().hex[:12]}",
                "pid": child.pid,
                "started_at": started_at,
            },
        )
        reason = None
        try:
            child.wait(request["timeout_sec"])
        except subprocess.TimeoutExpired:
            reason = "timeout"
            _stop_tree(child)
    write_json(
        launch_dir / "exit.json",
        {"rc": child.returncode, "ended_at": utc_now_iso(), "reason": reason},
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(Path(sys.argv[1])))
