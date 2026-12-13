"""Stage 3/4/5 deterministic card ranker, admission queue, gates, CAS promotion & rollback (v2.2.1).

Implements:
  - Deterministic card ranking (Impact * Confidence / Cost with canonical tie-break)
  - Admission queue with hard caps (6/epoch, 4/cell/epoch, 8/cell/cum, 12/cum)
    and strict zero-contrast no-free-look refunds
  - Clean `:res_g<gen>` successor slot IDs (R14-OPUS-NB6)
  - `phase` + `cell_id` persistence on slot intents & dispositions (R14-GPT-B16)
  - R = 2 fresh validation gate (Path A: delta_bar >= +0.25 * tau; Path B: no-harm + primary >= +0.75 * tau)
  - Pre-promotion regression sweep gate + `prior_sweep_exposed` tracking
  - Holdout Finalization Readiness Predicate + finalization fence (R14-GPT-B07)
  - Single-machine atomic CAS promotion (`controls/control_manifest_epoch_<N+1>.json`
    via staged no-replace publish + `CONTROL_COMMIT_MATERIALIZED`, failing closed
    to `HALTED_INTEGRITY_REVIEW` on any pre-existing destination hash mismatch)
  - Monotonic forward rollback (`CONTROL_ROLLBACK`)
"""

from __future__ import annotations

import argparse
import json
import os
import re
import statistics
import sys
from pathlib import Path
from typing import Any, Mapping, Sequence

from ._common import (
    SCHEMA_VERSION,
    FileLock,
    GarageError,
    append_jsonl_chained,
    atomic_publish_no_replace,
    atomic_write_bytes,
    atomic_write_json,
    canonical_json_bytes,
    format_cell_id,
    parse_cell_id,
    read_jsonl,
    sha256_bytes,
    sha256_file,
    sha256_text,
    strict_json_load_file,
    utc_now_iso,
)
from .council_runner import assert_council_clearance_for_commit, compute_anti_shopping_case_key
from .idea_card_validator import (
    compute_card_sha256,
    compute_control_manifest_sha256,
    fold_card_states_from_ledger,
)

# Default hard caps (v2.2.1 §6.1).
K_MAX_EPOCH = 6
K_MAX_CELL_EPOCH = 4
K_MAX_CELL_CUMULATIVE = 8
K_MAX_CUMULATIVE = 12

EFFICIENCY_RATIO_CAP = 1.25
FRESH_PATH_A_TAU_FACTOR = 0.25
FRESH_PATH_B_NO_HARM_TAU_FACTOR = -0.25
FRESH_PATH_B_PRIMARY_MEDIAN_TAU = 0.75
GUARD_CEILING_REGRESSION_TOL = 0.01

VALID_SLOT_PHASES = frozenset(
    {
        "CALIBRATION_AA",
        "SCREENING",
        "CONFIRMATION",
        "FRESH_VALIDATION",
        "REGRESSION_SWEEP",
        "HOLDOUT_CONFIRMATION",
    }
)
TERMINAL_SLOT_DISPOSITIONS = frozenset({"ACCEPTED", "UNATTAINABLE", "CANCELLED"})
VALID_SLOT_DISPOSITIONS = frozenset({"ACCEPTED", "INFRA_FAILED", "CANCELLED", "UNATTAINABLE"})

_RES_SUFFIX_RE = re.compile(r"^(?P<root>.+?):res_g(?P<gen>\d+)$")


# ---------------------------------------------------------------------------
# Clean `:res_g<gen>` successor IDs (R14-OPUS-NB6)
# ---------------------------------------------------------------------------


def parse_logical_slot_id(slot_id: str) -> tuple[str, int]:
    """Return (root_logical_slot_id, generation). Base slots have generation 0."""
    s = str(slot_id).strip()
    if not s:
        raise GarageError("INVALID_SLOT_ID", "slot_id must be non-empty.")
    m = _RES_SUFFIX_RE.match(s)
    if not m:
        return (s, 0)
    root = m.group("root")
    if _RES_SUFFIX_RE.match(root):
        raise GarageError("MALFORMED_NESTED_RESCHEDULE_ID", f"Nested :res_g suffix is forbidden: {s}")
    return (root, int(m.group("gen")))


def allocate_rescheduled_slot_id(
    slot_id_or_root: str,
    existing_slot_ids: Sequence[str] = (),
) -> tuple[str, str, int]:
    """Allocate a clean `:res_g<gen>` successor ID without ever nesting suffixes (R14-OPUS-NB6).

    Returns (new_slot_id, root_logical_slot_id, new_generation).
    """
    root, current_gen = parse_logical_slot_id(slot_id_or_root)
    max_gen = current_gen
    for existing in existing_slot_ids:
        ex_root, ex_gen = parse_logical_slot_id(existing)
        if ex_root == root and ex_gen > max_gen:
            max_gen = ex_gen
    next_gen = max_gen + 1
    return (f"{root}:res_g{next_gen}", root, next_gen)


# ---------------------------------------------------------------------------
# Phase + cell_id persistence on slot intents & dispositions (R14-GPT-B16)
# ---------------------------------------------------------------------------


def record_slot_intent(
    *,
    workspace_dir: str | Path,
    slot_id: str,
    card_id: str,
    control_epoch: int,
    phase: str,
    cell_id: str | Sequence[str],
    pair_index: int,
    concurrency_c: int = 2,
) -> dict[str, Any]:
    """Persist slot intent with explicit `phase` and `cell_id` (R14-GPT-B16)."""
    if phase not in VALID_SLOT_PHASES:
        raise GarageError("INVALID_SLOT_PHASE", f"Unknown phase {phase!r}; expected one of {sorted(VALID_SLOT_PHASES)}")
    root_id, gen = parse_logical_slot_id(slot_id)
    cid = format_cell_id(cell_id)
    ws = Path(workspace_dir)
    ledger_path = ws / "idea_ledger.jsonl"
    lock = FileLock(ws / "locks" / "intake_ledger.lock")
    with lock:
        return append_jsonl_chained(
            ledger_path,
            {
                "schema_version": SCHEMA_VERSION,
                "event_type": "SLOT_INTENT_RECORDED",
                "slot_id": slot_id,
                "root_logical_slot_id": root_id,
                "reschedule_gen": gen,
                "card_id": card_id,
                "control_epoch": int(control_epoch),
                "phase": phase,
                "cell_id": cid,
                "pair_index": int(pair_index),
                "concurrency_c": int(concurrency_c),
                "timestamp_utc": utc_now_iso(),
            },
        )


