"""Proves every saved score again, from the kept files alone.

It needs only the state folder: not the working copies, the official checkout, an
approval or a network. Each run is held against the list the ledger bound to it at
launch, never against the config. It changes no result.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from tools.garage._common import GarageError, sha256_file

from . import PipelineError, proof
from .config import _load_json
from .store import Ledger, OsLock, read_json


def _attempt(state: Path, row: dict[str, Any]) -> dict[str, Any]:
    path = state / "evidence" / f"{row['id']}.json"
    try:
        evidence = read_json(path) if sha256_file(path) == row["evidence_sha256"] else None
    except (OSError, GarageError):
        evidence = None
    bound = row.get("contract_sha256")
    if not evidence:
        found = proof.unverified("evidence_changed")
    elif not bound and row["outcome"] == proof.COMPLETE:
        found = proof.never_bound(row["score_check"])
    else:
        found = proof.check(state, evidence, bound)
    task = read_json(proof.folder(state, row["id"], row["launches"]) / "manifest.json") if "score" in found else None
    identity = task["run_identity"] if task else {}
    return {
        "attempt": row["id"],
        "arm": row["arm"],
        "prompt_sha256": row["prompt_sha256"],
        "job_id": row.get("job_id"),
        "model": identity.get("model", {}).get("served_as"),
        "scorer_revision": identity.get("scorer", {}).get("revision"),
        "outcome": row["outcome"],
        # The components stay in the private ledger, not on a screen or in a log.
        "score_check": {key: value for key, value in found.items() if key != "components"},
        "same_as_recorded": found == row["score_check"] if bound else None,
    }


def audit(config_path: Path) -> tuple[int, dict[str, Any] | list[str]]:
    problems: list[str] = []
    raw = _load_json(config_path, "config", problems)
    if problems:
        return 2, problems
    try:
        state = (config_path.resolve().parent / raw["state_dir"]).resolve()
    except (KeyError, TypeError):
        return 2, ["config: state_dir is needed"]
    if not (state / "ledger.jsonl").is_file():
        problems.append("state_dir: holds no ledger")
    if problems:
        return 2, problems
    lock = OsLock(state / "controller.lock")
    if not lock.try_acquire():
        return 2, ["state_dir: a batch is still running; audit it when it has finished"]
    try:
        ledger = Ledger(state / "ledger.jsonl")
        rows = [_attempt(state, row) for row in ledger.attempts.values() if row["state"] == "finished"]
        open_runs = sum(row["state"] != "finished" for row in ledger.attempts.values())
    except PipelineError as exc:
        return 2, [f"state_dir: {exc.code}"]
    except (GarageError, OSError):
        return 2, ["state_dir: not readable"]
    finally:
        lock.release()
    verified = sum(row["score_check"]["status"] == proof.VERIFIED for row in rows)
    report = {"attempts": rows, "scores_verified": verified, "finished": len(rows), "not_finished": open_runs}
    return (0 if rows and verified == len(rows) and not open_runs else 1), report
