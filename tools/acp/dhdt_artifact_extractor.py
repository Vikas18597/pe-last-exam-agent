"""Sanitized per-check extractor for DHDT verifier ``artifacts.json`` payloads.

Strictly strips all prose, free-form text, and non-identifier strings so future S1/S2
runs of ``data-hall-device-takeoff`` classify cleanly into ``FC-1``..``FC-5`` instead of
``FC-6`` while maintaining zero gated-task-text leakage (0 10-word shingles).
"""

from __future__ import annotations

import hashlib
import re
from typing import Any, Collection

SCHEMA_VERSION = "dhdt-sanitized-artifacts-1.0.0"
SAFE_CHECK_ID_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,48}$")
SAFE_OBJECTIVE_KEYS = frozenset({"cost", "bound", "O", "G", "A", "beats_bound"})


def _safe_check_id(raw: Any) -> str | None:
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    if SAFE_CHECK_ID_RE.match(text):
        return text
    # Never emit free-form prose: hash any non-conforming key deterministically.
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:10]
    return f"id_sha256_{digest}"


def _sanitize_objective(raw_obj: Any) -> dict[str, float | int | bool | None]:
    if not isinstance(raw_obj, dict):
        return {}
    out: dict[str, float | int | bool | None] = {}
    for key in sorted(SAFE_OBJECTIVE_KEYS):
        if key not in raw_obj:
            continue
        val = raw_obj[key]
        if isinstance(val, (bool, int, float)) or val is None:
            out[key] = val
    return out


def extract_dhdt_artifacts(
    artifacts: dict[str, Any] | None,
    *,
    hard_ids: Collection[str] | None = None,
) -> dict[str, Any]:
    """Extract strictly prose-free per-check ``satisfied``/``cited`` telemetry from ``artifacts.json``.

    Args:
        artifacts: Parsed ``verifier/artifacts.json`` dict (or ``None`` when absent).
        hard_ids: Optional explicit set of hard check IDs. When omitted, uses
            ``artifacts.get("hard_families")`` if present, else falls back to the
            ``"H"`` check-ID prefix convention when any ID starts with ``"H"``.

    Returns:
        Prose-free dictionary containing ``available``, ``per_check``, aggregate pass/
        register-forfeit counts, numeric ``objective``, and ``primary_failure_class``
        (``"PASS"``, ``"FC-4"``, ``"FC-3"``, or ``"FC-6"`` when unavailable).
    """
    if not isinstance(artifacts, dict):
        return _empty_result("artifacts_missing")

    sat_raw = artifacts.get("satisfied")
    cit_raw = artifacts.get("cited")
    if not isinstance(sat_raw, dict) or not isinstance(cit_raw, dict):
        return _empty_result("satisfied_or_cited_missing")

    sat_map: dict[str, bool] = {}
    for raw_k, raw_v in sat_raw.items():
        tok = _safe_check_id(raw_k)
        if tok:
            sat_map[tok] = bool(raw_v)

    cit_map: dict[str, bool] = {}
    for raw_k, raw_v in cit_raw.items():
        tok = _safe_check_id(raw_k)
        if tok:
            cit_map[tok] = bool(raw_v)

    all_ids = sorted(set(sat_map) | set(cit_map))
    if not all_ids:
        return _empty_result("empty_check_maps")

    explicit_hard: set[str] | None = None
    if hard_ids is not None:
        explicit_hard = {tok for x in hard_ids if (tok := _safe_check_id(x))}
    elif isinstance(artifacts.get("hard_families"), (list, tuple, set)):
        explicit_hard = {
            tok for x in artifacts["hard_families"] if (tok := _safe_check_id(x))
        }
    has_h_prefix = any(cid.startswith("H") for cid in all_ids)

    per_check: list[dict[str, Any]] = []
    failed_ids: list[str] = []
    register_forfeit_ids: list[str] = []
    physical_fail_ids: list[str] = []

    for cid in all_ids:
        sat = bool(sat_map.get(cid, False))
        cit = bool(cit_map.get(cid, False))
        eng = sat and cit
        reg_forfeit = sat and (not cit)
        if explicit_hard is not None:
            is_hard: bool | None = cid in explicit_hard
        elif has_h_prefix:
            is_hard = cid.startswith("H")
        else:
            is_hard = None

        per_check.append({
            "check_id": cid,
            "hard": is_hard,
            "physical_pass": sat,
            "registered": cit,
            "engineered_pass": eng,
            "register_forfeit": reg_forfeit,
        })
        if not eng:
            failed_ids.append(cid)
        if reg_forfeit:
            register_forfeit_ids.append(cid)
        elif not sat:
            physical_fail_ids.append(cid)

    checks_total = len(per_check)
    checks_passed = sum(1 for c in per_check if c["engineered_pass"])
    physical_only_passed = sum(1 for c in per_check if c["physical_pass"])
    cited_count = sum(1 for c in per_check if c["registered"])
    register_forfeit_count = len(register_forfeit_ids)
    physical_fail_count = len(physical_fail_ids)

    hard_checks = [c for c in per_check if c["hard"] is True]
    hard_total = len(hard_checks)
    hard_passed = sum(1 for c in hard_checks if c["engineered_pass"])
    hard_pass_rate = round(hard_passed / hard_total, 6) if hard_total > 0 else None
    mean_p = round(checks_passed / checks_total, 6) if checks_total > 0 else 0.0

    objective = _sanitize_objective(artifacts.get("objective"))
    hard_gate_passed: bool | None = None
    if isinstance(objective.get("G"), bool):
        hard_gate_passed = objective["G"]
    elif hard_total > 0:
        hard_gate_passed = hard_passed == hard_total

    if checks_passed == checks_total:
        primary_class = "PASS"
    elif register_forfeit_count > 0 and register_forfeit_count >= physical_fail_count:
        primary_class = "FC-4"
    else:
        primary_class = "FC-3"

    return {
        "schema_version": SCHEMA_VERSION,
        "available": True,
        "reason": "ok",
        "privacy_sanitized": True,
        "checks_total": checks_total,
        "checks_passed": checks_passed,
        "physical_only_passed": physical_only_passed,
        "cited_count": cited_count,
        "register_forfeit_count": register_forfeit_count,
        "physical_fail_count": physical_fail_count,
        "mean_p": mean_p,
        "hard_passed": hard_passed,
        "hard_total": hard_total,
        "hard_pass_rate": hard_pass_rate,
        "hard_gate_passed": hard_gate_passed,
        "primary_failure_class": primary_class,
        "failed_check_ids": failed_ids,
        "register_forfeit_check_ids": register_forfeit_ids,
        "physical_fail_check_ids": physical_fail_ids,
        "objective": objective,
        "per_check": per_check,
    }


def _empty_result(reason: str) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "available": False,
        "reason": reason,
        "privacy_sanitized": True,
        "checks_total": 0,
        "checks_passed": 0,
        "physical_only_passed": 0,
        "cited_count": 0,
        "register_forfeit_count": 0,
        "physical_fail_count": 0,
        "mean_p": None,
        "hard_passed": 0,
        "hard_total": 0,
        "hard_pass_rate": None,
        "hard_gate_passed": None,
        "primary_failure_class": "FC-6",
        "failed_check_ids": [],
        "register_forfeit_check_ids": [],
        "physical_fail_check_ids": [],
        "objective": {},
        "per_check": [],
    }
