"""Read-Only Workspace Manifest, Trigger Gate, Snapshot/Rollback & Prompt Builder.

100% pure Python 3.12 stdlib, 100% task-blind, read-only host/container manifest builder:
- Hard <= 50 ms wall-clock budget via time.monotonic(); on exhaustion, stops enriching
  metadata and emits all remaining paths with metadata="unknown" (never omitted).
- NEVER parses PDF or DOCX content on the host (path + size_bytes only).
- Extracts .xlsx sheet names via stdlib zipfile + xml.etree.ElementTree (xl/workbook.xml only).
- Extracts .csv/.tsv header row + row count under bounded reads.
- Provides deterministic should_trigger_verification(...), byte-identical snapshot_outputs(...)
  and rollback_outputs(...), validate_post_turn2(...), and the opt-in
  3-point Turn-2 verification prompt builder build_verification_prompt(...).
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import time
from typing import Any
import xml.etree.ElementTree as ET
import zipfile

SCHEMA_VERSION = "w16v-manifest-1.0.0"

DEFAULT_BUDGET_MS = 50.0
MIN_TIME_LEFT_FOR_TURN2_S = 180.0
MAX_GATE_TURNS = 1

PRUNE_DIRS = frozenset({
    ".git",
    "__pycache__",
    ".venv",
    "venv",
    "node_modules",
    ".pytest_cache",
    ".mypy_cache",
})
DELIV_DIR_NAMES = frozenset({
    "output",
    "outputs",
    "submission",
    "submissions",
    "deliverables",
})
SCRATCH_EXTS = frozenset({
    ".py",
    ".sh",
    ".pyc",
    ".pyo",
    ".log",
    ".tmp",
    ".bak",
    ".swp",
    ".swo",
})
STRUCTURED_INPUT_EXTS = frozenset({".pdf", ".docx", ".xlsx", ".csv", ".tsv"})
OPAQUE_DOC_EXTS = frozenset({".pdf", ".docx"})

MAX_CSV_READ_BYTES = 2 * 1024 * 1024
MAX_TEXT_READ_BYTES = 2 * 1024 * 1024
MAX_JSON_READ_BYTES = 2 * 1024 * 1024
MAX_WORKBOOK_XML_BYTES = 2 * 1024 * 1024
HASH_CHUNK_BYTES = 65536
DESTRUCTIVE_SHRINK_RATIO = 0.80


def _sha256_file(path: str | Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(HASH_CHUNK_BYTES)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _is_within_root(root_real: str, candidate_real: str) -> bool:
    try:
        common = os.path.commonpath([root_real, candidate_real])
    except ValueError:
        return False
    return common == root_real


def _rel_posix(root_real: str, file_path: str) -> str:
    rel = os.path.relpath(file_path, root_real)
    return rel.replace("\\", "/")


def _in_deliverable_dir(rel_posix: str) -> bool:
    parts = [p.lower() for p in rel_posix.split("/")[:-1] if p]
    return any(p in DELIV_DIR_NAMES for p in parts)


def _is_scratch(rel_posix: str) -> bool:
    ext = os.path.splitext(rel_posix)[1].lower()
    return ext in SCRATCH_EXTS and not _in_deliverable_dir(rel_posix)


def _is_link_or_junction(entry: os.DirEntry[str]) -> bool:
    try:
        if entry.is_symlink():
            return True
        isjunction = getattr(os.path, "isjunction", None)
        if callable(isjunction) and isjunction(entry.path):
            return True
    except OSError:
        return True
    return False


def _walk_safe_files(workspace: str | Path) -> tuple[str, list[tuple[str, str, os.stat_result]]]:
    """Walk non-hidden regular files inside workspace, skipping symlinks, junctions, and escapes."""
    root_real = os.path.realpath(str(workspace))
    if not os.path.isdir(root_real):
        return root_real, []

    collected: list[tuple[str, str, os.stat_result]] = []
    stack: list[str] = [root_real]
    while stack:
        current = stack.pop()
        try:
            entries = sorted(os.scandir(current), key=lambda e: e.name)
        except OSError:
            continue
        subdirs: list[str] = []
        for entry in entries:
            name = entry.name
            if name.startswith("."):
                continue
            try:
                if _is_link_or_junction(entry):
                    continue
                if entry.is_dir(follow_symlinks=False):
                    if name in PRUNE_DIRS:
                        continue
                    sub_norm = os.path.normpath(entry.path)
                    if _is_within_root(root_real, sub_norm):
                        subdirs.append(sub_norm)
                elif entry.is_file(follow_symlinks=False):
                    st = entry.stat(follow_symlinks=False)
                    file_norm = os.path.normpath(entry.path)
                    if not _is_within_root(root_real, file_norm):
                        continue
                    collected.append((file_norm, _rel_posix(root_real, file_norm), st))
            except OSError:
                continue
        for sd in reversed(subdirs):
            stack.append(sd)

    collected.sort(key=lambda item: item[1])
    return root_real, collected


def capture_initial_snapshot(workspace: str | Path) -> dict[str, Any]:
    """Capture pre-Turn-1 file stats {relpath: [size_bytes, mtime_ns]} read-only."""
    root_real, entries = _walk_safe_files(workspace)
    files: dict[str, list[int]] = {}
    for _abs_p, rel_p, st in entries:
        files[rel_p] = [int(st.st_size), int(st.st_mtime_ns)]
    return {
        "schema_version": SCHEMA_VERSION,
        "workspace_real": root_real,
        "files": files,
    }


def _extract_xlsx_sheets(abs_path: str) -> dict[str, Any] | str:
    try:
        with zipfile.ZipFile(abs_path, "r") as zf:
            names = set(zf.namelist())
            wb_member = None
            for cand in ("xl/workbook.xml", "xl/Workbook.xml"):
                if cand in names:
                    wb_member = cand
                    break
            if wb_member is None:
                return {"sheets": [], "sheet_count": 0}
            info = zf.getinfo(wb_member)
            if info.file_size > MAX_WORKBOOK_XML_BYTES:
                return "unknown"
            xml_bytes = zf.read(wb_member)
        root = ET.fromstring(xml_bytes)
        sheets: list[str] = []
        for elem in root.iter():
            tag = elem.tag.rsplit("}", 1)[-1]
            if tag == "sheet":
                sname = elem.attrib.get("name")
                if sname:
                    sheets.append(sname)
        return {"sheets": sheets, "sheet_count": len(sheets)}
    except Exception:
        return "unknown"


def _extract_csv_meta(abs_path: str, size_bytes: int, delimiter: str) -> dict[str, Any] | str:
    try:
        truncated = size_bytes > MAX_CSV_READ_BYTES
        with open(abs_path, "rb") as fh:
            raw = fh.read(MAX_CSV_READ_BYTES)
        text = raw.decode("utf-8-sig", errors="replace")
        reader = csv.reader(io.StringIO(text), delimiter=delimiter)
        header: list[str] = []
        data_rows = 0
        for row in reader:
            if not any(cell.strip() for cell in row):
                continue
            if not header:
                header = [cell.strip() for cell in row]
            else:
                data_rows += 1
        meta: dict[str, Any] = {
            "header": header,
            "column_count": len(header),
            "row_count": data_rows,
        }
        if truncated:
            meta["row_count_truncated"] = True
        return meta
    except Exception:
        return "unknown"


def _extract_output_meta(abs_path: str, ext: str, size_bytes: int) -> dict[str, Any] | str:
    if ext == ".csv":
        return _extract_csv_meta(abs_path, size_bytes, ",")
    if ext == ".tsv":
        return _extract_csv_meta(abs_path, size_bytes, "\t")
    if ext == ".xlsx":
        return _extract_xlsx_sheets(abs_path)
    if ext in OPAQUE_DOC_EXTS:
        return {"size_bytes": size_bytes, "host_parsed": False}
    if ext in (".md", ".txt"):
        if size_bytes > MAX_TEXT_READ_BYTES:
            return {"size_bytes": size_bytes, "line_count": None, "truncated": True}
        try:
            with open(abs_path, "rb") as fh:
                raw = fh.read(MAX_TEXT_READ_BYTES)
            lines = raw.splitlines()
            return {"size_bytes": size_bytes, "line_count": len(lines)}
        except OSError:
            return "unknown"
    if ext == ".json":
        if size_bytes > MAX_JSON_READ_BYTES:
            return {"size_bytes": size_bytes, "parsed": False}
        try:
            with open(abs_path, "rb") as fh:
                obj = json.loads(fh.read(MAX_JSON_READ_BYTES).decode("utf-8"))
            if isinstance(obj, dict):
                return {"size_bytes": size_bytes, "top_level_type": "object", "key_count": len(obj)}
            if isinstance(obj, list):
                return {"size_bytes": size_bytes, "top_level_type": "array", "item_count": len(obj)}
            return {"size_bytes": size_bytes, "top_level_type": type(obj).__name__}
        except Exception:
            return "unknown"
    return {"size_bytes": size_bytes}


def _extract_input_meta(abs_path: str, ext: str, size_bytes: int) -> dict[str, Any] | str:
    # NEVER parse PDF or DOCX on host — path + size only.
    if ext in OPAQUE_DOC_EXTS:
        return {"size_bytes": size_bytes, "host_parsed": False}
    if ext == ".xlsx":
        return _extract_xlsx_sheets(abs_path)
    if ext == ".csv":
        return _extract_csv_meta(abs_path, size_bytes, ",")
    if ext == ".tsv":
        return _extract_csv_meta(abs_path, size_bytes, "\t")
    return {"size_bytes": size_bytes}


def build_workspace_manifest(
    workspace: str | Path,
    *,
    initial_snapshot: dict[str, Any] | None = None,
    budget_ms: float = DEFAULT_BUDGET_MS,
) -> dict[str, Any]:
    """Build a read-only workspace manifest strictly bounded by budget_ms (default 50 ms).

    If time.monotonic() reaches the budget deadline during metadata enrichment, enrichment
    stops immediately and all remaining discovered files are emitted with metadata="unknown"
    (never empty or omitted).
    """
    t0 = time.monotonic()
    deadline = t0 + max(0.0, float(budget_ms)) / 1000.0

    root_real, walked = _walk_safe_files(workspace)
    prev_files: dict[str, list[int]] = {}
    has_initial = isinstance(initial_snapshot, dict) and isinstance(initial_snapshot.get("files"), dict)
    if has_initial:
        prev_files = initial_snapshot["files"]

    inputs: list[dict[str, Any]] = []
    outputs: list[dict[str, Any]] = []

    for abs_p, rel_p, st in walked:
        ext = os.path.splitext(rel_p)[1].lower()
        size_bytes = int(st.st_size)
        mtime_ns = int(st.st_mtime_ns)
        base_rec: dict[str, Any] = {
            "path": abs_p,
            "relpath": rel_p,
            "ext": ext,
            "size_bytes": size_bytes,
            "mtime_ns": mtime_ns,
            "metadata": "unknown",
        }
        if has_initial:
            prev = prev_files.get(rel_p)
            unchanged = (
                prev is not None
                and len(prev) >= 2
                and int(prev[0]) == size_bytes
                and int(prev[1]) == mtime_ns
            )
            if unchanged:
                inputs.append(base_rec)
            elif not _is_scratch(rel_p):
                outputs.append(base_rec)
        else:
            if _in_deliverable_dir(rel_p) and not _is_scratch(rel_p):
                outputs.append(base_rec)
            elif not _is_scratch(rel_p):
                inputs.append(base_rec)

    budget_exceeded = False

    for rec in outputs:
        if time.monotonic() >= deadline:
            budget_exceeded = True
            rec["metadata"] = "unknown"
            continue
        rec["metadata"] = _extract_output_meta(rec["path"], rec["ext"], rec["size_bytes"])

    for rec in inputs:
        if time.monotonic() >= deadline:
            budget_exceeded = True
            rec["metadata"] = "unknown"
            continue
        rec["metadata"] = _extract_input_meta(rec["path"], rec["ext"], rec["size_bytes"])

    structured_inputs = [r for r in inputs if r["ext"] in STRUCTURED_INPUT_EXTS]
    elapsed_ms = round((time.monotonic() - t0) * 1000.0, 3)

    return {
        "schema_version": SCHEMA_VERSION,
        "workspace": root_real,
        "budget_ms": float(budget_ms),
        "elapsed_ms": elapsed_ms,
        "budget_exceeded": budget_exceeded,
        "inputs": inputs,
        "structured_inputs": structured_inputs,
        "outputs": outputs,
        "counts": {
            "inputs": len(inputs),
            "structured_inputs": len(structured_inputs),
            "outputs": len(outputs),
        },
    }


def should_trigger_verification(
    manifest: dict[str, Any],
    time_left_s: float,
    gate_turns_used: int,
) -> tuple[bool, str]:
    """Universal opt-in Turn-2 verification trigger (zero task/filename/score exemptions).

    Returns True iff:
      - gate_turns_used == 0
      - time_left_s >= 180.0
      - len(manifest["outputs"]) >= 1
      - (len(manifest["structured_inputs"]) >= 1 OR len(manifest["outputs"]) >= 2)
    """
    if int(gate_turns_used) != 0:
        return False, "gate_turns_exhausted"
    if float(time_left_s) < MIN_TIME_LEFT_FOR_TURN2_S:
        return False, "insufficient_time_left"
    outputs = manifest.get("outputs") or []
    structured_inputs = manifest.get("structured_inputs") or []
    if len(outputs) < 1:
        return False, "no_outputs"
    if len(structured_inputs) < 1 and len(outputs) < 2:
        return False, "insufficient_inputs_and_outputs"
    return True, "triggered"


def snapshot_outputs(
    workspace: str | Path,
    snapshot_dir: str | Path,
    *,
    output_relpaths: list[str] | None = None,
    initial_snapshot: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Create a byte-identical pre-Turn-2 snapshot of deliverables outside the workspace."""
    root_real, walked = _walk_safe_files(workspace)
    snap_root = Path(snapshot_dir)
    files_dir = snap_root / "files"
    if snap_root.exists():
        shutil.rmtree(snap_root)
    files_dir.mkdir(parents=True, exist_ok=True)

    pre_turn2_relpaths = sorted(rel_p for _abs_p, rel_p, _st in walked)
    walked_map = {rel_p: (abs_p, st) for abs_p, rel_p, st in walked}

    if output_relpaths is None:
        manifest = build_workspace_manifest(
            root_real,
            initial_snapshot=initial_snapshot,
            budget_ms=DEFAULT_BUDGET_MS,
        )
        targets = [r["relpath"] for r in manifest["outputs"]]
    else:
        targets = [p.replace("\\", "/") for p in output_relpaths]

    snapshotted: list[dict[str, Any]] = []
    for rel_p in sorted(set(targets)):
        if rel_p not in walked_map:
            continue
        abs_p, st = walked_map[rel_p]
        dest = files_dir / Path(*rel_p.split("/"))
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(abs_p, dest)
        digest = _sha256_file(dest)
        snapshotted.append({
            "relpath": rel_p,
            "size_bytes": int(st.st_size),
            "sha256": digest,
        })

    meta = {
        "schema_version": SCHEMA_VERSION,
        "workspace_real": root_real,
        "created_epoch": time.time(),
        "pre_turn2_files": pre_turn2_relpaths,
        "snapshotted_outputs": snapshotted,
    }
    (snap_root / "snapshot_meta.json").write_text(
        json.dumps(meta, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return meta


def rollback_outputs(workspace: str | Path, snapshot_dir: str | Path) -> dict[str, Any]:
    """Restore pre-Turn-2 deliverables byte-identically and delete newly created Turn-2 files."""
    snap_root = Path(snapshot_dir)
    meta_path = snap_root / "snapshot_meta.json"
    if not meta_path.is_file():
        raise FileNotFoundError(f"Snapshot metadata missing: {meta_path}")
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    root_real = os.path.realpath(str(workspace))
    files_dir = snap_root / "files"

    pre_set = set(meta.get("pre_turn2_files") or [])
    _root_now, walked_now = _walk_safe_files(root_real)

    deleted_new_files: list[str] = []
    for abs_p, rel_p, _st in walked_now:
        if rel_p not in pre_set:
            try:
                os.unlink(abs_p)
                deleted_new_files.append(rel_p)
            except OSError:
                pass

    restored_files: list[dict[str, Any]] = []
    all_hashes_verified = True
    for item in meta.get("snapshotted_outputs") or []:
        rel_p = item["relpath"]
        expected_sha = item["sha256"]
        src = files_dir / Path(*rel_p.split("/"))
        dst = Path(root_real) / Path(*rel_p.split("/"))
        dst_parent_real = os.path.realpath(str(dst.parent))
        if not _is_within_root(root_real, dst_parent_real):
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst_parent_real = os.path.realpath(str(dst.parent))
            if not _is_within_root(root_real, dst_parent_real):
                all_hashes_verified = False
                continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        actual_sha = _sha256_file(dst)
        matched = actual_sha == expected_sha
        if not matched:
            all_hashes_verified = False
        restored_files.append({
            "relpath": rel_p,
            "expected_sha256": expected_sha,
            "restored_sha256": actual_sha,
            "sha256_match": matched,
        })

    return {
        "schema_version": SCHEMA_VERSION,
        "workspace_real": root_real,
        "restored_files": restored_files,
        "deleted_new_files": sorted(deleted_new_files),
        "all_hashes_verified": all_hashes_verified,
    }


def validate_post_turn2(
    before_manifest: dict[str, Any],
    after_manifest: dict[str, Any],
    readiness_result: dict[str, Any] | None,
    *,
    turn2_status: str = "ok",
) -> tuple[bool, str]:
    """Validate Turn-2 outputs; returns (False, reason) to trigger auto-rollback on regression."""
    if turn2_status != "ok":
        return False, f"turn2_status_{turn2_status}"

    if readiness_result is not None and not bool(readiness_result.get("passed", False)):
        findings = readiness_result.get("findings") or []
        first = str(findings[0])[:120] if findings else "unknown"
        return False, f"readiness_failed:{first}"

    before_outputs = {
        r["relpath"]: r for r in (before_manifest.get("outputs") or []) if r.get("relpath")
    }
    after_outputs = {
        r["relpath"]: r for r in (after_manifest.get("outputs") or []) if r.get("relpath")
    }
    if not after_outputs:
        return False, "all_outputs_missing"

    for rel_p, b_rec in sorted(before_outputs.items()):
        a_rec = after_outputs.get(rel_p)
        if a_rec is None:
            return False, f"pre_existing_output_deleted:{rel_p}"
        b_size = int(b_rec.get("size_bytes") or 0)
        a_size = int(a_rec.get("size_bytes") or 0)
        if b_size > 0 and a_size == 0:
            return False, f"output_emptied:{rel_p}"
        if b_size > 0 and a_size < int(b_size * DESTRUCTIVE_SHRINK_RATIO):
            return False, f"destructive_byte_shrinkage:{rel_p}({b_size}->{a_size})"

        b_meta = b_rec.get("metadata")
        a_meta = a_rec.get("metadata")
        if (
            isinstance(b_meta, dict)
            and isinstance(a_meta, dict)
            and isinstance(b_meta.get("row_count"), int)
            and isinstance(a_meta.get("row_count"), int)
            and not b_meta.get("row_count_truncated")
            and not a_meta.get("row_count_truncated")
            and a_meta["row_count"] < b_meta["row_count"]
        ):
            return (
                False,
                f"destructive_row_loss:{rel_p}({b_meta['row_count']}->{a_meta['row_count']})",
            )

    return True, "validated"


def _format_manifest_section(manifest: dict[str, Any]) -> str:
    lines: list[str] = ["### Workspace Manifest (Read-Only Snapshot)"]
    inputs = manifest.get("inputs") or []
    outputs = manifest.get("outputs") or []

    lines.append(f"Participant-supplied inputs ({len(inputs)}):")
    if not inputs:
        lines.append("- (none)")
    for rec in inputs:
        rel = rec.get("relpath", "")
        sz = rec.get("size_bytes", 0)
        meta = rec.get("metadata", "unknown")
        if meta == "unknown":
            detail = "metadata=unknown"
        elif isinstance(meta, dict):
            if "sheets" in meta:
                sheets = meta.get("sheets") or []
                detail = f"sheets={sheets}"
            elif "header" in meta:
                detail = f"columns={meta.get('header')} rows={meta.get('row_count')}"
            elif meta.get("host_parsed") is False:
                detail = f"size_bytes={sz} (inspect via task-container Python parser)"
            else:
                detail = f"size_bytes={sz}"
        else:
            detail = str(meta)
        lines.append(f"- `{rel}` ({sz} bytes; {detail})")

    lines.append(f"\nCurrent deliverables ({len(outputs)}):")
    if not outputs:
        lines.append("- (none)")
    for rec in outputs:
        rel = rec.get("relpath", "")
        sz = rec.get("size_bytes", 0)
        meta = rec.get("metadata", "unknown")
        if meta == "unknown":
            detail = "metadata=unknown"
        elif isinstance(meta, dict) and "row_count" in meta:
            detail = f"rows={meta.get('row_count')} cols={meta.get('column_count')}"
        elif isinstance(meta, dict) and "line_count" in meta:
            detail = f"lines={meta.get('line_count')}"
        elif isinstance(meta, dict) and "sheets" in meta:
            detail = f"sheets={meta.get('sheets')}"
        elif isinstance(meta, dict) and "top_level_type" in meta:
            detail = f"json={meta.get('top_level_type')}"
        else:
            detail = f"size_bytes={sz}"
        lines.append(f"- `{rel}` ({sz} bytes; {detail})")

    if manifest.get("budget_exceeded"):
        lines.append(
            "\n(Note: host manifest 50 ms budget reached; items marked metadata=unknown must still be inspected inside the task container.)"
        )
    return "\n".join(lines)


def build_verification_prompt(manifest: dict[str, Any], sub_deadline_s: float) -> str:
    """Build the opt-in 3-point Turn-2 verification prompt."""
    budget_s = max(1, int(round(float(sub_deadline_s))))
    manifest_block = _format_manifest_section(manifest)
    return (
        "## Independent Post-Solve Verification Pass (IC-W16-V)\n"
        f"You have a bounded verification budget of **{budget_s} seconds**. "
        "Perform a disciplined, tool-backed audit of your saved final deliverables using Python inside the task container.\n\n"
        f"{manifest_block}\n\n"
        "### Mandatory 3-Point Verification Checklist\n"
        "1. **Prompt & Exclusion Audit (via Python inside the task container):**\n"
        "   - Verify every required output file, required section/column, citation/reference format, unit system, and explicit prohibition/exclusion stated in the task prompt.\n"
        "   - Locate any discrepancy by exact prompt clause and exact artifact location (file + section/row/cell).\n"
        "2. **Source Coverage Audit (via task-container Python parsers across EVERY listed `.xlsx` all sheets, `.csv`, `.pdf`, and `.docx`):**\n"
        "   - Inspect every listed input file (including every sheet of every `.xlsx`, every `.csv`, and every `.pdf`/`.docx` using Python parsers inside the container).\n"
        "   - Trace distinct requirements, constraints, and data items to specific output locations.\n"
        "   - Add any omitted items or split merged sibling obligations, citing each source document's own title/code and filename.\n"
        "   - If a source file or field is unreadable or ambiguous, mark the evidence `unknown`; NEVER invent IDs, values, or rows.\n"
        "3. **Independent Numerical Recomputation (via Python inside the task container against saved final artifacts):**\n"
        "   - Read the saved final deliverables back from disk and independently recompute key calculations in Python: units, rounding, cross-table/formula agreement, and geometry/spacing/capacity bounds.\n\n"
        "### Strict Edit Policy (Additive & Verified-Defect Only)\n"
        "- ONLY add genuinely missing items or fix concrete, tool-verified defects.\n"
        "- NEVER delete, rename, restructure, or reformat existing correct content.\n"
        "- If a check is inconclusive, leave the original artifact untouched.\n"
        "- After any edit, re-verify the modified file on disk with Python, then provide a concise summary of verified findings and edits."
    )


def _cli(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Workspace manifest & snapshot/rollback CLI")
    ap.add_argument(
        "--action",
        choices=("initial-snapshot", "manifest", "snapshot", "rollback"),
        required=True,
    )
    ap.add_argument("--workspace", required=True)
    ap.add_argument("--initial-snapshot-file", default=None)
    ap.add_argument("--snapshot-dir", default="/tmp/.fm_w16_snapshot")
    ap.add_argument("--budget-ms", type=float, default=DEFAULT_BUDGET_MS)
    ap.add_argument("--out", default=None)
    args = ap.parse_args(argv)

    if args.action == "initial-snapshot":
        res = capture_initial_snapshot(args.workspace)
    elif args.action == "manifest":
        init_snap = None
        if args.initial_snapshot_file and os.path.isfile(args.initial_snapshot_file):
            init_snap = json.loads(Path(args.initial_snapshot_file).read_text(encoding="utf-8"))
        res = build_workspace_manifest(
            args.workspace,
            initial_snapshot=init_snap,
            budget_ms=args.budget_ms,
        )
    elif args.action == "snapshot":
        init_snap = None
        if args.initial_snapshot_file and os.path.isfile(args.initial_snapshot_file):
            init_snap = json.loads(Path(args.initial_snapshot_file).read_text(encoding="utf-8"))
        res = snapshot_outputs(
            args.workspace,
            args.snapshot_dir,
            initial_snapshot=init_snap,
        )
    elif args.action == "rollback":
        res = rollback_outputs(args.workspace, args.snapshot_dir)
    else:
        raise SystemExit(2)

    out_text = json.dumps(res, sort_keys=True)
    if args.out:
        Path(args.out).write_text(out_text + "\n", encoding="utf-8")
    print(out_text)
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli())
