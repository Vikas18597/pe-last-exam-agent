"""What does and does not prove a score. The expected numbers are worked by hand
from the official rule: `0.4 p + 0.6 G O'` per item, then the mean."""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from typing import Any

from tools.garage._common import canonical_sha256
from tools.prompt_pipeline import proof
from tools.prompt_pipeline.config import in_memory_only

MAP = {
    "file": "verifier/grade.json", "items": "/designs", "met": "/met", "total": "/of",
    "gate": "/hard_ok", "objective": "/value", "naive_objective": "/plain",
}
# p = 3/4 and O' = (0.6 - 0.2) / 0.8 = 0.5, so 0.3 + 0.3 = 0.6.
SOUND = {"met": 3, "of": 4, "hard_ok": True, "value": 0.6, "plain": 0.2}
# p = 2/4 and a failed hard constraint, so 0.2 + 0 = 0.2.
GATED = {"met": 2, "of": 4, "hard_ok": False, "value": 0.9, "plain": 0.2}
# The mean of the two is 0.4.

# The same two items kept by ID with one yes or no per check. The second has only
# two checks, so pooling all checks (4/6) would not give the right mean p (0.625).
NAMED = {
    "file": "verifier/grade.json", "items": "/designs", "checks": "/checks",
    "gate": "/hard_ok", "objective": "/value", "naive_objective": "/plain",
}
FIRST = {"checks": {"a": True, "b": True, "c": False, "d": True}, "hard_ok": True, "value": 0.6, "plain": 0.2}
SECOND = {"checks": {"a": False, "e": True}, "hard_ok": False, "value": 0.9, "plain": 0.2}


class ProofTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="pp-proof-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.count = 0

    def saved(
        self, reward: Any = 0.4, items: Any = (SOUND, GATED), weights: Any = (0.4, 0.0, 0.6),
        extra: dict | None = None, **files: str,
    ) -> dict[str, Any]:
        """Seals one invented result and returns the evidence that points at it."""
        self.count += 1
        trial = self.root / f"work-{self.count}" / "trial"
        (trial / "verifier").mkdir(parents=True)
        rewards = {"reward": reward, **(extra or {})}
        (trial / "result.json").write_text(json.dumps({"verifier_result": {"rewards": rewards}}))
        if items is not None:
            (trial / "verifier" / "grade.json").write_text(json.dumps({"designs": items}))
        for name, text in files.items():
            (trial / "verifier" / name.replace("_", ".")).write_text(text)
        identity = {"task": {"score_weights": list(weights)}, "model": "invented"}
        binding = {
            "id": f"attempt-{self.count}", "launches": 1, "prompt_sha256": "p", "job_id": "j",
            "package_commit": "c", "run_identity": identity,
        }
        evidence = {key: binding[key] for key in ("id", "launches", "prompt_sha256", "job_id", "package_commit")}
        return {
            **evidence, "outcome": "complete", "run_identity_sha256": canonical_sha256(identity),
            "proof_sha256": proof.seal(self.root, [trial], binding),
        }

    def check(self, where: dict[str, Any] = MAP, **case: Any) -> dict[str, Any]:
        return proof.check(self.root, self.saved(**case), where)

    def reason(self, where: dict[str, Any] = MAP, **case: Any) -> str | None:
        found = self.check(where, **case)
        if found["status"] == "verified":
            return None
        self.assertNotIn("score", found)
        self.assertTrue(found["next_step"])
        return found["reason"]

    def test_the_score_is_rebuilt_from_every_item(self) -> None:
        found = self.check()
        self.assertEqual((found["status"], found["score"]), ("verified", 0.4))
        parts = found["components"]
        self.assertAlmostEqual(parts["mean_p"], 0.625)
        self.assertAlmostEqual(parts["mean_objective"], 0.25)
        self.assertEqual((parts["constraints_lost"], parts["hard_gates_failed"]), (3, 1))

    def test_missing_items_block_the_proof_and_an_unexplained_number_does_not(self) -> None:
        for items, extra, expected in (
            ((SOUND, GATED), None, (None, None)),
            ((SOUND, GATED), {"mystery": 0.4}, (None, 1)),
            (None, None, ("components_missing", None)),
            (None, {"mystery": 0.4}, ("components_missing", 1)),
        ):
            with self.subTest(items=bool(items), extra=extra):
                found = self.check(items=items, extra=extra)
                self.assertEqual((found.get("reason"), found.get("unexplained_values")), expected)

    def test_the_design_part_is_kept_between_zero_and_one(self) -> None:
        high = {**SOUND, "met": 4, "value": 1.5}
        low = {**SOUND, "met": 0, "value": 0.1}
        self.assertIsNone(self.reason(reward=0.5, items=[high, low]))

    def test_a_task_without_a_baseline_uses_zero(self) -> None:
        # p = 3/4 and O' = O = 0.6, so 0.3 + 0.36.
        where = {**MAP, "naive_objective": None}
        self.assertIsNone(self.reason(where, reward=0.66, items=[SOUND]))

    def test_a_failed_gate_needs_no_objective(self) -> None:
        self.assertIsNone(self.reason(reward=0.2, items=[{"met": 2, "of": 4, "hard_ok": False}]))

    def test_unproven_scores_say_why(self) -> None:
        for name, case, expected in (
            ("reward is off by 0.00001", {"reward": 0.40001}, "score_mismatch"),
            ("copied totals agree but there are no items",
             {"items": None, "metrics_json": '{"mean_p": 0.625, "mean_objective": 0.25}', "reward_txt": "0.4"},
             "components_missing"),
            ("no items in the list", {"items": []}, "components_missing"),
            ("items kept by name instead of in a list", {"items": {"first": SOUND, "second": GATED}},
             "components_malformed"),
            ("an item without its gate", {"items": [{"met": 3, "of": 4, "value": 0.6, "plain": 0.2}]},
             "components_missing"),
            ("an item without its objective", {"items": [{"met": 3, "of": 4, "hard_ok": True, "plain": 0.2}]},
             "components_missing"),
            ("more met than there are", {"items": [{**SOUND, "met": 5}]}, "components_malformed"),
            ("a gate that is not yes or no", {"items": [{**SOUND, "hard_ok": "yes"}]}, "components_malformed"),
            ("a baseline of one", {"items": [{**SOUND, "plain": 1}]}, "components_malformed"),
            ("a number too large to use", {"items": [{**SOUND, "value": 10**400}]}, "components_malformed"),
            ("a broken grader file", {"items": None, "grade_json": '{"designs": ['}, "components_malformed"),
            ("saved total contradicts the items", {"metrics_json": '{"mean_p": 0.9}'}, "records_disagree"),
            ("reward.txt contradicts the result", {"reward_txt": "0.5"}, "records_disagree"),
            ("reward.txt is not a number", {"reward_txt": "nan"}, "records_disagree"),
            ("the run was marked invalid", {"metrics_json": '{"valid": 0}'}, "score_mismatch"),
            ("a ready-made total", {"weights": (1.0, 0.0, 0.0)}, "unsupported_rule"),
        ):
            with self.subTest(name):
                self.assertEqual(self.reason(**case), expected)

    def test_named_checks_prove_the_same_score_as_counts(self) -> None:
        named = self.check(NAMED, items={"first": FIRST, "second": SECOND})
        self.assertEqual((named["status"], named.get("score")), ("verified", 0.4))
        self.assertEqual(named, self.check(items=[SOUND, {**GATED, "met": 1, "of": 2}]))

    def test_named_checks_that_prove_nothing_say_why(self) -> None:
        def first(**change: Any) -> dict[str, Any]:
            return {"items": {"first": {**FIRST, **change}, "second": SECOND}}

        def text(first_checks: str, then: str = "") -> dict[str, Any]:
            rest = '"hard_ok": true, "value": 0.6, "plain": 0.2}'
            return {"reward": 0.6, "items": None,
                    "grade_json": f'{{"designs": {{"first": {{"checks": {first_checks}, {rest}{then}}}}}'}

        right = '{"a": true, "b": true, "c": false, "d": true}'
        self.assertIsNone(self.reason(NAMED, **text(right)))
        agreeing = {"metrics_json": '{"mean_p": 0.625, "mean_objective": 0.25}', "reward_txt": "0.4"}
        for name, case, expected in (
            ("a word instead of yes or no", first(checks={**FIRST["checks"], "a": "true"}), "components_malformed"),
            ("a number instead of yes or no", first(checks={**FIRST["checks"], "a": 1}), "components_malformed"),
            ("a check without an answer", first(checks={**FIRST["checks"], "c": None}), "components_malformed"),
            ("answers without names", first(checks=[True, True, False, True]), "components_malformed"),
            ("an item without checks", first(checks={}), "components_missing"),
            ("an item that lost its checks", first(checks=None), "components_missing"),
            ("no items", {"items": {}}, "components_missing"),
            ("items without IDs", {"items": [FIRST, SECOND]}, "components_malformed"),
            ("the same check twice", text(right.replace('"b"', '"a"')), "components_malformed"),
            ("the same item twice", text(right, ', "first": {}'), "components_malformed"),
            ("a check left out, under totals that agree",
             {**first(checks={"a": True, "b": True, "d": True}), **agreeing}, "score_mismatch"),
            ("a saved total that contradicts the checks",
             {**first(), "metrics_json": '{"mean_p": 0.9}'}, "records_disagree"),
        ):
            with self.subTest(name):
                self.assertEqual(self.reason(NAMED, **case), expected)

    def test_a_corrected_map_proves_a_kept_result(self) -> None:
        evidence = self.saved(items={"list": [SOUND, GATED]})
        self.assertEqual(proof.check(self.root, evidence, MAP)["reason"], "components_malformed")
        found = proof.check(self.root, evidence, {**MAP, "items": "/designs/list"})
        self.assertEqual((found["status"], found["score"]), ("verified", 0.4))

    def test_only_the_untouched_files_of_the_same_run_count(self) -> None:
        def reason(evidence: dict[str, Any]) -> str:
            return proof.check(self.root, evidence, MAP)["reason"]

        evidence = self.saved()
        for key in ("prompt_sha256", "job_id", "package_commit", "run_identity_sha256"):
            self.assertEqual(reason({**evidence, key: "other"}), "proof_of_another_run", key)
        root = proof.folder(self.root, evidence["id"], 1)
        extra = root / "files" / "trial" / "verifier" / "metrics.json"
        extra.write_text('{"valid": 1}')
        self.assertEqual(reason(evidence), "proof_changed")
        extra.unlink()
        self.assertEqual(proof.check(self.root, evidence, MAP)["status"], "verified")
        (root / "files" / "trial" / "result.json").unlink()
        self.assertEqual(reason(evidence), "proof_missing")

    def test_links_in_the_grader_folder_are_not_followed(self) -> None:
        secret = self.root / "secret.txt"
        secret.write_text("elsewhere")
        trial = self.root / "work" / "trial"
        (trial / "verifier").mkdir(parents=True)
        (trial / "result.json").write_text("{}")
        try:
            os.symlink(secret, trial / "verifier" / "grade.json")
        except OSError:
            self.skipTest("this account may not create links")
        proof.seal(self.root, [trial], {"id": "linked", "launches": 1})
        manifest = json.loads((proof.folder(self.root, "linked", 1) / "manifest.json").read_text())
        self.assertEqual((list(manifest["files"]), manifest["skipped_non_files"]), (["trial/result.json"], 1))

    def test_a_state_folder_in_memory_is_recognised(self) -> None:
        mounts = "/dev/sda1 / ext4 rw 0 0\ntmpfs /tmp tmpfs rw 0 0\n/dev/sdb1 /tmp/kept\\040disk ext4 rw 0 0\n"
        for path, expected in (("/srv/state", False), ("/tmp/state", True), ("/tmp/kept disk/state", False)):
            self.assertEqual(in_memory_only(Path(path), mounts), expected, path)


if __name__ == "__main__":
    unittest.main()
