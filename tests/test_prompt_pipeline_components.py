"""When saved checks prove a score against a list of expected checks. All of it is
invented, and the expected numbers are worked by hand from the official rule:
`0.4 p + 0.6 G O'` per item, then the mean."""

from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from tools.prompt_pipeline import proof
from tools.prompt_pipeline.components import Unproven
from tools.prompt_pipeline.config import SCORE_MAP_SHAPE, check_shape

MAP = {
    "file": "verifier/grade.json", "items": "/designs", "checks": "/ok", "registered": "/listed",
    "gate": None, "objective": "/value", "naive_objective": "/plain",
    "expected": {
        "forfeits_fail_gate": True, "answers": "true-or-false", "saved_decimals": None,
        "source": {"input_sha256": "1" * 64, "scorer_revision": "2" * 40, "files": {"tests/grader.py": "3" * 64}},
        "items": {
            "oak": {"o1": True, "o2": True, "o3": False, "o4": False},
            "elm": {"e1": True, "e2": False, "e3": False, "e4": False, "e5": False},
        },
    },
}
ITEMS = {
    # p = 3/4 and O' = (0.6 - 0.2) / 0.8 = 0.5, so 0.3 + 0.3 = 0.6.
    "oak": {"ok": {"o1": True, "o2": True, "o3": True, "o4": False},
            "listed": {"o1": True, "o2": True, "o3": True, "o4": True}, "value": 0.6, "plain": 0.2},
    # e1 is hard and failed, and e4 is forfeited: p = 3/5 and G = 0, so 0.24.
    "elm": {"ok": {"e1": False, "e2": True, "e3": True, "e4": True, "e5": True},
            "listed": {"e1": True, "e2": True, "e3": True, "e4": False, "e5": True}, "value": 0.9, "plain": 0.2},
}
# The mean of the two is 0.42. Pooling all nine checks would give 0.41666...


def changed(value: Any, path: str, new: Any) -> Any:
    """A copy with one value replaced, or removed when `new` is `...`."""
    value = copy.deepcopy(value)
    *steps, last = path.split("/")
    inner, last = value, last.replace("~", "/")  # `~` stands for a slash inside a name
    for step in steps:
        inner = inner[step]
    if new is ...:
        del inner[last]
    else:
        inner[last] = new
    return value


