"""Independent, tool-free 3-Model Decision Council runner (v2.2.1).

Runs the pinned 3-model council roster:
  - claude-opus-5.5
  - gemini-4-neon
  - gpt-6.2-astra

Provides a pluggable transport interface (CopilotCliTransport for real tool-free
CLI invocations; MockCouncilTransport for offline zero-spend tests), fail-closed
receipt verification (served_models == [requested_model], tool_free == True,
clean exit, leakage lint, verdict consistency), canonical ledger logging into
idea_ledger.jsonl, two-arm presentation-free anti_shopping_case_key, and the
atomic "no open convocation" check before action commit (R14-GPT-B19).
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tempfile
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from ._common import (
    SCHEMA_VERSION,
    FileLock,
    GarageError,
    append_jsonl_chained,
    atomic_write_json,
    canonical_sha256,
    read_jsonl,
    sha256_text,
    strict_json_load_file,
    utc_now_iso,
)
from .card_linter import PROFILE_B_COUNCIL_OPS, PROFILE_C_PUBLIC_SPEC, LeakageLinter

COUNCIL_ROSTER: tuple[str, str, str] = (
    "claude-opus-5.5",
    "gemini-4-neon",
    "gpt-6.2-astra",
)

MEMBER_STATUSES = frozenset(
    {
        "PRE_SPAWN_CRASHED",
        "INDETERMINATE_CRASHED",
        "INFRA_FAILED",
        "SUCCEEDED",
        "UNVERIFIED_OR_NON_APPROVAL_FAILED",
    }
)

VALID_VERDICTS = frozenset({"APPROVE", "REQUEST_CHANGES", "REJECT"})

# Presentation/framing fields stripped when deriving anti_shopping_case_key.
_PRESENTATION_STRIP_KEYS = frozenset(
    {
        "prose",
        "summary",
        "rationale",
        "notes",
        "packet_text",
        "packet_sha256",
        "prompt_text",
        "convocation_id",
        "timestamp_utc",
        "opened_utc",
        "finalized_utc",
        "subject_sha256",
    }
)

_VERDICT_RE = re.compile(r"(?im)^\s*VERDICT\s*:\s*(APPROVE|REQUEST_CHANGES|REJECT)\s*$")
_BLOCKING_COUNT_RE = re.compile(r"(?im)^\s*BLOCKING_COUNT\s*:\s*(\d+)\s*$")
_SECTION_RE = re.compile(
    r"(?im)^\s*(BLOCKING_ISSUES|MAJOR_RISKS|EVIDENCE_SUMMARY)\s*:\s*(.*)$"
)


@dataclass(frozen=True)
class CouncilMemberRequest:
    convocation_id: str
    decision_type: str
    requested_model: str
    prompt_text: str
    timeout_sec: int = 300


@dataclass(frozen=True)
class CouncilMemberTransportResult:
    requested_model: str
    exit_code: int
    stdout: str
    stderr: str = ""
    usage_receipt: dict[str, Any] | None = None
    transport_error_kind: str | None = None  # "PRE_SPAWN_CRASHED" | "INDETERMINATE_CRASHED" | "INFRA_FAILED" | None
    transport_error_detail: str = ""
    wall_sec: float = 0.0


TransportFn = Callable[[CouncilMemberRequest], CouncilMemberTransportResult]


class CopilotCliTransport:
    """Real tool-free Copilot CLI transport (isolated empty cwd, stdin pipe)."""

    def __init__(self, binary: str = "copilot", reasoning_effort: str = "high") -> None:
        self.binary = binary
        self.reasoning_effort = reasoning_effort

    def build_command(self, model: str) -> list[str]:
        return [
            self.binary,
            "--model",
            model,
            "--reasoning-effort",
            self.reasoning_effort,
            "--available-tools=",
            "--disable-builtin-mcps",
            "--no-custom-instructions",
            "--sync-session=off",
        ]

    def __call__(self, request: CouncilMemberRequest) -> CouncilMemberTransportResult:
        cmd = self.build_command(request.requested_model)
        try:
            with tempfile.TemporaryDirectory(prefix="ple_council_") as tmpdir:
                proc = subprocess.run(
                    cmd,
                    input=request.prompt_text,
                    text=True,
                    capture_output=True,
                    cwd=tmpdir,
                    timeout=request.timeout_sec,
                    check=False,
                )
        except FileNotFoundError as exc:
            return CouncilMemberTransportResult(
                requested_model=request.requested_model,
                exit_code=-1,
                stdout="",
                stderr=str(exc),
                transport_error_kind="PRE_SPAWN_CRASHED",
                transport_error_detail=f"CLI binary not found: {self.binary}",
            )
        except subprocess.TimeoutExpired as exc:
            return CouncilMemberTransportResult(
                requested_model=request.requested_model,
                exit_code=-1,
                stdout=str(exc.stdout or ""),
                stderr=str(exc.stderr or ""),
                transport_error_kind="INDETERMINATE_CRASHED",
                transport_error_detail=f"Timed out after {request.timeout_sec}s",
            )
        except OSError as exc:
            return CouncilMemberTransportResult(
                requested_model=request.requested_model,
                exit_code=-1,
                stdout="",
                stderr=str(exc),
                transport_error_kind="INFRA_FAILED",
                transport_error_detail=str(exc),
            )

        receipt = _extract_receipt_from_stderr(proc.stderr)
        return CouncilMemberTransportResult(
            requested_model=request.requested_model,
            exit_code=proc.returncode,
            stdout=proc.stdout,
            stderr=proc.stderr,
            usage_receipt=receipt,
            transport_error_kind="INFRA_FAILED" if proc.returncode != 0 and not proc.stdout.strip() else None,
            transport_error_detail=proc.stderr[:400] if proc.returncode != 0 else "",
        )


def _extract_receipt_from_stderr(stderr: str) -> dict[str, Any] | None:
    """Best-effort parse of a JSON usage receipt line emitted on stderr."""
    for line in reversed(stderr.splitlines()):
        s = line.strip()
        if s.startswith("{") and s.endswith("}"):
            try:
                obj = json.loads(s)
                if isinstance(obj, dict) and ("served_models" in obj or "tool_free" in obj):
                    return obj
            except json.JSONDecodeError:
                continue
    return None


class MockCouncilTransport:
    """Deterministic offline transport for unit tests."""

    def __init__(self, responses_by_model: Mapping[str, CouncilMemberTransportResult | Callable[[CouncilMemberRequest], CouncilMemberTransportResult]]) -> None:
        self._responses = dict(responses_by_model)
        self.calls: list[CouncilMemberRequest] = []

    def __call__(self, request: CouncilMemberRequest) -> CouncilMemberTransportResult:
        self.calls.append(request)
        handler = self._responses.get(request.requested_model)
        if handler is None:
            return CouncilMemberTransportResult(
                requested_model=request.requested_model,
                exit_code=-1,
                stdout="",
                transport_error_kind="PRE_SPAWN_CRASHED",
                transport_error_detail=f"No mock handler registered for {request.requested_model}",
            )
        if callable(handler):
            return handler(request)
        return handler


def compute_anti_shopping_case_key(decision_type: str, case_identity: Mapping[str, Any]) -> str:
    """Compute presentation-free anti_shopping_case_key from structured operational IDs only."""
    cleaned: dict[str, Any] = {"decision_type": str(decision_type)}
    for k, v in case_identity.items():
        if k in _PRESENTATION_STRIP_KEYS:
            continue
        cleaned[str(k)] = v
    return canonical_sha256(cleaned)


def compute_subject_sha256(subject_payload: Mapping[str, Any] | str) -> str:
    if isinstance(subject_payload, str):
        return sha256_text(subject_payload)
    return canonical_sha256(dict(subject_payload))


def parse_member_verdict(stdout: str) -> tuple[dict[str, Any] | None, str | None]:
    """Parse structured verdict block (or JSON object) from council member stdout."""
    stripped = stdout.strip()
    if not stripped:
        return None, "EMPTY_MEMBER_OUTPUT"

    # Optional JSON verdict support.
    if stripped.startswith("{") and stripped.endswith("}"):
        try:
            obj = json.loads(stripped)
            if isinstance(obj, dict):
                verdict = str(obj.get("verdict", "")).upper().strip()
                if verdict not in VALID_VERDICTS:
                    return None, f"INVALID_VERDICT:{verdict}"
                bc = obj.get("blocking_count")
                if not isinstance(bc, int) or isinstance(bc, bool) or bc < 0:
                    return None, "INVALID_BLOCKING_COUNT"
                return (
                    {
                        "verdict": verdict,
                        "blocking_count": bc,
                        "blocking_issues": list(obj.get("blocking_issues") or []),
                        "major_risks": list(obj.get("major_risks") or []),
                        "evidence_summary": str(obj.get("evidence_summary") or "").strip(),
                    },
                    None,
                )
        except json.JSONDecodeError:
            pass

    vm = _VERDICT_RE.search(stripped)
    bm = _BLOCKING_COUNT_RE.search(stripped)
    if not vm or not bm:
        return None, "MALFORMED_VERDICT_HEADER"

    verdict = vm.group(1).upper()
    blocking_count = int(bm.group(1))

    sections: dict[str, list[str]] = {"BLOCKING_ISSUES": [], "MAJOR_RISKS": [], "EVIDENCE_SUMMARY": []}
    current_sec: str | None = None
    for line in stripped.splitlines():
        sm = _SECTION_RE.match(line)
        if sm:
            current_sec = sm.group(1).upper()
            tail = sm.group(2).strip()
            if tail:
                sections[current_sec].append(tail)
        elif current_sec is not None:
            s = line.strip()
            if s and not _VERDICT_RE.match(line) and not _BLOCKING_COUNT_RE.match(line):
                sections[current_sec].append(s.lstrip("-* ").strip())

    return (
        {
            "verdict": verdict,
            "blocking_count": blocking_count,
            "blocking_issues": sections["BLOCKING_ISSUES"],
            "major_risks": sections["MAJOR_RISKS"],
            "evidence_summary": " ".join(sections["EVIDENCE_SUMMARY"]).strip(),
        },
        None,
    )


def verify_member_result(
    *,
    requested_model: str,
    result: CouncilMemberTransportResult,
    linter: LeakageLinter | None = None,
    lint_profile: str = PROFILE_B_COUNCIL_OPS,
) -> dict[str, Any]:
    """Fail-closed verification of one council member execution into the 5-variant union."""
    base = {
        "requested_model": requested_model,
        "exit_code": result.exit_code,
        "stdout_sha256": sha256_text(result.stdout),
        "wall_sec": round(float(result.wall_sec), 3),
        "served_models": None,
        "tool_free": None,
        "tool_calls_total": None,
        "verdict": None,
        "blocking_count": None,
        "blocking_issues": [],
        "major_risks": [],
        "evidence_summary": "",
        "failure_reason": None,
    }

    if result.transport_error_kind in ("PRE_SPAWN_CRASHED", "INDETERMINATE_CRASHED", "INFRA_FAILED"):
        base["status"] = result.transport_error_kind
        base["failure_reason"] = result.transport_error_detail or result.transport_error_kind
        return base

    if result.exit_code != 0:
        base["status"] = "UNVERIFIED_OR_NON_APPROVAL_FAILED"
        base["failure_reason"] = f"NON_ZERO_EXIT:{result.exit_code}"
        return base

    receipt = result.usage_receipt
    if not isinstance(receipt, Mapping):
        base["status"] = "UNVERIFIED_OR_NON_APPROVAL_FAILED"
        base["failure_reason"] = "MISSING_USAGE_RECEIPT"
        return base

    served_models = receipt.get("served_models")
    tool_free = receipt.get("tool_free")
    tool_calls_total = receipt.get("tool_calls_total", 0)

    base["served_models"] = list(served_models) if isinstance(served_models, list) else served_models
    base["tool_free"] = tool_free
    base["tool_calls_total"] = tool_calls_total

    # CHK-2: exact served_models == [requested_model]
    if not isinstance(served_models, list) or served_models != [requested_model]:
        base["status"] = "UNVERIFIED_OR_NON_APPROVAL_FAILED"
        base["failure_reason"] = f"SERVED_MODEL_MISMATCH:expected={[requested_model]},got={served_models!r}"
        return base

    # Tool-free enforcement: tool_free === True and tool_calls_total == 0
    if tool_free is not True or not isinstance(tool_calls_total, int) or isinstance(tool_calls_total, bool) or tool_calls_total != 0:
        base["status"] = "UNVERIFIED_OR_NON_APPROVAL_FAILED"
        base["failure_reason"] = f"TOOL_USE_DETECTED:tool_free={tool_free!r},tool_calls_total={tool_calls_total!r}"
        return base

    # Leakage lint on member response.
    if linter is not None:
        lint_res = linter.lint_text(
            result.stdout,
            profile=lint_profile,
            surface=f"council_member_output:{requested_model}",
        )
        if not lint_res.passed:
            base["status"] = "UNVERIFIED_OR_NON_APPROVAL_FAILED"
            base["failure_reason"] = f"COUNCIL_OUTPUT_LEAKAGE:{len(lint_res.violations)}"
            return base

    parsed, parse_err = parse_member_verdict(result.stdout)
    if parse_err or parsed is None:
        base["status"] = "UNVERIFIED_OR_NON_APPROVAL_FAILED"
        base["failure_reason"] = parse_err or "PARSE_FAILED"
        return base

    # Consistency check: APPROVE requires BLOCKING_COUNT == 0; dissent requires BLOCKING_COUNT >= 1.
    if parsed["verdict"] == "APPROVE" and parsed["blocking_count"] != 0:
        base["status"] = "UNVERIFIED_OR_NON_APPROVAL_FAILED"
        base["failure_reason"] = f"APPROVE_WITH_NONZERO_BLOCKING_COUNT:{parsed['blocking_count']}"
        return base
    if parsed["verdict"] in ("REQUEST_CHANGES", "REJECT") and parsed["blocking_count"] < 1:
        base["status"] = "UNVERIFIED_OR_NON_APPROVAL_FAILED"
        base["failure_reason"] = f"DISSENT_WITH_ZERO_BLOCKING_COUNT:{parsed['verdict']}"
        return base

    base["status"] = "SUCCEEDED"
    base["verdict"] = parsed["verdict"]
    base["blocking_count"] = parsed["blocking_count"]
    base["blocking_issues"] = parsed["blocking_issues"]
    base["major_risks"] = parsed["major_risks"]
    base["evidence_summary"] = parsed["evidence_summary"]
    return base


def _classify_panel(member_records: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    panel_complete = len(member_records) == len(COUNCIL_ROSTER) and all(
        m["status"] == "SUCCEEDED" for m in member_records
    )
    dissent_members = [
        m for m in member_records if m["status"] == "SUCCEEDED" and m["verdict"] in ("REQUEST_CHANGES", "REJECT")
    ]
    dissent_observed = len(dissent_members) > 0

    if panel_complete and not dissent_observed:
        panel_outcome = "COMPLETE_UNANIMOUS"
        effective_verdict = "APPROVE"
    elif panel_complete and dissent_observed:
        panel_outcome = "COMPLETE_DISSENT"
        effective_verdict = "DISSENT_BLOCKED"
    elif (not panel_complete) and dissent_observed:
        panel_outcome = "INCOMPLETE_WITH_DISSENT"
        effective_verdict = "DISSENT_BLOCKED"
    else:
        panel_outcome = "DEGRADED_OUTAGE"
        effective_verdict = "DEGRADED_OUTAGE"

    verdict_counts = {
        "APPROVE": sum(1 for m in member_records if m["status"] == "SUCCEEDED" and m["verdict"] == "APPROVE"),
        "REQUEST_CHANGES": sum(1 for m in member_records if m["status"] == "SUCCEEDED" and m["verdict"] == "REQUEST_CHANGES"),
        "REJECT": sum(1 for m in member_records if m["status"] == "SUCCEEDED" and m["verdict"] == "REJECT"),
        "FAILED_OR_UNVERIFIED": sum(1 for m in member_records if m["status"] != "SUCCEEDED"),
    }

    dissent_lines: list[str] = []
    for m in dissent_members:
        issues = "; ".join(m.get("blocking_issues") or []) or m.get("evidence_summary") or "no details"
        dissent_lines.append(f"{m['requested_model']} ({m['verdict']}, blocking={m['blocking_count']}): {issues}")

    synthesis_parts = [
        f"outcome={panel_outcome}",
        f"approve={verdict_counts['APPROVE']}",
        f"request_changes={verdict_counts['REQUEST_CHANGES']}",
        f"reject={verdict_counts['REJECT']}",
        f"failed={verdict_counts['FAILED_OR_UNVERIFIED']}",
    ]

    return {
        "panel_complete": panel_complete,
        "dissent_observed": dissent_observed,
        "panel_outcome": panel_outcome,
        "effective_panel_verdict": effective_verdict,
        "verdict_counts": verdict_counts,
        "synthesis_summary": ", ".join(synthesis_parts),
        "dissent_summary": " | ".join(dissent_lines),
    }


def _find_open_convocations(
    ledger_rows: Sequence[Mapping[str, Any]],
    *,
    decision_type: str,
    subject_sha256: str,
    anti_shopping_case_key: str,
) -> list[dict[str, Any]]:
    """Return any open (opened without matching finalized) convocations on EITHER arm."""
    opened: dict[str, dict[str, Any]] = {}
    finalized: set[str] = set()
    for row in ledger_rows:
        et = row.get("event_type")
        cid = row.get("convocation_id")
        if not cid:
            continue
        if et == "COUNCIL_CONVOCATION_OPENED":
            opened[str(cid)] = dict(row)
        elif et == "COUNCIL_CONVOCATION_FINALIZED":
            finalized.add(str(cid))

    matches: list[dict[str, Any]] = []
    for cid, row in opened.items():
        if cid in finalized:
            continue
        if row.get("decision_type") != decision_type:
            continue
        if (
            row.get("subject_sha256") == subject_sha256
            or row.get("anti_shopping_case_key") == anti_shopping_case_key
        ):
            matches.append(row)
    return matches


def record_owner_override(
    *,
    workspace_dir: str | Path,
    decision_type: str,
    convocation_id: str,
    subject_sha256: str,
    anti_shopping_case_key: str,
    override_reason: str,
    owner_actor: str = "repo_owner",
) -> dict[str, Any]:
    """Record an explicit repo-owner override for a dissent-blocked or degraded convocation."""
    ws = Path(workspace_dir)
    ledger_path = ws / "idea_ledger.jsonl"
    lock = FileLock(ws / "locks" / "intake_ledger.lock")
    override_id = f"ovr_{uuid.uuid4().hex[:12]}"
    if not override_reason.strip():
        raise GarageError("EMPTY_OVERRIDE_REASON", "Owner override requires a non-empty override_reason.")
    with lock:
        row = append_jsonl_chained(
            ledger_path,
            {
                "schema_version": SCHEMA_VERSION,
                "event_type": "OWNER_COUNCIL_OVERRIDE",
                "override_decision_id": override_id,
                "decision_type": decision_type,
                "convocation_id": convocation_id,
                "subject_sha256": subject_sha256,
                "anti_shopping_case_key": anti_shopping_case_key,
                "owner_actor": owner_actor,
                "override_reason": override_reason.strip(),
                "timestamp_utc": utc_now_iso(),
            },
        )
    return row


def assert_council_clearance_for_commit(
    *,
    ledger_rows: Sequence[Mapping[str, Any]],
    decision_type: str,
    subject_sha256: str,
    anti_shopping_case_key: str,
    owner_override_decision_id: str | None = None,
) -> dict[str, Any]:
    """Enforce atomic 'no open convocation' (R14-GPT-B19) + two-arm anti-shopping clearance.

    Call this INSIDE the same ledger lock that commits the gated action.
    """
    # 1. Atomic "no open convocation" check across BOTH arms (R14-GPT-B19).
    open_rows = _find_open_convocations(
        ledger_rows,
        decision_type=decision_type,
        subject_sha256=subject_sha256,
        anti_shopping_case_key=anti_shopping_case_key,
    )
    if open_rows:
        raise GarageError(
            "OPEN_CONVOCATION_EXISTS",
            f"Cannot commit {decision_type}: {len(open_rows)} open convocation(s) still in progress.",
            details={"open_convocation_ids": [r["convocation_id"] for r in open_rows]},
        )

    # 2. Collect finalized convocations and recorded owner overrides.
    subject_finals: list[Mapping[str, Any]] = []
    case_finals: list[Mapping[str, Any]] = []
    overrides: dict[str, Mapping[str, Any]] = {}

    for row in ledger_rows:
        et = row.get("event_type")
        if et == "COUNCIL_CONVOCATION_FINALIZED" and row.get("decision_type") == decision_type:
            if row.get("subject_sha256") == subject_sha256:
                subject_finals.append(row)
            if row.get("anti_shopping_case_key") == anti_shopping_case_key:
                case_finals.append(row)
        elif et == "OWNER_COUNCIL_OVERRIDE" and row.get("decision_type") == decision_type:
            overrides[str(row["override_decision_id"])] = row

    if not subject_finals:
        raise GarageError(
            "NO_COUNCIL_DECISION",
            f"No finalized council convocation for ({decision_type}, subject_sha256={subject_sha256[:12]}).",
        )

    latest_subject = max(subject_finals, key=lambda r: int(r["seq"]))
    latest_case = max(case_finals, key=lambda r: int(r["seq"])) if case_finals else latest_subject

    def _has_valid_override(conv_row: Mapping[str, Any]) -> bool:
        if not owner_override_decision_id:
            return False
        ov = overrides.get(owner_override_decision_id)
        if not ov:
            return False
        return (
            ov.get("convocation_id") == conv_row.get("convocation_id")
            and (
                ov.get("subject_sha256") == subject_sha256
                or ov.get("anti_shopping_case_key") == anti_shopping_case_key
            )
        )

    # 3. Latest finalized convocation on EITHER arm must not be dissent-blocked or degraded (unless overridden).
    for arm_name, conv in (("subject", latest_subject), ("anti_shopping_case", latest_case)):
        if conv.get("effective_panel_verdict") != "APPROVE":
            if _has_valid_override(conv):
                continue
            code = (
                "COUNCIL_DISSENT_LOCKED"
                if conv.get("dissent_observed")
                else "COUNCIL_DEGRADED_OUTAGE"
            )
            raise GarageError(
                code,
                f"Council {arm_name} arm latest convocation {conv['convocation_id']} is {conv.get('panel_outcome')} "
                f"(verdict={conv.get('effective_panel_verdict')}).",
                details={"convocation_id": conv["convocation_id"], "arm": arm_name},
            )

    # 4. Anti-shopping protection: if an earlier finalized convocation on the same
    #    anti_shopping_case_key observed dissent, forbid re-shopping the exact same
    #    subject_sha256 OR re-wrapping without explicitly resolving the prior dissent.
    prior_case_dissents = [
        r for r in case_finals if r.get("dissent_observed") and int(r["seq"]) < int(latest_subject["seq"])
    ]
    if prior_case_dissents:
        last_dissent = max(prior_case_dissents, key=lambda r: int(r["seq"]))
        if not _has_valid_override(last_dissent):
            same_subject_re_shop = last_dissent.get("subject_sha256") == subject_sha256
            resolves_id = latest_subject.get("resolves_convocation_id")
            if same_subject_re_shop or resolves_id != last_dissent.get("convocation_id"):
                raise GarageError(
                    "ANTI_SHOPPING_BLOCKED",
                    f"Prior dissent in {last_dissent['convocation_id']} on anti_shopping_case_key cannot be bypassed "
                    f"without a substantive subject change referencing resolves_convocation_id or an owner override.",
                    details={"prior_dissent_convocation_id": last_dissent["convocation_id"]},
                )

    return {
        "cleared": True,
        "convocation_id": latest_subject["convocation_id"],
        "panel_outcome": latest_subject["panel_outcome"],
        "effective_panel_verdict": latest_subject["effective_panel_verdict"],
        "owner_override_decision_id": owner_override_decision_id,
    }


def open_council_convocation(
    *,
    workspace_dir: str | Path,
    decision_type: str,
    subject_payload: Mapping[str, Any] | str,
    case_identity: Mapping[str, Any],
    packet_text: str,
    roster: Sequence[str] = COUNCIL_ROSTER,
    linter: LeakageLinter | None = None,
    lint_profile: str = PROFILE_B_COUNCIL_OPS,
    resolves_convocation_id: str | None = None,
) -> dict[str, Any]:
    """Step 1 of a council run: lint packet, verify roster, and log COUNCIL_CONVOCATION_OPENED."""
    if tuple(roster) != COUNCIL_ROSTER:
        raise GarageError(
            "INVALID_COUNCIL_ROSTER",
            f"Council roster must be exact {COUNCIL_ROSTER}; got {tuple(roster)}",
        )

    if linter is not None:
        combined_packet = f"{packet_text}\n{json.dumps(dict(case_identity), sort_keys=True)}"
        lint_res = linter.lint_text(
            combined_packet,
            profile=lint_profile,
            surface="council_outbound_packet",
        )
        if not lint_res.passed:
            raise GarageError(
                "COUNCIL_PACKET_LEAKAGE",
                f"Council packet failed {lint_profile} leakage lint ({len(lint_res.violations)} violation(s)).",
                details={"audit": lint_res.to_audit_dict()},
            )

    ws = Path(workspace_dir)
    ledger_path = ws / "idea_ledger.jsonl"
    lock = FileLock(ws / "locks" / "intake_ledger.lock")

    subject_sha = compute_subject_sha256(subject_payload)
    case_key = compute_anti_shopping_case_key(decision_type, case_identity)
    packet_sha = sha256_text(packet_text)
    convocation_id = f"cnv_{uuid.uuid4().hex[:12]}"

    with lock:
        ledger_rows = read_jsonl(ledger_path)
        existing_open = _find_open_convocations(
            ledger_rows,
            decision_type=decision_type,
            subject_sha256=subject_sha,
            anti_shopping_case_key=case_key,
        )
        if existing_open:
            raise GarageError(
                "OPEN_CONVOCATION_EXISTS",
                f"Another open convocation already exists for {decision_type} ({existing_open[0]['convocation_id']}).",
            )

        opened_row = append_jsonl_chained(
            ledger_path,
            {
                "schema_version": SCHEMA_VERSION,
                "event_type": "COUNCIL_CONVOCATION_OPENED",
                "convocation_id": convocation_id,
                "decision_type": decision_type,
                "subject_sha256": subject_sha,
                "anti_shopping_case_key": case_key,
                "packet_sha256": packet_sha,
                "roster": list(COUNCIL_ROSTER),
                "lint_profile": lint_profile,
                "resolves_convocation_id": resolves_convocation_id,
                "opened_utc": utc_now_iso(),
            },
        )
    return opened_row


def finalize_council_convocation(
    *,
    workspace_dir: str | Path,
    opened_row: Mapping[str, Any],
    member_records: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Step 2 of a council run: persist receipt JSON and append COUNCIL_CONVOCATION_FINALIZED."""
    ws = Path(workspace_dir)
    ledger_path = ws / "idea_ledger.jsonl"
    lock = FileLock(ws / "locks" / "intake_ledger.lock")
    convocation_id = str(opened_row["convocation_id"])
    panel = _classify_panel(member_records)

    receipt_rel = f"council_receipts/{convocation_id}.json"
    receipt_obj = {
        "schema_version": SCHEMA_VERSION,
        "convocation_id": convocation_id,
        "decision_type": opened_row["decision_type"],
        "subject_sha256": opened_row["subject_sha256"],
        "anti_shopping_case_key": opened_row["anti_shopping_case_key"],
        "packet_sha256": opened_row["packet_sha256"],
        "roster": list(COUNCIL_ROSTER),
        "resolves_convocation_id": opened_row.get("resolves_convocation_id"),
        "members": list(member_records),
        **panel,
        "finalized_utc": utc_now_iso(),
    }

    with lock:
        receipt_sha = atomic_write_json(ws / receipt_rel, receipt_obj)
        final_row = append_jsonl_chained(
            ledger_path,
            {
                "schema_version": SCHEMA_VERSION,
                "event_type": "COUNCIL_CONVOCATION_FINALIZED",
                "convocation_id": convocation_id,
                "decision_type": opened_row["decision_type"],
                "subject_sha256": opened_row["subject_sha256"],
                "anti_shopping_case_key": opened_row["anti_shopping_case_key"],
                "packet_sha256": opened_row["packet_sha256"],
                "resolves_convocation_id": opened_row.get("resolves_convocation_id"),
                "panel_complete": panel["panel_complete"],
                "dissent_observed": panel["dissent_observed"],
                "panel_outcome": panel["panel_outcome"],
                "effective_panel_verdict": panel["effective_panel_verdict"],
                "member_verdicts": {
                    m["requested_model"]: {
                        "status": m["status"],
                        "verdict": m["verdict"],
                        "blocking_count": m["blocking_count"],
                        "failure_reason": m["failure_reason"],
                    }
                    for m in member_records
                },
                "synthesis_summary": panel["synthesis_summary"],
                "dissent_summary": panel["dissent_summary"],
                "receipt_path": receipt_rel,
                "receipt_sha256": receipt_sha,
                "finalized_utc": receipt_obj["finalized_utc"],
            },
        )
    return {"receipt": receipt_obj, "ledger_row": final_row}


