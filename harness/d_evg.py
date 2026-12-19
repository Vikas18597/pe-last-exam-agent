"""Shared Deterministic Extended Verification Gate (D-EVG), pure Python 3.12 stdlib.

Composes strictly ON TOP of the SHA-256 frozen ``harness/pre_exit_gate.py``
without modifying it. Adds bounded pure-stdlib ``.xlsx`` integrity and
formula-error checks (including ``.xlsx`` members inside ``.zip`` deliverables),
strict monotonic repair comparison, and surgical repair prompt construction.
"""

from __future__ import annotations

from collections.abc import Sequence
import io
import json
import math
import os
from pathlib import Path
import posixpath
import sys
from typing import Any
import xml.etree.ElementTree as ET
import zipfile
import zlib

try:
    from harness import pre_exit_gate
except ImportError:  # standalone container script alongside pre_exit_gate.py
    import pre_exit_gate  # type: ignore[no-redef]

MAX_FINDINGS = pre_exit_gate.MAX_FINDINGS
MAX_D_EVG_TURNS = 1
GATE_TIMEOUT_S = pre_exit_gate.GATE_TIMEOUT_S
DEFAULT_ROOTS = pre_exit_gate.DEFAULT_ROOTS
PLACEHOLDERS = pre_exit_gate.PLACEHOLDERS

EXCEL_ERROR_VALUES = frozenset({
    "#REF!",
    "#DIV/0!",
    "#VALUE!",
    "#NAME?",
    "#N/A",
    "#NUM!",
    "#NULL!",
})

MAX_XLSX_BYTES = 64 * 1024 * 1024
MAX_XLSX_MEMBER_XML_BYTES = 16 * 1024 * 1024
MAX_XLSX_TOTAL_XML_BYTES = 32 * 1024 * 1024
MAX_XLSX_SHEETS = 200
_READ_CHUNK_BYTES = 65536


class _BoundedReadError(RuntimeError):
    """Raised when a ZIP/XML member exceeds safety byte bounds."""


def _local_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _read_zip_member_bounded(
    zf: zipfile.ZipFile,
    member: str | zipfile.ZipInfo,
    max_member_bytes: int,
    budget: list[int],
) -> bytes:
    info = zf.getinfo(member) if isinstance(member, str) else member
    if info.file_size > max_member_bytes:
        raise _BoundedReadError(
            f"member {info.filename} exceeds XML byte limit ({info.file_size} > {max_member_bytes})"
        )
    if info.file_size > budget[0]:
        raise _BoundedReadError(
            f"workbook exceeds total XML byte limit while reading {info.filename}"
        )
    buf = bytearray()
    with zf.open(info, "r") as fh:
        while True:
            chunk = fh.read(_READ_CHUNK_BYTES)
            if not chunk:
                break
            if len(buf) + len(chunk) > max_member_bytes:
                raise _BoundedReadError(
                    f"member {info.filename} decompressed past XML byte limit"
                )
            if len(chunk) > budget[0]:
                raise _BoundedReadError(
                    f"workbook decompressed past total XML byte limit on {info.filename}"
                )
            budget[0] -= len(chunk)
            buf.extend(chunk)
    return bytes(buf)


def _find_member_case_insensitive(names: Sequence[str], target: str) -> str | None:
    if target in names:
        return target
    target_lower = target.lower()
    for name in names:
        if name.lower() == target_lower:
            return name
    return None


def _normalize_sheet_target(target: str) -> str:
    clean = target.replace("\\", "/").strip()
    if clean.startswith("/"):
        norm = posixpath.normpath(clean.lstrip("/"))
    elif clean.lower().startswith("xl/"):
        norm = posixpath.normpath(clean)
    else:
        norm = posixpath.normpath(posixpath.join("xl", clean))
    return norm.lstrip("/")


def _parse_shared_strings(xml_bytes: bytes) -> list[str]:
    root = ET.fromstring(xml_bytes)
    strings: list[str] = []
    for child in root:
        if _local_tag(child.tag) != "si":
            continue
        parts: list[str] = []
        for elem in child.iter():
            if _local_tag(elem.tag) == "t" and elem.text:
                parts.append(elem.text)
        strings.append("".join(parts))
    return strings


def _classify_cell_value(value: str) -> str | None:
    stripped = value.strip()
    if not stripped:
        return None
    upper = stripped.upper()
    if upper in EXCEL_ERROR_VALUES:
        return f"error value {upper}"
    lower = stripped.lower()
    if lower in PLACEHOLDERS:
        return f"placeholder/NaN {stripped!r}"
    return None


