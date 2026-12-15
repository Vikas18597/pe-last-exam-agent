"""Read-only task-container view for the frozen gate, evaluated in server memory."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
from pathlib import Path
import posixpath
import shlex
from types import SimpleNamespace
from typing import Any
import zipfile

from harness import VENDOR_DIR  # noqa: F401
from harness import pre_exit_gate
import protocol
import taskbridge

PRE_EXIT_GATE_PATH = Path(__file__).resolve().parent / "pre_exit_gate.py"
PRE_EXIT_GATE_SHA256 = (
    "5df53d3958ecc6cf26c0940f35da91d2c672bf96b1f4a8fde0f3ad50d1e658a7"
)
RELAY_MAX_ARG_BYTES = 100_000

_PROBE = """
import json, os, stat, sys
req = json.loads(sys.argv[1])
out = {"walked": [], "files": {}}
def fail(exc):
    raise exc
def record(fp):
    try:
        st = os.stat(fp)
    except FileNotFoundError:
        if fp in req["cited"]:
            return
        raise
    out["files"][fp] = [
        st.st_size, st.st_mtime_ns, os.path.realpath(fp),
        stat.S_ISREG(st.st_mode),
    ]
    if len(json.dumps(out).encode("utf-8")) >= req["limit"]:
        raise RuntimeError("workspace metadata exceeds output limit")
for root in req["roots"]:
    try:
        root_st = os.stat(root)
    except FileNotFoundError:
        continue
    if not stat.S_ISDIR(root_st.st_mode):
        continue
    for dp, dns, fns in os.walk(root, onerror=fail):
        dns[:] = [d for d in dns if d not in req["prune"] and not d.startswith(".")]
        for fn in sorted(fns):
            if not fn.startswith("."):
                fp = os.path.join(dp, fn)
                out["walked"].append(fp)
                record(fp)
for fp in req["cited"]:
    if fp not in out["files"]:
        record(fp)
print(json.dumps(out))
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
        last_line = text.splitlines()[-1].strip()
        parsed = json.loads(last_line)
    if not isinstance(parsed, dict):
        raise RuntimeError("pre_exit_gate output is not a JSON object")
    return parsed


class PreExitGateBridge:
    """Runs untouched gate rules over an isolated, in-memory container view."""

    def __init__(self, script_bytes: bytes | None = None):
        raw = verify_pre_exit_gate_hash() if script_bytes is None else script_bytes
        self._gate_code = compile(raw, "pre_exit_gate.py", "exec")

    async def exec_readonly(
        self,
        session: Any,
        payload: dict[str, Any],
        timeout_sec: int = pre_exit_gate.GATE_TIMEOUT_S,
    ) -> dict[str, Any]:
        cited = sorted({
            match.group(1).rstrip(".")
            for match in pre_exit_gate.CITED_RE.finditer(payload.get("final_reply", ""))
            if not pre_exit_gate._is_scratch(match.group(1).rstrip("."))
            and "/.../" not in match.group(1)
        })
        request = {
            "roots": payload["roots"],
            "cited": cited,
            "prune": sorted(pre_exit_gate.PRUNE_DIRS),
            "limit": protocol.MAX_OUTPUT_BYTES,
        }
        cmd = (
            "PY=$(command -v python3 || command -v python) && "
            f'"$PY" -I -B -c {shlex.quote(_PROBE)} '
            f"{shlex.quote(json.dumps(request))}"
        )
        if len(shlex.quote(cmd).encode("utf-8")) >= RELAY_MAX_ARG_BYTES // 2:
            raise RuntimeError("pre_exit_gate probe exceeds relay argument limit")
        async with asyncio.timeout(timeout_sec):
            res = await session.exec(cmd, timeout_sec=timeout_sec)
            if res.get("timed_out"):
                raise TimeoutError(f"pre_exit_gate timed out after {timeout_sec}s")
            if res.get("truncated"):
                raise RuntimeError("pre_exit_gate output was truncated")
            if res.get("exit_code") != 0:
                raise RuntimeError(
                    f"pre_exit_gate exited with status {res.get('exit_code')}"
                )
            view = _extract_json(str(res.get("output", "")))
            walked, files = view["walked"], view["files"]
            if (
                not isinstance(walked, list)
                or not isinstance(files, dict)
                or any(not isinstance(fp, str) or fp not in files for fp in walked)
                or any(
                    not isinstance(fp, str)
                    or not isinstance(info, list)
                    or len(info) != 4
                    or type(info[0]) is not int
                    or info[0] < 0
                    or type(info[1]) is not int
                    or not isinstance(info[2], str)
                    or not isinstance(info[3], bool)
                    for fp, info in files.items()
                )
            ):
                raise RuntimeError("pre_exit_gate workspace metadata is incomplete")

            contents: dict[str, bytes] = {}
            previous = payload.get("input_snapshot", {}).get("files", {})
            snapshot = payload["action"] == "snapshot"
            for fp in dict.fromkeys([*walked, *cited]):
                info = files.get(fp)
                if info is None or not info[3] or info[0] == 0:
                    continue
                ext = posixpath.splitext(fp)[1].lower()
                if snapshot:
                    if (
                        ext not in (".json", ".csv", ".tsv")
                        or info[0] > pre_exit_gate.MAX_TMPL_BYTES
                    ):
                        continue
                elif (
                    pre_exit_gate._is_scratch(fp)
                    or ext not in (".json", ".csv", ".tsv", ".zip")
                    or (info[2] in previous and previous[info[2]][:2] == info[:2])
                ):
                    continue
                raw = await session.read_file(fp)
                if len(raw) != info[0]:
                    raise RuntimeError("pre_exit_gate file changed during read")
                contents[fp] = raw

        gate: dict[str, Any] = {"__name__": "pre_exit_gate_memory"}
        exec(self._gate_code, gate)
        paths = SimpleNamespace(**vars(posixpath))
        paths.realpath = lambda fp: files[fp][2]
        paths.isfile = lambda fp: fp in files and files[fp][3]
        gate["os"] = SimpleNamespace(
            path=paths,
            stat=lambda fp: SimpleNamespace(
                st_size=files[fp][0], st_mtime_ns=files[fp][1]
            ),
        )
        gate["_walk"] = lambda _roots: iter(walked)
        gate["Path"] = lambda fp: SimpleNamespace(read_bytes=lambda: contents[fp])
        gate["zipfile"] = SimpleNamespace(
            ZipFile=lambda fp, mode: zipfile.ZipFile(io.BytesIO(contents[fp]), mode)
        )
        if snapshot:
            return gate["snapshot_workspace"](payload["roots"])
        return gate["inspect_workspace"](
            payload["roots"], payload["input_snapshot"], payload["final_reply"]
        )

    async def snapshot(self, session: Any) -> dict[str, Any] | None:
        """Captures the initial read-only workspace snapshot before Turn 1."""
        roots = _roots_for(getattr(session, "workdir", None))
        try:
            return await self.exec_readonly(
                session,
                {"action": "snapshot", "roots": list(roots)},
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
        """Runs frozen gate comparison and repair formatting in server memory."""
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