def run_council_convocation(
    *,
    workspace_dir: str | Path,
    decision_type: str,
    subject_payload: Mapping[str, Any] | str,
    case_identity: Mapping[str, Any],
    packet_text: str,
    transport: TransportFn | None = None,
    linter: LeakageLinter | None = None,
    lint_profile: str = PROFILE_B_COUNCIL_OPS,
    timeout_sec: int = 300,
    resolves_convocation_id: str | None = None,
) -> dict[str, Any]:
    """Run an independent, tool-free 3-model council convocation end-to-end."""
    tx = transport or CopilotCliTransport()
    opened_row = open_council_convocation(
        workspace_dir=workspace_dir,
        decision_type=decision_type,
        subject_payload=subject_payload,
        case_identity=case_identity,
        packet_text=packet_text,
        linter=linter,
        lint_profile=lint_profile,
        resolves_convocation_id=resolves_convocation_id,
    )

    convocation_id = str(opened_row["convocation_id"])
    member_records: list[dict[str, Any]] = []
    for model in COUNCIL_ROSTER:
        req = CouncilMemberRequest(
            convocation_id=convocation_id,
            decision_type=decision_type,
            requested_model=model,
            prompt_text=packet_text,
            timeout_sec=timeout_sec,
        )
        raw_res = tx(req)
        verified = verify_member_result(
            requested_model=model,
            result=raw_res,
            linter=linter,
            lint_profile=lint_profile,
        )
        member_records.append(verified)

    return finalize_council_convocation(
        workspace_dir=workspace_dir,
        opened_row=opened_row,
        member_records=member_records,
    )