def record_slot_disposition(
    *,
    workspace_dir: str | Path,
    slot_id: str,
    card_id: str,
    control_epoch: int,
    phase: str,
    cell_id: str | Sequence[str],
    disposition: str,
    delta: float | None = None,
    wall_ratio: float | None = None,
    token_ratio: float | None = None,
    impossibility_reason: str | None = None,
) -> dict[str, Any]:
    """Persist slot disposition with explicit `phase` and `cell_id` (R14-GPT-B16)."""
    if phase not in VALID_SLOT_PHASES:
        raise GarageError("INVALID_SLOT_PHASE", f"Unknown phase {phase!r}")
    if disposition not in VALID_SLOT_DISPOSITIONS:
        raise GarageError("INVALID_SLOT_DISPOSITION", f"Unknown disposition {disposition!r}")
    if disposition == "UNATTAINABLE" and not (impossibility_reason or "").strip():
        raise GarageError("MISSING_IMPOSSIBILITY_REASON", "UNATTAINABLE disposition requires impossibility_reason.")
    root_id, gen = parse_logical_slot_id(slot_id)
    cid = format_cell_id(cell_id)
    ws = Path(workspace_dir)
    ledger_path = ws / "idea_ledger.jsonl"
    lock = FileLock(ws / "locks" / "intake_ledger.lock")
    with lock:
        return append_jsonl_chained(
            ledger_path,
            {
                "schema_version": SCHEMA_VERSION,
                "event_type": "SLOT_DISPOSITION_RECORDED",
                "slot_id": slot_id,
                "root_logical_slot_id": root_id,
                "reschedule_gen": gen,
                "card_id": card_id,
                "control_epoch": int(control_epoch),
                "phase": phase,
                "cell_id": cid,
                "disposition": disposition,
                "delta": float(delta) if delta is not None else None,
                "wall_ratio": float(wall_ratio) if wall_ratio is not None else None,
                "token_ratio": float(token_ratio) if token_ratio is not None else None,
                "impossibility_reason": (impossibility_reason or "").strip() or None,
                "timestamp_utc": utc_now_iso(),
            },
        )


def get_prior_sweep_exposed_cells(
    ledger_rows: Sequence[Mapping[str, Any]],
    *,
    control_epoch: int,
    card_id: str | None = None,
) -> list[str]:
    """Derive `prior_sweep_exposed` cells directly from persisted phase+cell_id records (R14-GPT-B16)."""
    exposed: set[str] = set()
    for row in ledger_rows:
        if row.get("event_type") not in ("SLOT_INTENT_RECORDED", "SLOT_DISPOSITION_RECORDED"):
            continue
        if int(row.get("control_epoch", -1)) != int(control_epoch):
            continue
        if card_id is not None and row.get("card_id") != card_id:
            continue
        if row.get("phase") == "REGRESSION_SWEEP" and row.get("cell_id"):
            exposed.add(str(row["cell_id"]))
    return sorted(exposed)


# ---------------------------------------------------------------------------
# Deterministic Card Ranker (Stage 3)
# ---------------------------------------------------------------------------


def score_card_priority(
    card: Mapping[str, Any],
    *,
    baseline_cells: Mapping[str, Mapping[str, Any]],
    confidence_override: float | None = None,
) -> dict[str, Any]:
    """Compute mechanical Impact * Confidence / Cost priority score for a frozen Idea Card."""
    expected_map = (card.get("predicted_effect") or {}).get("expected_delta_by_cell") or {}
    impact = 0.0
    for cid, exp_delta in expected_map.items():
        base_mean = float((baseline_cells.get(cid) or {}).get("mean_reward", 0.0))
        headroom = max(0.0, 1.0 - base_mean)
        impact += min(max(float(exp_delta), 0.0), headroom)

    if confidence_override is not None:
        confidence = min(1.0, max(0.10, float(confidence_override)))
    else:
        prov_mode = str(card.get("provenance_mode", "FAILURE_MINED"))
        if prov_mode == "CAPTAIN_EXEMPT":
            confidence = 0.70
        else:
            # Higher confidence when more provenance failures back the card.
            n_prov = len(card.get("provenance_failure_ids") or [])
            confidence = 1.0 if n_prov >= len(expected_map) else 0.85

    cc = card.get("computed_cost") or {}
    est_wall = max(0.10, float(cc.get("est_wall_hours_screen", 0.50)))
    est_aa = int(cc.get("est_aa_pairs_needed", 0))
    cost = est_wall * (1.0 + 0.15 * est_aa)
    priority_score = (impact * confidence) / cost

    return {
        "card_id": str(card["card_id"]),
        "impact": round(impact, 6),
        "confidence": round(confidence, 6),
        "cost": round(cost, 6),
        "priority_score": round(priority_score, 6),
        "est_pairs_min": int(cc.get("est_pairs_min", 0)),
        "diff_churn_bytes": int(card.get("diff_churn_bytes", 0)),
        "frozen_utc": str(card.get("frozen_utc", "")),
    }


def rank_frozen_cards(
    cards: Sequence[Mapping[str, Any]],
    *,
    baseline_cells: Mapping[str, Mapping[str, Any]],
    confidence_overrides: Mapping[str, float] | None = None,
) -> list[dict[str, Any]]:
    """Deterministically rank frozen Idea Cards using canonical tie-break tuple."""
    overrides = confidence_overrides or {}
    scored = [
        score_card_priority(
            card,
            baseline_cells=baseline_cells,
            confidence_override=overrides.get(str(card["card_id"])),
        )
        for card in cards
    ]
    scored.sort(
        key=lambda r: (
            -round(float(r["priority_score"]), 6),
            int(r["est_pairs_min"]),
            int(r["diff_churn_bytes"]),
            str(r["frozen_utc"]),
            str(r["card_id"]),
        )
    )
    return scored


# ---------------------------------------------------------------------------
# Admission Queue & Hard Caps
# ---------------------------------------------------------------------------


def _assert_not_halted(state: Mapping[str, Any]) -> None:
    if state.get("halted_integrity_review"):
        raise GarageError(
            "HALTED_INTEGRITY_REVIEW",
            f"Workspace is halted for integrity review: {state.get('halt_reason', 'unknown')}",
        )


