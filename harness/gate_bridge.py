"""Read-only `taskbridge.Session` adapter for the frozen Wave 11 `pre_exit_gate.py`.

Executes the untouched `harness/pre_exit_gate.py` strictly in-memory inside the
task container (zero files written to disk) and delegates all defect rules,
caps, and repair prompt formatting verbatim to `pre_exit_gate.run_pre_exit_gate`.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
from pathlib import Path
from typing import Any

from harness import VENDOR_DIR  # noqa: F401
from harness import pre_exit_gate
import taskbridge

PRE_EXIT_GATE_PATH = Path(__file__).resolve().parent / "pre_exit_gate.py"
PRE_EXIT_GATE_SHA256 = (
    "5df53d3958ecc6cf26c0940f35da91d2c672bf96b1f4a8fde0f3ad50d1e658a7"
)

_LOADER = (
    "import base64,io,sys;"
    "sys.stdin=io.StringIO("
    "base64.b64decode(sys.stdin.read().strip()).decode('utf-8'));"
    "exec(compile(base64.b64decode(sys.argv[1]),'pre_exit_gate.py','exec'))"
)


def verify_pre_exit_gate_hash() -> bytes:
    """Returns `pre_exit_gate.py` bytes after asserting the frozen Wave 11 SHA-256."""
    data = PRE_EXIT_GATE_PATH.read_bytes()
    actual = hashlib.sha256(data).hexdigest()
    if actual != PRE_EXIT_GATE_SHA256:
        raise RuntimeError(
            f"pre_exit_gate.py SHA-256 mismatch: {actual} != {PRE_EXIT_GATE_SHA256}"
        )
    return data


def _roots_for(workdir: str | None) -> tuple[str, ...]:
    roots = list(pre_exit_gate.DEFAULT_ROOTS)
    if workdir and workdir.startswith("/") and workdir not in ("/", *roots):
        roots.append(workdir)
    return tuple(roots)


def _extract_json(output: str) -> dict[str, Any]:
    text = output.strip()
    if not text:
        raise RuntimeError("pre_exit_gate returned empty output")
    try:
        parsed = json.loads(text)
    except ValueError:
        # Handle any shell startup noise preceding the final JSON line.
        last_line = text.splitlines()[-1].strip()
        parsed = json.loads(last_line)
    if not isinstance(parsed, dict):
        raise RuntimeError("pre_exit_gate output is not a JSON object")
    return parsed


class PreExitGateBridge:
    """Async read-only container bridge around frozen `harness/pre_exit_gate.py`."""

    def __init__(self, script_bytes: bytes | None = None):
        raw = verify_pre_exit_gate_hash() if script_bytes is None else script_bytes
        self._script_b64 = base64.b64encode(raw).decode("ascii")

    async def exec_readonly(
        self,
        session: Any,
        payload: dict[str, Any],
        timeout_sec: int = pre_exit_gate.GATE_TIMEOUT_S,
    ) -> dict[str, Any]:
        req_b64 = base64.b64encode(
            json.dumps(payload, separators=(",", ":")).encode("utf-8")
        ).decode("ascii")
        # Pass the script via argv[1] (~16 KB) and the JSON payload via quoted
        # stdin heredoc so large workspace snapshots never hit MAX_ARG_STRLEN.
        cmd = (
            "PY=$(command -v python3 || command -v python) && "
            f'"$PY" -I -c "{_LOADER}" \'{self._script_b64}\' '
            f"<<'__PLE_GATE_REQ__'\n{req_b64}\n__PLE_GATE_REQ__"
        )
        res = await session.exec(cmd, timeout_sec=timeout_sec)
        if res.get("timed_out"):
            raise TimeoutError(f"pre_exit_gate timed out after {timeout_sec}s")
        if res.get("truncated"):
            raise RuntimeError("pre_exit_gate output was truncated")
        if res.get("exit_code") != 0:
            raise RuntimeError(
                f"pre_exit_gate exited with status {res.get('exit_code')}"
            )
        return _extract_json(str(res.get("output", "")))

    async def snapshot(self, session: Any) -> dict[str, Any] | None:
        """Captures the initial read-only workspace snapshot before Turn 1."""
        roots = _roots_for(getattr(session, "workdir", None))
        try:
            return await self.exec_readonly(
                session,
                {"action": "snapshot", "roots": list(roots)},
                timeout_sec=pre_exit_gate.GATE_TIMEOUT_S,
            )
        except (taskbridge.Cancelled, asyncio.CancelledError):
            raise
        except Exception as exc:  # pylint: disable=broad-exception-caught
            await session.log(
                f"pre_exit_gate snapshot failed open ({type(exc).__name__})"
            )
            return None

    async def inspect(
        self,
        session: Any,
        input_snapshot: dict[str, Any] | None,
        final_reply: str,
        *,
        gate_turns_used: int,
    ) -> tuple[bool, list[str], str | None, dict[str, Any]]:
        """Runs frozen `pre_exit_gate.run_pre_exit_gate` over `session.exec`."""
        if input_snapshot is None:
            return True, [], None, {"skipped": "snapshot_unavailable"}
        roots = _roots_for(getattr(session, "workdir", None))
        if gate_turns_used >= pre_exit_gate.MAX_GATE_TURNS:
            return pre_exit_gate.run_pre_exit_gate(
                lambda _p, _t: {},
                input_snapshot,
                final_reply,
                gate_turns_used,
                roots=roots,
            )

        payload = {
            "action": "inspect",
            "roots": list(roots),
            "input_snapshot": input_snapshot,
            "final_reply": final_reply,
        }
        error: Exception | None = None
        result: dict[str, Any] = {}
        try:
            result = await self.exec_readonly(
                session, payload, timeout_sec=pre_exit_gate.GATE_TIMEOUT_S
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
