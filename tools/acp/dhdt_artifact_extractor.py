"""Extract prose-free per-check IDs and statuses from DHDT verifier artifacts."""

from __future__ import annotations

import hashlib
import re
from typing import Any

SCHEMA_VERSION = "dhdt-sanitized-artifacts-1.0.0"
SAFE_CHECK_ID_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,48}$")


def _safe_check_id(raw: str) -> str:
    if SAFE_CHECK_ID_RE.fullmatch(raw):
        return raw
    return f"id_sha256_{hashlib.sha256(raw.encode('utf-8')).hexdigest()}"


def extract_dhdt_artifacts(artifacts: dict[str, Any] | None) -> dict[str, Any]:
    """Extract per-check statuses from parsed ``verifier/artifacts.json``.

    Only the ``satisfied`` and ``cited`` boolean maps are read. Rows join on the
    original check ID, with absent entries treated as false. IDs that do not
    match ``SAFE_CHECK_ID_RE`` exactly become ``id_sha256_`` followed by the
    SHA-256 hex digest of the original UTF-8 bytes.

    Rows are sorted by sanitized ID. Missing or malformed input, a lack of
    check IDs, or a sanitized ID collision yields no rows and ``available=False``.
    """
    if not isinstance(artifacts, dict):
        return _empty_result("artifacts_missing")

    satisfied = artifacts.get("satisfied")
    cited = artifacts.get("cited")
    if not isinstance(satisfied, dict) or not isinstance(cited, dict):
        return _empty_result("satisfied_or_cited_missing")
    for checks in (satisfied, cited):
        if any(not isinstance(key, str) or not isinstance(value, bool) for key, value in checks.items()):
            return _empty_result("invalid_check_entry")

    raw_ids = satisfied.keys() | cited.keys()
    if not raw_ids:
        return _empty_result("empty_check_maps")

    per_check: dict[str, dict[str, Any]] = {}
    for raw_id in raw_ids:
        try:
            check_id = _safe_check_id(raw_id)
        except UnicodeEncodeError:
            return _empty_result("invalid_check_entry")
        if check_id in per_check:
            return _empty_result("check_id_collision")

        sat = satisfied.get(raw_id, False)
        cit = cited.get(raw_id, False)
        per_check[check_id] = {
            "check_id": check_id,
            "physical_pass": sat,
            "registered": cit,
            "engineered_pass": sat and cit,
            "register_forfeit": sat and not cit,
        }

    return {
        "schema_version": SCHEMA_VERSION,
        "available": True,
        "reason": "ok",
        "privacy_sanitized": True,
        "per_check": [per_check[check_id] for check_id in sorted(per_check)],
    }


def _empty_result(reason: str) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "available": False,
        "reason": reason,
        "privacy_sanitized": True,
        "per_check": [],
    }
