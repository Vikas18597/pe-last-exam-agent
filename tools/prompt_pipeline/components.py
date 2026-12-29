"""Holds the checks a grader saved against a list of checks fixed in advance.

Saved checks alone cannot show that one of them, or a whole item, is missing.
The `expected` part of a score map can: it names every item, every check in it
and whether that check is hard. It must come from the approved local grader,
never from a result it is used to check.

expected = {
    "forfeits_fail_gate": true | false | "no_forfeits",
    "answers": "true-or-false",       # one plain answer per check, no part marks
    "saved_decimals": null | 6 or more,   # null: the grader does not round
    "items": {item: {check: is_hard}},
    "source": {"input_sha256": ..., "scorer_revision": ..., "files": {file: sha256}},
}

`source` says what the list was read from: the exact input, the exact scorer and
at least one grader file in the task's own folder.

"no_forfeits" says that this task never takes credit away. Only then may the
separate record of forfeits be absent: a failed check alone cannot show whether
it was never met or was met and then forfeited.
"""

from __future__ import annotations

import re
from typing import Any

NO_FORFEITS = "no_forfeits"
ANSWERS = "true-or-false"
# With fewer decimals the rebuilt score cannot be held to 0.000001.
MIN_SAVED_DECIMALS = 6


class Unproven(Exception):
    """The score is not proven. The message is a key of `proof.NEXT_STEP`."""


def _hex(value: Any, length: int) -> bool:
    return isinstance(value, str) and re.fullmatch(rf"[0-9a-f]{{{length}}}", value) is not None


def _is_source(value: Any) -> bool:
    if not isinstance(value, dict) or set(value) != {"input_sha256", "scorer_revision", "files"}:
        return False
    files = value["files"]
    return (
        _hex(value["input_sha256"], 64) and _hex(value["scorer_revision"], 40)
        and isinstance(files, dict) and bool(files)
        and all(
            not {"", ".", ".."} & set(name.split("/")) and not {"\\", ":", "\0"} & set(name) and _hex(digest, 64)
            for name, digest in files.items()
        )
    )


def is_expected(value: Any, forfeits: bool) -> bool:
    if not isinstance(value, dict) or set(value) != {
        "forfeits_fail_gate", "answers", "saved_decimals", "items", "source",
    }:
        return False
    rule, decimals, items = value["forfeits_fail_gate"], value["saved_decimals"], value["items"]
    known = type(rule) is bool if forfeits else rule == NO_FORFEITS
    precise = decimals is None or type(decimals) is int and decimals >= MIN_SAVED_DECIMALS
    return known and precise and value["answers"] == ANSWERS and _is_source(value["source"]) and (
        isinstance(items, dict) and bool(items) and all(
            name and isinstance(checks, dict) and checks
            and all(check and type(hard) is bool for check, hard in checks.items())
            for name, checks in items.items()
        )
    )


def complete(expected: dict[str, Any], saved: Any) -> None:
    """Every expected name was saved, and no other."""
    if saved is None:
        raise Unproven("components_missing")
    if not isinstance(saved, dict) or set(saved) - set(expected):
        raise Unproven("components_malformed")
    if set(expected) - set(saved):
        raise Unproven("components_missing")


def tally(
    expected: dict[str, bool], satisfied: Any, registered: Any, forfeits_fail_gate: bool | str,
) -> tuple[int, int, bool]:
    """Constraints met after forfeits, constraints, and the hard gate of one item.

    A check that is satisfied but not registered forfeits its credit.
    """
    for saved in (satisfied, registered):
        complete(expected, saved)
        if any(type(answer) is not bool for answer in saved.values()):
            raise Unproven("components_malformed")
    met = sum(satisfied[name] and registered[name] for name in expected)
    hard = [name for name, is_hard in expected.items() if is_hard]
    gate = all(satisfied[name] for name in hard)
    if gate and not all(registered[name] for name in hard):
        gate = forfeits_fail_gate is False
    return met, len(expected), gate