def admit_card(
    *,
    workspace_dir: str | Path,
    card_id: str,
    k_max_epoch: int = K_MAX_EPOCH,
    k_max_cell_epoch: int = K_MAX_CELL_EPOCH,
    k_max_cell_cumulative: int = K_MAX_CELL_CUMULATIVE,
    k_max_cumulative: int = K_MAX_CUMULATIVE,
) -> dict[str, Any]:
    """Admit a FROZEN_QUEUED card to the bench, enforcing all four hard admission caps."""
    ws = Path(workspace_dir)
    state_path = ws / "controls" / "control_state.json"
    ledger_path = ws / "idea_ledger.jsonl"
    lock = FileLock(ws / "locks" / "intake_ledger.lock")

    with lock:
        state = strict_json_load_file(state_path)
        _assert_not_halted(state)
        ledger_rows = read_jsonl(ledger_path)
        folded = fold_card_states_from_ledger(ledger_rows)

        card_meta = folded.get(card_id)
        if not card_meta:
            raise GarageError("CARD_NOT_FOUND", f"Card {card_id} not found in ledger.")
        if card_meta.get("state") != "FROZEN_QUEUED":
            raise GarageError("INVALID_CARD_STATE", f"Card {card_id} is in state {card_meta.get('state')!r}, not FROZEN_QUEUED.")

        # Enforce sequential bench queue in v1 (at most 1 active in-flight bench card).
        active_bench_states = {
            "ADMITTED_PENDING_CALIBRATION",
            "ADMITTED_TO_BENCH",
            "PENDING_MULTIPLICITY_CHECK",
            "PENDING_REGRESSION_SWEEP",
        }
        in_flight = [cid for cid, meta in folded.items() if meta.get("state") in active_bench_states]
        if in_flight:
            raise GarageError("BENCH_SLOT_BUSY", f"Another card is currently active on the bench: {in_flight[0]}")

        card_path = ws / str(card_meta["card_path"])
        card = strict_json_load_file(card_path)

        # Verify card integrity & parent manifest match.
        recomputed_sha = compute_card_sha256(card)
        if recomputed_sha != card.get("card_sha256") or recomputed_sha != card_meta.get("canonical_card_sha256"):
            raise GarageError("CARD_HASH_MISMATCH", f"Card file {card_id} failed SHA-256 verification.")
        if card.get("control_manifest_sha256") != state["control_manifest_sha256"]:
            raise GarageError("STALE_CARD_EPOCH", f"Card {card_id} targets stale control manifest.")

        # Hard cap checks.
        k_epoch = int(state["k_epoch"])
        k_cum = int(state["k_cum"])
        cell_epoch: dict[str, int] = dict(state.get("cell_attempts_in_epoch") or {})
        cell_cum: dict[str, int] = dict(state.get("cell_attempts_cumulative") or {})
        target_cids = [format_cell_id(c) for c in card["target_cells"]]

        if k_epoch + 1 > k_max_epoch:
            raise GarageError("CAP_EXCEEDED_K_EPOCH", f"Epoch cap reached ({k_epoch}/{k_max_epoch}).")
        if k_cum + 1 > k_max_cumulative:
            raise GarageError("CAP_EXCEEDED_K_CUMULATIVE", f"Cumulative cap reached ({k_cum}/{k_max_cumulative}).")
        for cid in target_cids:
            if int(cell_epoch.get(cid, 0)) + 1 > k_max_cell_epoch:
                raise GarageError(
                    "CAP_EXCEEDED_CELL_EPOCH",
                    f"Per-cell epoch cap reached for {cid} ({cell_epoch.get(cid, 0)}/{k_max_cell_epoch}).",
                )
            if int(cell_cum.get(cid, 0)) + 1 > k_max_cell_cumulative:
                raise GarageError(
                    "CAP_EXCEEDED_CELL_CUMULATIVE",
                    f"Per-cell cumulative cap reached for {cid} ({cell_cum.get(cid, 0)}/{k_max_cell_cumulative}).",
                )

        # Apply increments.
        state["k_epoch"] = k_epoch + 1
        state["k_cum"] = k_cum + 1
        for cid in target_cids:
            cell_epoch[cid] = int(cell_epoch.get(cid, 0)) + 1
            cell_cum[cid] = int(cell_cum.get(cid, 0)) + 1
        state["cell_attempts_in_epoch"] = cell_epoch
        state["cell_attempts_cumulative"] = cell_cum
        state["updated_utc"] = utc_now_iso()

        needs_cal = int((card.get("computed_cost") or {}).get("est_aa_pairs_needed", 0)) > 0
        to_state = "ADMITTED_PENDING_CALIBRATION" if needs_cal else "ADMITTED_TO_BENCH"

        atomic_write_json(state_path, state)
        row = append_jsonl_chained(
            ledger_path,
            {
                "schema_version": SCHEMA_VERSION,
                "event_type": "CARD_ADMITTED",
                "card_id": card_id,
                "control_epoch": int(state["control_epoch"]),
                "control_manifest_sha256": state["control_manifest_sha256"],
                "from_state": "FROZEN_QUEUED",
                "to_state": to_state,
                "target_cells": target_cids,
                "k_epoch": state["k_epoch"],
                "k_cum": state["k_cum"],
                "cumulative_cycle_id": int(state["cumulative_cycle_id"]),
                "timestamp_utc": state["updated_utc"],
            },
        )
    return {"card_id": card_id, "to_state": to_state, "control_state": state, "ledger_row": row}


def refund_zero_contrast_card(
    *,
    workspace_dir: str | Path,
    card_id: str,
    finalized_accepted_contrasts: int,
    reason: str = "INFRA_ABORT_ZERO_CONTRASTS",
) -> dict[str, Any]:
    """No-free-look refund: allowed strictly when finalized_accepted_contrasts == 0."""
    if int(finalized_accepted_contrasts) != 0:
        raise GarageError(
            "REFUND_FORBIDDEN_CONTRAST_OBSERVED",
            f"Cannot refund {card_id}: {finalized_accepted_contrasts} finalized accepted contrast(s) already observed.",
        )

    ws = Path(workspace_dir)
    state_path = ws / "controls" / "control_state.json"
    ledger_path = ws / "idea_ledger.jsonl"
    lock = FileLock(ws / "locks" / "intake_ledger.lock")

    with lock:
        state = strict_json_load_file(state_path)
        _assert_not_halted(state)
        ledger_rows = read_jsonl(ledger_path)
        folded = fold_card_states_from_ledger(ledger_rows)
        card_meta = folded.get(card_id)
        if not card_meta:
            raise GarageError("CARD_NOT_FOUND", f"Card {card_id} not found.")
        card = strict_json_load_file(ws / str(card_meta["card_path"]))
        target_cids = [format_cell_id(c) for c in card["target_cells"]]

        state["k_epoch"] = max(0, int(state["k_epoch"]) - 1)
        state["k_cum"] = max(0, int(state["k_cum"]) - 1)
        cell_epoch: dict[str, int] = dict(state.get("cell_attempts_in_epoch") or {})
        cell_cum: dict[str, int] = dict(state.get("cell_attempts_cumulative") or {})
        for cid in target_cids:
            cell_epoch[cid] = max(0, int(cell_epoch.get(cid, 0)) - 1)
            cell_cum[cid] = max(0, int(cell_cum.get(cid, 0)) - 1)
        state["cell_attempts_in_epoch"] = cell_epoch
        state["cell_attempts_cumulative"] = cell_cum
        state["updated_utc"] = utc_now_iso()
        atomic_write_json(state_path, state)

        row = append_jsonl_chained(
            ledger_path,
            {
                "schema_version": SCHEMA_VERSION,
                "event_type": "CARD_STATE_TRANSITION",
                "card_id": card_id,
                "control_epoch": int(state["control_epoch"]),
                "from_state": card_meta.get("state"),
                "to_state": "FROZEN_QUEUED",
                "refund_applied": True,
                "reason": reason,
                "timestamp_utc": state["updated_utc"],
            },
        )
    return {"card_id": card_id, "refunded": True, "control_state": state, "ledger_row": row}


# ---------------------------------------------------------------------------
# R = 2 Fresh Validation Gate (Stage 4b)
# ---------------------------------------------------------------------------


