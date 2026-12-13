"""Stage 2 write-once Idea Card validator, freezer, and Epoch 0 bootstrap (v2.2.1).

Validates single-lever Idea Cards (prompt_text enabled in v1; non-prompt levers
gated behind registered runner bindings), assigns payload-independent
guard_cells and fresh_validation_cell using a precommitted epoch nonce, enforces
exact & near-duplicate retired-loser exclusion (CHK-10), freezes immutable
card_sha256, and supports Epoch 0 CONTROL_COMMIT_MATERIALIZED bootstrap
(R14-GPT-B12).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from ._common import (
    SCHEMA_VERSION,
    FileLock,
    GarageError,
    append_jsonl_chained,
    atomic_write_bytes,
    atomic_write_json,
    canonical_json_str,
    canonical_sha256,
    diff_added_deleted_lines,
    diff_tokens,
    format_cell_id,
    jaccard_similarity,
    normalize_payload_bytes,
    normalized_levenshtein,
    parse_cell_id,
    read_jsonl,
    sha256_bytes,
    sha256_file,
    sha256_text,
    strict_json_load_file,
    utc_now_iso,
)
from .card_linter import PROFILE_A_AUTHORING, LeakageLinter

ALL_LEVERS = frozenset({"prompt_text", "harness_tool_setup", "step_budget", "per_task_model_choice"})
V1_DEFAULT_ENABLED_LEVERS = frozenset({"prompt_text"})

EXACT_FINGERPRINT_LOCKED_STATES = frozenset(
    {
        "PROPOSAL_COMMITTED_PENDING_FREEZE",
        "FROZEN_QUEUED",
        "ADMITTED_PENDING_CALIBRATION",
        "ADMITTED_TO_BENCH",
        "PENDING_MULTIPLICITY_CHECK",
        "PENDING_REGRESSION_SWEEP",
        "TUNING_WINNER_PENDING_APPROVAL",
        "PAUSED_INFRA_HALT",
        "PAUSED_BUDGET_CAP",
        "HALTED_INTEGRITY_REVIEW",
        "DECLINED_BY_CAPTAIN",
        "RETIRED_LOSER",
    }
)

LIVE_NEAR_DUP_STATES = frozenset(
    {
        "PROPOSAL_COMMITTED_PENDING_FREEZE",
        "FROZEN_QUEUED",
        "ADMITTED_PENDING_CALIBRATION",
        "ADMITTED_TO_BENCH",
        "PENDING_MULTIPLICITY_CHECK",
        "PENDING_REGRESSION_SWEEP",
        "TUNING_WINNER_PENDING_APPROVAL",
        "PAUSED_INFRA_HALT",
        "PAUSED_BUDGET_CAP",
        "HALTED_INTEGRITY_REVIEW",
    }
)

LIVE_NEAR_DUP_JACCARD_THRESHOLD = 0.80
LOSER_NEAR_DUP_JACCARD_THRESHOLD = 0.85
LOSER_NEAR_DUP_LEVENSHTEIN_THRESHOLD = 0.10

_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,48}$")


def compute_control_manifest_sha256(manifest: Mapping[str, Any]) -> str:
    """Compute RFC 8785 semantic SHA-256 of a control manifest (excluding self-hash)."""
    return canonical_sha256(dict(manifest), exclude_keys=("control_manifest_sha256",))


def compute_card_sha256(card: Mapping[str, Any]) -> str:
    """Compute RFC 8785 semantic SHA-256 of a write-once Idea Card (excluding self-hashes)."""
    return canonical_sha256(dict(card), exclude_keys=("canonical_card_sha256", "card_sha256"))


def compute_novelty_fingerprint(
    *,
    control_manifest_sha256: str,
    change_type: str,
    payload_bytes: bytes | str,
) -> str:
    norm = normalize_payload_bytes(payload_bytes)
    prefix = f"{control_manifest_sha256}|{change_type}|".encode("utf-8")
    return sha256_bytes(prefix + norm)


def compute_selection_seed(
    *,
    epoch_selection_nonce: str,
    control_manifest_sha256: str,
    change_type: str,
    target_cells: Sequence[Sequence[str]],
    provenance_failure_ids: Sequence[str],
) -> str:
    """Payload-independent deterministic selection seed (v2.2.1 §4.2).

    Explicitly excludes novelty_fingerprint, payload bytes, card_id slugs, and
    timestamps so minor prompt perturbations receive the exact same cell draw.
    """
    sorted_targets = sorted([list(parse_cell_id(c)) for c in target_cells])
    sorted_prov = sorted(str(fid) for fid in provenance_failure_ids)
    material = "|".join(
        [
            epoch_selection_nonce,
            control_manifest_sha256,
            change_type,
            canonical_json_str(sorted_targets),
            canonical_json_str(sorted_prov),
        ]
    )
    return sha256_text(material)


def _save_epoch_nonce(workspace_dir: Path, epoch: int, nonce_hex: str) -> str:
    nonces_path = workspace_dir / "controls" / "private" / "epoch_selection_nonces.json"
    data: dict[str, Any] = strict_json_load_file(nonces_path) if nonces_path.exists() else {}
    data[str(epoch)] = nonce_hex
    atomic_write_json(nonces_path, data)
    return sha256_text(nonce_hex)


def _load_epoch_nonce(workspace_dir: Path, epoch: int, expected_sha256: str | None = None) -> str:
    nonces_path = workspace_dir / "controls" / "private" / "epoch_selection_nonces.json"
    if not nonces_path.exists():
        raise GarageError("EPOCH_NONCE_MISSING", f"Missing epoch selection nonce store: {nonces_path}")
    data = strict_json_load_file(nonces_path)
    nonce = data.get(str(epoch))
    if not isinstance(nonce, str) or not nonce:
        raise GarageError("EPOCH_NONCE_MISSING", f"No selection nonce found for epoch {epoch}")
    if expected_sha256 and sha256_text(nonce) != expected_sha256:
        raise GarageError("EPOCH_NONCE_HASH_MISMATCH", f"Nonce digest mismatch for epoch {epoch}")
    return nonce


def bootstrap_epoch0_control(
    *,
    workspace_dir: str | Path,
    prompt_text: str,
    default_model: str,
    harness_config: Mapping[str, Any] | None = None,
    step_budget: Mapping[str, int] | None = None,
    baseline_freeze_by_c: Mapping[str, Mapping[str, Any]] | None = None,
    epoch_selection_nonce: str | None = None,
) -> dict[str, Any]:
    """Initialize Epoch 0 composite control manifest + CONTROL_COMMIT_MATERIALIZED receipt (R14-GPT-B12).

    Writes:
      - controls/prompts/control_epoch_0.md
      - controls/configs/harness_epoch_0.json
      - controls/control_manifest_epoch_0.json
      - controls/private/epoch_selection_nonces.json
      - controls/control_state.json
      - idea_ledger.jsonl (EPOCH_INIT + CONTROL_COMMIT_MATERIALIZED)
    """
    ws = Path(workspace_dir)
    ledger_path = ws / "idea_ledger.jsonl"
    lock = FileLock(ws / "locks" / "intake_ledger.lock")

    with lock:
        manifest_path = ws / "controls" / "control_manifest_epoch_0.json"
        if manifest_path.exists():
            raise GarageError("EPOCH0_ALREADY_BOOTSTRAPPED", f"Epoch 0 manifest already exists: {manifest_path}")

        prompt_rel = "controls/prompts/control_epoch_0.md"
        prompt_abs = ws / prompt_rel
        prompt_bytes = prompt_text.encode("utf-8")
        prompt_sha = atomic_write_bytes(prompt_abs, prompt_bytes)

        cfg_rel = "controls/configs/harness_epoch_0.json"
        cfg_abs = ws / cfg_rel
        cfg_obj = dict(harness_config or {"profile": "default_v1"})
        cfg_sha = atomic_write_json(cfg_abs, cfg_obj)

        budget_obj = dict(step_budget or {"wall_cap_sec": 3600, "turn_cap": 60, "tool_call_cap": 120})

        manifest: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "commit_kind": "EPOCH_INIT",
            "ledger_generation": 0,
            "control_epoch": 0,
            "parent_control_manifest_sha256": None,
            "promoted_from_card_id": None,
            "rolled_back_to_epoch": None,
            "prompt_text": {
                "path": prompt_rel,
                "sha256": prompt_sha,
                "bytes": len(prompt_bytes),
            },
            "harness_tool_setup": {
                "config_path": cfg_rel,
                "config_sha256": cfg_sha,
            },
            "step_budget": budget_obj,
            "model_routing": {
                "mode": "single_model",
                "default_model": default_model,
                "routing_table_path": None,
                "routing_table_sha256": None,
                "deployment_endpoint_id": "default_local",
            },
        }
        manifest["control_manifest_sha256"] = compute_control_manifest_sha256(manifest)
        manifest_file_sha = atomic_write_json(manifest_path, manifest)

        nonce = epoch_selection_nonce or os.urandom(32).hex()
        nonce_sha = _save_epoch_nonce(ws, 0, nonce)

        freeze_hashes: dict[str, str] = {}
        if baseline_freeze_by_c:
            for c_key, freeze_obj in baseline_freeze_by_c.items():
                c_label = c_key if str(c_key).startswith("c") else f"c{c_key}"
                fpath = ws / "controls" / f"historical_baseline_freeze_epoch_0_{c_label}.json"
                freeze_copy = dict(freeze_obj)
                freeze_copy.setdefault("schema_version", SCHEMA_VERSION)
                freeze_copy["control_epoch"] = 0
                freeze_copy["control_manifest_sha256"] = manifest["control_manifest_sha256"]
                f_sem_sha = canonical_sha256(freeze_copy, exclude_keys=("historical_baseline_freeze_sha256",))
                freeze_copy["historical_baseline_freeze_sha256"] = f_sem_sha
                atomic_write_json(fpath, freeze_copy)
                freeze_hashes[c_label] = f_sem_sha

        init_row = append_jsonl_chained(
            ledger_path,
            {
                "schema_version": SCHEMA_VERSION,
                "event_type": "EPOCH_INIT",
                "ledger_generation": 0,
                "control_epoch": 0,
                "new_control_epoch": 0,
                "new_control_manifest_sha256": manifest["control_manifest_sha256"],
                "new_control_manifest_file_sha256": manifest_file_sha,
                "parent_control_manifest_sha256": None,
                "epoch_selection_nonce_sha256": nonce_sha,
                "head_holdout_status": "CONFIRMED_HOLDOUT",
                "timestamp_utc": utc_now_iso(),
            },
        )
        commit_seq = int(init_row["seq"])

        state_obj = {
            "schema_version": SCHEMA_VERSION,
            "ledger_generation": 0,
            "control_epoch": 0,
            "control_manifest_path": "controls/control_manifest_epoch_0.json",
            "control_manifest_sha256": manifest["control_manifest_sha256"],
            "control_manifest_file_sha256": manifest_file_sha,
            "epoch0_control_manifest_sha256": manifest["control_manifest_sha256"],
            "epoch_selection_nonce_sha256": nonce_sha,
            "materialized_ledger_generation": 0,
            "materialized_commit_event_seq": commit_seq,
            "head_holdout_status": "CONFIRMED_HOLDOUT",
            "cumulative_cycle_id": 0,
            "k_epoch": 0,
            "k_cum": 0,
            "cell_attempts_in_epoch": {},
            "cell_attempts_cumulative": {},
            "historical_baseline_freeze_sha256_by_c": freeze_hashes,
            "active_fwer_policy_override_sha256": None,
            "updated_utc": utc_now_iso(),
        }
        atomic_write_json(ws / "controls" / "control_state.json", state_obj)

        # Explicit Epoch 0 CONTROL_COMMIT_MATERIALIZED receipt (R14-GPT-B12).
        mat_row = append_jsonl_chained(
            ledger_path,
            {
                "schema_version": SCHEMA_VERSION,
                "event_type": "CONTROL_COMMIT_MATERIALIZED",
                "ledger_generation": 0,
                "commit_event_seq": commit_seq,
                "new_control_epoch": 0,
                "new_control_manifest_file_sha256": manifest_file_sha,
                "timestamp_utc": utc_now_iso(),
            },
        )

    return {
        "control_manifest": manifest,
        "control_state": state_obj,
        "epoch_init_seq": commit_seq,
        "materialized_seq": int(mat_row["seq"]),
    }


def fold_card_states_from_ledger(ledger_rows: Sequence[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    """Fold current lifecycle state and metadata per card_id from idea_ledger.jsonl."""
    cards: dict[str, dict[str, Any]] = {}
    for row in ledger_rows:
        et = row.get("event_type")
        cid = row.get("card_id")
        if not cid:
            continue
        entry = cards.setdefault(
            str(cid),
            {
                "card_id": str(cid),
                "state": None,
                "control_epoch": row.get("control_epoch"),
                "control_manifest_sha256": row.get("control_manifest_sha256"),
                "change_type": row.get("change_type"),
                "novelty_fingerprint": row.get("novelty_fingerprint"),
                "diff_text": row.get("diff_text", ""),
                "effective_validation_scope": list(row.get("effective_validation_scope") or []),
                "executed_fresh_cells": [],
            },
        )
        for key in (
            "control_epoch",
            "control_manifest_sha256",
            "change_type",
            "novelty_fingerprint",
            "diff_text",
            "effective_validation_scope",
            "canonical_card_sha256",
            "card_path",
            "cumulative_cycle_id",
            "k_epoch",
            "k_cum",
            "qualification_policy_sha256",
        ):
            if row.get(key) is not None:
                entry[key] = row[key]

        if et == "CARD_PROPOSAL_COMMITTED":
            entry["state"] = "PROPOSAL_COMMITTED_PENDING_FREEZE"
        elif et == "CARD_FROZEN":
            entry["state"] = "FROZEN_QUEUED"
        elif et == "CARD_STATE_TRANSITION":
            entry["state"] = row["to_state"]
            if row.get("executed_fresh_cell"):
                entry["executed_fresh_cells"].append(row["executed_fresh_cell"])
        elif et == "CARD_ADMITTED":
            entry["state"] = row.get("to_state", "ADMITTED_TO_BENCH")
        elif et == "PROMOTED_WINNER":
            entry["state"] = "PROMOTED_WINNER"
        elif et == "FRESH_VALIDATION_EXECUTED":
            for cell in row.get("cells") or []:
                entry["executed_fresh_cells"].append(format_cell_id(cell))
    return cards


def collect_executed_fresh_cells(ledger_rows: Sequence[Mapping[str, Any]]) -> set[str]:
    """Return lifetime set of cell IDs previously executed in PENDING_MULTIPLICITY_CHECK."""
    used: set[str] = set()
    for row in ledger_rows:
        et = row.get("event_type")
        if et == "FRESH_VALIDATION_EXECUTED":
            for c in row.get("cells") or []:
                used.add(format_cell_id(c))
        elif et == "CARD_STATE_TRANSITION" and row.get("from_state") == "PENDING_MULTIPLICITY_CHECK":
            for c in row.get("executed_fresh_cells") or []:
                used.add(format_cell_id(c))
        elif et == "LEDGER_REROOTED_CLEAN_EPOCH":
            for c in (row.get("resealed_executed_fresh_cells_sorted") or []) + (
                row.get("quarantined_uncertain_fresh_cells_sorted") or []
            ):
                used.add(format_cell_id(c))
    return used


def select_reusable_calibration_owner(
    *,
    completed_calibrations: Sequence[Mapping[str, Any]],
    control_epoch: int,
    concurrency_c: int,
    candidate_model: str,
    required_routed_cells: Sequence[str],
) -> str | None:
    """Select an authoritative reusable joint calibration owner (R14-GPT-B06).

    Matches a single completed MODEL_CALIBRATION_AA campaign covering ALL routed
    cells jointly across >= 3 synchronized passes and >= 3 distinct 6-hour UTC
    windows, breaking ties deterministically by earliest completed_event_seq.
    """
    req = set(required_routed_cells)
    if not req:
        return None
    eligible: list[tuple[int, str]] = []
    for cal in completed_calibrations:
        if (
            int(cal.get("control_epoch", -1)) == control_epoch
            and int(cal.get("concurrency_c", -1)) == concurrency_c
            and str(cal.get("candidate_model", "")) == candidate_model
            and int(cal.get("completed_passes", 0)) >= 3
            and int(cal.get("distinct_6h_windows", 0)) >= 3
        ):
            covered = {format_cell_id(c) for c in (cal.get("covered_cells") or [])}
            if req.issubset(covered):
                eligible.append((int(cal.get("completed_event_seq", 0)), str(cal["calibration_owner_id"])))
    if not eligible:
        return None
    eligible.sort(key=lambda item: (item[0], item[1]))
    return eligible[0][1]


def _assign_guard_and_fresh_cells(
    *,
    selection_seed: str,
    target_cells: list[tuple[str, str]],
    cited_failure_cells: set[str],
    baseline_cells: Mapping[str, Mapping[str, Any]],
    executed_fresh_cells: set[str],
    prior_fingerprint_exposed_cells: set[str],
) -> dict[str, Any]:
    """Deterministically assign guard_cells and fresh_validation_cell from selection_seed."""
    target_set = {format_cell_id(c) for c in target_cells}
    targeted_models = sorted({m for m, _ in target_cells})

    guard_cells: list[list[str]] = []
    ceiling_guard_count = 0
    fallback_guard_count = 0
    no_ceiling_guard_models: list[str] = []
    no_guard_fallback_unavailable = False

    for m in targeted_models:
        m_guards = sorted(
            [
                (m, parse_cell_id(cid)[1])
                for cid, meta in baseline_cells.items()
                if parse_cell_id(cid)[0] == m and meta.get("cell_role") == "C_guard"
            ]
        )
        if m_guards:
            if len(m_guards) <= 3:
                chosen = m_guards
            else:
                chosen = sorted(
                    m_guards,
                    key=lambda pair: sha256_text(f"{selection_seed}|guard|{pair[0]}|{pair[1]}"),
                )[:3]
            for gm, gt in chosen:
                guard_cells.append([gm, gt])
                ceiling_guard_count += 1
        else:
            no_ceiling_guard_models.append(m)
            fallback_pool = [
                (m, parse_cell_id(cid)[1])
                for cid, meta in baseline_cells.items()
                if parse_cell_id(cid)[0] == m
                and meta.get("cell_role") == "C_tune"
                and cid not in target_set
                and cid not in cited_failure_cells
            ]
            if fallback_pool:
                fallback_pool.sort(
                    key=lambda pair: sha256_text(f"{selection_seed}|no_guard_fallback|{pair[0]}|{pair[1]}")
                )
                fm, ft = fallback_pool[0]
                guard_cells.append([fm, ft])
                fallback_guard_count += 1
            else:
                no_guard_fallback_unavailable = True

    guard_set = {format_cell_id(c) for c in guard_cells}
    excluded = target_set | guard_set | cited_failure_cells | executed_fresh_cells | prior_fingerprint_exposed_cells

    # Prefer targeted models when available; allow panel-wide C_tune (required for 1-cell fallback).
    targeted_fresh_pool = [
        parse_cell_id(cid)
        for cid, meta in baseline_cells.items()
        if meta.get("cell_role") == "C_tune" and cid not in excluded and parse_cell_id(cid)[0] in targeted_models
    ]
    panel_fresh_pool = [
        parse_cell_id(cid)
        for cid, meta in baseline_cells.items()
        if meta.get("cell_role") == "C_tune" and cid not in excluded
    ]
    pool = targeted_fresh_pool if targeted_fresh_pool else panel_fresh_pool
    fresh_validation_cell: list[str] | None = None
    if pool:
        pool.sort(key=lambda pair: sha256_text(f"{selection_seed}|fresh_val|{pair[0]}|{pair[1]}"))
        fresh_validation_cell = [pool[0][0], pool[0][1]]

    return {
        "guard_cells": guard_cells,
        "ceiling_guard_count": ceiling_guard_count,
        "fallback_guard_count": fallback_guard_count,
        "no_ceiling_guard_models": no_ceiling_guard_models,
        "no_guard_fallback_unavailable": no_guard_fallback_unavailable,
        "fresh_validation_cell": fresh_validation_cell,
        "fresh_cell_exhausted": fresh_validation_cell is None,
    }


def validate_and_freeze_card(
    *,
    workspace_dir: str | Path,
    proposal: Mapping[str, Any],
    payload_text: str,
    baseline_freeze: Mapping[str, Any],
    failure_bank_path: str | Path | None = None,
    linter: LeakageLinter | None = None,
    registered_lever_bindings: Mapping[str, Mapping[str, Any]] | None = None,
    completed_calibrations: Sequence[Mapping[str, Any]] = (),
    uncalibrated_rubric_task_ids: Iterable[str] = (),
    auditor: str = "card_linter",
) -> dict[str, Any]:
    """Validate a candidate Idea Card proposal and freeze it write-once into idea_cards/<card_id>.json."""
    ws = Path(workspace_dir)
    state_path = ws / "controls" / "control_state.json"
    if not state_path.exists():
        raise GarageError("CONTROL_STATE_MISSING", f"Run Epoch 0 bootstrap first: missing {state_path}")
    ledger_path = ws / "idea_ledger.jsonl"
    lock = FileLock(ws / "locks" / "intake_ledger.lock")

    with lock:
        state = strict_json_load_file(state_path)
        active_epoch = int(state["control_epoch"])
        active_manifest_sha = str(state["control_manifest_sha256"])
        active_manifest = strict_json_load_file(ws / state["control_manifest_path"])

        # 1. Parent manifest check (expected_parent_manifest_sha256).
        expected_parent = str(
            proposal.get("expected_parent_manifest_sha256") or proposal.get("control_manifest_sha256") or ""
        )
        if expected_parent != active_manifest_sha:
            raise GarageError(
                "REJECTED_STALE_CONTROL",
                f"expected_parent_manifest_sha256={expected_parent!r} != active {active_manifest_sha!r}",
            )

        # 2. Single-lever invariant & v1 lever enablement gate (CHK-9).
        change_type = str(proposal.get("change_type", "")).strip()
        if change_type not in ALL_LEVERS:
            raise GarageError("REJECTED_INVALID_LEVER", f"Unknown change_type: {change_type!r}")

        modified_levers = proposal.get("modified_levers")
        if modified_levers is not None:
            lev_set = {str(x) for x in modified_levers}
            if len(lev_set) != 1 or lev_set != {change_type}:
                raise GarageError(
                    "REJECTED_MULTI_CHANGE",
                    f"Idea Card must modify exactly one lever ({change_type}); got {sorted(lev_set)}",
                )

        if change_type not in V1_DEFAULT_ENABLED_LEVERS:
            bindings = registered_lever_bindings or {}
            binding = bindings.get(change_type)
            if not binding or not binding.get("unlocked"):
                raise GarageError(
                    "BENCH_LEVER_UNSUPPORTED",
                    f"Non-prompt lever {change_type!r} is disabled in v1 without registered runner binding & unlock.",
                )

        # 3. Concurrency & baseline freeze binding.
        target_concurrency_c = int(proposal.get("target_concurrency_c", 2))
        if target_concurrency_c not in (2, 3):
            raise GarageError("REJECTED_INVALID_CONCURRENCY", f"target_concurrency_c must be 2 or 3, got {target_concurrency_c}")

        c_key = f"c{target_concurrency_c}"
        pinned_freeze_sha = (state.get("historical_baseline_freeze_sha256_by_c") or {}).get(c_key)
        provided_freeze_sha = baseline_freeze.get("historical_baseline_freeze_sha256") or canonical_sha256(
            dict(baseline_freeze), exclude_keys=("historical_baseline_freeze_sha256",)
        )
        if pinned_freeze_sha and provided_freeze_sha != pinned_freeze_sha:
            raise GarageError(
                "REJECTED_BASELINE_FREEZE_MISMATCH",
                f"Baseline freeze SHA {provided_freeze_sha} != pinned {pinned_freeze_sha} for {c_key}",
            )
        if proposal.get("historical_baseline_freeze_sha256") and (
            proposal["historical_baseline_freeze_sha256"] != provided_freeze_sha
        ):
            raise GarageError("REJECTED_BASELINE_FREEZE_MISMATCH", "Proposal baseline freeze SHA does not match freeze.")

        baseline_cells: dict[str, dict[str, Any]] = dict(baseline_freeze.get("cells") or {})
        if not baseline_cells:
            raise GarageError("REJECTED_EMPTY_BASELINE", "Pinned baseline_freeze has no cells.")

        # 4. Target cells & predicted_effect validation.
        raw_targets = proposal.get("target_cells") or []
        if not isinstance(raw_targets, list) or not raw_targets:
            raise GarageError("REJECTED_NO_TARGET_CELLS", "target_cells must be a non-empty list of [model, task].")
        target_cells = [parse_cell_id(c) for c in raw_targets]
        target_cell_ids = [format_cell_id(c) for c in target_cells]
        if len(set(target_cell_ids)) != len(target_cell_ids):
            raise GarageError("REJECTED_DUPLICATE_TARGET_CELLS", "target_cells contains duplicates.")

        for cid in target_cell_ids:
            meta = baseline_cells.get(cid)
            if not meta:
                raise GarageError("REJECTED_CELL_NOT_IN_BASELINE", f"Target cell {cid} missing from pinned baseline.")
            if meta.get("cell_role") != "C_tune":
                raise GarageError("REJECTED_TARGET_NOT_CTUNE", f"Target cell {cid} has role {meta.get('cell_role')!r}, not C_tune.")

        targeted_models = sorted({m for m, _ in target_cells})
        eligible_ctune_for_models = [
            cid
            for cid, meta in baseline_cells.items()
            if meta.get("cell_role") == "C_tune" and parse_cell_id(cid)[0] in targeted_models
        ]
        fallback_single_cell = False
        if len(target_cells) == 1:
            if len(eligible_ctune_for_models) >= 2:
                raise GarageError(
                    "REJECTED_MIN_TARGET_CELLS",
                    "At least 2 target_cells are required whenever >= 2 eligible C_tune cells exist.",
                )
            if not bool(proposal.get("fallback_single_cell_approved", False)):
                raise GarageError(
                    "REJECTED_SINGLE_CELL_REQUIRES_APPROVAL",
                    "1-cell fallback card requires Council review and repo-owner sign-off.",
                )
            fallback_single_cell = True

        predicted_effect = dict(proposal.get("predicted_effect") or {})
        expected_delta_by_cell = dict(predicted_effect.get("expected_delta_by_cell") or {})
        if set(expected_delta_by_cell.keys()) != set(target_cell_ids):
            raise GarageError(
                "REJECTED_PREDICTED_EFFECT_KEYS",
                f"expected_delta_by_cell keys {sorted(expected_delta_by_cell)} != target_cells {sorted(target_cell_ids)}",
            )

        # 5. Provenance validation (FAILURE_MINED vs CAPTAIN_EXEMPT).
        provenance_mode = str(proposal.get("provenance_mode", "FAILURE_MINED"))
        provenance_failure_ids = [str(fid) for fid in (proposal.get("provenance_failure_ids") or [])]
        cited_failure_cells: set[str] = set()
        if provenance_mode == "FAILURE_MINED":
            if not provenance_failure_ids:
                raise GarageError("REJECTED_MISSING_PROVENANCE", "FAILURE_MINED card requires provenance_failure_ids.")
            fb_path = Path(failure_bank_path) if failure_bank_path else (ws / "failure_bank.jsonl")
            bank_by_id = {r["failure_id"]: r for r in read_jsonl(fb_path)}
            failure_classes: set[str] = set()
            for fid in provenance_failure_ids:
                rec = bank_by_id.get(fid)
                if not rec:
                    raise GarageError("REJECTED_UNKNOWN_FAILURE_ID", f"Failure ID not found in failure_bank: {fid}")
                if rec.get("record_scope") != "CONTROL_BASELINE":
                    raise GarageError(
                        "REJECTED_INVALID_PROVENANCE_SCOPE",
                        f"Failure {fid} has record_scope={rec.get('record_scope')!r}; only CONTROL_BASELINE allowed.",
                    )
                if float(rec.get("attributed_lost_reward", 0.0)) <= 0.0:
                    raise GarageError("REJECTED_ZERO_LOSS_PROVENANCE", f"Failure {fid} has attributed_lost_reward <= 0.")
                if rec.get("control_manifest_sha256") != active_manifest_sha:
                    raise GarageError("REJECTED_STALE_PROVENANCE", f"Failure {fid} belongs to a different control manifest.")
                cited_failure_cells.add(str(rec["cell_id"]))
                failure_classes.add(str(rec["failure_class"]))
            if len(failure_classes) > 1:
                raise GarageError(
                    "REJECTED_INCONSISTENT_FAILURE_CLASS",
                    f"Cited failures must share a consistent failure_class; got {sorted(failure_classes)}",
                )
            direct_cells = [cid for cid in target_cell_ids if cid in cited_failure_cells]
            transferred_cells = [cid for cid in target_cell_ids if cid not in cited_failure_cells]
            if not direct_cells:
                raise GarageError("REJECTED_NO_DIRECT_MINED_CELL", "At least 1 target_cell must be directly mined.")
            if len(transferred_cells) > min(2, len(direct_cells)):
                raise GarageError(
                    "REJECTED_TOO_MANY_TRANSFERRED_CELLS",
                    f"Transferred cells ({len(transferred_cells)}) exceed min(2, {len(direct_cells)}).",
                )
        elif provenance_mode == "CAPTAIN_EXEMPT":
            if not bool(proposal.get("captain_exempt_approved", False)):
                raise GarageError("REJECTED_CAPTAIN_EXEMPT_UNAPPROVED", "CAPTAIN_EXEMPT requires Council + owner approval.")
        else:
            raise GarageError("REJECTED_INVALID_PROVENANCE_MODE", f"Unknown provenance_mode: {provenance_mode!r}")

        # 6. Active control lever baseline text, diff & novelty_fingerprint.
        if change_type == "prompt_text":
            ctrl_prompt_path = ws / active_manifest["prompt_text"]["path"]
            base_text = ctrl_prompt_path.read_text(encoding="utf-8")
        elif change_type == "harness_tool_setup":
            ctrl_cfg_path = ws / active_manifest["harness_tool_setup"]["config_path"]
            base_text = ctrl_cfg_path.read_text(encoding="utf-8")
        elif change_type == "step_budget":
            base_text = json.dumps(active_manifest["step_budget"], indent=2, sort_keys=True) + "\n"
        else:
            base_text = json.dumps(active_manifest["model_routing"], indent=2, sort_keys=True) + "\n"

        payload_bytes = payload_text.encode("utf-8")
        payload_sha = sha256_bytes(payload_bytes)
        if normalize_payload_bytes(payload_bytes) == normalize_payload_bytes(base_text):
            raise GarageError("REJECTED_NOOP_PAYLOAD", "Candidate payload is identical to active control after normalization.")

        diff_text, diff_churn_bytes = diff_added_deleted_lines(base_text, payload_text)
        cand_diff_tokens = diff_tokens(diff_text)
        normalized_diff_tokens_sha256 = sha256_text(" ".join(sorted(cand_diff_tokens)))
        novelty_fingerprint = compute_novelty_fingerprint(
            control_manifest_sha256=active_manifest_sha,
            change_type=change_type,
            payload_bytes=payload_bytes,
        )

        # 7. Exact fingerprint uniqueness & CHK-10b near-duplicate exclusion.
        ledger_rows = read_jsonl(ledger_path)
        folded_cards = fold_card_states_from_ledger(ledger_rows)
        prior_fp_exposed_cells: set[str] = set()

        for other in folded_cards.values():
            other_state = other.get("state")
            other_fp = other.get("novelty_fingerprint")
            other_epoch = other.get("control_epoch")
            other_ct = other.get("change_type")

            if other_fp == novelty_fingerprint:
                if other_state == "RETIRED_LOSER" or (
                    other_epoch == active_epoch and other_state in EXACT_FINGERPRINT_LOCKED_STATES
                ):
                    raise GarageError(
                        "REJECTED_DUPLICATE_CARD",
                        f"novelty_fingerprint already owned by {other['card_id']} (state={other_state})",
                    )
                for c in other.get("executed_fresh_cells") or []:
                    prior_fp_exposed_cells.add(format_cell_id(c))

            if other_ct != change_type:
                continue
            other_diff = str(other.get("diff_text") or "")
            if not other_diff:
                continue
            other_tokens = diff_tokens(other_diff)
            jacc = jaccard_similarity(cand_diff_tokens, other_tokens)

            if other_epoch == active_epoch and other_state in LIVE_NEAR_DUP_STATES:
                if jacc >= LIVE_NEAR_DUP_JACCARD_THRESHOLD:
                    raise GarageError(
                        "REJECTED_LIVE_NEAR_DUPLICATE",
                        f"Diff Jaccard {jacc:.3f} >= {LIVE_NEAR_DUP_JACCARD_THRESHOLD} against live card {other['card_id']}",
                    )

            if other_state == "RETIRED_LOSER":
                lev = normalized_levenshtein(diff_text, other_diff)
                if jacc >= LOSER_NEAR_DUP_JACCARD_THRESHOLD or lev <= LOSER_NEAR_DUP_LEVENSHTEIN_THRESHOLD:
                    has_override = (
                        bool(proposal.get("supersedes_or_revises_card_id"))
                        and bool(str(proposal.get("revision_rationale") or "").strip())
                        and bool(proposal.get("near_dup_loser_override_approved", False))
                    )
                    if not has_override:
                        raise GarageError(
                            "REJECTED_NEAR_DUPLICATE_LOSER",
                            f"Near-duplicate of RETIRED_LOSER {other['card_id']} (jaccard={jacc:.3f}, norm_lev={lev:.3f}).",
                        )

        # 8. Deterministic payload-independent guard & fresh validation cell draw.
        nonce_sha_expected = state.get("epoch_selection_nonce_sha256")
        epoch_nonce = _load_epoch_nonce(ws, active_epoch, expected_sha256=nonce_sha_expected)
        selection_seed = compute_selection_seed(
            epoch_selection_nonce=epoch_nonce,
            control_manifest_sha256=active_manifest_sha,
            change_type=change_type,
            target_cells=target_cells,
            provenance_failure_ids=provenance_failure_ids,
        )
        executed_fresh_cells = collect_executed_fresh_cells(ledger_rows)
        draw = _assign_guard_and_fresh_cells(
            selection_seed=selection_seed,
            target_cells=target_cells,
            cited_failure_cells=cited_failure_cells,
            baseline_cells=baseline_cells,
            executed_fresh_cells=executed_fresh_cells,
            prior_fingerprint_exposed_cells=prior_fp_exposed_cells,
        )

        fresh_cell = draw["fresh_validation_cell"]
        fresh_exhausted = bool(draw["fresh_cell_exhausted"])
        if fallback_single_cell and fresh_exhausted:
            raise GarageError(
                "REJECTED_SINGLE_CELL_NO_FRESH_CELL",
                "1-cell fallback card requires an eligible disjoint fresh_validation_cell.",
            )

        if not fresh_exhausted and fresh_cell is not None:
            stage_b_strategy = "FRESH_CELL_PATH_A_B"
            effective_validation_scope = [fresh_cell]
            fresh_val_max_pairs = 3
        else:
            alt_strategy = str(proposal.get("exhausted_alt_strategy") or "")
            alt_decision_id = proposal.get("exhausted_alt_decision_id")
            if alt_strategy not in {"EXHAUSTED_ALT_I_CROSS_MODEL", "EXHAUSTED_ALT_II_REPEAT3"} or not alt_decision_id:
                raise GarageError(
                    "REJECTED_FRESH_CELL_EXHAUSTED_NO_ALT",
                    "fresh_cell_exhausted=true requires pre-freeze exhausted_alt_decision_id and exhausted_alt_strategy.",
                )
            stage_b_strategy = alt_strategy
            if alt_strategy == "EXHAUSTED_ALT_I_CROSS_MODEL":
                alt_cell = proposal.get("exhausted_alt_cross_model_cell")
                if not alt_cell:
                    raise GarageError("REJECTED_MISSING_ALT_CELL", "EXHAUSTED_ALT_I_CROSS_MODEL requires exhausted_alt_cross_model_cell.")
                alt_pair = parse_cell_id(alt_cell)
                effective_validation_scope = [[alt_pair[0], alt_pair[1]]]
                fresh_val_max_pairs = 3
            else:
                effective_validation_scope = sorted([[m, t] for m, t in target_cells])
                fresh_val_max_pairs = 3 * len(target_cells)

        # 9. Construct card_id and stage immutable payload & proposal bundle.
        slug = str(proposal.get("slug", "card")).strip().lower()
        if not _SLUG_RE.match(slug):
            raise GarageError("REJECTED_INVALID_SLUG", f"Card slug must match {_SLUG_RE.pattern}: {slug!r}")
        existing_epoch_cards = [c for c in folded_cards.values() if c.get("control_epoch") == active_epoch]
        seq_num = len(existing_epoch_cards) + 1
        card_id = f"ic_e{active_epoch}_{seq_num:03d}_{slug}"
        card_path = ws / "idea_cards" / f"{card_id}.json"
        if card_path.exists():
            raise GarageError("CARD_FILE_ALREADY_EXISTS", f"Write-once card file already exists: {card_path}")

        ext = ".md" if change_type == "prompt_text" else ".json"
        payload_rel = f"idea_cards/payloads/{card_id}{ext}"
        payload_abs = ws / payload_rel

        # 10. Computed cost (mechanical, including R14-GPT-B06 authoritative calibration reuse).
        guard_cells = draw["guard_cells"]
        if change_type == "per_task_model_choice":
            cand_model = str(proposal.get("candidate_model", ""))
            routed_cells = sorted(
                set(target_cell_ids)
                | {format_cell_id(c) for c in guard_cells}
                | {format_cell_id(c) for c in effective_validation_scope}
            )
            reuse_owner = select_reusable_calibration_owner(
                completed_calibrations=completed_calibrations,
                control_epoch=active_epoch,
                concurrency_c=target_concurrency_c,
                candidate_model=cand_model,
                required_routed_cells=routed_cells,
            )
            if reuse_owner:
                cal_reuse_owner = reuse_owner
                cal_sponsor = None
                cal_req_cells: list[str] = []
                est_aa_pairs_needed = 0
            else:
                cal_reuse_owner = None
                cal_sponsor = card_id
                cal_req_cells = routed_cells
                est_aa_pairs_needed = 3 * len(routed_cells)
        else:
            cal_reuse_owner = None
            cal_sponsor = None
            cal_req_cells = []
            est_aa_pairs_needed = 0

        screen_cell_ids = list(target_cell_ids) + [format_cell_id(c) for c in guard_cells]
        wall_sum = sum(float((baseline_cells.get(cid) or {}).get("mean_wall_hours", 0.40)) for cid in screen_cell_ids)
        est_wall_hours_screen = round(max(0.10, wall_sum / float(target_concurrency_c)), 6)

        est_pairs_min = len(target_cells) + len(guard_cells) + est_aa_pairs_needed
        est_pairs_max = (
            3 * len(target_cells)
            + 2 * int(draw["ceiling_guard_count"])
            + 3 * int(draw["fallback_guard_count"])
            + fresh_val_max_pairs
        )

        visited_ids = set(target_cell_ids) | {format_cell_id(c) for c in guard_cells}
        remaining_c_guard = sum(
            1
            for cid, meta in baseline_cells.items()
            if cid not in visited_ids and meta.get("cell_role") == "C_guard" and parse_cell_id(cid)[0] in targeted_models
        )
        remaining_c_tune = sum(
            1
            for cid, meta in baseline_cells.items()
            if cid not in visited_ids and meta.get("cell_role") == "C_tune" and parse_cell_id(cid)[0] in targeted_models
        )
        est_sweep_pairs_max = 2 * remaining_c_guard + 3 * remaining_c_tune
        nominal_total = est_aa_pairs_needed + est_pairs_max + est_sweep_pairs_max
        est_card_bench_pairs_ceiling = 2 * nominal_total
        max_fillers_per_card = 4 * nominal_total
        est_total_reserved_pairs_ceiling = est_card_bench_pairs_ceiling + max_fillers_per_card
        est_marginal_dollar_cost = float(proposal.get("est_marginal_dollar_cost", 0.0))

        computed_cost = {
            "calibration_reuse_owner_id_or_null": cal_reuse_owner,
            "calibration_sponsor_card_id_or_null": cal_sponsor,
            "calibration_required_routed_cells_sorted": cal_req_cells,
            "est_aa_pairs_needed": est_aa_pairs_needed,
            "est_pairs_min": est_pairs_min,
            "est_pairs_max": est_pairs_max,
            "est_sweep_pairs_max": est_sweep_pairs_max,
            "est_card_bench_pairs_ceiling": est_card_bench_pairs_ceiling,
            "max_fillers_per_card": max_fillers_per_card,
            "est_total_reserved_pairs_ceiling": est_total_reserved_pairs_ceiling,
            "est_wall_hours_screen": est_wall_hours_screen,
            "est_marginal_dollar_cost": est_marginal_dollar_cost,
        }

        author_actor = str(proposal.get("author_actor", "garage_author"))
        now_utc = utc_now_iso()

        # Build draft card before leakage audit.
        card: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "card_id": card_id,
            "control_epoch": active_epoch,
            "control_manifest_sha256": active_manifest_sha,
            "expected_parent_manifest_sha256": expected_parent,
            "historical_baseline_freeze_sha256": provided_freeze_sha,
            "change_type": change_type,
            "routing_scope": proposal.get("routing_scope") if change_type == "per_task_model_choice" else None,
            "change_summary": str(proposal.get("change_summary", "")).strip(),
            "payload_path": payload_rel,
            "payload_sha256": payload_sha,
            "payload_bytes": len(payload_bytes),
            "diff_churn_bytes": diff_churn_bytes,
            "diff_summary": str(proposal.get("diff_summary", "")).strip(),
            "target_cells": [[m, t] for m, t in target_cells],
            "fallback_single_cell": fallback_single_cell,
            "guard_cells": guard_cells,
            "no_ceiling_guard_models": draw["no_ceiling_guard_models"],
            "no_guard_fallback_unavailable": draw["no_guard_fallback_unavailable"],
            "fresh_validation_cell": fresh_cell,
            "fresh_cell_exhausted": fresh_exhausted,
            "stage_b_strategy": stage_b_strategy,
            "effective_validation_scope": effective_validation_scope,
            "exhausted_alt_decision_id": proposal.get("exhausted_alt_decision_id") if fresh_exhausted else None,
            "selection_seed_sha256": sha256_text(selection_seed),
            "target_concurrency_c": target_concurrency_c,
            "predicted_effect": {
                "direction": str(predicted_effect.get("direction", "increase")),
                "metric_targets": list(predicted_effect.get("metric_targets") or ["official_reward"]),
                "expected_delta_by_cell": {k: float(v) for k, v in sorted(expected_delta_by_cell.items())},
                "falsification_condition": str(predicted_effect.get("falsification_condition", "")).strip(),
            },
            "computed_cost": computed_cost,
            "provenance_mode": provenance_mode,
            "provenance_failure_ids": sorted(provenance_failure_ids),
            "supersedes_or_revises_card_id": proposal.get("supersedes_or_revises_card_id"),
            "revision_rationale": str(proposal.get("revision_rationale") or "").strip(),
            "novelty_fingerprint": novelty_fingerprint,
            "normalized_diff_tokens_sha256": normalized_diff_tokens_sha256,
            "scores_at_card_freeze": 0,
            "author_actor": author_actor,
            "created_utc": str(proposal.get("created_utc") or now_utc),
            "frozen_utc": now_utc,
        }

        # 11. Multi-surface leakage audit (CHK-11 / CHK-12).
        if linter is not None:
            lint_res = linter.lint_card(
                card,
                full_payload_text=payload_text,
                diff_text=diff_text,
                profile=PROFILE_A_AUTHORING,
                uncalibrated_rubric_task_ids=uncalibrated_rubric_task_ids,
                auditor=auditor,
            )
            if not lint_res.passed:
                raise GarageError(
                    "REJECTED_LEAKAGE_AUDIT",
                    f"Card failed {PROFILE_A_AUTHORING} leakage audit with {len(lint_res.violations)} violation(s).",
                    details={"audit": lint_res.to_audit_dict()},
                )
            card["leakage_audit"] = {
                "holdout_refs_count": lint_res.holdout_refs_count,
                "uncalibrated_rubric_refs_count": lint_res.uncalibrated_rubric_refs_count,
                "gated_ngram_matches": lint_res.gated_ngram_matches,
                "denylist_matches": lint_res.denylist_matches,
                "ast_scan_passed": lint_res.ast_scan_passed,
                "linter_profile": lint_res.profile,
                "linter_version": lint_res.linter_version,
                "audited_utc": lint_res.audited_utc,
                "auditor": lint_res.auditor,
            }
        else:
            if author_actor == auditor:
                raise GarageError("AUDITOR_EQUALS_AUTHOR", "Leakage auditor must differ from author_actor.")
            card["leakage_audit"] = {
                "holdout_refs_count": 0,
                "uncalibrated_rubric_refs_count": 0,
                "gated_ngram_matches": 0,
                "denylist_matches": 0,
                "ast_scan_passed": True,
                "linter_profile": PROFILE_A_AUTHORING,
                "linter_version": "no_index_offline",
                "audited_utc": now_utc,
                "auditor": auditor,
            }

        # Freeze semantic card hash (no mutable status field ever written to the card file).
        card_hash = compute_card_sha256(card)
        card["canonical_card_sha256"] = card_hash
        card["card_sha256"] = card_hash

        # 12. Durable pre-draw proposal bundle + payload, then ledger commit, then write-once card.
        atomic_write_bytes(payload_abs, payload_bytes)
        proposal_bundle = {
            "card_id": card_id,
            "control_manifest_sha256": active_manifest_sha,
            "novelty_fingerprint": novelty_fingerprint,
            "payload_sha256": payload_sha,
            "change_type": change_type,
            "target_cells": card["target_cells"],
            "provenance_failure_ids": card["provenance_failure_ids"],
            "expected_delta_by_cell": card["predicted_effect"]["expected_delta_by_cell"],
            "diff_churn_bytes": diff_churn_bytes,
        }
        bundle_path = ws / "idea_cards" / "pending" / f"{card_id}.proposal.json"
        bundle_file_sha = atomic_write_json(bundle_path, proposal_bundle)

        append_jsonl_chained(
            ledger_path,
            {
                "schema_version": SCHEMA_VERSION,
                "event_type": "CARD_PROPOSAL_COMMITTED",
                "card_id": card_id,
                "control_epoch": active_epoch,
                "control_manifest_sha256": active_manifest_sha,
                "change_type": change_type,
                "novelty_fingerprint": novelty_fingerprint,
                "proposal_bundle_sha256": bundle_file_sha,
                "diff_text": diff_text,
                "timestamp_utc": now_utc,
            },
        )

        card_file_sha = atomic_write_json(card_path, card)

        append_jsonl_chained(
            ledger_path,
            {
                "schema_version": SCHEMA_VERSION,
                "event_type": "CARD_FROZEN",
                "card_id": card_id,
                "card_path": f"idea_cards/{card_id}.json",
                "control_epoch": active_epoch,
                "control_manifest_sha256": active_manifest_sha,
                "change_type": change_type,
                "novelty_fingerprint": novelty_fingerprint,
                "canonical_card_sha256": card_hash,
                "card_file_sha256": card_file_sha,
                "selection_seed_sha256": card["selection_seed_sha256"],
                "guard_cells": guard_cells,
                "fresh_validation_cell": fresh_cell,
                "stage_b_strategy": stage_b_strategy,
                "effective_validation_scope": effective_validation_scope,
                "calibration_reuse_owner_id_or_null": cal_reuse_owner,
                "diff_text": diff_text,
                "timestamp_utc": now_utc,
            },
        )

    return card


def _cli(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="PLE Garage Idea Card validator & Epoch 0 bootstrap (v2.2.1).")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_boot = sub.add_parser("bootstrap-epoch0", help="Bootstrap Epoch 0 control manifest & CONTROL_COMMIT_MATERIALIZED.")
    p_boot.add_argument("--workspace", required=True)
    p_boot.add_argument("--prompt-file", required=True)
    p_boot.add_argument("--default-model", required=True)
    p_boot.add_argument("--baseline-c2", default=None, help="Optional JSON baseline freeze for c=2.")

    p_val = sub.add_parser("freeze-card", help="Validate and freeze a write-once Idea Card.")
    p_val.add_argument("--workspace", required=True)
    p_val.add_argument("--proposal", required=True)
    p_val.add_argument("--payload-file", required=True)
    p_val.add_argument("--baseline", required=True)
    p_val.add_argument("--failure-bank", default=None)
    p_val.add_argument("--leakage-index", default=None)

    args = parser.parse_args(argv)
    if args.cmd == "bootstrap-epoch0":
        prompt_text = Path(args.prompt_file).read_text(encoding="utf-8")
        baselines = {"c2": strict_json_load_file(args.baseline_c2)} if args.baseline_c2 else None
        out = bootstrap_epoch0_control(
            workspace_dir=args.workspace,
            prompt_text=prompt_text,
            default_model=args.default_model,
            baseline_freeze_by_c=baselines,
        )
        print(
            json.dumps(
                {
                    "status": "ok",
                    "control_manifest_sha256": out["control_manifest"]["control_manifest_sha256"],
                    "epoch_init_seq": out["epoch_init_seq"],
                    "materialized_seq": out["materialized_seq"],
                },
                indent=2,
            )
        )
        return 0

    if args.cmd == "freeze-card":
        proposal = strict_json_load_file(args.proposal)
        payload_text = Path(args.payload_file).read_text(encoding="utf-8")
        baseline = strict_json_load_file(args.baseline)
        linter = LeakageLinter.from_file(args.leakage_index) if args.leakage_index else None
        card = validate_and_freeze_card(
            workspace_dir=args.workspace,
            proposal=proposal,
            payload_text=payload_text,
            baseline_freeze=baseline,
            failure_bank_path=args.failure_bank,
            linter=linter,
        )
        print(
            json.dumps(
                {
                    "status": "ok",
                    "card_id": card["card_id"],
                    "card_sha256": card["card_sha256"],
                    "guard_cells": card["guard_cells"],
                    "fresh_validation_cell": card["fresh_validation_cell"],
                },
                indent=2,
            )
        )
        return 0

    return 2


if __name__ == "__main__":
    sys.exit(_cli())
