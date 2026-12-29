"""Keeps the official files of a finished run and proves its score from them.

A run that worked is not yet a proven score. `seal` copies what the grader
wrote before anything is cleaned up. `check` then rebuilds the score from every
graded item in that copy with the official rule, `0.4 p + 0.6 G O'` per item,
and says exactly what is missing when it cannot. A total never proves itself.
"""

from __future__ import annotations

import math
import os
import shutil
from pathlib import Path
from typing import Any

from tools.garage._common import (
    GarageError,
    canonical_sha256,
    fsync_dir_best_effort,
    sha256_file,
    strict_json_load_file,
)
from tools.garage.failure_miner import CHK6_TOLERANCE, verify_chk6_score

from .components import NO_FORFEITS, Unproven as _Unproven, complete, tally
from .store import when_free, write_json

COMPLETE = "complete"
VERIFIED = "verified"
RULE_WEIGHTS = [0.40, 0.0, 0.60]
# The names CHK-6 lists. Any other number next to the score has no documented
# meaning here, so it is counted, kept with the files and never used.
DOCUMENTED = frozenset({
    "reward", "valid", "feasible_all_scenarios", "mean_p", "hard_pass_rate", "mean_objective",
    "register_recall", "register_hard_recall", "Numerical_Score", "Deterministic_Rubric_Score",
})
AGAIN = "then run the same command again; it rechecks the kept files and starts no new run"
NEXT_STEP = {
    "run_not_complete": "see the outcome of this attempt; there is no finished run to check",
    "evidence_changed": "restore state/evidence/<attempt>.json from a backup, " + AGAIN,
    "evidence_not_saved": "make space for, or access to, the state folder and the run's files, " + AGAIN,
    "proof_missing": "restore state/proof/<attempt>/ from a backup, " + AGAIN,
    "proof_changed": "restore state/proof/<attempt>/ from a backup, " + AGAIN,
    "proof_of_another_run": "restore the right state/proof/<attempt>/ folder, " + AGAIN,
    "unsupported_rule": "this task has no documented per-item rule, so its score stays unverified",
    "components_missing": "check that scorer.score_map names the file and fields where this grader saves each item, "
    + AGAIN + ". If the grader did not save them, the score stays unverified",
    "components_malformed": "compare scorer.score_map with the kept grader files (items must "
    "point at a list, or with `checks` at an object keyed by item ID), " + AGAIN,
    "forfeit_rule_unknown": "read in the official rules whether a hard check that was met but forfeited fails the "
    "gate, set scorer.score_map.expected.forfeits_fail_gate, " + AGAIN,
    "score_mismatch": "do not use this score; find out which rule or values the grader used, correct "
    "scorer.score_map if it was wrong, " + AGAIN,
    "records_disagree": "do not use this score; the official files contradict each other",
}
# Every later run would hit these too, so nothing more is submitted.
HALTING = frozenset({"evidence_not_saved", "score_mismatch", "records_disagree"})
# While no score at all can be read, the score map is probably wrong, and more runs
# would be spent before anyone noticed. A run whose solver failed or left nothing
# usable says nothing about the map, so the controller does not count it here.
UNREADABLE = frozenset({"components_missing", "components_malformed", "forfeit_rule_unknown"})


def number(value: Any) -> float | None:
    try:
        return float(value) if type(value) in (int, float) and math.isfinite(value) else None
    except OverflowError:
        return None


def pointer(value: Any, path: str) -> Any:
    """The value at a JSON pointer, or None when there is nothing there."""
    for part in path.split("/")[1:]:
        part = part.replace("~1", "/").replace("~0", "~")
        if isinstance(value, list) and part.isascii() and part.isdigit() and int(part) < len(value):
            value = value[int(part)]
        elif isinstance(value, dict) and part in value:
            value = value[part]
        else:
            return None
    return value


# Keeping the files


def folder(state: Path, attempt: str, launch: int) -> Path:
    return state / "proof" / attempt / str(launch)


def _copy(source: Path, target: Path) -> dict[str, Any]:
    target.parent.mkdir(parents=True, exist_ok=True)
    with open(source, "rb") as src, open(target, "wb") as dst:
        shutil.copyfileobj(src, dst)
        dst.flush()
        os.fsync(dst.fileno())
    return {"sha256": sha256_file(target), "bytes": target.stat().st_size}


