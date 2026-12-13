"""Offline unit tests for JCS canonicalization, R1/R2/R4 classifiers, CHK-6, and failure_miner."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from tools.garage._common import (
    GarageError,
    canonical_json_bytes,
    read_jsonl,
    sha256_text,
    verify_jsonl_chain,
)
from tools.garage.failure_miner import (
    classify_oom_evidence,
    classify_pre_first_turn_disconnect,
    compute_attributed_lost_reward,
    evaluate_pair_retry_r2,
    mine_run,
    mine_runs_to_bank,
    verify_chk6_score,
    verify_oom_failure_receipt,
)


def _valid_oom_receipt(
    *,
    oom_phase: str = "SOLVING",
    mcp_calls: int = 4,
    exit_code: int = 137,
    baseline: int | None = 0,
    at_death: int | None = 1,
    official_reward: float = 0.0,
    valid: float = 0.0,
) -> dict:
    rec: dict = {
        "schema_version": "2.2.1",
        "receipt_type": "runner_zero_solver_oom",
        "run_id": "run_syn_oom_001",
        "pair_id": "pair_syn_001",
        "container_id": "ctr_syn_9999",
        "container_init_host_pid": 4242,
        "cgroup_parent": "docker-ctr_syn_9999.scope",
        "oom_phase": oom_phase,
        "mcp_bridge_tool_calls_dispatched": mcp_calls,
        "container_exit_code": exit_code,
        "weights_pinned": [0.40, 0.30, 0.30],
        "official_reward": official_reward,
        "valid": valid,
        "submetrics": {"mean_p": 0.0, "hard_pass_rate": 0.0, "mean_objective": 0.0},
    }
    if baseline is not None:
        rec["cgroup_oom_events_baseline"] = baseline
    if at_death is not None:
        rec["cgroup_oom_events_at_death"] = at_death
    return rec


_LOCAL_KERNEL_EXCERPT = (
    "Memory cgroup out of memory: Killed process 4242 (python) in docker-ctr_syn_9999.scope"
)
_GLOBAL_KERNEL_EXCERPT = (
    "Out of memory: Killed process 4242 (python) total-vm:16384000kB"
)


def _sample_control_run(
    *,
    run_id: str = "run_syn_001",
    task_id: str = "syn_thermal_pipe",
    model_id: str = "gemini-4-neon",
    official_reward: float = 0.52,
    valid: float = 1.0,
    mean_p: float = 0.70,
    hard_pass_rate: float = 0.40,
    mean_objective: float = 0.40,
    slot_status: str = "ACCEPTED",
    run_category: str = "valid_scored",
    scoring_source: str = "official_verifier",
    control_manifest_sha256: str = "a" * 64,
    instruction_sha256: str | None = None,
    lost_checks: list[str] | None = None,
    oom_receipt: dict | None = None,
    oom_kernel_excerpt_text: str | None = None,
) -> dict:
    return {
        "run_id": run_id,
        "pair_id": f"pair_{run_id}",
        "control_epoch": 0,
        "control_manifest_sha256": control_manifest_sha256,
        "evaluated_config_sha256": control_manifest_sha256,
        "pair_purpose": "EPOCH_BASELINE_AA",
        "arm_role": "A1",
        "cell_role": "C_tune",
        "model_id": model_id,
        "task_id": task_id,
        "instruction_sha256": instruction_sha256 or sha256_text(f"synthetic_instruction_{task_id}"),
        "valid_for_comparison": True,
        "slot_status": slot_status,
        "run_category": run_category,
        "scoring_source": scoring_source,
        "official_reward": official_reward,
        "submetrics": {
            "valid": valid,
            "mean_p": mean_p,
            "hard_pass_rate": hard_pass_rate,
            "mean_objective": mean_objective,
        },
        "weights": [0.40, 0.30, 0.30],
        "lost_checks": lost_checks if lost_checks is not None else ["hard_gate:max_stress_exceeded"],
        "hard_gate_cited": True,
        "oom_failure_receipt": oom_receipt,
        "oom_kernel_excerpt_text": oom_kernel_excerpt_text,
    }


class TestJcsAndClassifiers(unittest.TestCase):
    def test_rfc8785_normative_vector(self) -> None:
        raw = canonical_json_bytes({"b": "\u00b5", "a": 1, "d": -0.0, "c": 0.25})
        self.assertEqual(
            raw.hex(),
            "7b2261223a312c2262223a22c2b5222c2263223a302e32352c2264223a307d",
        )

    def test_r4_shared_oom_classifier_local_global_unknown(self) -> None:
        # Proved LOCAL solver OOM during SOLVING -> Rule 6a solver_failure_oom
        cls_local = classify_oom_evidence(
            oom_phase="SOLVING",
            mcp_bridge_tool_calls_dispatched=3,
            pid1_alive=False,
            container_id="ctr_syn_9999",
            cgroup_parent="docker-ctr_syn_9999.scope",
            container_init_host_pid=4242,
            cgroup_oom_events_baseline=0,
            cgroup_oom_events_at_death=1,
            kernel_excerpt_text=_LOCAL_KERNEL_EXCERPT,
        )
        self.assertEqual(cls_local.attribution, "LOCAL")
        self.assertEqual(cls_local.rule, "RULE_6A")

        rule_l, cat_l, _ = verify_oom_failure_receipt(
            _valid_oom_receipt(), kernel_excerpt_text=_LOCAL_KERNEL_EXCERPT
        )
        self.assertEqual((rule_l, cat_l), ("RULE_6A", "solver_failure_oom"))

        # Proved GLOBAL host OOM -> Rule 4 infra (even without receipt!)
        cls_global = classify_oom_evidence(
            oom_phase="SOLVING",
            mcp_bridge_tool_calls_dispatched=3,
            pid1_alive=False,
            container_id="ctr_syn_9999",
            cgroup_parent="docker-ctr_syn_9999.scope",
            container_init_host_pid=4242,
            cgroup_oom_events_baseline=0,
            cgroup_oom_events_at_death=0,
            kernel_excerpt_text=_GLOBAL_KERNEL_EXCERPT,
        )
        self.assertEqual(cls_global.attribution, "GLOBAL")
        self.assertEqual(cls_global.rule, "RULE_4")

        rule_g, cat_g, _ = verify_oom_failure_receipt(
            _valid_oom_receipt(baseline=0, at_death=0), kernel_excerpt_text=_GLOBAL_KERNEL_EXCERPT
        )
        self.assertEqual((rule_g, cat_g), ("RULE_4", "infra_failure_oom"))

        # Missing/ambiguous evidence -> UNKNOWN -> Rule 1b fail closed
        cls_unknown = classify_oom_evidence(
            oom_phase="SOLVING",
            mcp_bridge_tool_calls_dispatched=3,
            pid1_alive=False,
            container_id="ctr_syn_9999",
            container_init_host_pid=4242,
            cgroup_oom_events_baseline=None,
            cgroup_oom_events_at_death=None,
            kernel_excerpt_text="",
        )
        self.assertEqual(cls_unknown.attribution, "UNKNOWN")
        self.assertEqual(cls_unknown.rule, "RULE_1B")

        # LOCAL OOM with bad receipt schema (non-zero official_reward) -> Rule 5
        rule_bad, cat_bad, _ = verify_oom_failure_receipt(
            _valid_oom_receipt(official_reward=0.25), kernel_excerpt_text=_LOCAL_KERNEL_EXCERPT
        )
        self.assertEqual((rule_bad, cat_bad), ("RULE_5", "BLOCKED_RECONSTRUCTION_MISMATCH"))

        # Non-SOLVING phase (VERIFYING) -> Rule 4 infra
        rule_v, cat_v, _ = verify_oom_failure_receipt(
            _valid_oom_receipt(oom_phase="VERIFYING"), kernel_excerpt_text=_LOCAL_KERNEL_EXCERPT
        )
        self.assertEqual((rule_v, cat_v), ("RULE_4", "infra_failure_oom"))

    def test_r1_pre_first_turn_disconnect_and_injective_request_id(self) -> None:
        valid_tx_row = {
            "transport_seq": 1,
            "request_id": "req_001",
            "transport_outcome": "TCP_RESET_BEFORE_RESPONSE_HEADERS",
            "model_completion_bytes_received": 0,
            "http_response_headers_received": False,
            "http_status_or_null": None,
        }
        res = classify_pre_first_turn_disconnect(
            requested_model="gemini-4-neon",
            served_models=[],
            completed_requests_count=0,
            mcp_bridge_tool_calls_dispatched=0,
            workspace_artifacts_written=0,
            input_tokens=0,
            output_tokens=0,
            elapsed_wall_sec=18.5,
            copilot_spawn_state="SPAWNED_EXITED",
            copilot_rc=1,
            positive_fault_kind="MCP_STARTUP_DISCONNECT",
            transport_rows=[valid_tx_row],
        )
        self.assertEqual(res.rule, "RULE_2B")
        self.assertTrue(res.retryable_infra)

        # Null request_id violates injectivity -> Rule 1 BLOCKED_MODEL_ROUTE
        res_null = classify_pre_first_turn_disconnect(
            requested_model="gemini-4-neon",
            served_models=[],
            completed_requests_count=0,
            mcp_bridge_tool_calls_dispatched=0,
            workspace_artifacts_written=0,
            input_tokens=0,
            output_tokens=0,
            elapsed_wall_sec=12.0,
            copilot_spawn_state="SPAWNED_EXITED",
            copilot_rc=1,
            positive_fault_kind="MCP_STARTUP_DISCONNECT",
            transport_rows=[{**valid_tx_row, "request_id": None}],
        )
        self.assertEqual(res_null.run_category, "BLOCKED_MODEL_ROUTE")
        self.assertFalse(res_null.retryable_infra)

        # Exceeded 120s startup window -> Rule 1 BLOCKED_MODEL_ROUTE
        res_late = classify_pre_first_turn_disconnect(
            requested_model="gemini-4-neon",
            served_models=[],
            completed_requests_count=0,
            mcp_bridge_tool_calls_dispatched=0,
            workspace_artifacts_written=0,
            input_tokens=0,
            output_tokens=0,
            elapsed_wall_sec=145.0,
            copilot_spawn_state="SPAWNED_EXITED",
            copilot_rc=1,
            positive_fault_kind="MCP_STARTUP_DISCONNECT",
            transport_rows=[valid_tx_row],
        )
        self.assertEqual(res_late.run_category, "BLOCKED_MODEL_ROUTE")

    def test_r2_paired_retry_and_skew(self) -> None:
        r_ok = evaluate_pair_retry_r2(
            attempt_index=1,
            arm_a_category="infra_failure_oom",
            arm_b_category="valid_scored",
            launch_skew_sec=2.4,
        )
        self.assertEqual(r_ok.slot_status, "RETRY_REQUIRED_FULL_PAIR")
        self.assertTrue(r_ok.rerun_both_arms)

        r_skew = evaluate_pair_retry_r2(
            attempt_index=1,
            arm_a_category="valid_scored",
            arm_b_category="valid_scored",
            launch_skew_sec=6.1,
        )
        self.assertEqual(r_skew.slot_status, "RETRY_REQUIRED_FULL_PAIR")

        r_exhausted = evaluate_pair_retry_r2(
            attempt_index=2,
            arm_a_category="infra_failure_oom",
            arm_b_category="valid_scored",
            launch_skew_sec=1.0,
        )
        self.assertEqual(r_exhausted.slot_status, "UNRESOLVED_MISSING_INFRA")

        r_solver_fail = evaluate_pair_retry_r2(
            attempt_index=1,
            arm_a_category="solver_timeout",
            arm_b_category="valid_scored",
            launch_skew_sec=1.0,
        )
        self.assertEqual(r_solver_fail.slot_status, "ACCEPTED")

    def test_chk6_score_reconstruction(self) -> None:
        ok, _ = verify_chk6_score(
            official_reward=0.52, valid=1.0, mean_p=0.70, hard_pass_rate=0.40, mean_objective=0.40
        )
        self.assertTrue(ok)

        ok_rubric, _ = verify_chk6_score(
            official_reward=0.85,
            valid=1.0,
            mean_p=0.85,
            hard_pass_rate=0.0,
            mean_objective=0.0,
            weights=(1.0, 0.0, 0.0),
        )
        self.assertTrue(ok_rubric)

        bad, _ = verify_chk6_score(
            official_reward=0.99, valid=1.0, mean_p=0.70, hard_pass_rate=0.40, mean_objective=0.40
        )
        self.assertFalse(bad)


class TestFailureMiner(unittest.TestCase):
    def test_mine_valid_control_run_and_oom_rule6a(self) -> None:
        msha = "a" * 64
        run = _sample_control_run(control_manifest_sha256=msha)
        out = mine_run(run, active_control_manifest_sha256=msha, holdout_task_ids={"syn_holdout_1"})
        self.assertEqual(out.status, "MINED")
        assert out.record is not None
        self.assertEqual(out.record["record_scope"], "CONTROL_BASELINE")
        self.assertEqual(out.record["failure_class"], "constraint_or_geometry_violation")
        self.assertAlmostEqual(out.record["attributed_lost_reward"], 0.18, places=6)
        self.assertNotIn("raw_prompt", out.record)

        # Rule 6a verified solver-local OOM mines cleanly with attributed_lost_reward == 1.0
        oom_run = _sample_control_run(
            run_id="run_syn_oom_001",
            control_manifest_sha256=msha,
            official_reward=0.0,
            valid=0.0,
            mean_p=0.0,
            hard_pass_rate=0.0,
            mean_objective=0.0,
            run_category="solver_failure_oom",
            scoring_source="runner_zero_solver_oom",
            oom_receipt=_valid_oom_receipt(),
            oom_kernel_excerpt_text=_LOCAL_KERNEL_EXCERPT,
        )
        oom_out = mine_run(oom_run, active_control_manifest_sha256=msha)
        self.assertEqual(oom_out.status, "MINED")
        assert oom_out.record is not None
        self.assertEqual(oom_out.record["failure_class"], "solver_memory_exhaustion")
        self.assertAlmostEqual(oom_out.record["attributed_lost_reward"], 1.0, places=6)

        # Global OOM is rejected for mining (routes to Rule 4 infra)
        global_oom_run = _sample_control_run(
            run_id="run_syn_oom_global",
            control_manifest_sha256=msha,
            official_reward=0.0,
            valid=0.0,
            mean_p=0.0,
            hard_pass_rate=0.0,
            mean_objective=0.0,
            run_category="solver_failure_oom",
            scoring_source="runner_zero_solver_oom",
            oom_receipt=_valid_oom_receipt(baseline=0, at_death=0),
            oom_kernel_excerpt_text=_GLOBAL_KERNEL_EXCERPT,
        )
        g_out = mine_run(global_oom_run, active_control_manifest_sha256=msha)
        self.assertEqual(g_out.status, "REJECTED")
        self.assertIn("RULE_4", g_out.reason)

    def test_rejects_holdout_self_grading_and_zero_loss(self) -> None:
        msha = "a" * 64
        # Holdout task ID rejected
        holdout_run = _sample_control_run(task_id="syn_holdout_secret", control_manifest_sha256=msha)
        out_h = mine_run(holdout_run, active_control_manifest_sha256=msha, holdout_task_ids={"syn_holdout_secret"})
        self.assertEqual(out_h.status, "REJECTED")
        self.assertEqual(out_h.reason, "REJECTED_HOLDOUT_TASK")

        # Holdout instruction SHA-256 rejected even with renamed task_id
        h_sha = sha256_text("synthetic_holdout_instruction")
        holdout_hash_run = _sample_control_run(task_id="renamed_task", instruction_sha256=h_sha, control_manifest_sha256=msha)
        out_hh = mine_run(holdout_hash_run, active_control_manifest_sha256=msha, holdout_instruction_sha256s={h_sha})
        self.assertEqual(out_hh.status, "REJECTED")
        self.assertEqual(out_hh.reason, "REJECTED_HOLDOUT_TASK")

        # Model self-grading rejected
        self_graded = _sample_control_run(scoring_source="model_self_graded", control_manifest_sha256=msha)
        out_sg = mine_run(self_graded, active_control_manifest_sha256=msha)
        self.assertEqual(out_sg.status, "REJECTED")
        self.assertIn("REJECTED_SELF_GRADING_FORBIDDEN", out_sg.reason)

        # Perfect score skipped cleanly
        perfect = _sample_control_run(
            control_manifest_sha256=msha,
            official_reward=1.0,
            valid=1.0,
            mean_p=1.0,
            hard_pass_rate=1.0,
            mean_objective=1.0,
        )
        out_perf = mine_run(perfect, active_control_manifest_sha256=msha)
        self.assertEqual(out_perf.status, "SKIPPED")

    def test_mine_runs_to_bank_writes_hash_chained_jsonl(self) -> None:
        msha = "a" * 64
        with tempfile.TemporaryDirectory() as tmp:
            bank_path = Path(tmp) / "failure_bank.jsonl"
            runs = [
                _sample_control_run(run_id="r1", task_id="syn_task_a", control_manifest_sha256=msha),
                _sample_control_run(
                    run_id="r2",
                    task_id="syn_task_b",
                    control_manifest_sha256=msha,
                    official_reward=1.0,
                    mean_p=1.0,
                    hard_pass_rate=1.0,
                    mean_objective=1.0,
                ),
                _sample_control_run(run_id="r3", task_id="syn_holdout_x", control_manifest_sha256=msha),
            ]
            summary = mine_runs_to_bank(
                runs=runs,
                bank_path=bank_path,
                active_control_manifest_sha256=msha,
                holdout_task_ids={"syn_holdout_x"},
            )
            self.assertEqual(summary["mined_count"], 1)
            self.assertEqual(summary["skipped_count"], 1)
            self.assertEqual(summary["rejected_count"], 1)

            rows = read_jsonl(bank_path)
            self.assertEqual(len(rows), 1)
            ok_chain, errs = verify_jsonl_chain(bank_path)
            self.assertTrue(ok_chain, errs)


if __name__ == "__main__":
    unittest.main()
