"""Reads one finished official run and says whether the run itself worked.

This does not score anything and does not vouch for the score: `proof` does
that. Whatever went wrong is a named failure, never a zero.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

from tools.garage._common import GarageError, sha256_file, strict_json_load_file

from . import PipelineError
from .config import PROMPT_PATH, tree_sha256
from .package import is_unchanged
from .proof import COMPLETE, number, pointer, seal

# These have a cause every run shares, so nothing more is submitted. Any other
# failure belongs to one attempt and never cancels the rest of the batch.
HALTING = frozenset({"model_mismatch", "input_changed", "input_unconfirmed"})
ACCESS_MARKERS = (
    b"GatedRepoError", b"401 Client Error", b"403 Client Error", b"401 Unauthorized", b"403 Forbidden",
    b"PERMISSION_DENIED", b"UNAUTHENTICATED", b"invalid_api_key", b"AuthenticationError", b"PermissionDeniedError",
)


def trial_dirs(work: Path, pattern: str) -> list[Path]:
    """Trial folders in this run's own copy, with or without a result yet."""
    return sorted(p for p in work.glob(str(Path(pattern).parent)) if p.is_dir())


def _denied(launch: Path, results: list[Path]) -> bool:
    for path in (launch / "raw" / "stdout.log", launch / "raw" / "stderr.log"):
        if path.exists() and any(marker in path.read_bytes() for marker in ACCESS_MARKERS):
            return True
    for path in results:
        try:
            exception = strict_json_load_file(path).get("exception_info")
        except (OSError, GarageError, AttributeError, UnicodeDecodeError):
            continue
        if exception and any(marker in json.dumps(exception).encode() for marker in ACCESS_MARKERS):
            return True
    return False


def _artifacts_accepted(work: Path, request: dict[str, Any]) -> bool:
    try:
        return subprocess.run(
            request["artifact_check"], cwd=request["cwd"], env={**os.environ, **request["env"]},
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=900, check=False,
        ).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _used_input(result: Path, work: Path) -> Path | None:
    """The tasks folder that the official run recorded above this trial's own folder."""
    for parent in result.parent.parents:
        if parent == work:
            break
        try:
            used = strict_json_load_file(parent / "results.json").get("tasks_dir")
        except FileNotFoundError:
            continue
        except (OSError, GarageError, AttributeError, UnicodeDecodeError):
            break
        return Path(used) if isinstance(used, str) else None
    return None


def _outcome(launch: Path, prompt_sha256: str, request: dict[str, Any], finish: dict[str, Any]) -> dict[str, Any]:
    work = launch / "work"
    rules = request["grading"]
    results = sorted(work.glob(rules["result_glob"]))

    def failed(outcome: str) -> dict[str, Any]:
        if outcome not in HALTING and _denied(launch, results):
            outcome = "access_denied"
        return {"outcome": outcome}

    if finish["reason"]:
        return failed("timed_out" if finish["reason"] == "timeout" else "launch_failed")
    if finish["rc"] != 0:
        return failed("run_failed")
    try:
        packaged = sha256_file(work / "entry" / PROMPT_PATH)
    except OSError:
        packaged = None
    if packaged != prompt_sha256 or not is_unchanged(work / "entry", request["package_commit"]):
        return failed("package_changed")
    if not is_unchanged(work / "official", request["scorer_revision"]):
        return failed("scorer_changed")
    try:
        if tree_sha256(Path(rules["input_path"])) != rules["input_sha256"]:
            return failed("input_changed")
    except (OSError, PipelineError):
        return failed("input_changed")
    if len(results) != 1:
        return failed("no_result" if not results else "extra_results")
    if _used_input(results[0], work) != Path(rules["input_path"]).parent:
        return failed("input_unconfirmed")

    try:
        result = strict_json_load_file(results[0])
        digest = sha256_file(results[0])
    except (OSError, ValueError, GarageError):
        return failed("partial_result")
    if not isinstance(result, dict) or not isinstance(result.get("id"), str):
        return failed("partial_result")
    if result.get("exception_info") is not None:
        return failed("agent_failed")
    if str(result.get("task_name", "")).rsplit("/", 1)[-1] != rules["task"]:
        return failed("task_mismatch")
    if pointer(result, rules["served_models_pointer"]) != [rules["served_as"]]:
        return failed("model_mismatch")
    reward = number(pointer(result, "/verifier_result/rewards/reward"))
    if reward is None or not 0.0 <= reward <= 1.0:
        return failed("partial_result")
    if not _artifacts_accepted(work, request):
        return failed("artifacts_rejected")
    return {
        "outcome": COMPLETE, "reported_reward": reward,
        "official_trial_id": result["id"], "official_result_sha256": digest,
    }


def grade(
    state: Path, launch: Path, binding: dict[str, Any], request: dict[str, Any], finish: dict[str, Any]
) -> dict[str, Any]:
    """Keeps the official files first, whatever happened, then names the outcome.

    Returns IDs, digests and the reported reward only; never file contents.
    """
    trials = trial_dirs(launch / "work", request["grading"]["result_glob"])
    try:
        kept = seal(state, trials, binding)
    except OSError:
        kept = None
    return {**_outcome(launch, binding["prompt_sha256"], request, finish), "proof_sha256": kept}