def evaluate_fresh_validation_gate(
    *,
    workspace_dir: str | Path,
    card_id: str,
    fresh_deltas: Sequence[float],
    fresh_tau: float,
    primary_deltas_by_cell: Mapping[str, float],
    primary_tau_by_cell: Mapping[str, float],
    wall_ratios: Sequence[float] = (1.0, 1.0),
    token_ratios: Sequence[float] = (1.0, 1.0),
) -> dict[str, Any]:
    """Evaluate R = 2 fresh validation gate (Path A: delta_bar >= +0.25*tau; Path B: no-harm + primary)."""
    if len(fresh_deltas) < 2:
        raise GarageError("INSUFFICIENT_FRESH_REPEATS", f"R = 2 repeats required for fresh validation; got {len(fresh_deltas)}.")
    if float(fresh_tau) <= 0.0:
        raise GarageError("INVALID_TAU", f"fresh_tau must be > 0, got {fresh_tau}")

    deltas = [float(d) for d in fresh_deltas]
    tau = float(fresh_tau)
    delta_bar = sum(deltas) / len(deltas)
    min_delta = min(deltas)
    max_wall_ratio = max(float(x) for x in wall_ratios) if wall_ratios else 1.0
    max_token_ratio = max(float(x) for x in token_ratios) if token_ratios else 1.0

    primary_norm_values: list[float] = []
    for cid, p_delta in primary_deltas_by_cell.items():
        p_tau = float(primary_tau_by_cell.get(cid, 0.0))
        if p_tau <= 0.0:
            raise GarageError("INVALID_PRIMARY_TAU", f"Missing or non-positive primary tau for {cid}")
        primary_norm_values.append(float(p_delta) / p_tau)
    primary_median_norm = statistics.median(primary_norm_values) if primary_norm_values else 0.0

    efficiency_ok = max_wall_ratio <= EFFICIENCY_RATIO_CAP and max_token_ratio <= EFFICIENCY_RATIO_CAP
    no_severe_contradiction = min_delta > -tau

    if not efficiency_ok:
        outcome = "FAIL_EFFICIENCY"
        passed = False
    elif delta_bar >= FRESH_PATH_A_TAU_FACTOR * tau and no_severe_contradiction:
        outcome = "PASS_PATH_A"
        passed = True
    elif (
        delta_bar > FRESH_PATH_B_NO_HARM_TAU_FACTOR * tau
        and no_severe_contradiction
        and primary_median_norm >= FRESH_PATH_B_PRIMARY_MEDIAN_TAU
    ):
        outcome = "PASS_PATH_B"
        passed = True
    else:
        outcome = "FAIL_FRESH_VALIDATION"
        passed = False

    ws = Path(workspace_dir)
    state_path = ws / "controls" / "control_state.json"
    ledger_path = ws / "idea_ledger.jsonl"
    lock = FileLock(ws / "locks" / "intake_ledger.lock")

    with lock:
        state = strict_json_load_file(state_path)
        _assert_not_halted(state)
        ledger_rows = read_jsonl(ledger_path)
        folded = fold_card_states_from_ledger(ledger_rows)
        card_meta = folded.get(card_id)
        if not card_meta:
            raise GarageError("CARD_NOT_FOUND", f"Card {card_id} not found.")
        card = strict_json_load_file(ws / str(card_meta["card_path"]))
        fresh_cells = [format_cell_id(c) for c in (card.get("effective_validation_scope") or [])]

        append_jsonl_chained(
            ledger_path,
            {
                "schema_version": SCHEMA_VERSION,
                "event_type": "FRESH_VALIDATION_EXECUTED",
                "card_id": card_id,
                "control_epoch": int(state["control_epoch"]),
                "cells": fresh_cells,
                "fresh_deltas": deltas,
                "delta_bar": round(delta_bar, 6),
                "fresh_tau": tau,
                "primary_median_norm": round(primary_median_norm, 6),
                "max_wall_ratio": round(max_wall_ratio, 6),
                "max_token_ratio": round(max_token_ratio, 6),
                "gate_outcome": outcome,
                "passed": passed,
                "timestamp_utc": utc_now_iso(),
            },
        )
        to_state = "PENDING_REGRESSION_SWEEP" if passed else "RETIRED_LOSER"
        trans_row = append_jsonl_chained(
            ledger_path,
            {
                "schema_version": SCHEMA_VERSION,
                "event_type": "CARD_STATE_TRANSITION",
                "card_id": card_id,
                "control_epoch": int(state["control_epoch"]),
                "from_state": card_meta.get("state"),
                "to_state": to_state,
                "executed_fresh_cells": fresh_cells,
                "gate_outcome": outcome,
                "timestamp_utc": utc_now_iso(),
            },
        )

    return {
        "card_id": card_id,
        "passed": passed,
        "outcome": outcome,
        "to_state": to_state,
        "delta_bar": round(delta_bar, 6),
        "threshold_path_a": round(FRESH_PATH_A_TAU_FACTOR * tau, 6),
        "primary_median_norm": round(primary_median_norm, 6),
        "ledger_row": trans_row,
    }


# ---------------------------------------------------------------------------
# Pre-Promotion Regression Sweep Gate (Stage 4c)
# ---------------------------------------------------------------------------