def _cli(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="PLE Garage 3-Model Decision Council runner (v2.2.1).")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_run = sub.add_parser("convene", help="Run a 3-model council convocation using Copilot CLI.")
    p_run.add_argument("--workspace", required=True)
    p_run.add_argument("--decision-type", required=True)
    p_run.add_argument("--subject-json", required=True)
    p_run.add_argument("--case-identity-json", required=True)
    p_run.add_argument("--packet-file", required=True)
    p_run.add_argument("--leakage-index", default=None)
    p_run.add_argument("--profile", default=PROFILE_B_COUNCIL_OPS, choices=[PROFILE_B_COUNCIL_OPS, PROFILE_C_PUBLIC_SPEC])
    p_run.add_argument("--timeout-sec", type=int, default=300)

    p_chk = sub.add_parser("check-clearance", help="Verify atomic no-open-convocation + anti-shopping clearance.")
    p_chk.add_argument("--workspace", required=True)
    p_chk.add_argument("--decision-type", required=True)
    p_chk.add_argument("--subject-sha256", required=True)
    p_chk.add_argument("--case-key", required=True)
    p_chk.add_argument("--owner-override-id", default=None)

    args = parser.parse_args(argv)
    if args.cmd == "convene":
        subject = strict_json_load_file(args.subject_json)
        case_id = strict_json_load_file(args.case_identity_json)
        packet = Path(args.packet_file).read_text(encoding="utf-8")
        linter = LeakageLinter.from_file(args.leakage_index) if args.leakage_index else None
        out = run_council_convocation(
            workspace_dir=args.workspace,
            decision_type=args.decision_type,
            subject_payload=subject,
            case_identity=case_id,
            packet_text=packet,
            linter=linter,
            lint_profile=args.profile,
            timeout_sec=args.timeout_sec,
        )
        print(json.dumps(out["ledger_row"], indent=2))
        return 0 if out["ledger_row"]["effective_panel_verdict"] == "APPROVE" else 1

    if args.cmd == "check-clearance":
        rows = read_jsonl(Path(args.workspace) / "idea_ledger.jsonl")
        res = assert_council_clearance_for_commit(
            ledger_rows=rows,
            decision_type=args.decision_type,
            subject_sha256=args.subject_sha256,
            anti_shopping_case_key=args.case_key,
            owner_override_decision_id=args.owner_override_id,
        )
        print(json.dumps(res, indent=2))
        return 0

    return 2


if __name__ == "__main__":
    sys.exit(_cli())