def inspect_xlsx_bytes(raw: bytes, label: str) -> list[str]:
    """Pure-stdlib bounded ``.xlsx`` integrity and formula-error check."""
    if len(raw) > MAX_XLSX_BYTES:
        return [f"INVALID_XLSX: {label} (file exceeds {MAX_XLSX_BYTES} byte limit)"]
    if not raw:
        return [f"INVALID_XLSX: {label} (empty file)"]

    findings: list[str] = []
    budget = [MAX_XLSX_TOTAL_XML_BYTES]

    try:
        with zipfile.ZipFile(io.BytesIO(raw), "r") as zf:
            names = zf.namelist()
            wb_member = _find_member_case_insensitive(names, "xl/workbook.xml")
            if wb_member is None:
                return [f"INVALID_XLSX: {label} (missing xl/workbook.xml)"]

            try:
                wb_xml = _read_zip_member_bounded(
                    zf, wb_member, MAX_XLSX_MEMBER_XML_BYTES, budget
                )
                wb_root = ET.fromstring(wb_xml)
            except (
                ET.ParseError,
                zipfile.BadZipFile,
                zlib.error,
                RuntimeError,
                _BoundedReadError,
            ) as exc:
                return [f"INVALID_XLSX: {label} (workbook.xml: {exc})"]

            rels_map: dict[str, str] = {}
            rels_member = _find_member_case_insensitive(
                names, "xl/_rels/workbook.xml.rels"
            )
            if rels_member is not None:
                try:
                    rels_xml = _read_zip_member_bounded(
                        zf, rels_member, MAX_XLSX_MEMBER_XML_BYTES, budget
                    )
                    rels_root = ET.fromstring(rels_xml)
                    for rel_elem in rels_root.iter():
                        if _local_tag(rel_elem.tag) == "Relationship":
                            rid = rel_elem.attrib.get("Id")
                            target = rel_elem.attrib.get("Target")
                            if rid and target:
                                rels_map[rid] = _normalize_sheet_target(target)
                except (
                    ET.ParseError,
                    zipfile.BadZipFile,
                    zlib.error,
                    RuntimeError,
                    _BoundedReadError,
                ) as exc:
                    return [f"INVALID_XLSX: {label} (workbook.xml.rels: {exc})"]

            sheets: list[tuple[str, str]] = []
            for idx, elem in enumerate(wb_root.iter(), start=1):
                if _local_tag(elem.tag) != "sheet":
                    continue
                sname = elem.attrib.get("name") or f"Sheet{len(sheets) + 1}"
                rid = None
                for attr_k, attr_v in elem.attrib.items():
                    if _local_tag(attr_k) == "id":
                        rid = attr_v
                        break
                target = (
                    rels_map.get(rid)
                    if rid and rid in rels_map
                    else f"xl/worksheets/sheet{len(sheets) + 1}.xml"
                )
                sheets.append((sname, target))
                if len(sheets) >= MAX_XLSX_SHEETS:
                    break

            if not sheets:
                return [f"EMPTY_XLSX: {label}"]

            shared_strings: list[str] = []
            ss_member = _find_member_case_insensitive(names, "xl/sharedStrings.xml")
            if ss_member is not None:
                try:
                    ss_xml = _read_zip_member_bounded(
                        zf, ss_member, MAX_XLSX_MEMBER_XML_BYTES, budget
                    )
                    shared_strings = _parse_shared_strings(ss_xml)
                except (
                    ET.ParseError,
                    zipfile.BadZipFile,
                    zlib.error,
                    RuntimeError,
                    _BoundedReadError,
                ) as exc:
                    return [f"INVALID_XLSX: {label} (sharedStrings.xml: {exc})"]

            total_populated_cells = 0
            for sname, target in sheets:
                ws_member = _find_member_case_insensitive(names, target)
                if ws_member is None:
                    findings.append(
                        f"INVALID_XLSX: {label} (missing worksheet {sname!r}: {target})"
                    )
                    continue
                try:
                    ws_xml = _read_zip_member_bounded(
                        zf, ws_member, MAX_XLSX_MEMBER_XML_BYTES, budget
                    )
                    ws_root = ET.fromstring(ws_xml)
                except (
                    ET.ParseError,
                    zipfile.BadZipFile,
                    zlib.error,
                    RuntimeError,
                    _BoundedReadError,
                ) as exc:
                    findings.append(
                        f"INVALID_XLSX: {label} (worksheet {sname!r}: {exc})"
                    )
                    continue

                row_num = 0
                for row_elem in ws_root.iter():
                    if _local_tag(row_elem.tag) != "row":
                        continue
                    row_num += 1
                    col_num = 0
                    for cell in row_elem:
                        if _local_tag(cell.tag) != "c":
                            continue
                        col_num += 1
                        cell_ref = cell.attrib.get("r") or f"R{row_num}C{col_num}"
                        cell_type = cell.attrib.get("t", "")

                        v_text: str | None = None
                        f_text: str | None = None
                        is_text: str | None = None
                        for child in cell:
                            ctag = _local_tag(child.tag)
                            if ctag == "v" and child.text is not None:
                                v_text = child.text
                            elif ctag == "f" and child.text is not None:
                                f_text = child.text
                            elif ctag == "is":
                                parts = [
                                    t.text
                                    for t in child.iter()
                                    if _local_tag(t.tag) == "t" and t.text
                                ]
                                is_text = "".join(parts)

                        has_value = bool(
                            (v_text is not None and v_text.strip() != "")
                            or (f_text is not None and f_text.strip() != "")
                            or (is_text is not None and is_text.strip() != "")
                        )
                        if has_value:
                            total_populated_cells += 1
                        else:
                            continue

                        if cell_type == "e":
                            err_val = (v_text or "").strip() or "unknown"
                            findings.append(
                                f"XLSX_DEFECT: {label}!{sname}!{cell_ref} "
                                f"(formula error {err_val})"
                            )
                            continue

                        if cell_type == "s":
                            raw_idx = (v_text or "").strip()
                            try:
                                ss_idx = int(raw_idx)
                                if not (0 <= ss_idx < len(shared_strings)):
                                    raise IndexError(raw_idx)
                                text_val = shared_strings[ss_idx]
                            except (ValueError, IndexError):
                                findings.append(
                                    f"XLSX_DEFECT: {label}!{sname}!{cell_ref} "
                                    f"(invalid sharedStrings index {raw_idx!r})"
                                )
                                continue
                            issue = _classify_cell_value(text_val)
                            if issue:
                                findings.append(
                                    f"XLSX_DEFECT: {label}!{sname}!{cell_ref} ({issue})"
                                )
                            continue

                        if cell_type == "inlineStr":
                            issue = _classify_cell_value(is_text or "")
                            if issue:
                                findings.append(
                                    f"XLSX_DEFECT: {label}!{sname}!{cell_ref} ({issue})"
                                )
                            continue

                        # Numeric / cached formula / formula string result
                        if v_text is not None:
                            issue = _classify_cell_value(v_text)
                            if issue:
                                findings.append(
                                    f"XLSX_DEFECT: {label}!{sname}!{cell_ref} ({issue})"
                                )
                                continue
                            try:
                                num = float(v_text.strip())
                                if math.isnan(num) or math.isinf(num):
                                    findings.append(
                                        f"XLSX_DEFECT: {label}!{sname}!{cell_ref} "
                                        f"(non-finite float {v_text.strip()!r})"
                                    )
                            except ValueError:
                                pass

            if total_populated_cells == 0 and not any(
                f.startswith("INVALID_XLSX:") for f in findings
            ):
                findings.append(f"EMPTY_XLSX: {label}")
    except (zipfile.BadZipFile, OSError, zlib.error, RuntimeError, ValueError) as exc:
        return [f"INVALID_XLSX: {label} ({exc})"]

    return sorted(dict.fromkeys(findings))