def evaluate_regression_sweep_gate(
    *,
    workspace_dir: str | Path,
    card_id: str,
    sweep_cell_results: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Evaluate pre-promotion regression sweep across remaining C_guard and C_tune cells.

    Each entry in `sweep_cell_results` provides:
      - cell_id: "model::task"
      - cell_role: "C_guard" | "C_tune"
      - delta_bar: float
      - tau: float
      - treat_mean: float (optional, used for C_guard ceiling check)
      - wall_ratio: float (optional, default 1.0)
      - token_ratio: float (optional, default 1.0)
    """
    failures: list[dict[str, Any]] = []
    swept_cells: list[str] = []

    for item in sweep_cell_results:
        cid = format_cell_id(item["cell_id"])
        swept_cells.append(cid)
        role = str(item.get("cell_role", "C_tune"))
        delta_bar = float(item["delta_bar"])
        tau = float(item.get("tau", 0.020))
        wall_ratio = float(item.get("wall_ratio", 1.0))
        token_ratio = float(item.get("token_ratio", 1.0))

        if wall_ratio > EFFICIENCY_RATIO_CAP or token_ratio > EFFICIENCY_RATIO_CAP:
            failures.append({"cell_id": cid, "reason": "EFFICIENCY_CAP_EXCEEDED", "wall_ratio": wall_ratio, "token_ratio": token_ratio})
        if role == "C_guard":
            treat_mean = item.get("treat_mean")
            if delta_bar < -GUARD_CEILING_REGRESSION_TOL or delta_bar <= -tau:
                failures.append({"cell_id": cid, "reason": "GUARD_CELL_REGRESSION", "delta_bar": delta_bar, "tau": tau})
            elif treat_mean is not None and float(treat_mean) < 0.98 - GUARD_CEILING_REGRESSION_TOL:
                failures.append({"cell_id": cid, "reason": "GUARD_CEILING_BREACH", "treat_mean": float(treat_mean)})
        else:
            if delta_bar <= -tau:
                failures.append({"cell_id": cid, "reason": "CTUNE_SWEEP_REGRESSION", "delta_bar": delta_bar, "tau": tau})

    passed = len(failures) == 0
    ws = Path(workspace_dir)
    state_path = ws / "controls" / "control_state.json"
    ledger_path = ws / "idea_ledger.jsonl"
    lock = FileLock(ws / "locks" / "intake_ledger.lock")

    with lock:
        state = strict_json_load_file(state_path)
        _assert_not_halted(state)
        ledger_rows = read_jsonl(ledger_path)
        folded = fold_card_states_from_ledger(ledger_rows)
        card_meta = folded.get(card_id)
        if not card_meta:
            raise GarageError("CARD_NOT_FOUND", f"Card {card_id} not found.")
        if card_meta.get("state") != "PENDING_REGRESSION_SWEEP":
            raise GarageError(
                "INVALID_CARD_STATE",
                f"Card {card_id} must be in PENDING_REGRESSION_SWEEP, got {card_meta.get('state')!r}",
            )

        epoch = int(state["control_epoch"])
        # Record persisted phase+cell_id sweep dispositions if not already recorded.
        prior_exposed = set(get_prior_sweep_exposed_cells(ledger_rows, control_epoch=epoch, card_id=card_id))
        for idx, item in enumerate(sweep_cell_results):
            cid = format_cell_id(item["cell_id"])
            if cid not in prior_exposed:
                append_jsonl_chained(
                    ledger_path,
                    {
                        "schema_version": SCHEMA_VERSION,
                        "event_type": "SLOT_DISPOSITION_RECORDED",
                        "slot_id": f"{card_id}:sweep:{cid}:p{idx}",
                        "root_logical_slot_id": f"{card_id}:sweep:{cid}:p{idx}",
                        "reschedule_gen": 0,
                        "card_id": card_id,
                        "control_epoch": epoch,
                        "phase": "REGRESSION_SWEEP",
                        "cell_id": cid,
                        "disposition": "ACCEPTED",
                        "delta": float(item["delta_bar"]),
                        "wall_ratio": float(item.get("wall_ratio", 1.0)),
                        "token_ratio": float(item.get("token_ratio", 1.0)),
                        "timestamp_utc": utc_now_iso(),
                    },
                )
                prior_exposed.add(cid)

        to_state = "TUNING_WINNER_PENDING_APPROVAL" if passed else "RETIRED_LOSER"
        trans_row = append_jsonl_chained(
            ledger_path,
            {
                "schema_version": SCHEMA_VERSION,
                "event_type": "CARD_STATE_TRANSITION",
                "card_id": card_id,
                "control_epoch": epoch,
                "from_state": "PENDING_REGRESSION_SWEEP",
                "to_state": to_state,
                "sweep_passed": passed,
                "sweep_failures": failures,
                "prior_sweep_exposed": sorted(prior_exposed),
                "timestamp_utc": utc_now_iso(),
            },
        )

    return {
        "card_id": card_id,
        "passed": passed,
        "to_state": to_state,
        "failures": failures,
        "prior_sweep_exposed": sorted(prior_exposed),
        "ledger_row": trans_row,
    }


# ---------------------------------------------------------------------------
# Holdout Finalization Readiness Predicate (R14-GPT-B07)
# ---------------------------------------------------------------------------


def check_holdout_finalization_readiness(
    *,
    ledger_rows: Sequence[Mapping[str, Any]],
    control_epoch: int,
    required_holdout_cells: Sequence[str | Sequence[str]],
    repeats_r: int = 2,
) -> dict[str, Any]:
    """Evaluate Holdout Finalization Readiness Predicate (R14-GPT-B07).

    Ready ONLY when every required holdout cell has all `repeats_r` logical
    slots in a terminal disposition (`ACCEPTED` or `UNATTAINABLE` with a durable
    impossibility reason), and zero slots remain in-flight or retry-pending.
    """
    req_cids = sorted({format_cell_id(c) for c in required_holdout_cells})
    if not req_cids:
        return {"ready": False, "blocking_reasons": ["NO_REQUIRED_HOLDOUT_CELLS"], "cells": {}}

    # Track latest disposition per (cell_id, root_logical_slot_id) for HOLDOUT_CONFIRMATION.
    intents_by_cell: dict[str, set[str]] = {cid: set() for cid in req_cids}
    latest_disp: dict[tuple[str, str], Mapping[str, Any]] = {}

    for row in ledger_rows:
        if int(row.get("control_epoch", -1)) != int(control_epoch):
            continue
        if row.get("phase") != "HOLDOUT_CONFIRMATION":
            continue
        cid = str(row.get("cell_id", ""))
        if cid not in intents_by_cell:
            continue
        root_id = str(row.get("root_logical_slot_id") or parse_logical_slot_id(str(row["slot_id"]))[0])
        if row.get("event_type") == "SLOT_INTENT_RECORDED":
            intents_by_cell[cid].add(root_id)
        elif row.get("event_type") == "SLOT_DISPOSITION_RECORDED":
            intents_by_cell[cid].add(root_id)
            key = (cid, root_id)
            prev = latest_disp.get(key)
            if prev is None or int(row.get("seq", 0)) >= int(prev.get("seq", 0)):
                latest_disp[key] = row

    blocking_reasons: list[str] = []
    cell_summaries: dict[str, dict[str, Any]] = {}
    for cid in req_cids:
        roots = sorted(intents_by_cell[cid])
        accepted = 0
        unattainable = 0
        pending_or_retry: list[str] = []
        for r_id in roots:
            disp_row = latest_disp.get((cid, r_id))
            if disp_row is None:
                pending_or_retry.append(r_id)
            else:
                d = disp_row.get("disposition")
                if d == "ACCEPTED":
                    accepted += 1
                elif d == "UNATTAINABLE" and disp_row.get("impossibility_reason"):
                    unattainable += 1
                else:
                    pending_or_retry.append(r_id)

        terminal_total = accepted + unattainable
        if pending_or_retry:
            blocking_reasons.append(f"{cid}:in_flight_or_retry_pending:{pending_or_retry}")
        if terminal_total < repeats_r:
            blocking_reasons.append(f"{cid}:incomplete_terminal_slots:{terminal_total}/{repeats_r}")
        cell_summaries[cid] = {
            "accepted": accepted,
            "unattainable": unattainable,
            "pending_or_retry": pending_or_retry,
            "ready": (not pending_or_retry) and (terminal_total >= repeats_r),
        }

    return {
        "ready": len(blocking_reasons) == 0,
        "blocking_reasons": blocking_reasons,
        "cells": cell_summaries,
    }


def finalize_holdout_outcome(
    *,
    workspace_dir: str | Path,
    control_epoch: int,
    required_holdout_cells: Sequence[str | Sequence[str]],
    holdout_status: str,
    repeats_r: int = 2,
) -> dict[str, Any]:
    """Persist HOLDOUT_FINALIZATION_FENCE and finalize holdout status if readiness predicate holds (R14-GPT-B07)."""
    if holdout_status not in ("CONFIRMED_HOLDOUT", "HOLDOUT_REGRESSION"):
        raise GarageError("INVALID_HOLDOUT_STATUS", f"Invalid holdout_status: {holdout_status!r}")

    ws = Path(workspace_dir)
    state_path = ws / "controls" / "control_state.json"
    ledger_path = ws / "idea_ledger.jsonl"
    lock = FileLock(ws / "locks" / "intake_ledger.lock")

    with lock:
        state = strict_json_load_file(state_path)
        _assert_not_halted(state)
        if int(state["control_epoch"]) != int(control_epoch):
            raise GarageError("EPOCH_MISMATCH", f"Active epoch is {state['control_epoch']}, not {control_epoch}")

        ledger_rows = read_jsonl(ledger_path)
        readiness = check_holdout_finalization_readiness(
            ledger_rows=ledger_rows,
            control_epoch=control_epoch,
            required_holdout_cells=required_holdout_cells,
            repeats_r=repeats_r,
        )
        if not readiness["ready"]:
            raise GarageError(
                "HOLDOUT_NOT_READY_FOR_FINALIZATION",
                f"Holdout readiness predicate failed: {readiness['blocking_reasons']}",
                details=readiness,
            )

        fence_row = append_jsonl_chained(
            ledger_path,
            {
                "schema_version": SCHEMA_VERSION,
                "event_type": "HOLDOUT_FINALIZATION_FENCE",
                "control_epoch": int(control_epoch),
                "control_manifest_sha256": state["control_manifest_sha256"],
                "readiness_summary": readiness["cells"],
                "timestamp_utc": utc_now_iso(),
            },
        )
        final_row = append_jsonl_chained(
            ledger_path,
            {
                "schema_version": SCHEMA_VERSION,
                "event_type": "HOLDOUT_OUTCOME_FINALIZED",
                "control_epoch": int(control_epoch),
                "control_manifest_sha256": state["control_manifest_sha256"],
                "fence_seq": int(fence_row["seq"]),
                "head_holdout_status": holdout_status,
                "timestamp_utc": utc_now_iso(),
            },
        )
        state["head_holdout_status"] = holdout_status
        state["updated_utc"] = utc_now_iso()
        atomic_write_json(state_path, state)

    return {
        "control_epoch": control_epoch,
        "head_holdout_status": holdout_status,
        "fence_seq": int(fence_row["seq"]),
        "finalized_seq": int(final_row["seq"]),
    }


# ---------------------------------------------------------------------------
# Single-Machine Atomic CAS Promotion & Monotonic Rollback
# ---------------------------------------------------------------------------


def _verify_active_materialized_receipt(
    ledger_rows: Sequence[Mapping[str, Any]],
    state: Mapping[str, Any],
) -> None:
    """Verify latest CONTROL_COMMIT_MATERIALIZED matches active control_state (works from Epoch 0 via R14-GPT-B12)."""
    mat_rows = [r for r in ledger_rows if r.get("event_type") == "CONTROL_COMMIT_MATERIALIZED"]
    if not mat_rows:
        raise GarageError(
            "MISSING_MATERIALIZED_RECEIPT",
            "No CONTROL_COMMIT_MATERIALIZED receipt found in ledger (bootstrap Epoch 0 first).",
        )
    latest = max(mat_rows, key=lambda r: int(r["seq"]))
    if (
        int(latest.get("new_control_epoch", -1)) != int(state["control_epoch"])
        or latest.get("new_control_manifest_file_sha256") != state.get("control_manifest_file_sha256")
    ):
        raise GarageError(
            "CONTROL_STATE_MATERIALIZATION_MISMATCH",
            "Active control_state.json does not match latest CONTROL_COMMIT_MATERIALIZED receipt.",
        )


def _halt_workspace_integrity_review(
    *,
    ws: Path,
    state_path: Path,
    ledger_path: Path,
    state: dict[str, Any],
    reason: str,
    details: Mapping[str, Any],
) -> None:
    """Fail-closed transition to HALTED_INTEGRITY_REVIEW without modifying corrupt destination."""
    now = utc_now_iso()
    state["halted_integrity_review"] = True
    state["halt_reason"] = reason
    state["updated_utc"] = now
    atomic_write_json(state_path, state)
    append_jsonl_chained(
        ledger_path,
        {
            "schema_version": SCHEMA_VERSION,
            "event_type": "HALTED_INTEGRITY_REVIEW",
            "control_epoch": int(state["control_epoch"]),
            "reason": reason,
            "details": dict(details),
            "timestamp_utc": now,
        },
    )


def _stage_and_publish_no_replace(
    *,
    ws: Path,
    state_path: Path,
    ledger_path: Path,
    state: dict[str, Any],
    dest_rel: str,
    data: bytes,
    halt_reason: str,
) -> str:
    """Stage bytes and atomically publish without replacing a mismatched destination."""
    expected_sha = sha256_bytes(data)
    staged = ws / "controls" / "staging" / f"{Path(dest_rel).name}.{expected_sha[:12]}.staged"
    atomic_write_bytes(staged, data)
    try:
        atomic_publish_no_replace(staged, ws / dest_rel, expected_sha)
    except GarageError as exc:
        if exc.code == "DESTINATION_HASH_MISMATCH":
            _halt_workspace_integrity_review(
                ws=ws,
                state_path=state_path,
                ledger_path=ledger_path,
                state=state,
                reason=halt_reason,
                details={"path": dest_rel, **exc.details},
            )
            raise GarageError(
                "HALTED_INTEGRITY_REVIEW",
                f"Pre-existing destination {dest_rel} hash mismatch; halted without overwriting.",
                details=exc.details,
            ) from exc
        raise
    finally:
        if staged.exists():
            staged.unlink()
    return expected_sha


def _rotate_epoch_nonce(ws: Path, new_epoch: int, custom_nonce: str | None = None) -> str:
    nonces_path = ws / "controls" / "private" / "epoch_selection_nonces.json"
    data = strict_json_load_file(nonces_path) if nonces_path.exists() else {}
    nonce = custom_nonce or os.urandom(32).hex()
    data[str(new_epoch)] = nonce
    atomic_write_json(nonces_path, data)
    return sha256_text(nonce)


def promote_winning_card(
    *,
    workspace_dir: str | Path,
    card_id: str,
    require_council: bool = True,
    owner_override_decision_id: str | None = None,
    new_epoch_selection_nonce: str | None = None,
) -> dict[str, Any]:
    """Atomically promote a TUNING_WINNER_PENDING_APPROVAL card from Epoch N -> N+1 via CAS.

    Publishes `controls/control_manifest_epoch_<N+1>.json` via staged no-replace
    rename/hardlink. If a pre-existing destination file exists with a mismatched
    SHA-256, NEVER overwrites it — persists `HALTED_INTEGRITY_REVIEW` and raises.
    """
    ws = Path(workspace_dir)
    state_path = ws / "controls" / "control_state.json"
    ledger_path = ws / "idea_ledger.jsonl"
    lock = FileLock(ws / "locks" / "intake_ledger.lock")

    with lock:
        state = strict_json_load_file(state_path)
        _assert_not_halted(state)
        ledger_rows = read_jsonl(ledger_path)
        _verify_active_materialized_receipt(ledger_rows, state)

        folded = fold_card_states_from_ledger(ledger_rows)
        card_meta = folded.get(card_id)
        if not card_meta:
            raise GarageError("CARD_NOT_FOUND", f"Card {card_id} not found.")
        if card_meta.get("state") != "TUNING_WINNER_PENDING_APPROVAL":
            raise GarageError(
                "INVALID_CARD_STATE_FOR_PROMOTION",
                f"Card {card_id} is in state {card_meta.get('state')!r}, expected TUNING_WINNER_PENDING_APPROVAL.",
            )

        card = strict_json_load_file(ws / str(card_meta["card_path"]))
        recomputed_card_sha = compute_card_sha256(card)
        if recomputed_card_sha != card.get("card_sha256"):
            raise GarageError("CARD_HASH_MISMATCH", f"Card {card_id} hash mismatch.")

        cur_epoch = int(state["control_epoch"])
        cur_manifest_sha = str(state["control_manifest_sha256"])
        if card.get("expected_parent_manifest_sha256") != cur_manifest_sha:
            raise GarageError(
                "CAS_PARENT_MANIFEST_MISMATCH",
                f"Card expected parent {card.get('expected_parent_manifest_sha256')} != active {cur_manifest_sha}.",
            )

        # Atomic "no open convocation" + anti-shopping council clearance (R14-GPT-B19).
        council_clearance: dict[str, Any] | None = None
        if require_council:
            case_key = compute_anti_shopping_case_key(
                "PROMOTION_APPROVAL",
                {
                    "card_id": card_id,
                    "control_epoch": cur_epoch,
                    "control_manifest_sha256": cur_manifest_sha,
                },
            )
            council_clearance = assert_council_clearance_for_commit(
                ledger_rows=ledger_rows,
                decision_type="PROMOTION_APPROVAL",
                subject_sha256=recomputed_card_sha,
                anti_shopping_case_key=case_key,
                owner_override_decision_id=owner_override_decision_id,
            )

        cur_manifest = strict_json_load_file(ws / str(state["control_manifest_path"]))
        new_epoch = cur_epoch + 1
        new_manifest: dict[str, Any] = json.loads(json.dumps(cur_manifest))
        new_manifest["commit_kind"] = "PROMOTION"
        new_manifest["control_epoch"] = new_epoch
        new_manifest["parent_control_manifest_sha256"] = cur_manifest_sha
        new_manifest["promoted_from_card_id"] = card_id
        new_manifest["rolled_back_to_epoch"] = None

        change_type = str(card["change_type"])
        payload_abs = ws / str(card["payload_path"])
        payload_bytes = payload_abs.read_bytes()
        if sha256_bytes(payload_bytes) != card["payload_sha256"]:
            raise GarageError("PAYLOAD_HASH_MISMATCH", f"Payload file for {card_id} failed SHA-256 verification.")

        if change_type == "prompt_text":
            new_prompt_rel = f"controls/prompts/control_epoch_{new_epoch}.md"
            prompt_file_sha = _stage_and_publish_no_replace(
                ws=ws,
                state_path=state_path,
                ledger_path=ledger_path,
                state=state,
                dest_rel=new_prompt_rel,
                data=payload_bytes,
                halt_reason="DESTINATION_PROMPT_HASH_MISMATCH",
            )
            new_manifest["prompt_text"] = {
                "path": new_prompt_rel,
                "sha256": prompt_file_sha,
                "bytes": len(payload_bytes),
            }
        elif change_type == "harness_tool_setup":
            new_cfg_rel = f"controls/configs/harness_epoch_{new_epoch}.json"
            cfg_file_sha = _stage_and_publish_no_replace(
                ws=ws,
                state_path=state_path,
                ledger_path=ledger_path,
                state=state,
                dest_rel=new_cfg_rel,
                data=payload_bytes,
                halt_reason="DESTINATION_CONFIG_HASH_MISMATCH",
            )
            new_manifest["harness_tool_setup"] = {
                "config_path": new_cfg_rel,
                "config_sha256": cfg_file_sha,
            }
        elif change_type == "step_budget":
            new_manifest["step_budget"] = json.loads(payload_bytes.decode("utf-8"))
        elif change_type == "per_task_model_choice":
            new_manifest["model_routing"] = json.loads(payload_bytes.decode("utf-8"))

        new_manifest["control_manifest_sha256"] = compute_control_manifest_sha256(new_manifest)
        new_manifest_rel = f"controls/control_manifest_epoch_{new_epoch}.json"
        new_manifest_bytes = canonical_json_bytes(new_manifest) + b"\n"

        # Atomic CAS staged no-replace publish — fail closed to HALTED_INTEGRITY_REVIEW on hash mismatch!
        new_manifest_file_sha = _stage_and_publish_no_replace(
            ws=ws,
            state_path=state_path,
            ledger_path=ledger_path,
            state=state,
            dest_rel=new_manifest_rel,
            data=new_manifest_bytes,
            halt_reason="DESTINATION_MANIFEST_HASH_MISMATCH",
        )
        new_nonce_sha = _rotate_epoch_nonce(ws, new_epoch, custom_nonce=new_epoch_selection_nonce)
        now = utc_now_iso()

        promo_row = append_jsonl_chained(
            ledger_path,
            {
                "schema_version": SCHEMA_VERSION,
                "event_type": "PROMOTED_WINNER",
                "card_id": card_id,
                "canonical_card_sha256": recomputed_card_sha,
                "ledger_generation": int(state["ledger_generation"]),
                "old_control_epoch": cur_epoch,
                "new_control_epoch": new_epoch,
                "parent_control_manifest_sha256": cur_manifest_sha,
                "new_control_manifest_sha256": new_manifest["control_manifest_sha256"],
                "new_control_manifest_file_sha256": new_manifest_file_sha,
                "epoch_selection_nonce_sha256": new_nonce_sha,
                "council_clearance": council_clearance,
                "timestamp_utc": now,
            },
        )
        commit_seq = int(promo_row["seq"])

        state["control_epoch"] = new_epoch
        state["control_manifest_path"] = new_manifest_rel
        state["control_manifest_sha256"] = new_manifest["control_manifest_sha256"]
        state["control_manifest_file_sha256"] = new_manifest_file_sha
        state["epoch_selection_nonce_sha256"] = new_nonce_sha
        state["materialized_commit_event_seq"] = commit_seq
        state["head_holdout_status"] = "UNCONFIRMED_PENDING_HOLDOUT"
        # Reset per-epoch counters; preserve cumulative counters!
        state["k_epoch"] = 0
        state["cell_attempts_in_epoch"] = {}
        state["updated_utc"] = now
        atomic_write_json(state_path, state)

        mat_row = append_jsonl_chained(
            ledger_path,
            {
                "schema_version": SCHEMA_VERSION,
                "event_type": "CONTROL_COMMIT_MATERIALIZED",
                "ledger_generation": int(state["ledger_generation"]),
                "commit_event_seq": commit_seq,
                "new_control_epoch": new_epoch,
                "new_control_manifest_file_sha256": new_manifest_file_sha,
                "timestamp_utc": now,
            },
        )

    return {
        "status": "PROMOTED",
        "card_id": card_id,
        "new_control_epoch": new_epoch,
        "new_control_manifest_path": new_manifest_rel,
        "new_control_manifest_sha256": new_manifest["control_manifest_sha256"],
        "new_control_manifest_file_sha256": new_manifest_file_sha,
        "promo_seq": commit_seq,
        "materialized_seq": int(mat_row["seq"]),
    }


def rollback_control_epoch(
    *,
    workspace_dir: str | Path,
    target_epoch: int,
    reason: str,
    new_epoch_selection_nonce: str | None = None,
) -> dict[str, Any]:
    """Monotonic forward rollback from Epoch N -> N+1 restoring target_epoch's 4 levers."""
    ws = Path(workspace_dir)
    state_path = ws / "controls" / "control_state.json"
    ledger_path = ws / "idea_ledger.jsonl"
    lock = FileLock(ws / "locks" / "intake_ledger.lock")

    if not reason.strip():
        raise GarageError("EMPTY_ROLLBACK_REASON", "Rollback requires a non-empty reason.")

    with lock:
        state = strict_json_load_file(state_path)
        _assert_not_halted(state)
        ledger_rows = read_jsonl(ledger_path)
        _verify_active_materialized_receipt(ledger_rows, state)

        cur_epoch = int(state["control_epoch"])
        if int(target_epoch) < 0 or int(target_epoch) >= cur_epoch:
            raise GarageError(
                "INVALID_ROLLBACK_TARGET",
                f"target_epoch must satisfy 0 <= target_epoch < {cur_epoch}; got {target_epoch}",
            )

        target_manifest_path = ws / f"controls/control_manifest_epoch_{int(target_epoch)}.json"
        if not target_manifest_path.exists():
            raise GarageError("ROLLBACK_TARGET_MISSING", f"Missing target manifest: {target_manifest_path}")
        target_manifest = strict_json_load_file(target_manifest_path)

        cur_manifest_sha = str(state["control_manifest_sha256"])
        new_epoch = cur_epoch + 1
        new_manifest: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "commit_kind": "CONTROL_ROLLBACK",
            "ledger_generation": int(state["ledger_generation"]),
            "control_epoch": new_epoch,
            "parent_control_manifest_sha256": cur_manifest_sha,
            "promoted_from_card_id": None,
            "rolled_back_to_epoch": int(target_epoch),
            "prompt_text": dict(target_manifest["prompt_text"]),
            "harness_tool_setup": dict(target_manifest["harness_tool_setup"]),
            "step_budget": dict(target_manifest["step_budget"]),
            "model_routing": dict(target_manifest["model_routing"]),
        }
        new_manifest["control_manifest_sha256"] = compute_control_manifest_sha256(new_manifest)
        new_manifest_rel = f"controls/control_manifest_epoch_{new_epoch}.json"
        new_manifest_bytes = canonical_json_bytes(new_manifest) + b"\n"

        new_manifest_file_sha = _stage_and_publish_no_replace(
            ws=ws,
            state_path=state_path,
            ledger_path=ledger_path,
            state=state,
            dest_rel=new_manifest_rel,
            data=new_manifest_bytes,
            halt_reason="ROLLBACK_DESTINATION_MANIFEST_HASH_MISMATCH",
        )
        new_nonce_sha = _rotate_epoch_nonce(ws, new_epoch, custom_nonce=new_epoch_selection_nonce)
        now = utc_now_iso()

        # If rolling back to Epoch 0 or a previously holdout-confirmed epoch, restore CONFIRMED_HOLDOUT.
        target_confirmed = int(target_epoch) == 0 or any(
            r.get("event_type") == "HOLDOUT_OUTCOME_FINALIZED"
            and int(r.get("control_epoch", -1)) == int(target_epoch)
            and r.get("head_holdout_status") == "CONFIRMED_HOLDOUT"
            for r in ledger_rows
        )
        new_holdout_status = "CONFIRMED_HOLDOUT" if target_confirmed else "UNCONFIRMED_PENDING_HOLDOUT"

        rb_row = append_jsonl_chained(
            ledger_path,
            {
                "schema_version": SCHEMA_VERSION,
                "event_type": "CONTROL_ROLLBACK",
                "ledger_generation": int(state["ledger_generation"]),
                "old_control_epoch": cur_epoch,
                "new_control_epoch": new_epoch,
                "rolled_back_to_epoch": int(target_epoch),
                "parent_control_manifest_sha256": cur_manifest_sha,
                "new_control_manifest_sha256": new_manifest["control_manifest_sha256"],
                "new_control_manifest_file_sha256": new_manifest_file_sha,
                "epoch_selection_nonce_sha256": new_nonce_sha,
                "reason": reason.strip(),
                "timestamp_utc": now,
            },
        )
        commit_seq = int(rb_row["seq"])

        state["control_epoch"] = new_epoch
        state["control_manifest_path"] = new_manifest_rel
        state["control_manifest_sha256"] = new_manifest["control_manifest_sha256"]
        state["control_manifest_file_sha256"] = new_manifest_file_sha
        state["epoch_selection_nonce_sha256"] = new_nonce_sha
        state["materialized_commit_event_seq"] = commit_seq
        state["head_holdout_status"] = new_holdout_status
        state["k_epoch"] = 0
        state["cell_attempts_in_epoch"] = {}
        state["updated_utc"] = now
        atomic_write_json(state_path, state)

        mat_row = append_jsonl_chained(
            ledger_path,
            {
                "schema_version": SCHEMA_VERSION,
                "event_type": "CONTROL_COMMIT_MATERIALIZED",
                "ledger_generation": int(state["ledger_generation"]),
                "commit_event_seq": commit_seq,
                "new_control_epoch": new_epoch,
                "new_control_manifest_file_sha256": new_manifest_file_sha,
                "timestamp_utc": now,
            },
        )

    return {
        "status": "ROLLED_BACK",
        "rolled_back_to_epoch": int(target_epoch),
        "new_control_epoch": new_epoch,
        "new_control_manifest_path": new_manifest_rel,
        "new_control_manifest_sha256": new_manifest["control_manifest_sha256"],
        "head_holdout_status": new_holdout_status,
        "rollback_seq": commit_seq,
        "materialized_seq": int(mat_row["seq"]),
    }