class ComponentsTest(unittest.TestCase):
    def rebuild(
        self, items: Any = ITEMS, reward: Any = 0.42, where: Any = MAP, weights: Any = (0.4, 0.0, 0.6),
        metrics: Any = None,
    ) -> dict[str, Any]:
        with tempfile.TemporaryDirectory(prefix="pp-parts-") as name:
            trial = Path(name)
            (trial / "verifier").mkdir()
            (trial / "result.json").write_text(json.dumps({"verifier_result": {"rewards": {"reward": reward}}}))
            (trial / "verifier" / "grade.json").write_text(json.dumps({"designs": items, "total": reward}))
            if metrics is not None:
                (trial / "verifier" / "metrics.json").write_text(json.dumps(metrics))
            return proof.rebuild(trial, list(weights), where)

    def reason(self, *args: Any, **case: Any) -> str | None:
        try:
            self.rebuild(*args, **case)
        except Unproven as exc:
            self.assertIn(str(exc), proof.NEXT_STEP)
            return str(exc)
        return None

    def test_the_score_is_rebuilt_from_the_expected_checks(self) -> None:
        found = self.rebuild(metrics={"valid": 1.0, "mean_p": 0.675, "mean_objective": 0.25})
        self.assertEqual(found["score"], 0.42)
        parts = found["components"]
        self.assertAlmostEqual(parts["mean_p"], 0.675)
        self.assertAlmostEqual(parts["mean_objective"], 0.25)
        self.assertEqual((parts["items"], parts["constraints_lost"], parts["hard_gates_failed"]), (2, 3, 1))

    def test_a_total_never_proves_itself(self) -> None:
        agreeing = {"valid": 1.0, "mean_p": 0.42}
        for name, case, expected in (
            ("a task that reports one total", {"weights": (1.0, 0.0, 0.0), "metrics": agreeing}, "unsupported_rule"),
            ("agreeing totals without items",
             {"items": None, "metrics": {"valid": 1.0, "mean_p": 0.675, "mean_objective": 0.25}},
             "components_missing"),
            ("a map that points at the total", {"where": {**MAP, "items": "/total"}}, "components_malformed"),
            ("a total in place of an item's checks", {"items": changed(ITEMS, "oak/ok", 0.75)},
             "components_malformed"),
        ):
            with self.subTest(name):
                self.assertEqual(self.reason(**case), expected)

    def test_every_expected_name_must_be_there_and_no_other(self) -> None:
        for path, new, expected in (
            ("elm", ..., "components_missing"), ("ash", ITEMS["elm"], "components_malformed"),
            ("oak/ok/o4", ..., "components_missing"), ("oak/ok/o9", True, "components_malformed"),
            ("oak/listed/o4", ..., "components_missing"), ("oak/listed/o9", True, "components_malformed"),
            ("oak/ok", ..., "components_missing"), ("oak/listed", ..., "components_missing"),
            ("oak/value", ..., "components_missing"), ("oak/plain", ..., "components_missing"),
        ):
            with self.subTest(path=path):
                self.assertEqual(self.reason(changed(ITEMS, path, new)), expected)

    def test_a_missing_item_is_noticed_when_the_mean_stays_the_same(self) -> None:
        oak = MAP["expected"]["items"]["oak"]
        where = changed(MAP, "expected/items", {"oak": oak, "twin": oak})
        self.assertIsNone(self.reason({"oak": ITEMS["oak"], "twin": ITEMS["oak"]}, 0.6, where))
        self.assertEqual(self.reason({"oak": ITEMS["oak"]}, 0.6, where), "components_missing")

    def test_only_plain_answers_and_usable_numbers_count(self) -> None:
        for path, new in (
            ("oak/ok/o1", 1), ("oak/ok/o1", "true"), ("oak/ok/o1", 0.5), ("oak/ok/o1", None),
            ("oak/listed/o1", 1), ("oak/value", True), ("oak/value", "0.6"), ("oak/value", 10**400),
            ("oak/plain", 1),
        ):
            with self.subTest(path=path, new=str(new)[:8]):
                self.assertEqual(self.reason(changed(ITEMS, path, new)), "components_malformed")
        for valid in (0.5, 2, "1"):
            with self.subTest(valid=valid):
                self.assertEqual(self.reason(metrics={"valid": valid}), "components_malformed")

    def test_zero_is_a_score_when_the_checks_prove_it(self) -> None:
        nothing = {name: {**item, "ok": dict.fromkeys(item["ok"], False)} for name, item in ITEMS.items()}
        self.assertEqual(self.rebuild(nothing, 0.0)["score"], 0.0)
        self.assertEqual(self.reason({}, 0.0), "components_missing")
        # An invalid submission scores zero whatever its checks say.
        self.assertIsNone(self.reason(reward=0.0, metrics={"valid": 0.0}))
        self.assertEqual(self.reason(metrics={"valid": 0.0}), "score_mismatch")

    def test_a_forfeited_hard_check_needs_a_known_rule(self) -> None:
        items = changed(ITEMS, "oak/listed/o1", False)
        # oak then has p = 2/4: 0.2 with a closed gate, 0.5 with an open one.
        for rule, reward, expected in (
            (True, 0.22, None), (True, 0.37, "score_mismatch"),
            (False, 0.37, None), (False, 0.22, "score_mismatch"),
        ):
            with self.subTest(rule=rule, reward=reward):
                where = changed(MAP, "expected/forfeits_fail_gate", rule)
                self.assertEqual(self.reason(items, reward, where), expected)

    def test_a_hard_check_that_was_never_met_needs_no_forfeit_rule(self) -> None:
        # The same p = 2/4 for oak as a forfeit, but the gate is closed under every rule.
        for registered in (True, False):
            items = changed(changed(ITEMS, "oak/ok/o1", False), "oak/listed/o1", registered)
            for rule in (True, False):
                with self.subTest(registered=registered, rule=rule):
                    where = changed(MAP, "expected/forfeits_fail_gate", rule)
                    self.assertIsNone(self.reason(items, 0.22, where))
                    self.assertEqual(self.reason(items, 0.37, where), "score_mismatch")

    def test_forfeits_need_their_own_record_unless_the_task_has_none(self) -> None:
        for rule in (True, False):
            with self.subTest(rule=rule):
                where = changed({**MAP, "registered": None}, "expected/forfeits_fail_gate", rule)
                self.assertEqual(check_shape(where, SCORE_MAP_SHAPE, "map"),
                                 ["map.registered: not an accepted value"])
                where = {**where, "registered": where["checks"]}
                self.assertEqual(self.reason(where=where), "components_malformed")
        where = changed(MAP, "expected/forfeits_fail_gate", "no_forfeits")
        self.assertEqual(check_shape(where, SCORE_MAP_SHAPE, "map"), ["map.expected: not an accepted value"])
        where["registered"] = None
        self.assertEqual(check_shape(where, SCORE_MAP_SHAPE, "map"), [])
        items = {name: {key: value for key, value in item.items() if key != "listed"} for name, item in ITEMS.items()}
        # Nothing is forfeited, so elm has p = 4/5 and scores 0.32: the mean is 0.46.
        self.assertIsNone(self.reason(items, 0.46, where))
        # Without o1 oak has p = 2/4 and a closed gate: (0.2 + 0.32) / 2.
        self.assertIsNone(self.reason(changed(items, "oak/ok/o1", False), 0.26, where))

    def test_anything_that_contradicts_the_checks_is_refused(self) -> None:
        where = {**MAP, "gate": "/open"}
        gated = changed(changed(ITEMS, "oak/open", True), "elm/open", False)
        self.assertIsNone(self.reason(gated, where=where))
        self.assertEqual(self.reason(changed(gated, "elm/open", True), where=where), "records_disagree")
        self.assertEqual(self.reason(where=where), "components_missing")
        self.assertEqual(self.reason(metrics={"mean_p": 0.67}), "records_disagree")
        self.assertEqual(self.reason(changed(ITEMS, "oak/ok/o4", True)), "score_mismatch")
        self.assertEqual(self.reason(reward=0.4 * 6 / 9 + 0.15), "score_mismatch", "checks pooled over all items")
        # A third of the checks: 0.4 / 3 = 0.133333..., which four decimals cannot prove.
        third = changed(MAP, "expected/items", {"fir": {"f1": True, "f2": False, "f3": False}})
        fir = {"fir": {"ok": {"f1": False, "f2": True, "f3": False},
                       "listed": {"f1": True, "f2": True, "f3": True}}}
        self.assertIsNone(self.reason(fir, 0.133333, third))
        self.assertEqual(self.reason(fir, 0.1333, third), "score_mismatch")

    def test_an_unusable_list_is_refused_before_anything_runs(self) -> None:
        self.assertEqual(check_shape(MAP, SCORE_MAP_SHAPE, "map"), [])
        for path, new in (
            ("expected", None), ("expected/items", {}), ("expected/items/oak", {}), ("expected/items/oak/o1", 1),
            ("expected/items/oak", ["o1"]), ("expected/items/oak/", True), ("expected/forfeits_fail_gate", "no"),
            ("expected/forfeits_fail_gate", None), ("expected/forfeits_fail_gate", ...), ("expected/note", "x"),
            ("expected/answers", "part-marks"), ("expected/answers", ...),
            ("expected/saved_decimals", 4), ("expected/saved_decimals", True), ("expected/saved_decimals", ...),
            ("expected/source", ...), ("expected/source/files", {}), ("expected/source/input_sha256", "1"),
            ("expected/source/scorer_revision", None), ("expected/source/files/..~grader.py", "3" * 64),
            ("expected/source/files/tests~grader.py", "x"),
            # Half a character: JSON can spell it, but it has no UTF-8 form to save or fingerprint.
            ("expected/items/\ud800", {"o1": True}), ("expected/items/oak/\ud800", True),
            ("expected/source/files/\ud800.py", "3" * 64),
        ):
            with self.subTest(path=path, new=new):
                self.assertEqual(check_shape(changed(MAP, path, new), SCORE_MAP_SHAPE, "map"),
                                 ["map.expected: not an accepted value"])
        self.assertEqual(check_shape(changed(MAP, "expected/saved_decimals", 6), SCORE_MAP_SHAPE, "map"), [])
        self.assertEqual(check_shape(changed(MAP, "expected", ...), SCORE_MAP_SHAPE, "map"), ["map.expected: missing"])
        counts = {key: value for key, value in MAP.items() if key not in ("checks", "registered", "expected")}
        self.assertTrue(check_shape({**counts, "met": "/met", "total": "/of"}, SCORE_MAP_SHAPE, "map"))

    def test_a_refusal_never_repeats_a_private_name(self) -> None:
        where = {**changed(MAP, "expected/items/oak/o1", "secret-value"), "secret-name": 1}
        problems = check_shape(where, SCORE_MAP_SHAPE, "map")
        self.assertEqual(problems, ["map: has an unknown setting", "map.expected: not an accepted value"])


if __name__ == "__main__":
    unittest.main()