def _grader_files(trial: Path) -> tuple[list[Path], int]:
    """Regular files only. A link could point at anything on this computer."""
    found = [trial / "result.json"] if (trial / "result.json").exists() else []
    verifier = trial / "verifier"
    links = int(verifier.is_symlink())
    if not links:
        def stop(error: OSError) -> None:
            raise error

        for root, folders, names in os.walk(verifier, onerror=stop) if verifier.exists() else ():
            found += [Path(root) / name for name in names]
            links += sum((Path(root) / name).is_symlink() for name in folders)
    files = sorted(p for p in found if p.is_file() and not p.is_symlink())
    return files, links + len(found) - len(files)


def seal(state: Path, trials: list[Path], binding: dict[str, Any]) -> str:
    """Saves the official files with whose they are. Returns the manifest digest.

    The folder appears in one step, so an interruption leaves all of it or
    nothing. An existing folder is never written again.
    """
    target = folder(state, binding["id"], binding["launches"])
    if not target.exists():
        stage = target.with_name(f"{target.name}.partial")
        if stage.exists():
            shutil.rmtree(stage)
        (state / "proof").mkdir(mode=0o700, parents=True, exist_ok=True)
        stage.mkdir(mode=0o700, parents=True)
        files, skipped = {}, 0
        for trial in trials:
            kept, links = _grader_files(trial)
            skipped += links
            for source in kept:
                name = f"{trial.name}/{source.relative_to(trial).as_posix()}"
                files[name] = _copy(source, stage / "files" / name)
        write_json(stage / "manifest.json", {**binding, "files": files, "skipped_non_files": skipped})
        for path in (*stage.rglob("*"), stage):
            if path.is_dir():
                fsync_dir_best_effort(path)
        when_free(lambda: os.rename(stage, target))
        fsync_dir_best_effort(target.parent)
    return sha256_file(target / "manifest.json")


# Proving the score


def _kept_trial(state: Path, evidence: dict[str, Any]) -> tuple[Path, dict[str, Any]]:
    """The kept folder of this exact run, once every byte in it is accounted for."""
    root = folder(state, evidence["id"], evidence["launches"])
    try:
        if sha256_file(root / "manifest.json") != evidence["proof_sha256"]:
            raise _Unproven("proof_changed")
        manifest = strict_json_load_file(root / "manifest.json")
        for name, saved in manifest["files"].items():
            if sha256_file(root / "files" / name) != saved["sha256"]:
                raise _Unproven("proof_changed")
        kept = {p.relative_to(root / "files").as_posix() for p in (root / "files").rglob("*") if not p.is_dir()}
        if kept != set(manifest["files"]):
            raise _Unproven("proof_changed")
    except OSError:
        raise _Unproven("proof_missing") from None
    same = all(manifest[key] == evidence[key] for key in ("id", "launches", "prompt_sha256", "job_id", "package_commit"))
    if not same or canonical_sha256(manifest["run_identity"]) != evidence["run_identity_sha256"]:
        raise _Unproven("proof_of_another_run")
    results = [name for name in manifest["files"] if name.count("/") == 1 and name.endswith("/result.json")]
    if len(results) != 1:
        raise _Unproven("proof_missing")
    return (root / "files" / results[0]).parent, manifest


def _read(path: Path) -> Any:
    try:
        return strict_json_load_file(path)
    except FileNotFoundError:
        return None
    except (OSError, GarageError, UnicodeDecodeError):
        raise _Unproven("components_malformed") from None


def _count(checks: Any) -> tuple[int, int]:
    """Constraints met and constraints, counted from one yes or no per named check."""
    if checks is None or checks == {}:
        raise _Unproven("components_missing")
    if not isinstance(checks, dict) or any(type(met) is not bool for met in checks.values()):
        raise _Unproven("components_malformed")
    return sum(checks.values()), len(checks)


def _item(item: Any, where: dict[str, Any], expected: dict[str, bool] | None = None) -> tuple[int, int, bool, float]:
    """Constraints met, constraints, hard gate and O' of one graded item."""
    own_gate = None
    if expected is not None:
        rule = where["expected"]["forfeits_fail_gate"]
        if where["registered"] == where["checks"]:
            raise _Unproven("components_malformed")
        kept = dict.fromkeys(expected, True) if rule == NO_FORFEITS else pointer(item, where["registered"])
        met, total, own_gate = tally(expected, pointer(item, where["checks"]), kept, rule)
    elif "checks" in where:
        met, total = _count(pointer(item, where["checks"]))
    else:
        met, total = pointer(item, where["met"]), pointer(item, where["total"])
    gate = own_gate if where["gate"] is None else pointer(item, where["gate"])
    if met is None or total is None or gate is None:
        raise _Unproven("components_missing")
    if type(met) is not int or type(total) is not int or not 0 <= met <= total or total == 0 or gate not in (0, 1):
        raise _Unproven("components_malformed")
    if own_gate is not None and gate != own_gate:
        raise _Unproven("records_disagree")
    if not gate:
        return met, total, False, 0.0  # the rule gives no design credit, whatever O is
    found = [pointer(item, where["objective"])]
    found.append(0 if where["naive_objective"] is None else pointer(item, where["naive_objective"]))
    if None in found:
        raise _Unproven("components_missing")
    objective, naive = map(number, found)
    if objective is None or naive is None or naive >= 1:
        raise _Unproven("components_malformed")
    return met, total, True, min(1.0, max(0.0, (objective - naive) / (1 - naive)))