def _cli(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="PLE Garage ranker, admission queue, gates, and CAS promoter (v2.2.1).")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_rank = sub.add_parser("rank", help="Rank frozen Idea Cards in a workspace.")
    p_rank.add_argument("--workspace", required=True)
    p_rank.add_argument("--baseline", required=True)

    p_admit = sub.add_parser("admit", help="Admit a FROZEN_QUEUED card enforcing hard caps.")
    p_admit.add_argument("--workspace", required=True)
    p_admit.add_argument("--card-id", required=True)

    p_prom = sub.add_parser("promote", help="Atomically CAS-promote a winning card to Epoch N+1.")
    p_prom.add_argument("--workspace", required=True)
    p_prom.add_argument("--card-id", required=True)
    p_prom.add_argument("--owner-override-id", default=None)

    p_rb = sub.add_parser("rollback", help="Monotonic forward rollback to an earlier control epoch.")
    p_rb.add_argument("--workspace", required=True)
    p_rb.add_argument("--target-epoch", type=int, required=True)
    p_rb.add_argument("--reason", required=True)

    args = parser.parse_args(argv)
    ws = Path(args.workspace)

    if args.cmd == "rank":
        baseline = strict_json_load_file(args.baseline)
        ledger = read_jsonl(ws / "idea_ledger.jsonl")
        folded = fold_card_states_from_ledger(ledger)
        cards = [
            strict_json_load_file(ws / str(m["card_path"]))
            for m in folded.values()
            if m.get("state") == "FROZEN_QUEUED" and m.get("card_path")
        ]
        ranked = rank_frozen_cards(cards, baseline_cells=baseline.get("cells") or {})
        print(json.dumps(ranked, indent=2))
        return 0

    if args.cmd == "admit":
        out = admit_card(workspace_dir=ws, card_id=args.card_id)
        print(json.dumps({"card_id": out["card_id"], "to_state": out["to_state"]}, indent=2))
        return 0

    if args.cmd == "promote":
        out = promote_winning_card(
            workspace_dir=ws,
            card_id=args.card_id,
            owner_override_decision_id=args.owner_override_id,
        )
        print(json.dumps(out, indent=2))
        return 0

    if args.cmd == "rollback":
        out = rollback_control_epoch(
            workspace_dir=ws,
            target_epoch=args.target_epoch,
            reason=args.reason,
        )
        print(json.dumps(out, indent=2))
        return 0

    return 2


if __name__ == "__main__":
    sys.exit(_cli())