def _inspect_zip_xlsx_members(zip_path: str, out: list[str]) -> None:
    """Inspects any non-empty .xlsx members inside a .zip deliverable."""
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            members = sorted(
                (
                    zi
                    for zi in zf.infolist()
                    if not zi.is_dir()
                    and not os.path.basename(zi.filename).startswith(".")
                    and not zi.filename.startswith("__MACOSX/")
                    and os.path.splitext(zi.filename)[1].lower() == ".xlsx"
                    and zi.file_size > 0
                ),
                key=lambda zi: zi.filename,
            )
            budget = [MAX_XLSX_BYTES]
            for zi in members:
                label = f"{zip_path}::{zi.filename}"
                try:
                    member_bytes = _read_zip_member_bounded(
                        zf, zi, MAX_XLSX_BYTES, budget
                    )
                except (
                    _BoundedReadError,
                    zipfile.BadZipFile,
                    zlib.error,
                    RuntimeError,
                ) as exc:
                    out.append(f"INVALID_XLSX: {label} ({exc})")
                    continue
                out.extend(inspect_xlsx_bytes(member_bytes, label))
    except (zipfile.BadZipFile, OSError, zlib.error, RuntimeError, ValueError):
        # Corrupt outer ZIP is already reported by frozen pre_exit_gate.
        return


