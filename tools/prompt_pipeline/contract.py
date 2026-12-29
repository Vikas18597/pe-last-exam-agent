"""Fixes, before a run starts, what its score will later be held against.

A contract joins the task, its exact input, the scorer, the scoring rule and the
list of expected checks. `keep` saves it in the state folder and the ledger
records its digest in the same event that reserves the run. Afterwards the
score is only ever checked against that saved contract, never against the
config, so a list that was made or changed later proves nothing.

The digest is not part of an attempt's ID. Otherwise a changed list would give a
prompt that already ran a new ID, and it would run again.

A contract holds private names. Nothing here prints them or puts them in a reason.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from tools.garage._common import GarageError, canonical_sha256, sha256_file

from .components import Unproven
from .store import read_json, write_json

NOT_SAVED = "list_not_saved"


def build(raw: dict[str, Any]) -> dict[str, Any]:
    """The contract of a config whose shape was already checked."""
    return {
        "task": raw["task"]["id"],
        "score_weights": raw["task"]["score_weights"],
        "input_sha256": raw["input"]["sha256"],
        "scorer_revision": raw["scorer"]["revision"],
        "score_map": raw["scorer"]["score_map"],
    }


def digest(contract: dict[str, Any]) -> str:
    return canonical_sha256(contract)


def problems(raw: dict[str, Any], task_folder: Path) -> list[str]:
    """Why this list cannot vouch for this task. Never says which name is wrong."""
    where = "scorer.score_map"
    score_map, found = raw["scorer"]["score_map"], []
    source = score_map["expected"]["source"]
    if source["input_sha256"] != raw["input"]["sha256"]:
        found.append(f"{where}.expected.source.input_sha256: the list was made for another input")
    if source["scorer_revision"] != raw["scorer"]["revision"]:
        found.append(f"{where}.expected.source.scorer_revision: the list was made for another scorer")
    if not task_folder.is_dir():
        return found  # already reported as a missing input
    try:
        same = all(
            not (task_folder / name).is_symlink() and sha256_file(task_folder / name) == wanted
            for name, wanted in source["files"].items()
        )
    except OSError:
        same = False
    if not same:
        found.append(f"{where}.expected.source.files: a grader file is missing or not the one the list was read from")
    if score_map["registered"] == score_map["checks"]:
        found.append(f"{where}.registered: must be a separate record from checks")
    return found


def _path(state: Path, wanted: str) -> Path:
    return state / "contracts" / f"{wanted}.json"


def load(state: Path, wanted: str) -> dict[str, Any]:
    """The saved contract with this digest, or raises with the reason."""
    try:
        contract = read_json(_path(state, wanted))
    except (OSError, GarageError, UnicodeDecodeError):
        raise Unproven("list_changed") from None
    if contract is None:
        raise Unproven("list_missing")
    if not isinstance(contract, dict) or digest(contract) != wanted:
        raise Unproven("list_changed")
    return contract


def keep(state: Path, contract: dict[str, Any]) -> str | None:
    """Saves the contract once. Returns why no run may start under it, or None.

    A saved file is never written again, so an edited one stays visible.
    """
    wanted = digest(contract)
    path = _path(state, wanted)
    try:
        if not path.exists():
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            write_json(path, contract)
            if os.name != "nt":
                path.chmod(0o600)
        load(state, wanted)
    except Unproven as exc:
        return str(exc)
    except (OSError, GarageError):
        return NOT_SAVED
    return None


def matches(contract: dict[str, Any], identity: Any) -> bool:
    """True when a run with this identity is the one the contract was made for."""
    try:
        return (
            identity["task"]["id"] == contract["task"]
            and identity["task"]["score_weights"] == contract["score_weights"]
            and identity["input"]["sha256"] == contract["input_sha256"]
            and identity["scorer"]["revision"] == contract["scorer_revision"]
        )
    except (KeyError, TypeError):
        return False
