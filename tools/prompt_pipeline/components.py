"""Holds the checks a grader saved against a list of checks fixed in advance.

Saved checks alone cannot show that one of them, or a whole item, is missing.
The `expected` part of a score map can: it names every item, every check in it
and whether that check is hard. It must come from the approved local grader,
never from a result it is used to check.

expected = {
    "forfeits_fail_gate": true | false | null | "no_forfeits",   # null: not known
    "items": {item: {check: is_hard}},
}

"no_forfeits" says that this task never takes credit away. Only then may the
separate record of forfeits be absent: a failed check alone cannot show whether
it was never met or was met and then forfeited.
"""

from __future__ import annotations

from typing import Any

NO_FORFEITS = "no_forfeits"


class Unproven(Exception):
    """The score is not proven. The message is a key of `proof.NEXT_STEP`."""


def is_expected(value: Any, forfeits: bool) -> bool:
    if not isinstance(value, dict) or set(value) != {"forfeits_fail_gate", "items"}:
        return False
    rule, items = value["forfeits_fail_gate"], value["items"]
    known = rule is None or type(rule) is bool if forfeits else rule == NO_FORFEITS
    return known and isinstance(items, dict) and bool(items) and all(
        isinstance(checks, dict) and checks and all(type(hard) is bool for hard in checks.values())
        for checks in items.values()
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
    expected: dict[str, bool], satisfied: Any, registered: Any, forfeits_fail_gate: bool | None,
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
        if forfeits_fail_gate is None:
            raise Unproven("forfeit_rule_unknown")
        gate = not forfeits_fail_gate
    return met, len(expected), gate
