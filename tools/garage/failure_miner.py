"""Stage 1 deterministic failure miner and R1/R2/R4 run classifiers (v2.2.1).

Reads only finalized ACCEPTED scored runs on allowed tuning cells (official
verifier metrics.json or verified R4 Rule 6a solver OOM receipts; never holdout
tasks, never model self-grading) and emits normalized, gated-text-free failure
records into failure_bank.jsonl.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from ._common import (
    SCHEMA_VERSION,
    FileLock,
    GarageError,
    append_jsonl_chained,
    format_cell_id,
    sha256_file,
    strict_json_load_file,
    utc_compact,
    utc_now_iso,
)
from .card_linter import PROFILE_A_AUTHORING, LeakageLinter

DEFAULT_COMPOSITE_WEIGHTS = (0.40, 0.30, 0.30)
DETERMINISTIC_ONLY_WEIGHTS = (1.0, 0.0, 0.0)
CHK6_TOLERANCE = 1e-6
STARTUP_FAULT_WINDOW_SEC = 120.0
MAX_LAUNCH_SKEW_SEC = 5.0

VALID_FAILURE_CLASSES = frozenset(
    {
        "verification_budget_dilution",
        "schema_or_key_mismatch",
        "output_token_ceiling",
        "timeout_or_step_exhaustion",
        "solver_memory_exhaustion",
        "tool_or_env_misuse",
        "constraint_or_geometry_violation",
        "deliverable_packaging_error",
        "other_documented",
    }
)

SCORED_RUN_CATEGORIES = frozenset(
    {
        "solver_failure_oom",  # Rule 6a
        "solver_timeout",  # Rule 6
        "solver_failure_output_token_ceiling",  # Rule 7
        "solver_failure_zero_deliverables",  # Rule 8
        "valid_scored",  # Rule 9
    }
)

PROVED_NON_RESPONSE_OUTCOMES = frozenset(
    {
        "SOCKET_ABORTED_BY_RUNNER_KILL",
        "DNS_RESOLUTION_FAILURE",
        "TCP_CONNECT_REFUSED",
        "TCP_CONNECT_TIMEOUT",
        "TCP_RESET_BEFORE_RESPONSE_HEADERS",
        "TLS_HANDSHAKE_FAILURE",
        "PRE_HEADER_READ_TIMEOUT",
        "HTTP_ERROR_NO_COMPLETION_BODY",
    }
)

TRANSIENT_HTTP_STATUSES = frozenset({408, 429, 500, 502, 503, 504})

PRE_FIRST_TURN_FAULT_KINDS = frozenset(
    {
        "MCP_STARTUP_DISCONNECT",
        "DOCKER_DAEMON_PRE_EXEC",
        "PRE_FIRST_TURN_TRANSPORT_ERROR",
        "PRE_FIRST_TURN_INFRA_OOM",
    }
)


@dataclass(frozen=True)
class OomClassification:
    """Result of shared raw-evidence OOM attribution (R14-GPT-B01)."""

    attribution: str  # "LOCAL" | "GLOBAL" | "UNKNOWN"
    rule: str  # "RULE_6A" | "RULE_4" | "RULE_1B" | "CHILD_ONLY_RECOVERED"
    run_category: str
    is_solver_oom: bool
    is_infra_oom: bool
    oom_attribution_unavailable: bool
    cgroup_local_oom_delta: int | None
    reason: str


def _has_cgroup_local_kernel_match(
    excerpt: str,
    *,
    container_id: str,
    cgroup_parent: str,
    container_init_host_pid: int,
) -> bool:
    if not excerpt:
        return False
    low = excerpt.lower()
    if "memory cgroup out of memory" not in low:
        return False
    pid_str = str(container_init_host_pid)
    has_pid = f"pid {pid_str}" in low or f"process {pid_str}" in low or f"({pid_str})" in low or pid_str in low
    has_scope = (bool(container_id) and container_id.lower() in low) or (
        bool(cgroup_parent) and cgroup_parent.lower() in low
    )
    return has_pid and has_scope


def _has_global_host_kernel_match(excerpt: str, *, container_init_host_pid: int | None) -> bool:
    if not excerpt:
        return False
    low = excerpt.lower()
    if "memory cgroup out of memory" in low:
        return False
    has_global_phrase = (
        "out of memory: killed process" in low
        or "global oom" in low
        or "host oom" in low
        or "invoked oom-killer" in low
    )
    if not has_global_phrase:
        return False
    if container_init_host_pid is None:
        return True
    return str(container_init_host_pid) in low or "dockerd" in low or "containerd" in low


def classify_oom_evidence(
    *,
    oom_phase: str,
    mcp_bridge_tool_calls_dispatched: int,
    pid1_alive: bool,
    container_id: str = "",
    cgroup_parent: str = "",
    container_init_host_pid: int | None = None,
    cgroup_oom_events_baseline: int | None = None,
    cgroup_oom_events_at_death: int | None = None,
    kernel_excerpt_text: str | None = None,
    cgroup_snapshots_path: str | Path | None = None,
    cgroup_snapshots_expected_sha256: str | None = None,
    kernel_excerpt_path: str | Path | None = None,
    kernel_excerpt_expected_sha256: str | None = None,
    victim_scope: str = "TASK_CONTAINER",
) -> OomClassification:
    """Shared raw-evidence OOM classifier returning LOCAL | GLOBAL | UNKNOWN (R14-GPT-B01).

    Evaluates raw cgroup and kernel OOM evidence BEFORE requiring solver
    oom_failure_receipt.json so proved GLOBAL OOM cleanly routes to Rule 4
    instead of failing closed at Rule 1b.
    """
    # Child-only in-container OOM while PID 1 stayed alive: session continues normally.
    if pid1_alive and victim_scope == "TASK_CONTAINER":
        return OomClassification(
            attribution="LOCAL",
            rule="CHILD_ONLY_RECOVERED",
            run_category="child_oom_recovered",
            is_solver_oom=False,
            is_infra_oom=False,
            oom_attribution_unavailable=False,
            cgroup_local_oom_delta=None,
            reason="In-container child OOM with PID 1 alive; session continues under Rules 6-9.",
        )

    # Host/daemon victim or non-solving phase or pre-first-tool solving OOM -> Rule 4 infra.
    if victim_scope == "HOST_OR_DAEMON" or oom_phase in {
        "PRE_SOLVE",
        "WAIT_VERIFIER_CAPACITY",
        "VERIFYING",
        "HOST_OR_DAEMON",
    }:
        return OomClassification(
            attribution="GLOBAL",
            rule="RULE_4",
            run_category="infra_failure_oom",
            is_solver_oom=False,
            is_infra_oom=True,
            oom_attribution_unavailable=False,
            cgroup_local_oom_delta=0 if oom_phase == "HOST_OR_DAEMON" else None,
            reason=f"Non-solver OOM in phase={oom_phase}, victim={victim_scope} routes to Rule 4 infra.",
        )

    if oom_phase == "SOLVING" and mcp_bridge_tool_calls_dispatched <= 0:
        return OomClassification(
            attribution="GLOBAL",
            rule="RULE_4",
            run_category="infra_failure_oom",
            is_solver_oom=False,
            is_infra_oom=True,
            oom_attribution_unavailable=False,
            cgroup_local_oom_delta=None,
            reason="Pre-first-tool OOM during SOLVING (0 dispatched tool calls) routes to Rule 4 infra.",
        )

    # Unexpected container-killing OOM during SOLVING with >= 1 dispatched tool call:
    # verify raw evidence files (if provided by path) and re-derive attribution.
    if cgroup_snapshots_path is not None:
        p_snap = Path(cgroup_snapshots_path)
        if not p_snap.exists():
            return OomClassification(
                attribution="UNKNOWN",
                rule="RULE_1B",
                run_category="BLOCKED_UNATTRIBUTED_OOM",
                is_solver_oom=False,
                is_infra_oom=False,
                oom_attribution_unavailable=True,
                cgroup_local_oom_delta=None,
                reason="Missing cgroup_memory_events_snapshots.json.",
            )
        if cgroup_snapshots_expected_sha256 and sha256_file(p_snap) != cgroup_snapshots_expected_sha256:
            return OomClassification(
                attribution="UNKNOWN",
                rule="RULE_1B",
                run_category="BLOCKED_UNATTRIBUTED_OOM",
                is_solver_oom=False,
                is_infra_oom=False,
                oom_attribution_unavailable=True,
                cgroup_local_oom_delta=None,
                reason="SHA-256 mismatch on cgroup_memory_events_snapshots.json.",
            )
        try:
            snap_data = strict_json_load_file(p_snap)
            if cgroup_oom_events_baseline is None and "cgroup_oom_events_baseline" in snap_data:
                cgroup_oom_events_baseline = int(snap_data["cgroup_oom_events_baseline"])
            if cgroup_oom_events_at_death is None and "cgroup_oom_events_at_death" in snap_data:
                cgroup_oom_events_at_death = int(snap_data["cgroup_oom_events_at_death"])
        except Exception:
            return OomClassification(
                attribution="UNKNOWN",
                rule="RULE_1B",
                run_category="BLOCKED_UNATTRIBUTED_OOM",
                is_solver_oom=False,
                is_infra_oom=False,
                oom_attribution_unavailable=True,
                cgroup_local_oom_delta=None,
                reason="Unreadable cgroup_memory_events_snapshots.json.",
            )

    if kernel_excerpt_path is not None:
        p_kern = Path(kernel_excerpt_path)
        if not p_kern.exists():
            return OomClassification(
                attribution="UNKNOWN",
                rule="RULE_1B",
                run_category="BLOCKED_UNATTRIBUTED_OOM",
                is_solver_oom=False,
                is_infra_oom=False,
                oom_attribution_unavailable=True,
                cgroup_local_oom_delta=None,
                reason="Missing oom_kernel_excerpt.txt.",
            )
        if kernel_excerpt_expected_sha256 and sha256_file(p_kern) != kernel_excerpt_expected_sha256:
            return OomClassification(
                attribution="UNKNOWN",
                rule="RULE_1B",
                run_category="BLOCKED_UNATTRIBUTED_OOM",
                is_solver_oom=False,
                is_infra_oom=False,
                oom_attribution_unavailable=True,
                cgroup_local_oom_delta=None,
                reason="SHA-256 mismatch on oom_kernel_excerpt.txt.",
            )
        kernel_excerpt_text = p_kern.read_text(encoding="utf-8")

    excerpt = kernel_excerpt_text or ""
    if cgroup_oom_events_baseline is None or cgroup_oom_events_at_death is None:
        # Even if cgroup counter was unavailable, check whether kernel explicitly proved a global host OOM.
        if _has_global_host_kernel_match(excerpt, container_init_host_pid=container_init_host_pid):
            return OomClassification(
                attribution="GLOBAL",
                rule="RULE_4",
                run_category="infra_failure_oom",
                is_solver_oom=False,
                is_infra_oom=True,
                oom_attribution_unavailable=False,
                cgroup_local_oom_delta=None,
                reason="Kernel excerpt positively attributes kill to global/host OOM.",
            )
        return OomClassification(
            attribution="UNKNOWN",
            rule="RULE_1B",
            run_category="BLOCKED_UNATTRIBUTED_OOM",
            is_solver_oom=False,
            is_infra_oom=False,
            oom_attribution_unavailable=True,
            cgroup_local_oom_delta=None,
            reason="Missing cgroup OOM event counters during SOLVING.",
        )

    delta = int(cgroup_oom_events_at_death) - int(cgroup_oom_events_baseline)
    if delta < 0:
        return OomClassification(
            attribution="UNKNOWN",
            rule="RULE_1B",
            run_category="BLOCKED_UNATTRIBUTED_OOM",
            is_solver_oom=False,
            is_infra_oom=False,
            oom_attribution_unavailable=True,
            cgroup_local_oom_delta=delta,
            reason="Negative cgroup OOM counter delta (contradictory raw evidence).",
        )

    local_kernel = (
        container_init_host_pid is not None
        and _has_cgroup_local_kernel_match(
            excerpt,
            container_id=container_id,
            cgroup_parent=cgroup_parent,
            container_init_host_pid=int(container_init_host_pid),
        )
    )
    global_kernel = _has_global_host_kernel_match(excerpt, container_init_host_pid=container_init_host_pid)

    if delta > 0 and local_kernel and not global_kernel:
        return OomClassification(
            attribution="LOCAL",
            rule="RULE_6A",
            run_category="solver_failure_oom",
            is_solver_oom=True,
            is_infra_oom=False,
            oom_attribution_unavailable=False,
            cgroup_local_oom_delta=delta,
            reason="Positive cgroup OOM delta and correlated kernel cgroup kill of container PID 1.",
        )

    if (delta == 0 and global_kernel) or (global_kernel and not local_kernel):
        return OomClassification(
            attribution="GLOBAL",
            rule="RULE_4",
            run_category="infra_failure_oom",
            is_solver_oom=False,
            is_infra_oom=True,
            oom_attribution_unavailable=False,
            cgroup_local_oom_delta=delta,
            reason="Proved non-cgroup global/host OOM routes to Rule 4 infra.",
        )

    return OomClassification(
        attribution="UNKNOWN",
        rule="RULE_1B",
        run_category="BLOCKED_UNATTRIBUTED_OOM",
        is_solver_oom=False,
        is_infra_oom=False,
        oom_attribution_unavailable=True,
        cgroup_local_oom_delta=delta,
        reason="Unattributable or contradictory solver-phase OOM evidence fails closed at Rule 1b.",
    )


def verify_oom_failure_receipt(
    receipt: Mapping[str, Any],
    *,
    kernel_excerpt_text: str | None = None,
    base_dir: str | Path | None = None,
) -> tuple[str, str, OomClassification]:
    """Verify a Rule 6a oom_failure_receipt.json using unified R4(4) + R14-GPT-B01 precedence.

    Returns (rule, run_category, oom_classification):
      - GLOBAL raw evidence -> ("RULE_4", "infra_failure_oom", ...)
      - UNKNOWN raw evidence -> ("RULE_1B", "BLOCKED_UNATTRIBUTED_OOM", ...)
      - LOCAL raw evidence + invalid receipt schema/fields -> ("RULE_5", "BLOCKED_RECONSTRUCTION_MISMATCH", ...)
      - LOCAL raw evidence + valid receipt -> ("RULE_6A", "solver_failure_oom", ...)
    """
    snap_path: Path | None = None
    kern_path: Path | None = None
    if receipt.get("cgroup_snapshots_path"):
        p = Path(str(receipt["cgroup_snapshots_path"]))
        snap_path = (Path(base_dir) / p) if (base_dir and not p.is_absolute()) else p
    if kernel_excerpt_text is None and receipt.get("oom_kernel_excerpt_path"):
        p = Path(str(receipt["oom_kernel_excerpt_path"]))
        kern_path = (Path(base_dir) / p) if (base_dir and not p.is_absolute()) else p

    cls = classify_oom_evidence(
        oom_phase=str(receipt.get("oom_phase", "")),
        mcp_bridge_tool_calls_dispatched=int(receipt.get("mcp_bridge_tool_calls_dispatched", 0)),
        pid1_alive=False,
        container_id=str(receipt.get("container_id", "")),
        cgroup_parent=str(receipt.get("cgroup_parent", "")),
        container_init_host_pid=(
            int(receipt["container_init_host_pid"]) if receipt.get("container_init_host_pid") is not None else None
        ),
        cgroup_oom_events_baseline=(
            int(receipt["cgroup_oom_events_baseline"])
            if receipt.get("cgroup_oom_events_baseline") is not None
            else None
        ),
        cgroup_oom_events_at_death=(
            int(receipt["cgroup_oom_events_at_death"])
            if receipt.get("cgroup_oom_events_at_death") is not None
            else None
        ),
        kernel_excerpt_text=kernel_excerpt_text,
        cgroup_snapshots_path=snap_path,
        cgroup_snapshots_expected_sha256=receipt.get("cgroup_snapshots_sha256"),
        kernel_excerpt_path=kern_path,
        kernel_excerpt_expected_sha256=receipt.get("oom_kernel_excerpt_sha256"),
    )

    if cls.attribution == "GLOBAL":
        return "RULE_4", "infra_failure_oom", cls
    if cls.attribution != "LOCAL" or not cls.is_solver_oom:
        return "RULE_1B", "BLOCKED_UNATTRIBUTED_OOM", cls

    # Raw evidence proved LOCAL solver OOM. Now verify receipt schema and canonical zero fields.
    required = (
        "schema_version",
        "receipt_type",
        "run_id",
        "pair_id",
        "container_id",
        "container_init_host_pid",
        "cgroup_parent",
        "oom_phase",
        "mcp_bridge_tool_calls_dispatched",
        "container_exit_code",
        "weights_pinned",
        "official_reward",
        "valid",
        "submetrics",
    )
    missing = [k for k in required if k not in receipt]
    if missing:
        return "RULE_5", "BLOCKED_RECONSTRUCTION_MISMATCH", cls
    if receipt.get("schema_version") != SCHEMA_VERSION or receipt.get("receipt_type") != "runner_zero_solver_oom":
        return "RULE_5", "BLOCKED_RECONSTRUCTION_MISMATCH", cls
    if int(receipt.get("container_exit_code", -1)) != 137:
        return "RULE_5", "BLOCKED_RECONSTRUCTION_MISMATCH", cls
    if float(receipt.get("official_reward", -1.0)) != 0.0 or float(receipt.get("valid", -1.0)) != 0.0:
        return "RULE_5", "BLOCKED_RECONSTRUCTION_MISMATCH", cls

    weights = receipt.get("weights_pinned")
    if not isinstance(weights, (list, tuple)) or len(weights) != 3:
        return "RULE_5", "BLOCKED_RECONSTRUCTION_MISMATCH", cls
    if abs(sum(float(w) for w in weights) - 1.0) > 1e-6:
        return "RULE_5", "BLOCKED_RECONSTRUCTION_MISMATCH", cls

    sub = receipt.get("submetrics")
    if not isinstance(sub, Mapping):
        return "RULE_5", "BLOCKED_RECONSTRUCTION_MISMATCH", cls
    for key in ("mean_p", "hard_pass_rate", "mean_objective"):
        v = sub.get(key)
        if v is not None and float(v) != 0.0:
            return "RULE_5", "BLOCKED_RECONSTRUCTION_MISMATCH", cls

    return "RULE_6A", "solver_failure_oom", cls


@dataclass(frozen=True)
class DisconnectClassification:
    """Result of R1 pre-first-turn startup disconnect vs Rule 1 BLOCKED_MODEL_ROUTE."""

    rule: str  # "RULE_1" | "RULE_2B" | "RULE_4"
    run_category: str
    retryable_infra: bool
    reason: str


def classify_pre_first_turn_disconnect(
    *,
    requested_model: str,
    served_models: Sequence[str],
    completed_requests_count: int,
    mcp_bridge_tool_calls_dispatched: int,
    workspace_artifacts_written: int,
    input_tokens: int,
    output_tokens: int,
    elapsed_wall_sec: float,
    copilot_spawn_state: str,  # "NOT_SPAWNED" | "SPAWNED_EXITED" | "SPAWNED_UNKNOWN_EXIT"
    copilot_rc: int | None,
    route_config_mismatch_observed: bool = False,
    positive_fault_kind: str | None = None,
    transport_rows: Sequence[Mapping[str, Any]] = (),
) -> DisconnectClassification:
    """Classify a zero-response startup failure under R1 vs Rule 1 BLOCKED_MODEL_ROUTE."""
    # Pre-set physical-request cardinality invariant: non-null unique request_id, contiguous 1..N.
    seen_req_ids: set[str] = set()
    for expected_seq, row in enumerate(transport_rows, start=1):
        if row.get("transport_seq") != expected_seq:
            return DisconnectClassification(
                rule="RULE_1",
                run_category="BLOCKED_MODEL_ROUTE",
                retryable_infra=False,
                reason=f"Non-contiguous transport_seq at index {expected_seq}.",
            )
        req_id = row.get("request_id")
        if not isinstance(req_id, str) or not req_id.strip():
            return DisconnectClassification(
                rule="RULE_1",
                run_category="BLOCKED_MODEL_ROUTE",
                retryable_infra=False,
                reason="Null or missing runner-assigned request_id in transport_log.",
            )
        if req_id in seen_req_ids:
            return DisconnectClassification(
                rule="RULE_1",
                run_category="BLOCKED_MODEL_ROUTE",
                retryable_infra=False,
                reason=f"Duplicate request_id {req_id!r} in transport_log.",
            )
        seen_req_ids.add(req_id)

        outcome = str(row.get("transport_outcome", ""))
        comp_bytes = int(row.get("model_completion_bytes_received", 0))
        headers_rx = bool(row.get("http_response_headers_received", False))
        status = row.get("http_status_or_null")
        is_proved_non_resp = (
            outcome in PROVED_NON_RESPONSE_OUTCOMES
            and comp_bytes == 0
            and ((not headers_rx) if outcome != "HTTP_ERROR_NO_COMPLETION_BODY" else (status in TRANSIENT_HTTP_STATUSES))
        )
        if not is_proved_non_resp:
            return DisconnectClassification(
                rule="RULE_1",
                run_category="BLOCKED_MODEL_ROUTE",
                retryable_infra=False,
                reason=f"Transport row {req_id!r} is not a proved non-response (outcome={outcome!r}).",
            )

    if len(transport_rows) > 1:
        return DisconnectClassification(
            rule="RULE_1",
            run_category="BLOCKED_MODEL_ROUTE",
            retryable_infra=False,
            reason="More than 1 transport request recorded before Turn 1.",
        )

    if route_config_mismatch_observed:
        return DisconnectClassification(
            rule="RULE_1",
            run_category="BLOCKED_MODEL_ROUTE",
            retryable_infra=False,
            reason="Observed model route configuration mismatch.",
        )

    if any(m != requested_model for m in served_models):
        return DisconnectClassification(
            rule="RULE_1",
            run_category="BLOCKED_MODEL_ROUTE",
            retryable_infra=False,
            reason=f"Observed served_models={list(served_models)} != requested_model={requested_model!r}.",
        )

    no_turn_verified = (
        completed_requests_count == 0
        and len(served_models) == 0
        and mcp_bridge_tool_calls_dispatched == 0
        and workspace_artifacts_written == 0
        and input_tokens == 0
        and output_tokens == 0
        and 0.0 <= float(elapsed_wall_sec) <= STARTUP_FAULT_WINDOW_SEC
    )
    if not no_turn_verified:
        return DisconnectClassification(
            rule="RULE_1",
            run_category="BLOCKED_MODEL_ROUTE",
            retryable_infra=False,
            reason="Failed 5-condition pre-first-turn zero-activity / <=120s startup window proof.",
        )

    valid_spawn = copilot_spawn_state == "NOT_SPAWNED" or (
        copilot_spawn_state == "SPAWNED_EXITED" and copilot_rc is not None and copilot_rc != 0
    )
    if not valid_spawn:
        return DisconnectClassification(
            rule="RULE_1",
            run_category="BLOCKED_MODEL_ROUTE",
            retryable_infra=False,
            reason=f"Invalid spawn/exit state for pre-first-turn fault: {copilot_spawn_state} rc={copilot_rc}.",
        )

    if positive_fault_kind not in PRE_FIRST_TURN_FAULT_KINDS:
        return DisconnectClassification(
            rule="RULE_1",
            run_category="BLOCKED_MODEL_ROUTE",
            retryable_infra=False,
            reason=f"Missing positive run-scoped startup fault evidence (got {positive_fault_kind!r}).",
        )

    if positive_fault_kind in {"DOCKER_DAEMON_PRE_EXEC", "PRE_FIRST_TURN_INFRA_OOM"}:
        return DisconnectClassification(
            rule="RULE_4",
            run_category="infra_failure_pre_first_turn_startup",
            retryable_infra=True,
            reason=f"Verified pre-first-turn {positive_fault_kind} within <=120s window.",
        )
    return DisconnectClassification(
        rule="RULE_2B",
        run_category="infra_failure_pre_first_turn_disconnect",
        retryable_infra=True,
        reason=f"Verified pre-first-turn {positive_fault_kind} within <=120s window.",
    )


@dataclass(frozen=True)
class PairDispositionDecision:
    """R2 full-pair retry disposition preserving <= 5.0 s launch skew."""

    transition_stage: str  # "ACCEPTED" | "ATTEMPT_1_PENDING_RETRY" | "TERMINAL"
    slot_status: str  # "ACCEPTED" | "RETRY_REQUIRED_FULL_PAIR" | "UNRESOLVED_MISSING_INFRA" | "HALTED_INTEGRITY_REVIEW"
    rerun_both_arms: bool
    invalidity_reason: str | None


def evaluate_pair_retry_r2(
    *,
    attempt_index: int,  # 1 or 2
    arm_a_category: str,
    arm_b_category: str,
    launch_skew_sec: float,
) -> PairDispositionDecision:
    """Adjudicate a paired run under R2 (never reusing a surviving arm on retry)."""
    if attempt_index not in (1, 2):
        raise GarageError("INVALID_ATTEMPT_INDEX", f"R2 allows only attempt 1 or 2, got {attempt_index}")

    cats = (arm_a_category, arm_b_category)
    if any(c.startswith("BLOCKED_") for c in cats):
        return PairDispositionDecision(
            transition_stage="TERMINAL",
            slot_status="HALTED_INTEGRITY_REVIEW",
            rerun_both_arms=False,
            invalidity_reason="INTEGRITY_HALT_BLOCKED_ARM",
        )

    skew_violation = float(launch_skew_sec) > MAX_LAUNCH_SKEW_SEC
    infra_hit = any(c.startswith("infra_failure_") for c in cats)

    if not skew_violation and not infra_hit:
        if all(c in SCORED_RUN_CATEGORIES for c in cats):
            return PairDispositionDecision(
                transition_stage="ACCEPTED",
                slot_status="ACCEPTED",
                rerun_both_arms=False,
                invalidity_reason=None,
            )
        return PairDispositionDecision(
            transition_stage="TERMINAL",
            slot_status="HALTED_INTEGRITY_REVIEW",
            rerun_both_arms=False,
            invalidity_reason="UNCLASSIFIED_ARM_CATEGORY",
        )

    reason = "PROTOCOL_INVALID_SKEW_OR_CONCURRENCY" if skew_violation else "RETRYABLE_INFRA_FAILURE"
    if attempt_index == 1:
        return PairDispositionDecision(
            transition_stage="ATTEMPT_1_PENDING_RETRY",
            slot_status="RETRY_REQUIRED_FULL_PAIR",
            rerun_both_arms=True,
            invalidity_reason=reason,
        )
    return PairDispositionDecision(
        transition_stage="TERMINAL",
        slot_status="UNRESOLVED_MISSING_INFRA",
        rerun_both_arms=False,
        invalidity_reason=reason,
    )


def verify_chk6_score(
    *,
    official_reward: float,
    valid: float,
    mean_p: float,
    hard_pass_rate: float = 0.0,
    mean_objective: float = 0.0,
    weights: Sequence[float] = DEFAULT_COMPOSITE_WEIGHTS,
) -> tuple[bool, float]:
    """Verify CHK-6 score reconstruction within 1e-6."""
    if len(weights) != 3:
        raise GarageError("INVALID_CHK6_WEIGHTS", f"Expected 3 weights, got {weights!r}")
    w_p, w_h, w_o = float(weights[0]), float(weights[1]), float(weights[2])
    expected = float(valid) * (w_p * float(mean_p) + w_h * float(hard_pass_rate) + w_o * float(mean_objective))
    diff = abs(float(official_reward) - expected)
    return diff <= CHK6_TOLERANCE, diff


def compute_attributed_lost_reward(
    *,
    official_reward: float,
    valid: float,
    mean_p: float,
    hard_pass_rate: float,
    mean_objective: float,
    weights: Sequence[float],
    lost_checks: Sequence[str],
    total_p_checks: int | None = None,
    failed_p_checks_cited: int | None = None,
    hard_gate_cited: bool = False,
    obj_cited: bool = False,
) -> float:
    """Deterministic v2.2.1 §3.2 attributed_lost_reward formula."""
    l_tot = max(0.0, 1.0 - float(official_reward))
    if float(valid) == 0.0:
        return l_tot

    w_p, w_h, w_o = float(weights[0]), float(weights[1]), float(weights[2])
    # Clarification (d) deterministic-only rubric task: weights == (1.0, 0.0, 0.0)
    if abs(w_p - 1.0) <= 1e-9 and abs(w_h) <= 1e-9 and abs(w_o) <= 1e-9:
        if not lost_checks:
            return 0.0
        return min(l_tot, max(0.0, w_p * (1.0 - float(mean_p))))

    p_term = 0.0
    if total_p_checks and total_p_checks > 0:
        cited_p = failed_p_checks_cited if failed_p_checks_cited is not None else len(
            [c for c in lost_checks if not c.startswith(("hard_gate:", "objective:"))]
        )
        p_term = w_p * (max(0, cited_p) / float(total_p_checks))
    h_term = w_h * (1.0 - float(hard_pass_rate)) if hard_gate_cited else 0.0
    o_term = w_o * (1.0 - float(mean_objective)) if obj_cited else 0.0
    return min(l_tot, max(0.0, p_term + h_term + o_term))


def _infer_failure_class(run_category: str, lost_checks: Sequence[str], verifier_tags: Sequence[str]) -> str:
    if run_category == "solver_failure_oom":
        return "solver_memory_exhaustion"
    if run_category == "solver_failure_output_token_ceiling":
        return "output_token_ceiling"
    if run_category == "solver_timeout":
        return "timeout_or_step_exhaustion"
    if run_category == "solver_failure_zero_deliverables":
        return "deliverable_packaging_error"
    joined = " ".join(list(lost_checks) + list(verifier_tags)).lower()
    if any(k in joined for k in ("schema", "key", "json", "format")):
        return "schema_or_key_mismatch"
    if any(k in joined for k in ("geometry", "constraint", "feasib", "load", "stress", "clear")):
        return "constraint_or_geometry_violation"
    if any(k in joined for k in ("tool", "env", "import", "permission")):
        return "tool_or_env_misuse"
    if any(k in joined for k in ("package", "deliverable", "missing_file")):
        return "deliverable_packaging_error"
    return "other_documented"


def _resolve_record_scope(run: Mapping[str, Any], active_control_manifest_sha256: str) -> str | None:
    """Evaluate mutually exclusive v2.2.1 §3.1(3) record scope strictly top-to-bottom."""
    pair_purpose = str(run.get("pair_purpose", ""))
    arm_role = str(run.get("arm_role", ""))
    reward = float(run["official_reward"])
    run_category = str(run.get("run_category", ""))
    cell_role = str(run.get("cell_role", "C_tune"))

    # (i) Candidate-model calibration A/A
    if pair_purpose == "MODEL_CALIBRATION_AA":
        return "MODEL_CALIBRATION_DIAGNOSTIC"

    # (ii) Treatment arm
    if arm_role == "treat":
        if reward < 1.0 or run_category in {"solver_timeout", "solver_failure_output_token_ceiling"}:
            return "TREAT_DIAGNOSTIC"
        return None

    # (iii) Efficiency-diagnostic telemetry (reward == 1.0 on timeout/token-ceiling)
    if reward >= 1.0 - 1e-12 and run_category in {"solver_timeout", "solver_failure_output_token_ceiling"}:
        return "EFFICIENCY_DIAGNOSTIC"

    # (iv) Control score-loss (CONTROL_BASELINE)
    allowed_purposes = {"EPOCH_BASELINE_AA", "TAIL_FILL_AA", "CARD_AB"}
    valid_arm = (pair_purpose in {"EPOCH_BASELINE_AA", "TAIL_FILL_AA"} and arm_role in {"A1", "A2"}) or (
        pair_purpose == "CARD_AB" and arm_role == "ctrl"
    )
    if (
        pair_purpose in allowed_purposes
        and valid_arm
        and run.get("evaluated_config_sha256") == active_control_manifest_sha256
        and run.get("evaluated_model_id", run.get("model_id")) == run.get("cell_control_model_id", run.get("model_id"))
    ):
        paired_delta = run.get("paired_delta")
        if cell_role == "C_tune" and reward < 1.0:
            return "CONTROL_BASELINE"
        if cell_role == "C_guard" and (reward < 0.99 or (paired_delta is not None and float(paired_delta) < -0.01)):
            return "CONTROL_BASELINE"
    return None


@dataclass
class MineOutcome:
    status: str  # "MINED" | "SKIPPED" | "REJECTED"
    reason: str
    record: dict[str, Any] | None = None


def mine_run(
    run: Mapping[str, Any],
    *,
    active_control_manifest_sha256: str,
    holdout_task_ids: Iterable[str] = (),
    holdout_instruction_sha256s: Iterable[str] = (),
    linter: LeakageLinter | None = None,
    miner_actor: str = "failure_miner",
    seq_hint: int = 1,
) -> MineOutcome:
    """Deterministically mine a single finalized ACCEPTED scored run into a failure record."""
    # Ban on model self-grading or substitute scoring.
    scoring_source = str(run.get("scoring_source", "official_verifier"))
    if scoring_source not in {"official_verifier", "runner_zero_solver_oom"}:
        return MineOutcome("REJECTED", f"REJECTED_SELF_GRADING_FORBIDDEN: scoring_source={scoring_source!r}")

    # Holdout firewall (CHK-7 / CHK-11) by both task_id and instruction SHA-256.
    task_id = str(run.get("task_id", "")).strip()
    inst_sha = str(run.get("instruction_sha256", "")).strip().lower()
    holdout_ids_norm = {str(t).strip().lower() for t in holdout_task_ids}
    holdout_shas_norm = {str(h).strip().lower() for h in holdout_instruction_sha256s}
    if (
        task_id.lower() in holdout_ids_norm
        or (inst_sha and inst_sha in holdout_shas_norm)
        or (linter is not None and (linter.is_holdout_task_id(task_id) or (inst_sha and linter.is_holdout_instruction_hash(inst_sha))))
    ):
        return MineOutcome("REJECTED", "REJECTED_HOLDOUT_TASK")

    # Rubric calibration gate (CHK-8).
    if bool(run.get("is_rubric_task", False)) and not bool(run.get("chk8_calibrated_enabled", False)):
        return MineOutcome("REJECTED", "REJECTED_UNCALIBRATED_RUBRIC_TASK")

    # Finalized ACCEPTED pair & valid_for_comparison gate (R2 excludes superseded Attempt 1).
    if not bool(run.get("valid_for_comparison", False)):
        return MineOutcome("SKIPPED", "SKIPPED_NOT_VALID_FOR_COMPARISON")
    if str(run.get("slot_status", "")) != "ACCEPTED":
        return MineOutcome("SKIPPED", f"SKIPPED_SLOT_STATUS_{run.get('slot_status')}")
    if bool(run.get("superseded_attempt_1", False)):
        return MineOutcome("SKIPPED", "SKIPPED_SUPERSEDED_ATTEMPT_1")

    run_category = str(run.get("run_category", ""))
    if run_category not in SCORED_RUN_CATEGORIES:
        return MineOutcome("SKIPPED", f"SKIPPED_NON_SCORED_CATEGORY_{run_category}")

    # Verify Rule 6a OOM receipt or CHK-6 score reconstruction.
    weights = tuple(run.get("weights", DEFAULT_COMPOSITE_WEIGHTS))
    submetrics = dict(run.get("submetrics") or {})
    if run_category == "solver_failure_oom":
        oom_receipt = run.get("oom_failure_receipt")
        if not isinstance(oom_receipt, Mapping):
            return MineOutcome("REJECTED", "REJECTED_MISSING_OOM_RECEIPT")
        rule, cat, _ = verify_oom_failure_receipt(
            oom_receipt,
            kernel_excerpt_text=run.get("oom_kernel_excerpt_text"),
            base_dir=run.get("artifact_base_dir"),
        )
        if rule != "RULE_6A" or cat != "solver_failure_oom":
            return MineOutcome("REJECTED", f"REJECTED_OOM_RECEIPT_{rule}_{cat}")
        official_reward = 0.0
        valid = 0.0
        mean_p = 0.0
        hard_pass_rate = 0.0
        mean_objective = 0.0
        lost_checks = ["solver_container_oom"]
    else:
        official_reward = float(run["official_reward"])
        valid = float(submetrics.get("valid", run.get("valid", 1.0)))
        mean_p = float(submetrics.get("mean_p", official_reward))
        hard_pass_rate = float(submetrics.get("hard_pass_rate", 0.0) or 0.0)
        mean_objective = float(submetrics.get("mean_objective", 0.0) or 0.0)
        ok_chk6, delta_chk6 = verify_chk6_score(
            official_reward=official_reward,
            valid=valid,
            mean_p=mean_p,
            hard_pass_rate=hard_pass_rate,
            mean_objective=mean_objective,
            weights=weights,
        )
        if not ok_chk6:
            return MineOutcome("REJECTED", f"REJECTED_CHK6_RECONSTRUCTION_MISMATCH: diff={delta_chk6:.8f}")
        lost_checks = [str(c) for c in (run.get("lost_checks") or [])]

    scope = _resolve_record_scope(run, active_control_manifest_sha256)
    if scope is None:
        return MineOutcome("SKIPPED", "SKIPPED_NO_MINEABLE_FAILURE")

    verifier_signal_tags = [str(t) for t in (run.get("verifier_signal_tags") or [])]
    diagnostic_tags: list[str] = []
    if scope == "MODEL_CALIBRATION_DIAGNOSTIC":
        lost_checks = []
        diagnostic_tags = ["model_calibration_aa"]
        attributed_loss = 0.0
    elif scope == "EFFICIENCY_DIAGNOSTIC":
        lost_checks = []
        diagnostic_tags = ["efficiency_ceiling_warning"]
        attributed_loss = 0.0
    else:
        if official_reward < 1.0 and not lost_checks:
            return MineOutcome("REJECTED", "REJECTED_ZERO_ATTRIBUTED_LOSS")
        attributed_loss = compute_attributed_lost_reward(
            official_reward=official_reward,
            valid=valid,
            mean_p=mean_p,
            hard_pass_rate=hard_pass_rate,
            mean_objective=mean_objective,
            weights=weights,
            lost_checks=lost_checks,
            total_p_checks=run.get("total_p_checks"),
            failed_p_checks_cited=run.get("failed_p_checks_cited"),
            hard_gate_cited=bool(run.get("hard_gate_cited", False)),
            obj_cited=bool(run.get("obj_cited", False)),
        )
        if official_reward < 1.0 and attributed_loss <= 0.0:
            return MineOutcome("REJECTED", "REJECTED_ZERO_ATTRIBUTED_LOSS")

    failure_class = str(run.get("failure_class") or _infer_failure_class(run_category, lost_checks, verifier_signal_tags))
    if failure_class not in VALID_FAILURE_CLASSES:
        failure_class = "other_documented"

    mechanism_hypothesis = str(
        run.get("mechanism_hypothesis")
        or f"Observed {failure_class} ({run_category}) with attributed loss {attributed_loss:.4f}."
    ).strip()
    if len(mechanism_hypothesis) > 300:
        mechanism_hypothesis = mechanism_hypothesis[:297] + "..."

    # Stage 1b sanitization verification (CHK-11 / CHK-12).
    if linter is not None:
        lint_res = linter.lint_text(
            mechanism_hypothesis,
            profile=PROFILE_A_AUTHORING,
            surface="mechanism_hypothesis",
            auditor="failure_miner_sanitizer",
        )
        if not lint_res.passed:
            return MineOutcome("REJECTED", f"REJECTED_LEAKAGE_IN_HYPOTHESIS: {lint_res.violations[0].category}")
        for tag in verifier_signal_tags:
            t_res = linter.lint_text(tag, profile=PROFILE_A_AUTHORING, surface="verifier_signal_tags")
            if not t_res.passed:
                return MineOutcome("REJECTED", f"REJECTED_LEAKAGE_IN_SIGNAL_TAG: {t_res.violations[0].category}")

    model_id = str(run["model_id"])
    run_id = str(run["run_id"])
    run_short = run_id[:12]
    failure_id = f"fr_{utc_compact()}_{run_short}_{seq_hint:04d}"

    record = {
        "schema_version": SCHEMA_VERSION,
        "failure_id": failure_id,
        "run_id": run_id,
        "source_run_id": run_id,
        "pair_id": str(run["pair_id"]),
        "campaign_id": str(run.get("campaign_id", "default_campaign")),
        "control_epoch": int(run["control_epoch"]),
        "control_manifest_sha256": str(run["control_manifest_sha256"]),
        "evaluated_config_sha256": str(run.get("evaluated_config_sha256", run["control_manifest_sha256"])),
        "evaluated_card_id": run.get("evaluated_card_id") if scope == "TREAT_DIAGNOSTIC" else None,
        "arm_role": str(run["arm_role"]),
        "record_scope": scope,
        "cell_id": format_cell_id((model_id, task_id)),
        "model_id": model_id,
        "task_id": task_id,
        "cell_role": str(run.get("cell_role", "C_tune")),
        "run_category": run_category,
        "reward": official_reward,
        "official_reward": official_reward,
        "hard_pass_rate": hard_pass_rate,
        "attributed_lost_reward": round(attributed_loss, 6),
        "submetrics": {
            "valid": valid,
            "mean_p": mean_p,
            "hard_pass_rate": hard_pass_rate,
            "mean_objective": mean_objective,
        },
        "failure_bucket": failure_class,
        "failure_class": failure_class,
        "lost_checks": lost_checks,
        "verifier_signal_tags": verifier_signal_tags,
        "diagnostic_tags": diagnostic_tags,
        "mechanism_hypothesis": mechanism_hypothesis,
        "evidence_pointers": list(run.get("evidence_pointers") or []),
        "mined_utc": utc_now_iso(),
        "miner_actor": miner_actor,
        "sanitization_verified": True,
    }
    return MineOutcome("MINED", "OK", record=record)


def mine_runs_to_bank(
    runs: Sequence[Mapping[str, Any]],
    *,
    bank_path: str | Path,
    active_control_manifest_sha256: str,
    holdout_task_ids: Iterable[str] = (),
    holdout_instruction_sha256s: Iterable[str] = (),
    linter: LeakageLinter | None = None,
    miner_actor: str = "failure_miner",
) -> dict[str, Any]:
    """Mine a batch of runs and append normalized records into failure_bank.jsonl."""
    bank = Path(bank_path)
    lock = FileLock(bank.with_suffix(".lock"))
    mined_records: list[dict[str, Any]] = []
    skipped: list[dict[str, str]] = []
    rejected: list[dict[str, str]] = []

    with lock:
        for idx, run in enumerate(runs, start=1):
            outcome = mine_run(
                run,
                active_control_manifest_sha256=active_control_manifest_sha256,
                holdout_task_ids=holdout_task_ids,
                holdout_instruction_sha256s=holdout_instruction_sha256s,
                linter=linter,
                miner_actor=miner_actor,
                seq_hint=idx,
            )
            if outcome.status == "MINED" and outcome.record is not None:
                persisted = append_jsonl_chained(bank, outcome.record, seq_field=None)
                mined_records.append(persisted)
            elif outcome.status == "SKIPPED":
                skipped.append({"run_id": str(run.get("run_id", "")), "reason": outcome.reason})
            else:
                rejected.append({"run_id": str(run.get("run_id", "")), "reason": outcome.reason})

    return {
        "bank_path": str(bank),
        "mined_count": len(mined_records),
        "skipped_count": len(skipped),
        "rejected_count": len(rejected),
        "mined_failure_ids": [r["failure_id"] for r in mined_records],
        "skipped": skipped,
        "rejected": rejected,
    }


def _cli(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="PLE Garage Stage 1 Failure Miner (v2.2.1).")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_mine = sub.add_parser("mine", help="Mine finalized ACCEPTED runs JSON into failure_bank.jsonl.")
    p_mine.add_argument("--runs", required=True, help="JSON file containing a list of run records.")
    p_mine.add_argument("--control-manifest", required=True, help="Active control manifest JSON.")
    p_mine.add_argument("--bank", required=True, help="Output failure_bank.jsonl path.")
    p_mine.add_argument("--holdout-registry", default=None, help="Optional holdout_registry.json path.")
    p_mine.add_argument("--leakage-index", default=None, help="Optional leakage_index_hashed.json path.")

    p_oom = sub.add_parser("classify-oom", help="Run shared raw-evidence OOM classifier (LOCAL|GLOBAL|UNKNOWN).")
    p_oom.add_argument("--evidence", required=True, help="JSON file with OOM raw evidence fields.")

    args = parser.parse_args(argv)
    if args.cmd == "mine":
        runs = strict_json_load_file(args.runs)
        if not isinstance(runs, list):
            raise GarageError("INVALID_RUNS_INPUT", "--runs must contain a JSON list")
        manifest = strict_json_load_file(args.control_manifest)
        holdout_ids: list[str] = []
        holdout_shas: list[str] = []
        if args.holdout_registry:
            reg = strict_json_load_file(args.holdout_registry)
            holdout_ids = list(reg.get("holdout_task_ids") or [])
            holdout_shas = list(reg.get("holdout_instruction_sha256s") or [])
        linter = LeakageLinter.from_file(args.leakage_index) if args.leakage_index else None
        summary = mine_runs_to_bank(
            runs,
            bank_path=args.bank,
            active_control_manifest_sha256=manifest["control_manifest_sha256"],
            holdout_task_ids=holdout_ids,
            holdout_instruction_sha256s=holdout_shas,
            linter=linter,
        )
        print(json.dumps(summary, indent=2))
        return 0

    if args.cmd == "classify-oom":
        ev = strict_json_load_file(args.evidence)
        res = classify_oom_evidence(**ev)
        print(json.dumps(res.__dict__, indent=2))
        return 0

    return 2


if __name__ == "__main__":
    sys.exit(_cli())
