"""Offline unit tests for council_runner (Tool 4) and idea_queue_promoter (Tool 5)."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from tools.garage._common import (
    GarageError,
    read_jsonl,
    sha256_text,
    strict_json_load_file,
    verify_jsonl_chain,
)
from tools.garage.council_runner import (
    COUNCIL_ROSTER,
    CouncilMemberTransportResult,
    MockCouncilTransport,
    assert_council_clearance_for_commit,
    compute_anti_shopping_case_key,
    open_council_convocation,
    record_owner_override,
    run_council_convocation,
)
from tools.garage.failure_miner import mine_runs_to_bank
from tools.garage.idea_card_validator import bootstrap_epoch0_control, validate_and_freeze_card
from tools.garage.idea_queue_promoter import (
    admit_card,
    allocate_rescheduled_slot_id,
    check_holdout_finalization_readiness,
    evaluate_fresh_validation_gate,
    evaluate_regression_sweep_gate,
    finalize_holdout_outcome,
    get_prior_sweep_exposed_cells,
    promote_winning_card,
    rank_frozen_cards,
    record_slot_disposition,
    record_slot_intent,
    refund_zero_contrast_card,
    rollback_control_epoch,
)


def _ok_member_response(model: str, verdict: str = "APPROVE", blocking: int = 0, issue: str = "") -> CouncilMemberTransportResult:
    body = (
        f"VERDICT: {verdict}\n"
        f"BLOCKING_COUNT: {blocking}\n"
        f"BLOCKING_ISSUES: {issue}\n"
        f"MAJOR_RISKS: none\n"
        f"EVIDENCE_SUMMARY: Verified synthetic evidence cleanly.\n"
    )
    return CouncilMemberTransportResult(
        requested_model=model,
        exit_code=0,
        stdout=body,
        usage_receipt={"served_models": [model], "tool_free": True, "tool_calls_total": 0},
    )


def _unanimous_transport() -> MockCouncilTransport:
    return MockCouncilTransport({m: _ok_member_response(m) for m in COUNCIL_ROSTER})


def _setup_workspace_and_card(ws: Path, slug: str = "verify_units") -> tuple[dict, dict, dict, list[str]]:
    model = "gemini-4-neon"
    baseline = {
        "concurrency_c": 2,
        "cells": {
            f"{model}::syn_t1": {"cell_role": "C_tune", "mean_reward": 0.50, "tau": 0.04, "mean_wall_hours": 0.30},
            f"{model}::syn_t2": {"cell_role": "C_tune", "mean_reward": 0.60, "tau": 0.04, "mean_wall_hours": 0.30},
            f"{model}::syn_t3": {"cell_role": "C_tune", "mean_reward": 0.65, "tau": 0.04, "mean_wall_hours": 0.30},
            f"{model}::syn_t4": {"cell_role": "C_tune", "mean_reward": 0.70, "tau": 0.04, "mean_wall_hours": 0.30},
            f"{model}::syn_g1": {"cell_role": "C_guard", "mean_reward": 0.99, "tau": 0.02, "mean_wall_hours": 0.20},
        },
    }
    base_prompt = "You are a solver.\nCheck inputs.\nReturn final answer.\n"
    boot = bootstrap_epoch0_control(
        workspace_dir=ws,
        prompt_text=base_prompt,
        default_model=model,
        baseline_freeze_by_c={"c2": baseline},
        epoch_selection_nonce="33" * 32,
    )
    msha = boot["control_manifest"]["control_manifest_sha256"]
    freeze_obj = strict_json_load_file(ws / "controls" / "historical_baseline_freeze_epoch_0_c2.json")

    runs = [
        {
            "run_id": f"r_{t}",
            "pair_id": f"pair_{t}",
            "control_epoch": 0,
            "control_manifest_sha256": msha,
            "evaluated_config_sha256": msha,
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
            "lost_checks": ["hard_gate:bounds_violation"],
            "hard_gate_cited": True,
        }
        for t in ("syn_t1", "syn_t2")
    ]
    mine_runs_to_bank(
        runs=runs,
        bank_path=ws / "failure_bank.jsonl",
        active_control_manifest_sha256=msha,
    )
    fids = [r["failure_id"] for r in read_jsonl(ws / "failure_bank.jsonl")]

    card = validate_and_freeze_card(
        workspace_dir=ws,
        proposal={
            "slug": slug,
            "expected_parent_manifest_sha256": msha,
            "change_type": "prompt_text",
            "target_cells": [[model, "syn_t1"], [model, "syn_t2"]],
            "predicted_effect": {
                "expected_delta_by_cell": {f"{model}::syn_t1": 0.14, f"{model}::syn_t2": 0.10}
            },
            "provenance_failure_ids": fids,
        },
        payload_text="You are a solver.\nCheck inputs and unit bounds explicitly.\nReturn final answer.\n",
        baseline_freeze=freeze_obj,
    )
    return boot, freeze_obj, card, fids


class TestCouncilRunner(unittest.TestCase):
    def test_receipt_verification_served_model_and_tool_free(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            # 1. Spoofed served_model -> UNVERIFIED_OR_NON_APPROVAL_FAILED -> DEGRADED_OUTAGE
            spoof_tx = MockCouncilTransport(
                {
                    "claude-opus-5.5": _ok_member_response("claude-opus-5.5"),
                    "gemini-4-neon": CouncilMemberTransportResult(
                        requested_model="gemini-4-neon",
                        exit_code=0,
                        stdout=_ok_member_response("gemini-4-neon").stdout,
                        usage_receipt={"served_models": ["gemini-3.8-flash"], "tool_free": True, "tool_calls_total": 0},
                    ),
                    "gpt-6.2-astra": _ok_member_response("gpt-6.2-astra"),
                }
            )
            out_spoof = run_council_convocation(
                workspace_dir=ws,
                decision_type="PROMOTION_APPROVAL",
                subject_payload={"card_id": "c1", "v": 1},
                case_identity={"card_id": "c1", "control_epoch": 0},
                packet_text="Review synthetic card c1.",
                transport=spoof_tx,
            )
            row = out_spoof["ledger_row"]
            self.assertEqual(row["panel_outcome"], "DEGRADED_OUTAGE")
            self.assertEqual(row["member_verdicts"]["gemini-4-neon"]["status"], "UNVERIFIED_OR_NON_APPROVAL_FAILED")
            self.assertIn("SERVED_MODEL_MISMATCH", row["member_verdicts"]["gemini-4-neon"]["failure_reason"])

            # 2. Non-zero tool calls -> TOOL_USE_DETECTED
            tool_tx = MockCouncilTransport(
                {
                    "claude-opus-5.5": _ok_member_response("claude-opus-5.5"),
                    "gemini-4-neon": _ok_member_response("gemini-4-neon"),
                    "gpt-6.2-astra": CouncilMemberTransportResult(
                        requested_model="gpt-6.2-astra",
                        exit_code=0,
                        stdout=_ok_member_response("gpt-6.2-astra").stdout,
                        usage_receipt={"served_models": ["gpt-6.2-astra"], "tool_free": False, "tool_calls_total": 2},
                    ),
                }
            )
            out_tool = run_council_convocation(
                workspace_dir=ws,
                decision_type="PROMOTION_APPROVAL",
                subject_payload={"card_id": "c2", "v": 1},
                case_identity={"card_id": "c2", "control_epoch": 0},
                packet_text="Review synthetic card c2.",
                transport=tool_tx,
            )
            row2 = out_tool["ledger_row"]
            self.assertEqual(row2["panel_outcome"], "DEGRADED_OUTAGE")
            self.assertIn("TOOL_USE_DETECTED", row2["member_verdicts"]["gpt-6.2-astra"]["failure_reason"])

    def test_anti_shopping_and_atomic_no_open_convocation_r14_gpt_b19(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            # Presentation-free anti_shopping_case_key ignores prose/rationale
            k1 = compute_anti_shopping_case_key("PROMOTION_APPROVAL", {"card_id": "c1", "control_epoch": 0, "prose": "A"})
            k2 = compute_anti_shopping_case_key("PROMOTION_APPROVAL", {"card_id": "c1", "control_epoch": 0, "prose": "B"})
            self.assertEqual(k1, k2)

            # Dissent locks case
            dissent_tx = MockCouncilTransport(
                {
                    "claude-opus-5.5": _ok_member_response("claude-opus-5.5"),
                    "gemini-4-neon": _ok_member_response("gemini-4-neon", "REQUEST_CHANGES", 1, "Weak guard check"),
                    "gpt-6.2-astra": _ok_member_response("gpt-6.2-astra"),
                }
            )
            d_out = run_council_convocation(
                workspace_dir=ws,
                decision_type="PROMOTION_APPROVAL",
                subject_payload={"card_id": "c1", "rev": 1},
                case_identity={"card_id": "c1", "control_epoch": 0},
                packet_text="Packet 1",
                transport=dissent_tx,
            )
            subj_sha = d_out["ledger_row"]["subject_sha256"]
            case_key = d_out["ledger_row"]["anti_shopping_case_key"]

            # Re-shopping exact same subject -> unanimous still blocked by ANTI_SHOPPING_BLOCKED!
            run_council_convocation(
                workspace_dir=ws,
                decision_type="PROMOTION_APPROVAL",
                subject_payload={"card_id": "c1", "rev": 1},
                case_identity={"card_id": "c1", "control_epoch": 0},
                packet_text="Rephrased persuasive packet",
                transport=_unanimous_transport(),
            )
            with self.assertRaises(GarageError) as ctx_shop:
                assert_council_clearance_for_commit(
                    ledger_rows=read_jsonl(ws / "idea_ledger.jsonl"),
                    decision_type="PROMOTION_APPROVAL",
                    subject_sha256=subj_sha,
                    anti_shopping_case_key=case_key,
                )
            self.assertEqual(ctx_shop.exception.code, "ANTI_SHOPPING_BLOCKED")

            # Explicit owner override unlocks it
            ov = record_owner_override(
                workspace_dir=ws,
                decision_type="PROMOTION_APPROVAL",
                convocation_id=d_out["ledger_row"]["convocation_id"],
                subject_sha256=subj_sha,
                anti_shopping_case_key=case_key,
                override_reason="Verified guard margin independently.",
            )
            cleared = assert_council_clearance_for_commit(
                ledger_rows=read_jsonl(ws / "idea_ledger.jsonl"),
                decision_type="PROMOTION_APPROVAL",
                subject_sha256=subj_sha,
                anti_shopping_case_key=case_key,
                owner_override_decision_id=ov["override_decision_id"],
            )
            self.assertTrue(cleared["cleared"])

            # Atomic "no open convocation" check (R14-GPT-B19): opening a convocation on same case_key blocks commit!
            open_council_convocation(
                workspace_dir=ws,
                decision_type="PROMOTION_APPROVAL",
                subject_payload={"card_id": "c1", "rev": 2},
                case_identity={"card_id": "c1", "control_epoch": 0},
                packet_text="New open convocation",
            )
            with self.assertRaises(GarageError) as ctx_open:
                assert_council_clearance_for_commit(
                    ledger_rows=read_jsonl(ws / "idea_ledger.jsonl"),
                    decision_type="PROMOTION_APPROVAL",
                    subject_sha256=subj_sha,
                    anti_shopping_case_key=case_key,
                    owner_override_decision_id=ov["override_decision_id"],
                )
            self.assertEqual(ctx_open.exception.code, "OPEN_CONVOCATION_EXISTS")


class TestQueueAndPromoter(unittest.TestCase):
    def test_clean_reschedule_ids_r14_opus_nb6(self) -> None:
        s1, root, g1 = allocate_rescheduled_slot_id("slot_e0_c1_p0")
        self.assertEqual((s1, root, g1), ("slot_e0_c1_p0:res_g1", "slot_e0_c1_p0", 1))
        # Passing prior successor ID produces :res_g2, NEVER :res_g1:res_g2!
        s2, root2, g2 = allocate_rescheduled_slot_id(s1, existing_slot_ids=[s1])
        self.assertEqual((s2, root2, g2), ("slot_e0_c1_p0:res_g2", "slot_e0_c1_p0", 2))
        self.assertNotIn(":res_g1:res_g2", s2)

    def test_ranker_caps_and_zero_contrast_refund(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            boot, freeze_obj, card1, fids = _setup_workspace_and_card(ws, slug="card_one")
            msha = boot["control_manifest"]["control_manifest_sha256"]
            card2 = validate_and_freeze_card(
                workspace_dir=ws,
                proposal={
                    "slug": "card_two",
                    "expected_parent_manifest_sha256": msha,
                    "change_type": "prompt_text",
                    "target_cells": [["gemini-4-neon", "syn_t1"], ["gemini-4-neon", "syn_t2"]],
                    "predicted_effect": {
                        "expected_delta_by_cell": {
                            "gemini-4-neon::syn_t1": 0.30,
                            "gemini-4-neon::syn_t2": 0.25,
                        }
                    },
                    "provenance_failure_ids": fids,
                },
                payload_text="You are a solver.\nCheck inputs.\nVerify conservation laws and numerical residuals.\nReturn final answer.\n",
                baseline_freeze=freeze_obj,
            )
            ranked = rank_frozen_cards([card1, card2], baseline_cells=freeze_obj["cells"])
            self.assertEqual(ranked[0]["card_id"], card2["card_id"])

            # Admit card2 with tight cap k_max_epoch=1
            admit_card(workspace_dir=ws, card_id=card2["card_id"], k_max_epoch=1)

            # Refund forbidden when >= 1 accepted contrast was observed
            with self.assertRaises(GarageError) as ctx_ref:
                refund_zero_contrast_card(workspace_dir=ws, card_id=card2["card_id"], finalized_accepted_contrasts=1)
            self.assertEqual(ctx_ref.exception.code, "REFUND_FORBIDDEN_CONTRAST_OBSERVED")

            # Zero-contrast refund succeeds and frees cap & bench slot
            refund_zero_contrast_card(workspace_dir=ws, card_id=card2["card_id"], finalized_accepted_contrasts=0)
            st = strict_json_load_file(ws / "controls" / "control_state.json")
            self.assertEqual(st["k_epoch"], 0)
            self.assertEqual(st["k_cum"], 0)

            # Now admit card1 and verify per-cell epoch cap enforcement when k_max_cell_epoch=1
            admit_card(workspace_dir=ws, card_id=card1["card_id"], k_max_cell_epoch=1)
            # Retire card1 via failing fresh validation so bench slot frees up
            res_fail = evaluate_fresh_validation_gate(
                workspace_dir=ws,
                card_id=card1["card_id"],
                fresh_deltas=[-0.02, -0.01],
                fresh_tau=0.04,
                primary_deltas_by_cell={"gemini-4-neon::syn_t1": 0.01, "gemini-4-neon::syn_t2": 0.01},
                primary_tau_by_cell={"gemini-4-neon::syn_t1": 0.04, "gemini-4-neon::syn_t2": 0.04},
            )
            self.assertFalse(res_fail["passed"])
            self.assertEqual(res_fail["to_state"], "RETIRED_LOSER")

            # Admitting card2 on same cell exceeds k_max_cell_epoch=1
            with self.assertRaises(GarageError) as ctx_cap:
                admit_card(workspace_dir=ws, card_id=card2["card_id"], k_max_cell_epoch=1)
            self.assertEqual(ctx_cap.exception.code, "CAP_EXCEEDED_CELL_EPOCH")

    def test_end_to_end_fresh_gate_sweep_cas_promote_holdout_and_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            boot, _, card, _ = _setup_workspace_and_card(ws, slug="winner_card")
            cid = card["card_id"]

            # 1. Admit -> R=2 Fresh Validation Path A pass -> Regression Sweep pass
            admit_card(workspace_dir=ws, card_id=cid)
            fresh_res = evaluate_fresh_validation_gate(
                workspace_dir=ws,
                card_id=cid,
                fresh_deltas=[0.015, 0.025],  # delta_bar = 0.020 >= 0.25 * 0.04 (0.010)
                fresh_tau=0.04,
                primary_deltas_by_cell={"gemini-4-neon::syn_t1": 0.12, "gemini-4-neon::syn_t2": 0.09},
                primary_tau_by_cell={"gemini-4-neon::syn_t1": 0.04, "gemini-4-neon::syn_t2": 0.04},
            )
            self.assertTrue(fresh_res["passed"])
            self.assertEqual(fresh_res["outcome"], "PASS_PATH_A")

            sweep_res = evaluate_regression_sweep_gate(
                workspace_dir=ws,
                card_id=cid,
                sweep_cell_results=[
                    {"cell_id": "gemini-4-neon::syn_g1", "cell_role": "C_guard", "delta_bar": 0.0, "tau": 0.02, "treat_mean": 0.99},
                    {"cell_id": "gemini-4-neon::syn_t4", "cell_role": "C_tune", "delta_bar": 0.02, "tau": 0.04},
                ],
            )
            self.assertTrue(sweep_res["passed"])
            self.assertEqual(sweep_res["to_state"], "TUNING_WINNER_PENDING_APPROVAL")
            # R14-GPT-B16: persisted phase + cell_id drives prior_sweep_exposed
            exposed = get_prior_sweep_exposed_cells(read_jsonl(ws / "idea_ledger.jsonl"), control_epoch=0, card_id=cid)
            self.assertEqual(exposed, ["gemini-4-neon::syn_g1", "gemini-4-neon::syn_t4"])

            # 2. Unanimous 3-model council approval for PROMOTION_APPROVAL
            run_council_convocation(
                workspace_dir=ws,
                decision_type="PROMOTION_APPROVAL",
                subject_payload=card["card_sha256"],
                case_identity={
                    "card_id": cid,
                    "control_epoch": 0,
                    "control_manifest_sha256": boot["control_manifest"]["control_manifest_sha256"],
                },
                packet_text="Promotion approval packet for winner_card.",
                transport=_unanimous_transport(),
            )
            # Note: promote_winning_card checks subject_sha256 == card["card_sha256"];
            # pass exact subject_sha256 via matching card dict or direct convocation:
            # Let's convene with the card dict (same canonical_sha256? No, card includes card_sha256;
            # let's test the exact API contract by passing the card minus self-hash keys).
            card_subject = {k: v for k, v in card.items() if k not in ("canonical_card_sha256", "card_sha256")}
            run_council_convocation(
                workspace_dir=ws,
                decision_type="PROMOTION_APPROVAL",
                subject_payload=card_subject,
                case_identity={
                    "card_id": cid,
                    "control_epoch": 0,
                    "control_manifest_sha256": boot["control_manifest"]["control_manifest_sha256"],
                },
                packet_text="Promotion approval packet with exact card subject.",
                transport=_unanimous_transport(),
            )

            # 3. Atomic CAS Promotion: Epoch 0 -> Epoch 1
            promo = promote_winning_card(workspace_dir=ws, card_id=cid, require_council=True)
            self.assertEqual(promo["new_control_epoch"], 1)
            self.assertTrue((ws / "controls" / "control_manifest_epoch_1.json").exists())

            st1 = strict_json_load_file(ws / "controls" / "control_state.json")
            self.assertEqual(st1["control_epoch"], 1)
            self.assertEqual(st1["k_epoch"], 0)
            self.assertEqual(st1["k_cum"], 1)
            self.assertEqual(st1["head_holdout_status"], "UNCONFIRMED_PENDING_HOLDOUT")

            # 4. Holdout Finalization Readiness Predicate (R14-GPT-B07)
            record_slot_intent(
                workspace_dir=ws,
                slot_id="ho_e1_h1_p0",
                card_id=cid,
                control_epoch=1,
                phase="HOLDOUT_CONFIRMATION",
                cell_id="gemini-4-neon::syn_holdout_1",
                pair_index=0,
            )
            record_slot_intent(
                workspace_dir=ws,
                slot_id="ho_e1_h1_p1",
                card_id=cid,
                control_epoch=1,
                phase="HOLDOUT_CONFIRMATION",
                cell_id="gemini-4-neon::syn_holdout_1",
                pair_index=1,
            )
            # Only 1 of 2 slots accepted -> NOT READY
            record_slot_disposition(
                workspace_dir=ws,
                slot_id="ho_e1_h1_p0",
                card_id=cid,
                control_epoch=1,
                phase="HOLDOUT_CONFIRMATION",
                cell_id="gemini-4-neon::syn_holdout_1",
                disposition="ACCEPTED",
                delta=0.06,
            )
            with self.assertRaises(GarageError) as ctx_ho:
                finalize_holdout_outcome(
                    workspace_dir=ws,
                    control_epoch=1,
                    required_holdout_cells=["gemini-4-neon::syn_holdout_1"],
                    holdout_status="CONFIRMED_HOLDOUT",
                )
            self.assertEqual(ctx_ho.exception.code, "HOLDOUT_NOT_READY_FOR_FINALIZATION")

            # Second slot accepted -> READY -> writes HOLDOUT_FINALIZATION_FENCE + HOLDOUT_OUTCOME_FINALIZED
            record_slot_disposition(
                workspace_dir=ws,
                slot_id="ho_e1_h1_p1",
                card_id=cid,
                control_epoch=1,
                phase="HOLDOUT_CONFIRMATION",
                cell_id="gemini-4-neon::syn_holdout_1",
                disposition="ACCEPTED",
                delta=0.05,
            )
            ho_res = finalize_holdout_outcome(
                workspace_dir=ws,
                control_epoch=1,
                required_holdout_cells=["gemini-4-neon::syn_holdout_1"],
                holdout_status="CONFIRMED_HOLDOUT",
            )
            self.assertLess(ho_res["fence_seq"], ho_res["finalized_seq"])

            # 5. Monotonic Forward Rollback: Epoch 1 -> Epoch 2 restoring Epoch 0 levers
            rb = rollback_control_epoch(workspace_dir=ws, target_epoch=0, reason="synthetic_rollback_test")
            self.assertEqual(rb["new_control_epoch"], 2)
            self.assertEqual(rb["head_holdout_status"], "CONFIRMED_HOLDOUT")
            m0 = strict_json_load_file(ws / "controls" / "control_manifest_epoch_0.json")
            m2 = strict_json_load_file(ws / "controls" / "control_manifest_epoch_2.json")
            self.assertEqual(m2["prompt_text"], m0["prompt_text"])
            self.assertEqual(m2["rolled_back_to_epoch"], 0)
            ok_chain, errs = verify_jsonl_chain(ws / "idea_ledger.jsonl")
            self.assertTrue(ok_chain, errs)

    def test_cas_promotion_destination_hash_mismatch_halts_without_overwrite(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            _, _, card, _ = _setup_workspace_and_card(ws, slug="cas_halt_card")
            cid = card["card_id"]
            admit_card(workspace_dir=ws, card_id=cid)
            evaluate_fresh_validation_gate(
                workspace_dir=ws,
                card_id=cid,
                fresh_deltas=[0.02, 0.02],
                fresh_tau=0.04,
                primary_deltas_by_cell={"gemini-4-neon::syn_t1": 0.12, "gemini-4-neon::syn_t2": 0.09},
                primary_tau_by_cell={"gemini-4-neon::syn_t1": 0.04, "gemini-4-neon::syn_t2": 0.04},
            )
            evaluate_regression_sweep_gate(
                workspace_dir=ws,
                card_id=cid,
                sweep_cell_results=[
                    {"cell_id": "gemini-4-neon::syn_g1", "cell_role": "C_guard", "delta_bar": 0.0, "tau": 0.02, "treat_mean": 0.99},
                ],
            )

            # Plant a pre-existing rogue destination manifest with mismatched content!
            rogue_path = ws / "controls" / "control_manifest_epoch_1.json"
            rogue_content = '{"rogue": true}\n'
            rogue_path.write_text(rogue_content, encoding="utf-8")

            with self.assertRaises(GarageError) as ctx:
                promote_winning_card(workspace_dir=ws, card_id=cid, require_council=False)
            self.assertEqual(ctx.exception.code, "HALTED_INTEGRITY_REVIEW")

            # Verify pre-existing file was NEVER overwritten!
            self.assertEqual(rogue_path.read_text(encoding="utf-8"), rogue_content)
            # Verify workspace entered HALTED_INTEGRITY_REVIEW in both state and ledger
            st = strict_json_load_file(ws / "controls" / "control_state.json")
            self.assertTrue(st["halted_integrity_review"])
            rows = read_jsonl(ws / "idea_ledger.jsonl")
            self.assertEqual(rows[-1]["event_type"], "HALTED_INTEGRITY_REVIEW")
            ok_chain, errs = verify_jsonl_chain(ws / "idea_ledger.jsonl")
            self.assertTrue(ok_chain, errs)


if __name__ == "__main__":
    unittest.main()
