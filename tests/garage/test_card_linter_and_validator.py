"""Offline unit tests for card_linter (Tool 3) and idea_card_validator (Tool 2)."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tools.garage._common import (
    GarageError,
    append_jsonl_chained,
    read_jsonl,
    sha256_text,
    verify_jsonl_chain,
)
from tools.garage.card_linter import (
    PROFILE_A_AUTHORING,
    PROFILE_B_COUNCIL_OPS,
    PROFILE_C_PUBLIC_SPEC,
    LeakageLinter,
    build_leakage_index,
)
from tools.garage.failure_miner import mine_runs_to_bank
from tools.garage.idea_card_validator import (
    bootstrap_epoch0_control,
    compute_card_sha256,
    select_reusable_calibration_owner,
    validate_and_freeze_card,
)


def _synthetic_baseline(model: str = "gemini-4-neon") -> dict:
    return {
        "concurrency_c": 2,
        "cells": {
            f"{model}::syn_task_a": {"cell_role": "C_tune", "mean_reward": 0.55, "tau": 0.04, "mean_wall_hours": 0.35},
            f"{model}::syn_task_b": {"cell_role": "C_tune", "mean_reward": 0.62, "tau": 0.04, "mean_wall_hours": 0.40},
            f"{model}::syn_task_c": {"cell_role": "C_tune", "mean_reward": 0.68, "tau": 0.03, "mean_wall_hours": 0.30},
            f"{model}::syn_task_d": {"cell_role": "C_tune", "mean_reward": 0.71, "tau": 0.03, "mean_wall_hours": 0.30},
            f"{model}::syn_guard_1": {"cell_role": "C_guard", "mean_reward": 0.99, "tau": 0.02, "mean_wall_hours": 0.25},
            f"{model}::syn_guard_2": {"cell_role": "C_guard", "mean_reward": 0.995, "tau": 0.02, "mean_wall_hours": 0.25},
        },
    }


def _seed_workspace_with_failures(ws: Path, model: str = "gemini-4-neon") -> tuple[dict, dict, list[str]]:
    base_prompt = (
        "You are an engineering solver.\n"
        "Inspect all constraints carefully before generating outputs.\n"
        "Verify units and boundary conditions before finishing.\n"
    )
    baseline = _synthetic_baseline(model)
    boot = bootstrap_epoch0_control(
        workspace_dir=ws,
        prompt_text=base_prompt,
        default_model=model,
        baseline_freeze_by_c={"c2": baseline},
        epoch_selection_nonce="11" * 32,
    )
    manifest_sha = boot["control_manifest"]["control_manifest_sha256"]
    freeze_path = ws / "controls" / "historical_baseline_freeze_epoch_0_c2.json"
    freeze_obj = json.loads(freeze_path.read_text(encoding="utf-8"))

    runs = [
        {
            "run_id": f"run_base_{t}",
            "pair_id": f"pair_base_{t}",
            "control_epoch": 0,
            "control_manifest_sha256": manifest_sha,
            "evaluated_config_sha256": manifest_sha,
            "pair_purpose": "EPOCH_BASELINE_AA",
            "arm_role": "A1",
            "cell_role": "C_tune",
            "model_id": model,
            "task_id": t,
            "instruction_sha256": sha256_text(f"inst_{t}"),
            "valid_for_comparison": True,
            "slot_status": "ACCEPTED",
            "run_category": "valid_scored",
            "scoring_source": "official_verifier",
            "official_reward": 0.52,
            "submetrics": {"valid": 1.0, "mean_p": 0.70, "hard_pass_rate": 0.40, "mean_objective": 0.40},
            "weights": [0.40, 0.30, 0.30],
            "lost_checks": ["hard_gate:unit_check_failed"],
            "hard_gate_cited": True,
        }
        for t in ("syn_task_a", "syn_task_b")
    ]
    mine_runs_to_bank(
        runs=runs,
        bank_path=ws / "failure_bank.jsonl",
        active_control_manifest_sha256=manifest_sha,
    )
    fids = [r["failure_id"] for r in read_jsonl(ws / "failure_bank.jsonl")]
    return boot, freeze_obj, fids


class TestCardLinter(unittest.TestCase):
    def test_salted_index_contains_no_raw_text_and_blocks_all_surfaces(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            secret_phrase = "calibrating the fictional hyperflux manifold pressure regulator at station seven"
            task_a_inst = f"Solve {secret_phrase} using custom_manifold_987654.csv with constant 987654.321.\n"
            holdout_text = "Compute synthetic holdout orbital truss thermal margin under load."

            idx_path = Path(tmp) / "leakage_index.json"
            index = build_leakage_index(
                task_sources=[
                    {
                        "task_id": "syn_task_a",
                        "instruction_text": task_a_inst,
                        "input_filenames": ["custom_manifold_987654.csv"],
                    },
                    {
                        "task_id": "syn_holdout_z",
                        "is_holdout": True,
                        "instruction_text": holdout_text,
                    },
                ],
                holdout_task_ids=["syn_holdout_z"],
                salt="22" * 32,
            )
            idx_path.write_text(json.dumps(index), encoding="utf-8")
            # Raw gated text must NEVER appear inside the serialized index.
            serialized = idx_path.read_text(encoding="utf-8")
            self.assertNotIn("hyperflux", serialized)
            self.assertNotIn("custom_manifold_987654", serialized)
            self.assertNotIn("syn_holdout_z", serialized)

            linter = LeakageLinter(index)

            # 1. Clean general engineering prompt passes all profiles.
            clean_res = linter.lint_text(
                "Always check dimensional consistency and verify solver residuals before concluding.",
                surface="diff",
                profile=PROFILE_A_AUTHORING,
            )
            self.assertTrue(clean_res.passed)

            # 2. Copied gated 6-gram blocked.
            ngram_res = linter.lint_text(
                f"Hint: when {secret_phrase}, double check signs.",
                surface="diff",
                profile=PROFILE_A_AUTHORING,
            )
            self.assertFalse(ngram_res.passed)
            self.assertGreater(ngram_res.gated_ngram_matches, 0)

            # 3. Holdout task ID and holdout instruction SHA-256 blocked.
            holdout_id_res = linter.lint_text(
                "Do not fail on syn_holdout_z.",
                surface="metadata",
                profile=PROFILE_A_AUTHORING,
            )
            self.assertFalse(holdout_id_res.passed)
            self.assertGreater(holdout_id_res.holdout_refs_count, 0)

            holdout_hash = sha256_text(holdout_text)
            holdout_hash_res = linter.lint_text(
                f"ref hash {holdout_hash}",
                surface="council",
                profile=PROFILE_B_COUNCIL_OPS,
            )
            self.assertFalse(holdout_hash_res.passed)
            self.assertGreater(holdout_hash_res.holdout_refs_count, 0)

            # 4. Task-specific filename / constant hardcoding blocked in PROFILE_A_AUTHORING.
            hardcode_res = linter.lint_text(
                "Read custom_manifold_987654.csv and multiply by 987654.321.",
                surface="diff",
                profile=PROFILE_A_AUTHORING,
            )
            self.assertFalse(hardcode_res.passed)
            self.assertGreater(hardcode_res.denylist_matches, 0)

            # 5. AST code surface detects task-ID branching.
            code_res = linter.lint_text(
                'def route(task_id):\n    if task_id == "syn_task_a":\n        return 1\n    return 0\n',
                surface="code",
                profile=PROFILE_A_AUTHORING,
                is_code_or_config=True,
            )
            self.assertFalse(code_res.passed)
            self.assertFalse(code_res.ast_scan_passed)

            # 6. PROFILE_B allows tuning task IDs in ops packet, PROFILE_C (SPEC_REVISION) blocks them.
            ops_ok = linter.lint_council_artifact("Evaluating syn_task_a.", decision_type="PROMOTION_APPROVAL")
            self.assertTrue(ops_ok.passed)
            pub_fail = linter.lint_council_artifact("Evaluating syn_task_a.", decision_type="SPEC_REVISION")
            self.assertFalse(pub_fail.passed)


class TestIdeaCardValidator(unittest.TestCase):
    def test_epoch0_bootstrap_emits_control_commit_materialized(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            boot, _, _ = _seed_workspace_with_failures(ws)
            rows = read_jsonl(ws / "idea_ledger.jsonl")
            ok_chain, errs = verify_jsonl_chain(ws / "idea_ledger.jsonl")
            self.assertTrue(ok_chain, errs)
            types = [r["event_type"] for r in rows]
            self.assertIn("EPOCH_INIT", types)
            self.assertIn("CONTROL_COMMIT_MATERIALIZED", types)
            self.assertEqual(boot["control_state"]["control_epoch"], 0)
            self.assertEqual(boot["control_state"]["materialized_commit_event_seq"], boot["epoch_init_seq"])

    def test_single_lever_and_non_prompt_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            boot, freeze_obj, fids = _seed_workspace_with_failures(ws)
            msha = boot["control_manifest"]["control_manifest_sha256"]

            base_prop = {
                "slug": "test_card",
                "expected_parent_manifest_sha256": msha,
                "change_type": "step_budget",
                "target_cells": [["gemini-4-neon", "syn_task_a"], ["gemini-4-neon", "syn_task_b"]],
                "predicted_effect": {
                    "expected_delta_by_cell": {
                        "gemini-4-neon::syn_task_a": 0.10,
                        "gemini-4-neon::syn_task_b": 0.08,
                    }
                },
                "provenance_failure_ids": fids,
            }
            # Non-prompt lever rejected by default in v1
            with self.assertRaises(GarageError) as ctx:
                validate_and_freeze_card(
                    workspace_dir=ws,
                    proposal=base_prop,
                    payload_text='{"wall_cap_sec": 4200, "turn_cap": 80, "tool_call_cap": 150}\n',
                    baseline_freeze=freeze_obj,
                )
            self.assertEqual(ctx.exception.code, "BENCH_LEVER_UNSUPPORTED")

            # Multi-lever change rejected
            multi_prop = {**base_prop, "change_type": "prompt_text", "modified_levers": ["prompt_text", "step_budget"]}
            with self.assertRaises(GarageError) as ctx2:
                validate_and_freeze_card(
                    workspace_dir=ws,
                    proposal=multi_prop,
                    payload_text="Updated prompt text.\n",
                    baseline_freeze=freeze_obj,
                )
            self.assertEqual(ctx2.exception.code, "REJECTED_MULTI_CHANGE")

            # Stale parent manifest rejected
            stale_prop = {**base_prop, "change_type": "prompt_text", "expected_parent_manifest_sha256": "0" * 64}
            with self.assertRaises(GarageError) as ctx3:
                validate_and_freeze_card(
                    workspace_dir=ws,
                    proposal=stale_prop,
                    payload_text="Updated prompt text.\n",
                    baseline_freeze=freeze_obj,
                )
            self.assertEqual(ctx3.exception.code, "REJECTED_STALE_CONTROL")

    def test_payload_independent_draw_and_write_once_freeze(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws1 = Path(tmp) / "ws1"
            ws2 = Path(tmp) / "ws2"
            # Failure IDs embed a second-resolution timestamp; pin it so both
            # workspaces cite identical provenance across a second boundary.
            with mock.patch("tools.garage.failure_miner.utc_compact", return_value="20260101T000000Z"):
                boot1, freeze1, fids1 = _seed_workspace_with_failures(ws1)
                boot2, freeze2, fids2 = _seed_workspace_with_failures(ws2)
            self.assertEqual(fids1, fids2)

            prop_template = {
                "slug": "unit_check",
                "expected_parent_manifest_sha256": boot1["control_manifest"]["control_manifest_sha256"],
                "change_type": "prompt_text",
                "target_cells": [["gemini-4-neon", "syn_task_a"], ["gemini-4-neon", "syn_task_b"]],
                "predicted_effect": {
                    "expected_delta_by_cell": {
                        "gemini-4-neon::syn_task_a": 0.12,
                        "gemini-4-neon::syn_task_b": 0.10,
                    }
                },
                "provenance_failure_ids": fids1,
            }
            card1 = validate_and_freeze_card(
                workspace_dir=ws1,
                proposal=prop_template,
                payload_text=(
                    "You are an engineering solver.\n"
                    "Inspect all constraints carefully before generating outputs.\n"
                    "Verify units, sign conventions, and boundary conditions before finishing.\n"
                ),
                baseline_freeze=freeze1,
            )
            card2 = validate_and_freeze_card(
                workspace_dir=ws2,
                proposal={**prop_template, "slug": "different_slug", "provenance_failure_ids": fids2},
                payload_text=(
                    "You are an engineering solver.\n"
                    "Always run an independent dimensional sanity check before saving artifacts.\n"
                    "Verify units and boundary conditions before finishing.\n"
                ),
                baseline_freeze=freeze2,
            )

            # Payload-independent draw: identical guard_cells & fresh_validation_cell!
            self.assertEqual(card1["guard_cells"], card2["guard_cells"])
            self.assertEqual(card1["fresh_validation_cell"], card2["fresh_validation_cell"])
            self.assertIsNotNone(card1["fresh_validation_cell"])

            # Fresh validation cell must be disjoint from target_cells U guard_cells
            disjoint_check = set(tuple(c) for c in card1["target_cells"]) | set(tuple(c) for c in card1["guard_cells"])
            self.assertNotIn(tuple(card1["fresh_validation_cell"]), disjoint_check)

            # Write-once card hash verified, and no mutable `status` field in card JSON.
            self.assertNotIn("status", card1)
            self.assertEqual(card1["card_sha256"], compute_card_sha256(card1))

    def test_exact_and_near_duplicate_retired_loser_exclusion(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            boot, freeze_obj, fids = _seed_workspace_with_failures(ws)
            msha = boot["control_manifest"]["control_manifest_sha256"]

            payload_v1 = (
                "You are an engineering solver.\n"
                "Inspect all constraints carefully before generating outputs.\n"
                "Verify units and boundary conditions before finishing.\n"
                "Perform a dedicated dimensional consistency audit across every formula and equation.\n"
            )
            prop = {
                "slug": "dim_audit",
                "expected_parent_manifest_sha256": msha,
                "change_type": "prompt_text",
                "target_cells": [["gemini-4-neon", "syn_task_a"], ["gemini-4-neon", "syn_task_b"]],
                "predicted_effect": {
                    "expected_delta_by_cell": {
                        "gemini-4-neon::syn_task_a": 0.12,
                        "gemini-4-neon::syn_task_b": 0.10,
                    }
                },
                "provenance_failure_ids": fids,
            }
            card1 = validate_and_freeze_card(
                workspace_dir=ws,
                proposal=prop,
                payload_text=payload_v1,
                baseline_freeze=freeze_obj,
            )

            # Exact duplicate rejected
            with self.assertRaises(GarageError) as ctx_dup:
                validate_and_freeze_card(
                    workspace_dir=ws,
                    proposal={**prop, "slug": "dim_audit_dup"},
                    payload_text=payload_v1,
                    baseline_freeze=freeze_obj,
                )
            self.assertEqual(ctx_dup.exception.code, "REJECTED_DUPLICATE_CARD")

            # Live near-duplicate rejected (Jaccard >= 0.80)
            payload_near = (
                "You are an engineering solver.\n"
                "Inspect all constraints carefully before generating outputs.\n"
                "Verify units and boundary conditions before finishing.\n"
                "Perform a dedicated dimensional consistency audit across every formula and equations.\n"
            )
            with self.assertRaises(GarageError) as ctx_live:
                validate_and_freeze_card(
                    workspace_dir=ws,
                    proposal={**prop, "slug": "dim_audit_near"},
                    payload_text=payload_near,
                    baseline_freeze=freeze_obj,
                )
            self.assertEqual(ctx_live.exception.code, "REJECTED_LIVE_NEAR_DUPLICATE")

            # Mark card1 RETIRED_LOSER -> near-duplicate loser rejected without override
            append_jsonl_chained(
                ws / "idea_ledger.jsonl",
                {
                    "event_type": "CARD_STATE_TRANSITION",
                    "card_id": card1["card_id"],
                    "from_state": "FROZEN_QUEUED",
                    "to_state": "RETIRED_LOSER",
                },
            )
            with self.assertRaises(GarageError) as ctx_loser:
                validate_and_freeze_card(
                    workspace_dir=ws,
                    proposal={**prop, "slug": "dim_audit_retry"},
                    payload_text=payload_near,
                    baseline_freeze=freeze_obj,
                )
            self.assertEqual(ctx_loser.exception.code, "REJECTED_NEAR_DUPLICATE_LOSER")

            # Explicit revision + approval override succeeds!
            card_rev = validate_and_freeze_card(
                workspace_dir=ws,
                proposal={
                    **prop,
                    "slug": "dim_audit_rev2",
                    "supersedes_or_revises_card_id": card1["card_id"],
                    "revision_rationale": "Adjusted wording after council feedback.",
                    "near_dup_loser_override_approved": True,
                },
                payload_text=payload_near,
                baseline_freeze=freeze_obj,
            )
            self.assertEqual(card_rev["supersedes_or_revises_card_id"], card1["card_id"])

    def test_calibration_reuse_owner_earliest_seq_tie_break(self) -> None:
        cals = [
            {
                "calibration_owner_id": "cal_later",
                "completed_event_seq": 42,
                "control_epoch": 0,
                "concurrency_c": 2,
                "candidate_model": "gpt-6.2-astra",
                "completed_passes": 3,
                "distinct_6h_windows": 3,
                "covered_cells": ["gpt-6.2-astra::t1", "gpt-6.2-astra::t2"],
            },
            {
                "calibration_owner_id": "cal_earlier",
                "completed_event_seq": 19,
                "control_epoch": 0,
                "concurrency_c": 2,
                "candidate_model": "gpt-6.2-astra",
                "completed_passes": 3,
                "distinct_6h_windows": 4,
                "covered_cells": ["gpt-6.2-astra::t1", "gpt-6.2-astra::t2", "gpt-6.2-astra::t3"],
            },
        ]
        owner = select_reusable_calibration_owner(
            completed_calibrations=cals,
            control_epoch=0,
            concurrency_c=2,
            candidate_model="gpt-6.2-astra",
            required_routed_cells=["gpt-6.2-astra::t1", "gpt-6.2-astra::t2"],
        )
        self.assertEqual(owner, "cal_earlier")


if __name__ == "__main__":
    unittest.main()
