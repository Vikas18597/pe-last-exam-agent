"""Reads one finished official run and decides whether its score can be trusted.

This does not score anything. It takes the official reward and checks that the
official files around it agree. Whatever cannot be proven is a named failure,
never a zero.
"""

from __future__ import annotations

import json
import math
import os
import subprocess
from pathlib import Path
from typing import Any

from tools.garage._common import GarageError, sha256_file, strict_json_load_file
from tools.garage.failure_miner import verify_chk6_score

from . import PipelineError
from .config import tree_sha256
from .package import is_unchanged

COMPLETE = "complete"
# These have a cause every run shares, so nothing more is submitted. Any other
# failure belongs to one attempt and never cancels the rest of the batch.
HALTING = frozenset({"model_mismatch", "score_mismatch", "input_changed"})
ACCESS_MARKERS = (
    b"GatedRepoError", b"401 Client Error", b"403 Client Error", b"401 Unauthorized", b"403 Forbidden",
    b"PERMISSION_DENIED", b"UNAUTHENTICATED", b"invalid_api_key", b"AuthenticationError", b"PermissionDeniedError",
)


def trial_dirs(work: Path, pattern: str) -> list[Path]:
    """Trial folders in this run's own copy, with or without a result yet."""
    return sorted(p for p in work.glob(str(Path(pattern).parent)) if p.is_dir())


def _pointer(value: Any, pointer: str) -> Any:
    for part in pointer.strip("/").split("/"):
        if not isinstance(value, dict) or part not in value:
            return None
        value = value[part]
    return value


def _number(value: Any) -> float | None:
    return float(value) if type(value) in (int, float) and math.isfinite(value) else None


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


def _metrics(raw: Any, weights: list[float]) -> dict[str, float] | None:
    if not isinstance(raw, dict):
        return None
    if weights == [1.0, 0.0, 0.0]:
        score = _number(raw.get("Deterministic_Rubric_Score", raw.get("mean_p")))
        return None if score is None else {"valid": 1.0, "mean_p": score, "hard_pass_rate": 0.0, "mean_objective": 0.0}
    values = {key: _number(raw.get(key)) for key in ("valid", "mean_p", "mean_objective")}
    if any(value is None for value in values.values()):
        return None
    return {**values, "hard_pass_rate": _number(raw.get("hard_pass_rate")) or 0.0}  # type: ignore[dict-item]


def _artifacts_accepted(work: Path, request: dict[str, Any]) -> bool:
    try:
        return subprocess.run(
            request["artifact_check"], cwd=request["cwd"], env={**os.environ, **request["env"]},
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=900, check=False,
        ).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def grade(launch: Path, request: dict[str, Any], finish: dict[str, Any]) -> dict[str, Any]:
    """Returns the outcome with scores, IDs and digests only; never file contents."""
    work = launch / "work"
    rules = request["grading"]
    results = sorted(work.glob(rules["result_glob"]))

    def failed(outcome: str) -> dict[str, Any]:
        if outcome not in HALTING and _denied(launch, results):
            outcome = "access_denied"
        return {"outcome": outcome, "score": None}

    if finish["reason"]:
        return failed("timed_out" if finish["reason"] == "timeout" else "launch_failed")
    if finish["rc"] != 0:
        return failed("run_failed")
    if not is_unchanged(work / "entry", request["package_commit"]):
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

    files = {
        "result": results[0],
        "reward": results[0].parent / "verifier" / "reward.txt",
        "metrics": results[0].parent / "verifier" / "metrics.json",
    }
    try:
        result = strict_json_load_file(files["result"])
        reward_file = float(files["reward"].read_text(encoding="utf-8"))
        metrics = _metrics(strict_json_load_file(files["metrics"]), rules["score_weights"])
        digests = {name: sha256_file(path) for name, path in files.items()}
    except (OSError, ValueError, GarageError):
        return failed("partial_result")
    if not isinstance(result, dict) or not isinstance(result.get("id"), str) or metrics is None:
        return failed("partial_result")
    if result.get("exception_info") is not None:
        return failed("agent_failed")
    if str(result.get("task_name", "")).rsplit("/", 1)[-1] != rules["task"]:
        return failed("task_mismatch")
    if _pointer(result, rules["served_models_pointer"]) != [rules["served_as"]]:
        return failed("model_mismatch")
    reward = _number(_pointer(result, "/verifier_result/rewards/reward"))
    if reward is None or not 0.0 <= reward <= 1.0:
        return failed("partial_result")
    consistent, _ = verify_chk6_score(official_reward=reward, weights=rules["score_weights"], **metrics)
    if not consistent or abs(reward - reward_file) > 1e-6:
        return failed("score_mismatch")
    if not _artifacts_accepted(work, request):
        return failed("artifacts_rejected")
    return {
        "outcome": COMPLETE, "score": reward, "metrics": metrics,
        "official_trial_id": result["id"], "official_files_sha256": digests,
    }