def inspect_deliverables_extended(
    roots: Sequence[str] = DEFAULT_ROOTS,
    input_snapshot: dict[str, Any] | None = None,
    final_reply: str = "",
) -> dict[str, Any]:
    """Runs frozen ``pre_exit_gate.inspect_workspace`` plus deterministic ``.xlsx`` checks."""
    snap = input_snapshot or {}
    base = pre_exit_gate.inspect_workspace(list(roots), snap, final_reply)

    base_findings = list(base.get("findings") or [])
    checked_files = sorted(dict.fromkeys(base.get("checked_files") or []))

    # Collect visible workspace files and per-file sizes for monotonic comparison & rollback.
    workspace_files: list[str] = []
    seen_ws: set[str] = set()
    for fp in pre_exit_gate._walk(list(roots)):
        if fp not in seen_ws:
            seen_ws.add(fp)
            workspace_files.append(fp)
    workspace_files.sort()

    file_sizes: dict[str, int] = {}
    xlsx_findings: list[str] = []
    for fp in checked_files:
        try:
            sz = int(os.stat(fp).st_size)
        except OSError:
            continue
        file_sizes[fp] = sz
        if sz == 0:
            continue
        ext = os.path.splitext(fp)[1].lower()
        if ext == ".xlsx":
            if sz > MAX_XLSX_BYTES:
                xlsx_findings.append(
                    f"INVALID_XLSX: {fp} (file exceeds {MAX_XLSX_BYTES} byte limit)"
                )
            else:
                try:
                    raw = Path(fp).read_bytes()
                except OSError as exc:
                    xlsx_findings.append(f"INVALID_XLSX: {fp} ({exc})")
                else:
                    xlsx_findings.extend(inspect_xlsx_bytes(raw, fp))
        elif ext == ".zip":
            _inspect_zip_xlsx_members(fp, xlsx_findings)

    all_findings = sorted(dict.fromkeys([*base_findings, *xlsx_findings]))
    # Account for any findings truncated by frozen pre_exit_gate before our merge.
    base_overflow = max(
        0, int(base.get("total_findings", len(base_findings))) - len(base_findings)
    )
    total_findings = len(all_findings) + base_overflow

    return {
        "findings": all_findings[:MAX_FINDINGS],
        "total_findings": total_findings,
        "checked_files": checked_files,
        "file_sizes": file_sizes,
        "workspace_files": workspace_files,
        "gate_error": None,
    }


def _finding_file_path(
    finding: str, known_files: set[str] | None = None
) -> str | None:
    """Extracts the deliverable file path referenced by a finding string."""
    if ": " not in finding:
        return None
    _, rest = finding.split(": ", 1)
    rest = rest.strip()
    if not rest:
        return None

    if known_files:
        best: str | None = None
        for fp in known_files:
            if (
                rest == fp
                or rest.startswith(fp + ":")
                or rest.startswith(fp + "!")
                or rest.startswith(fp + " ")
            ):
                if best is None or len(fp) > len(best):
                    best = fp
        if best is not None:
            return best

    # Fallback heuristic for synthetic unit-test findings without checked_files match.
    if rest.startswith("no newly created"):
        return None
    token = rest.split(" (", 1)[0].strip()
    if "::" in token:
        token = token.split("::", 1)[0]
    if "!" in token:
        token = token.split("!", 1)[0]
    # Split JSON/CSV key suffixes like `/app/a.json:$.k` while keeping `C:\...` intact.
    colon_idx = token.find(":", 2)
    if colon_idx != -1:
        token = token[:colon_idx]
    return token or None


