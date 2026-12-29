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
from tools.prompt_pipeline import contract, proof
from tools.prompt_pipeline.config import in_memory_only

# Two invented items. The second has only two checks, so pooling all checks (4/6)
# would not give the right mean p (0.625).
MAP = {
    "file": "verifier/grade.json", "items": "/designs", "checks": "/checks", "registered": None,
    "gate": "/hard_ok", "objective": "/value", "naive_objective": "/plain",
    "expected": {
        "forfeits_fail_gate": "no_forfeits", "answers": "true-or-false", "saved_decimals": None,
        "items": {"first": {"a": True, "b": False, "c": False, "d": False}, "second": {"a": True, "e": False}},
        "source": {"input_sha256": "1" * 64, "scorer_revision": "2" * 40, "files": {"tests/grader.py": "3" * 64}},
    },
}
# p = 3/4 and O' = (0.6 - 0.2) / 0.8 = 0.5, so 0.3 + 0.3 = 0.6.
FIRST = {"checks": {"a": True, "b": True, "c": False, "d": True}, "hard_ok": True, "value": 0.6, "plain": 0.2}
# p = 1/2 and a failed hard constraint, so 0.2 + 0 = 0.2.
SECOND = {"checks": {"a": False, "e": True}, "hard_ok": False, "value": 0.9, "plain": 0.2}
BOTH = {"first": FIRST, "second": SECOND}
# The mean of the two is 0.4.


def fixed(where: dict[str, Any] = MAP, **change: Any) -> dict[str, Any]:
    """The contract of the one invented task."""
    return {
        "task": "invented", "score_weights": [0.4, 0.0, 0.6], "input_sha256": "1" * 64,
        "scorer_revision": "2" * 40, "score_map": where, **change,
    }


class ProofTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="pp-proof-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.count = 0

    def saved(
        self, where: dict[str, Any] = MAP, reward: Any = 0.4, items: Any = BOTH, weights: Any = (0.4, 0.0, 0.6),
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
        bound = fixed(where, score_weights=list(weights))
        self.assertIsNone(contract.keep(self.root, bound))
        identity = {
            "task": {"id": "invented", "score_weights": list(weights)}, "model": "invented",
            "input": {"sha256": "1" * 64}, "scorer": {"revision": "2" * 40},
        }
        binding = {
            "id": f"attempt-{self.count}", "launches": 1, "prompt_sha256": "p", "job_id": "j",
            "package_commit": "c", "contract_sha256": contract.digest(bound), "run_identity": identity,
        }
        return {
            **{key: value for key, value in binding.items() if key != "run_identity"},
            "outcome": "complete", "run_identity_sha256": canonical_sha256(identity),
            "proof_sha256": proof.seal(self.root, [trial], binding),
        }

    def verdict(self, evidence: dict[str, Any]) -> dict[str, Any]:
        """The check with the digest the ledger would hold for this run."""
        return proof.check(self.root, evidence, evidence["contract_sha256"])

    def check(self, where: dict[str, Any] = MAP, **case: Any) -> dict[str, Any]:
        return self.verdict(self.saved(where, **case))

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
        self.assertEqual((parts["constraints_lost"], parts["hard_gates_failed"]), (2, 1))

    def test_missing_items_block_the_proof_and_an_unexplained_number_does_not(self) -> None:
        for items, extra, expected in (
            (BOTH, None, (None, None)),
            (BOTH, {"mystery": 0.4}, (None, 1)),
            (None, None, ("components_missing", None)),
            (None, {"mystery": 0.4}, ("components_missing", 1)),
        ):
            with self.subTest(items=bool(items), extra=extra):
                found = self.check(items=items, extra=extra)
                self.assertEqual((found.get("reason"), found.get("unexplained_values")), expected)

    def test_the_design_part_is_kept_between_zero_and_one(self) -> None:
        # The first gives 0.3 + 0.6. The second gives 0.4 + 0, as every check is met.
        high = {**FIRST, "value": 1.5}
        low = {"checks": {"a": True, "e": True}, "hard_ok": True, "value": 0.1, "plain": 0.2}
        self.assertIsNone(self.reason(reward=0.65, items={"first": high, "second": low}))

    def test_a_task_without_a_baseline_uses_zero(self) -> None:
        # The first has O' = O = 0.6, so (0.3 + 0.36 + 0.2) / 2.
        self.assertIsNone(self.reason({**MAP, "naive_objective": None}, reward=0.43))

    def test_a_failed_gate_needs_no_objective(self) -> None:
        self.assertIsNone(self.reason(items={**BOTH, "second": {"checks": SECOND["checks"], "hard_ok": False}}))

    def test_unproven_scores_say_why(self) -> None:
        def first(**change: Any) -> dict[str, Any]:
            return {"items": {**BOTH, "first": {**FIRST, **change}}}

        def text(first_checks: str, then: str = "") -> dict[str, Any]:
            rest = '"hard_ok": true, "value": 0.6, "plain": 0.2}'
            second = json.dumps(SECOND)
            return {"items": None, "grade_json":
                    f'{{"designs": {{"second": {second}, "first": {{"checks": {first_checks}, {rest}{then}}}}}'}

        right = '{"a": true, "b": true, "c": false, "d": true}'
        self.assertIsNone(self.reason(**text(right)))
        agreeing = {"metrics_json": '{"mean_p": 0.625, "mean_objective": 0.25}', "reward_txt": "0.4"}
        checks = FIRST["checks"]
        for name, case, expected in (
            ("reward is off by 0.00001", {"reward": 0.40001}, "score_mismatch"),
            ("copied totals agree but there are no items", {"items": None, **agreeing}, "components_missing"),
            ("no items", {"items": {}}, "components_missing"),
            ("items without IDs", {"items": [FIRST, SECOND]}, "components_malformed"),
            ("an item without its gate", {"items": {**BOTH, "first": {"checks": checks, "value": 0.6, "plain": 0.2}}},
             "components_missing"),
            ("an item without its objective", first(value=None), "components_missing"),
            ("a gate that is not yes or no", first(hard_ok="yes"), "components_malformed"),
            ("a gate that contradicts its hard check", first(hard_ok=False), "records_disagree"),
            ("a baseline of one", first(plain=1), "components_malformed"),
            ("a number too large to use", first(value=10**400), "components_malformed"),
            ("a word instead of yes or no", first(checks={**checks, "a": "true"}), "components_malformed"),
            ("a number instead of yes or no", first(checks={**checks, "a": 1}), "components_malformed"),
            ("a check without an answer", first(checks={**checks, "c": None}), "components_malformed"),
            ("answers without names", first(checks=[True, True, False, True]), "components_malformed"),
            ("an item that lost its checks", first(checks=None), "components_missing"),
            ("the same check twice", text(right.replace('"b"', '"a"')), "components_malformed"),
            ("the same item twice", text(right, ', "first": {}'), "components_malformed"),
            ("a check left out, under totals that agree",
             {**first(checks={"a": True, "b": True, "d": True}), **agreeing}, "components_missing"),
            ("two names swapped between the items, with the same totals",
             {"items": {"first": {**FIRST, "checks": {"e": True, "b": True, "c": False, "d": True}},
                        "second": {**SECOND, "checks": {"a": False, "b": True}}}, **agreeing},
             "components_malformed"),
            ("a broken grader file", {"items": None, "grade_json": '{"designs": {'}, "components_malformed"),
            ("saved total contradicts the items", {"metrics_json": '{"mean_p": 0.9}'}, "records_disagree"),
            ("reward.txt contradicts the result", {"reward_txt": "0.5"}, "records_disagree"),
            ("reward.txt is not a number", {"reward_txt": "nan"}, "records_disagree"),
            ("the run was marked invalid", {"metrics_json": '{"valid": 0}'}, "score_mismatch"),
            ("a ready-made total", {"weights": (1.0, 0.0, 0.0)}, "unsupported_rule"),
        ):
            with self.subTest(name):
                self.assertEqual(self.reason(**case), expected)

    # Only the list that was fixed before the run counts

    def test_a_missing_edited_or_other_list_proves_nothing(self) -> None:
        evidence = self.saved()
        bound = evidence["contract_sha256"]
        self.assertEqual(self.verdict(evidence)["status"], "verified")

        def reason(evidence: dict[str, Any], bound: str | None) -> str:
            found = proof.check(self.root, evidence, bound)
            self.assertNotIn("score", found)
            return found["reason"]

        other = fixed(task="another-invented-task")
        self.assertIsNone(contract.keep(self.root, other))
        self.assertEqual(reason(evidence, None), "no_list_before_launch")
        self.assertEqual(reason(evidence, contract.digest(other)), "list_of_another_run")
        swapped = {**evidence, "contract_sha256": contract.digest(other)}
        self.assertEqual(reason(swapped, contract.digest(other)), "proof_of_another_run")

        path = self.root / "contracts" / f"{bound}.json"
        kept = path.read_bytes()
        path.write_bytes(kept.replace(b'"e"', b'"x"'))
        self.assertEqual(reason(evidence, bound), "list_changed")
        self.assertEqual(contract.keep(self.root, fixed()), "list_changed")
        self.assertIn(b'"x"', path.read_bytes(), "an edited list is never quietly repaired")
        path.write_bytes(b"{")
        self.assertEqual(reason(evidence, bound), "list_changed")
        path.unlink()
        self.assertEqual(reason(evidence, bound), "list_missing")

    def test_a_list_for_other_settings_cannot_vouch_for_a_run(self) -> None:
        for change in (
            {"task": "another"}, {"input_sha256": "9" * 64}, {"scorer_revision": "9" * 40},
            {"score_weights": [0.5, 0.0, 0.5]},
        ):
            with self.subTest(change):
                identity = {
                    "task": {"id": "invented", "score_weights": [0.4, 0.0, 0.6]},
                    "input": {"sha256": "1" * 64}, "scorer": {"revision": "2" * 40},
                }
                self.assertTrue(contract.matches(fixed(), identity))
                self.assertFalse(contract.matches(fixed(**change), identity))

    def test_only_the_untouched_files_of_the_same_run_count(self) -> None:
        def reason(evidence: dict[str, Any]) -> str:
            return self.verdict(evidence)["reason"]

        evidence = self.saved()
        for key in ("prompt_sha256", "job_id", "package_commit", "run_identity_sha256"):
            self.assertEqual(reason({**evidence, key: "other"}), "proof_of_another_run", key)
        root = proof.folder(self.root, evidence["id"], 1)
        extra = root / "files" / "trial" / "verifier" / "metrics.json"
        extra.write_text('{"valid": 1}')
        self.assertEqual(reason(evidence), "proof_changed")
        extra.unlink()
        self.assertEqual(self.verdict(evidence)["status"], "verified")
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