def rebuild(trial: Path, weights: list[float], where: dict[str, Any]) -> dict[str, Any]:
    """Rebuilds the official reward from its items, or raises with the reason."""
    if weights != RULE_WEIGHTS:
        raise _Unproven("unsupported_rule")
    reward = number(pointer(_read(trial / "result.json"), "/verifier_result/rewards/reward"))
    if reward is None:
        raise _Unproven("components_malformed")
    rows = pointer(_read(trial / where["file"]), where["items"])
    # The map says which layout this grader uses. It is never guessed from the file.
    by_id = "checks" in where
    if rows is None or rows == [] or (by_id and rows == {}):
        raise _Unproven("components_missing")
    if not isinstance(rows, dict if by_id else list):
        raise _Unproven("components_malformed")
    if "expected" in where:
        plans = where["expected"]["items"]
        complete(plans, rows)
        items = [_item(rows[name], where, checks) for name, checks in plans.items()]
    else:
        items = [_item(row, where) for row in (rows.values() if by_id else rows)]
    mean_p = math.fsum(met / total for met, total, _, _ in items) / len(items)
    design = math.fsum(o for *_, o in items) / len(items)

    # These hold totals, so they can contradict the items but never replace them.
    totals = _read(trial / "verifier" / "metrics.json")
    totals = totals if isinstance(totals, dict) else {}
    valid = number(totals.get("valid", 1))
    if valid is None or ("expected" in where and valid not in (0, 1)):
        raise _Unproven("components_malformed")
    same, difference = verify_chk6_score(
        official_reward=reward, valid=valid, mean_p=mean_p, mean_objective=design, weights=weights
    )
    if not same:
        raise _Unproven("score_mismatch")
    copies = [(totals[key], value) for key, value in (("mean_p", mean_p), ("mean_objective", design)) if key in totals]
    if (trial / "verifier" / "reward.txt").exists():
        try:
            copies.append((float((trial / "verifier" / "reward.txt").read_text(encoding="utf-8")), reward))
        except (OSError, ValueError):
            raise _Unproven("components_malformed") from None
    for saved, value in copies:
        saved = number(saved)
        if saved is None or abs(saved - value) > CHK6_TOLERANCE:
            raise _Unproven("records_disagree")
    return {
        "score": reward,
        "difference": difference,
        "components": {
            "items": len(items), "valid": valid, "mean_p": mean_p, "mean_objective": design,
            "constraints_lost": sum(total - met for met, total, _, _ in items),
            "hard_gates_failed": sum(not gate for _, _, gate, _ in items),
        },
    }


def unexplained(trial: Path) -> int:
    """How many numbers sit next to the score without a documented meaning."""
    try:
        groups = [
            pointer(strict_json_load_file(trial / "result.json"), "/verifier_result/rewards"),
            strict_json_load_file(trial / "verifier" / "metrics.json")
            if (trial / "verifier" / "metrics.json").exists() else None,
        ]
    except (OSError, GarageError, UnicodeDecodeError):
        return 0
    names = {name for group in groups if isinstance(group, dict) for name, v in group.items() if number(v) is not None}
    return len(names - DOCUMENTED)


def unverified(reason: str, **more: Any) -> dict[str, Any]:
    return {"status": "unverified", "reason": reason, "next_step": NEXT_STEP[reason], **more}


def check(state: Path, evidence: dict[str, Any], where: dict[str, Any]) -> dict[str, Any]:
    """Says whether the kept files of one attempt prove its score, and why not."""
    if evidence["outcome"] != COMPLETE:
        return unverified("run_not_complete")
    if not evidence.get("proof_sha256"):
        return unverified("evidence_not_saved")
    more: dict[str, Any] = {}
    try:
        trial, manifest = _kept_trial(state, evidence)
        extra = unexplained(trial)
        if extra:
            more = {"unexplained_values": extra}
        proven = rebuild(trial, manifest["run_identity"]["task"]["score_weights"], where)
    except _Unproven as exc:
        return unverified(str(exc), **more)
    return {"status": VERIFIED, **proven, **more}