def compare_repair_outcome(
    before_result: dict[str, Any], after_result: dict[str, Any]
) -> dict[str, Any]:
    """Strict monotonic defect comparator deciding whether to accept or roll back a repair."""
    before_findings = list(before_result.get("findings") or [])
    after_findings = list(after_result.get("findings") or [])
    before_count = int(before_result.get("total_findings", len(before_findings)))
    after_count = int(after_result.get("total_findings", len(after_findings)))

    before_checked = set(before_result.get("checked_files") or [])
    after_checked = set(after_result.get("checked_files") or [])
    before_sizes: dict[str, int] = dict(before_result.get("file_sizes") or {})
    after_sizes: dict[str, int] = dict(after_result.get("file_sizes") or {})
    known_files = before_checked | after_checked

    if after_result.get("gate_error"):
        return {
            "accepted": False,
            "should_rollback": True,
            "reason": f"post_repair_gate_error:{after_result['gate_error']}",
            "before_findings_count": before_count,
            "after_findings_count": after_count,
            "regressed_files": [],
            "missing_deliverables": [],
            "emptied_deliverables": [],
        }

    # Determine previously defective, empty, valid, and clean deliverables.
    before_defective: set[str] = set()
    before_empty: set[str] = set()
    for f in before_findings:
        fp = _finding_file_path(f, known_files)
        if fp is not None:
            before_defective.add(fp)
            if f.startswith("MISSING_OR_EMPTY:"):
                before_empty.add(fp)

    before_valid_files = {
        fp
        for fp in before_checked
        if before_sizes.get(fp, 1) > 0 and fp not in before_empty
    }
    before_clean_files = before_valid_files - before_defective

    missing_deliverables = sorted(
        fp for fp in before_valid_files if fp not in after_checked
    )
    emptied_deliverables = sorted(
        fp
        for fp in before_valid_files
        if fp in after_checked
        and (
            after_sizes.get(fp, 1) == 0
            or any(
                f.startswith("MISSING_OR_EMPTY:")
                and _finding_file_path(f, known_files) == fp
                for f in after_findings
            )
        )
    )

    after_defective: set[str] = set()
    for f in after_findings:
        fp = _finding_file_path(f, known_files)
        if fp is not None:
            after_defective.add(fp)
    regressed_files = sorted(
        fp for fp in before_clean_files if fp in after_defective
    )

    if missing_deliverables:
        return {
            "accepted": False,
            "should_rollback": True,
            "reason": f"missing_deliverables:{','.join(missing_deliverables)}",
            "before_findings_count": before_count,
            "after_findings_count": after_count,
            "regressed_files": regressed_files,
            "missing_deliverables": missing_deliverables,
            "emptied_deliverables": emptied_deliverables,
        }

    if emptied_deliverables:
        return {
            "accepted": False,
            "should_rollback": True,
            "reason": f"emptied_deliverables:{','.join(emptied_deliverables)}",
            "before_findings_count": before_count,
            "after_findings_count": after_count,
            "regressed_files": regressed_files,
            "missing_deliverables": missing_deliverables,
            "emptied_deliverables": emptied_deliverables,
        }

    if regressed_files:
        return {
            "accepted": False,
            "should_rollback": True,
            "reason": f"regression_on_clean_file:{','.join(regressed_files)}",
            "before_findings_count": before_count,
            "after_findings_count": after_count,
            "regressed_files": regressed_files,
            "missing_deliverables": missing_deliverables,
            "emptied_deliverables": emptied_deliverables,
        }

    if after_count == 0:
        return {
            "accepted": True,
            "should_rollback": False,
            "reason": "all_defects_resolved",
            "before_findings_count": before_count,
            "after_findings_count": 0,
            "regressed_files": [],
            "missing_deliverables": [],
            "emptied_deliverables": [],
        }

    if after_count >= before_count:
        return {
            "accepted": False,
            "should_rollback": True,
            "reason": f"zero_progress:{before_count}->{after_count}",
            "before_findings_count": before_count,
            "after_findings_count": after_count,
            "regressed_files": [],
            "missing_deliverables": [],
            "emptied_deliverables": [],
        }

    return {
        "accepted": True,
        "should_rollback": False,
        "reason": f"strict_improvement:{before_count}->{after_count}",
        "before_findings_count": before_count,
        "after_findings_count": after_count,
        "regressed_files": [],
        "missing_deliverables": [],
        "emptied_deliverables": [],
    }


def build_d_evg_repair_prompt(findings: Sequence[str]) -> str:
    """Builds a concise, surgical repair prompt listing only concrete D-EVG defects."""
    bounded = [str(f).strip() for f in findings if str(f).strip()][:MAX_FINDINGS]
    bullets = "\n".join(f"- {item}" for item in bounded)
    return (
        "Automated read-only deterministic verification (D-EVG) found these "
        "concrete deliverable defects:\n"
        f"{bullets}\n\n"
        "Fix ONLY these listed defects and re-verify the modified file(s). "
        "Do not rewrite, delete, or alter already-valid deliverables unless "
        "required to fix a listed defect. Then provide your concise final "
        "summary reply without calling a tool."
    )


if __name__ == "__main__":
    req = json.loads(sys.stdin.read() or "{}")
    action = req.get("action") or "inspect"
    req_roots = req.get("roots") or DEFAULT_ROOTS
    if action == "snapshot":
        result = pre_exit_gate.snapshot_workspace(req_roots)
    else:
        result = inspect_deliverables_extended(
            req_roots,
            req.get("input_snapshot") or {},
            req.get("final_reply") or "",
        )
    print(json.dumps(result))
