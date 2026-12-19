"""Shared Deterministic Extended Verification Gate (D-EVG), pure Python 3.12 stdlib.

Composes strictly ON TOP of the SHA-256 frozen ``harness/pre_exit_gate.py``
without modifying it. Adds bounded pure-stdlib ``.xlsx`` integrity and
formula-error checks (including ``.xlsx`` members inside ``.zip`` deliverables),
strict monotonic repair comparison, and surgical repair prompt construction.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime
import hashlib
import io
import math
import os
from pathlib import Path
import posixpath
import re
from types import FunctionType, SimpleNamespace
from typing import Any
from urllib.parse import unquote, urlsplit
import xml.etree.ElementTree as ET
import zipfile
import zlib

try:
    from harness import pre_exit_gate
except ImportError:  # standalone container script alongside pre_exit_gate.py
    import pre_exit_gate  # type: ignore[no-redef]

MAX_FINDINGS = pre_exit_gate.MAX_FINDINGS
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
MAX_ZIP_MEMBERS = 4096
MAX_DECOMPRESSED_BYTES = 64 * 1024 * 1024
MAX_WORKSPACE_READ_BYTES = 128 * 1024 * 1024
MAX_STRUCTURED_BYTES = 8 * 1024 * 1024
STRUCTURED_EXTS = (".json", ".csv", ".tsv")
_READ_CHUNK_BYTES = 65536
_ZIP_ERRORS = (zipfile.BadZipFile, zlib.error, RuntimeError, EOFError, OSError, ValueError)
_OPC_REL = "{http://schemas.openxmlformats.org/package/2006/relationships}"
_OPC_CT = "{http://schemas.openxmlformats.org/package/2006/content-types}"
_DOC_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_STRICT_REL = "http://purl.oclc.org/ooxml/officeDocument/relationships"
_SHEETS = {
    "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}": _DOC_REL,
    "{http://purl.oclc.org/ooxml/spreadsheetml/main}": _STRICT_REL,
}
_XLSX_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml."
_NUMERIC = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
_RUN_PROPERTIES = frozenset({
    "rFont", "charset", "family", "b", "i", "strike", "outline", "shadow",
    "condense", "extend", "color", "sz", "u", "vertAlign", "scheme",
})


class _BoundedReadError(RuntimeError):
    """Raised when a file or member exceeds safety byte bounds."""


def workspace_file_read_limit(path: str) -> int:
    ext = os.path.splitext(path)[1].lower()
    if ext in STRUCTURED_EXTS:
        return MAX_STRUCTURED_BYTES
    return MAX_XLSX_BYTES if ext in (".xlsx", ".zip") else 0


def ordered_workspace_paths(walked, cited):
    return sorted(set(walked).union(cited))


class _BoundedZipFile(zipfile.ZipFile):
    def __init__(self, source: bytes):
        if len(source) > MAX_XLSX_BYTES:
            raise _BoundedReadError("ZIP file exceeds byte limit")
        stream = io.BytesIO(source)
        end = zipfile._EndRecData(stream)
        if end and (end[zipfile._ECD_ENTRIES_TOTAL] > MAX_ZIP_MEMBERS
                    or end[zipfile._ECD_SIZE] > 4 * 1024 * 1024):
            raise _BoundedReadError("ZIP central directory exceeds limits")
        super().__init__(stream)
        members = self.infolist()
        if (
            len(members) > MAX_ZIP_MEMBERS
            or sum(info.file_size for info in members) > MAX_DECOMPRESSED_BYTES
            or any(info.file_size > MAX_STRUCTURED_BYTES
                   and posixpath.splitext(info.filename)[1].lower() in STRUCTURED_EXTS
                   for info in members)
        ):
            self.close()
            raise _BoundedReadError("ZIP exceeds archive limits")
        if len(self.NameToInfo) != len(members) or any(
            info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
            for info in members
        ):
            self.close()
            raise zipfile.BadZipFile("duplicate member or unsupported compression")

    def check_member(self, info: zipfile.ZipInfo) -> None:
        with self.open(info) as handle:
            while handle.read(_READ_CHUNK_BYTES):
                pass

    def testzip(self):
        for info in self.infolist():
            try:
                self.check_member(info)
            except _ZIP_ERRORS:
                return info.filename
        return None


class _SpreadsheetXML(ET.TreeBuilder):
    def doctype(self, name, pubid, system):
        raise ValueError("DOCTYPE is not permitted in spreadsheet parts")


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


def _part_target(source: str, target: str) -> str:
    uri = urlsplit(target)
    if uri.scheme or uri.netloc or uri.query or uri.fragment:
        raise ValueError("relationship target must be an internal part")
    path = unquote(uri.path, errors="strict")
    if not path or "\\" in path or "\0" in path:
        raise ValueError("invalid relationship part name")
    joined = posixpath.join(posixpath.dirname(source), path).removeprefix("/")
    part = posixpath.normpath(joined)
    if part in (".", "..") or part.startswith(("../", "/")):
        raise ValueError("relationship target is outside the package")
    return part


def _relationships(root: ET.Element) -> dict[str, ET.Element]:
    if root.tag != _OPC_REL + "Relationships":
        raise ValueError("invalid relationship part")
    relationships = {}
    for rel in root:
        rid = rel.get("Id")
        if rel.tag != _OPC_REL + "Relationship" or not rid or rid in relationships:
            raise ValueError("invalid or duplicate relationship ID")
        relationships[rid] = rel
    return relationships


def _element_children(element, ns, order, repeated=()):
    if (element.text or "").strip():
        raise ValueError("unexpected text in spreadsheet element")
    last = -1
    for child in element:
        tag = child.tag.removeprefix(ns)
        if not child.tag.startswith(ns) or tag not in order:
            raise ValueError("unexpected spreadsheet child")
        index = order.index(tag)
        if index < last or (index == last and tag not in repeated):
            raise ValueError("unexpected order or duplicate spreadsheet child")
        if (child.tail or "").strip():
            raise ValueError("unexpected text after spreadsheet child")
        last = index
    return element


def _leaf_text(element: ET.Element) -> str:
    if len(element):
        raise ValueError("unexpected child in spreadsheet text")
    return element.text or ""


def _validate_extensions(element: ET.Element, ns: str) -> None:
    for extension in _element_children(element, ns, ("ext",), ("ext",)):
        if (not extension.get("uri") or len(extension) > 1 or (extension.text or "").strip()
                or any((child.tail or "").strip() for child in extension)):
            raise ValueError("invalid spreadsheet extension")


def _rich_text(root: ET.Element, ns: str) -> str:
    parts = []
    for child in _element_children(root, ns, ("t", "r", "rPh", "phoneticPr"), ("r", "rPh")):
        if child.tag == ns + "t":
            parts.append(_leaf_text(child))
        elif child.tag in (ns + "r", ns + "rPh"):
            order = ("rPr", "t") if child.tag == ns + "r" else ("t",)
            run = _element_children(child, ns, order)
            if len(run) == 0 or run[-1].tag != ns + "t":
                raise ValueError("rich string run is missing text")
            if len(run) == 2:
                props = run[0]
                if (props.text or "").strip() or any(
                    not prop.tag.startswith(ns) or prop.tag.removeprefix(ns) not in _RUN_PROPERTIES
                    or (prop.tail or "").strip() or _leaf_text(prop).strip()
                    for prop in props
                ):
                    raise ValueError("invalid rich string run properties")
            value = _leaf_text(run[-1])
            if child.tag == ns + "r":
                parts.append(value)
        elif len(child) or (child.text or "").strip():
            raise ValueError("unexpected phonetic properties content")
    return "".join(parts)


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
        return [f"UNVERIFIED_XLSX: {label} (file exceeds {MAX_XLSX_BYTES} byte limit)"]
    if not raw:
        return [f"INVALID_XLSX: {label} (empty file)"]

    findings: list[str] = []
    budget = [MAX_XLSX_TOTAL_XML_BYTES]

    try:
        with _BoundedZipFile(raw) as zf:
            def read_xml(part: str) -> ET.Element:
                return ET.fromstring(
                    _read_zip_member_bounded(zf, part, MAX_XLSX_MEMBER_XML_BYTES, budget),
                    parser=ET.XMLParser(target=_SpreadsheetXML()),
                )

            types = read_xml("[Content_Types].xml")
            if types.tag != _OPC_CT + "Types":
                raise ValueError("invalid content types part")
            overrides = {}
            defaults = {}
            for entry in types:
                if entry.tag == _OPC_CT + "Override":
                    key = entry.attrib["PartName"].lower()
                    value = entry.attrib["ContentType"]
                    target = overrides
                    if not key.startswith("/"):
                        raise ValueError("invalid content types part name")
                elif entry.tag == _OPC_CT + "Default":
                    key = entry.attrib["Extension"].lower()
                    value = entry.attrib["ContentType"]
                    target = defaults
                else:
                    raise ValueError("invalid content types declaration")
                if not key or not value or key in target:
                    raise ValueError("duplicate or invalid content types declaration")
                target[key] = value

            def require_type(part: str, expected: str) -> None:
                part = part.lower()
                actual = overrides.get("/" + part, defaults.get(part.rsplit(".", 1)[-1]))
                if actual != expected:
                    raise ValueError("incorrect or missing part content type")

            def target_of(rel: ET.Element, source: str) -> str:
                if rel.get("TargetMode", "Internal") != "Internal":
                    raise ValueError("external spreadsheet relationship")
                return _part_target(source, rel.attrib["Target"])

            rel_type = "application/vnd.openxmlformats-package.relationships+xml"
            require_type("_rels/.rels", rel_type)
            office = [
                rel for rel in _relationships(read_xml("_rels/.rels")).values()
                if rel.get("Type") in {f"{ns}/officeDocument" for ns in _SHEETS.values()}
            ]
            if len(office) != 1:
                raise ValueError("expected one officeDocument relationship")
            workbook = target_of(office[0], "")
            require_type(workbook, _XLSX_TYPE + "sheet.main+xml")
            wb_root = read_xml(workbook)
            ns = wb_root.tag.removesuffix("workbook")
            if wb_root.tag != ns + "workbook" or ns not in _SHEETS:
                raise ValueError("invalid workbook part")
            rel_ns = _SHEETS[ns]
            sheets = wb_root.findall(f"{ns}sheets/{ns}sheet")
            if len(sheets) > MAX_XLSX_SHEETS:
                return [f"UNVERIFIED_XLSX: {label} (sheet limit exceeded)"]
            sheet_names = set()
            sheet_ids = set()
            sheet_rel_ids = set()
            for sheet in sheets:
                name = sheet.get("name")
                sheet_id = sheet.get("sheetId")
                rel_id = sheet.get(f"{{{rel_ns}}}id")
                if (not name or not rel_id or not re.fullmatch(r"[0-9]+", sheet_id or "")
                        or int(sheet_id) <= 0 or name.casefold() in sheet_names
                        or int(sheet_id) in sheet_ids or rel_id in sheet_rel_ids):
                    raise ValueError("duplicate or invalid sheet identity")
                sheet_names.add(name.casefold())
                sheet_ids.add(int(sheet_id))
                sheet_rel_ids.add(rel_id)
            folder, filename = posixpath.split(workbook)
            rel_part = posixpath.join(folder, "_rels", filename + ".rels")
            rels = {}
            if sheets or rel_part in zf.NameToInfo:
                require_type(rel_part, rel_type)
                rels = _relationships(read_xml(rel_part))
            shared_strings: list[str] = []
            shared = [rel for rel in rels.values() if rel.get("Type") == rel_ns + "/sharedStrings"]
            if len(shared) > 1:
                raise ValueError("multiple shared string parts")
            if shared:
                part = target_of(shared[0], workbook)
                require_type(part, _XLSX_TYPE + "sharedStrings+xml")
                shared_root = read_xml(part)
                if shared_root.tag != ns + "sst":
                    raise ValueError("invalid shared strings part")
                for item in _element_children(shared_root, ns, ("si", "extLst"), ("si",)):
                    if item.tag == ns + "si":
                        shared_strings.append(_rich_text(item, ns))
                    else:
                        _validate_extensions(item, ns)

            sheet_parts = set()
            resolved_sheets = []
            for sheet in sheets:
                rel = rels[sheet.attrib[f"{{{rel_ns}}}id"]]
                sheet_type = rel.get("Type")
                if sheet_type not in (rel_ns + "/worksheet", rel_ns + "/chartsheet"):
                    raise ValueError("invalid sheet relationship")
                part = target_of(rel, workbook)
                if part.lower() in sheet_parts:
                    raise ValueError("multiple sheets reference the same part")
                sheet_parts.add(part.lower())
                resolved_sheets.append((sheet.attrib["name"], sheet_type.rsplit("/", 1)[1], part))

            total_populated_cells = 0
            for sname, kind, part in resolved_sheets:
                require_type(part, _XLSX_TYPE + kind + "+xml")
                ws_root = read_xml(part)
                if ws_root.tag != ns + kind:
                    raise ValueError("invalid sheet part")
                if kind == "chartsheet":
                    continue
                if ws_root.find(ns + "sheetData") is None:
                    raise ValueError("invalid worksheet part")

                row_num = 0
                for row_elem in ws_root.findall(f"{ns}sheetData/{ns}row"):
                    row_num += 1
                    col_num = 0
                    for cell in row_elem:
                        if cell.tag != ns + "c":
                            continue
                        col_num += 1
                        cell_ref = cell.attrib.get("r") or f"R{row_num}C{col_num}"
                        cell_type = cell.attrib.get("t", "n")

                        children = {
                            child.tag.removeprefix(ns): child
                            for child in _element_children(cell, ns, ("f", "v", "is", "extLst"))
                        }
                        has_inline = "is" in children
                        if has_inline != (cell_type == "inlineStr") or (
                            has_inline and ("f" in children or "v" in children)
                        ):
                            raise ValueError("invalid inline string cell structure")
                        if "extLst" in children:
                            _validate_extensions(children["extLst"], ns)
                        formula = _leaf_text(children["f"]).strip() if "f" in children else ""
                        raw_value = _leaf_text(children["v"]) if "v" in children else ""
                        value = _rich_text(children["is"], ns).strip() if has_inline else raw_value.strip()
                        issue = None
                        if cell_type not in {"n", "s", "inlineStr", "str", "b", "e", "d"}:
                            raise ValueError("unknown cell type")
                        elif cell_type == "s":
                            try:
                                if not re.fullmatch(r"[0-9]+", value):
                                    raise ValueError
                                value = shared_strings[int(value)].strip()
                            except (IndexError, ValueError):
                                raise ValueError("invalid sharedStrings index") from None
                        elif cell_type == "b" and value not in {"0", "1"}:
                            raise ValueError("invalid boolean cell")
                        elif cell_type == "e":
                            issue = f"formula error {value or 'unknown'}"
                        elif cell_type == "d":
                            try:
                                if "T" in value:
                                    datetime.fromisoformat(value)
                                else:
                                    date.fromisoformat(value)
                            except ValueError:
                                raise ValueError("invalid date cell") from None
                        elif cell_type == "n" and raw_value:
                            if not _NUMERIC.fullmatch(raw_value):
                                raise ValueError("invalid numeric cell")
                            if not math.isfinite(float(raw_value)):
                                raise ValueError("non-finite float")
                        if value or formula:
                            total_populated_cells += 1
                        issue = issue or _classify_cell_value(value)
                        if issue:
                            findings.append(f"XLSX_DEFECT: {label}!{sname}!{cell_ref} ({issue})")

            if zf.testzip() is not None:
                raise zipfile.BadZipFile("CRC error")
            if total_populated_cells == 0:
                findings.append(f"EMPTY_XLSX: {label}")
    except _BoundedReadError as exc:
        return [f"UNVERIFIED_XLSX: {label} ({exc})"]
    except (ET.ParseError, KeyError, *_ZIP_ERRORS) as exc:
        return [f"INVALID_XLSX: {label} ({exc})"]

    return sorted(dict.fromkeys(findings))


def _structured_issues(raw, label, ext, templates):
    findings = []
    if ext == ".json":
        pre_exit_gate._check_json(raw, label, templates.get("json") or {}, findings)
    else:
        pre_exit_gate._check_csv(raw, label, "\t" if ext == ".tsv" else ",",
                                 templates.get("csv") or {}, findings)
    invalid = bool(findings) and findings[0].startswith((
        "INVALID_JSON:", f"CSV_DEFECT: {label} (parse error:",
    ))
    return findings, invalid


def _inspect_zip_members(raw, path, templates, track_workbook):
    findings = []
    members = set()
    invalid_members = set()
    defective_members = set()
    unreadable_members = set()
    crc_failed = False
    with _BoundedZipFile(raw) as zf:
        budget = [MAX_DECOMPRESSED_BYTES]
        for info in sorted(zf.infolist(), key=lambda zi: zi.filename):
            name = info.filename
            visible = (
                not info.is_dir() and not posixpath.basename(name).startswith(".")
                and not name.startswith("__MACOSX/")
            )
            if visible:
                members.add(name)
            label = f"{path}::{name}"
            ext = posixpath.splitext(name)[1].lower()
            structured = ext in STRUCTURED_EXTS
            try:
                if visible and info.file_size and (structured or ext == ".xlsx"):
                    data = _read_zip_member_bounded(zf, info, workspace_file_read_limit(name), budget)
                else:
                    zf.check_member(info)
                    data = b""
            except _BoundedReadError:
                raise
            except _ZIP_ERRORS:
                crc_failed = True
                unreadable_members.add(name)
                invalid_members.add(name)
                defective_members.add(name)
                if visible and ext == ".xlsx" and info.file_size:
                    findings.append(f"INVALID_XLSX: {label} (unreadable ZIP member)")
                continue
            if not visible:
                continue
            if not info.file_size:
                issues, invalid = [f"MISSING_OR_EMPTY: {label}"], True
            elif structured:
                issues, invalid = _structured_issues(data, label, ext, templates)
            elif ext == ".xlsx":
                issues = inspect_xlsx_bytes(data, label)
                track_workbook(path, name, issues)
                invalid = any(issue.startswith(("INVALID_XLSX:", "UNVERIFIED_XLSX:")) for issue in issues)
            else:
                continue
            findings.extend(issues)
            if issues:
                defective_members.add(name)
            if invalid:
                invalid_members.add(name)
    if crc_failed:
        findings.append(f"INVALID_ZIP: {path} (CRC error)")
    elif not members:
        findings.append(f"INVALID_ZIP: {path} (empty archive)")
    return findings, members, invalid_members, defective_members, unreadable_members


_ARCHIVE_MEMBER_CITATION = re.compile(r"""([^\s`'"\)\],;:*<>]+)""")


def _citations(final_reply: str) -> set[tuple[str, str]]:
    citations = set()
    for match in pre_exit_gate.CITED_RE.finditer(final_reply):
        path = match[1].rstrip(".")
        member = ""
        if path.lower().endswith(".zip") and final_reply.startswith("::", match.end()):
            start = match.end() + 2
            opening = final_reply[match.start() - 1] if match.start() else ""
            if opening in ("`", "'", '"'):
                end = final_reply.find(opening, start)
                member = final_reply[start:end] if end >= 0 else ""
            else:
                found = _ARCHIVE_MEMBER_CITATION.match(final_reply, start)
                member = found[1].rstrip(".") if found else ""
        if not pre_exit_gate._is_scratch(path) and "/.../" not in path:
            citations.add((path, member))
    return citations


def cited_paths(final_reply: str) -> list[str]:
    return sorted({path for path, _ in _citations(final_reply)})


def _frozen_view(walked, files, *, snapshot_read=None):
    def get_stat(path):
        if path not in files:
            raise FileNotFoundError(path)
        size, mtime, _, _ = files[path]
        return SimpleNamespace(st_size=size, st_mtime_ns=mtime)

    overrides = {
        "MAX_FINDINGS": None,
        "_walk": lambda _roots: iter(walked),
        "os": SimpleNamespace(
            stat=get_stat,
            path=SimpleNamespace(
                basename=os.path.basename,
                splitext=os.path.splitext if snapshot_read is not None else lambda path: (path, ""),
                realpath=lambda path: files[path][2],
            ),
        ),
    }
    if snapshot_read is not None:
        overrides["Path"] = lambda path: SimpleNamespace(read_bytes=lambda: snapshot_read(path))
    return overrides


def _local_view(roots, final_reply):
    try:
        from harness import snapshot
    except ImportError:
        import snapshot

    allowed = snapshot._normalize_roots(roots)
    if not allowed:
        raise ValueError("no workspace roots")
    def fail(exc):
        raise exc

    walked = []
    for root in allowed:
        for directory, dirs, names in os.walk(root, onerror=fail):
            folder = Path(directory)
            snapshot._check_parents(folder)
            if snapshot._entry_kind(folder) != "directory":
                raise ValueError("workspace directory changed during inspection")
            dirs[:] = [d for d in dirs if not d.startswith(".") and d not in pre_exit_gate.PRUNE_DIRS
                       and snapshot._entry_kind(folder / d) == "directory"]
            walked.extend(os.path.join(directory, name) for name in sorted(names)
                          if not name.startswith("."))
    walked = list(dict.fromkeys(walked))
    files = {}
    for path in dict.fromkeys([*walked, *cited_paths(final_reply)]):
        if ".git" in Path(path).parts:
            continue
        try:
            _, _, leaf = snapshot._match_root_and_check_regular(allowed, path)
            st = leaf.lstat()
        except (FileNotFoundError, ValueError):
            continue
        files[path] = [st.st_size, st.st_mtime_ns, str(leaf), True]

    total = 0

    def read(path):
        nonlocal total
        _, _, leaf = snapshot._match_root_and_check_regular(allowed, path)
        limit = min(workspace_file_read_limit(path), MAX_WORKSPACE_READ_BYTES - total)
        try:
            raw = snapshot._read_regular_bounded(leaf, limit)
        except ValueError as exc:
            raise _BoundedReadError("workspace read exceeds limits") from exc
        total += len(raw)
        return raw

    return walked, files, read


def snapshot_workspace(roots: Sequence[str]) -> dict[str, Any]:
    walked, files, read = _local_view(roots, "")
    frozen = FunctionType(
        pre_exit_gate.snapshot_workspace.__code__,
        {**vars(pre_exit_gate), **_frozen_view(sorted(walked), files, snapshot_read=read)},
    )
    return frozen(list(roots))


def inspect_workspace_view(roots, walked, files, read, input_snapshot, final_reply):
    citations = _citations(final_reply)
    candidates = ordered_workspace_paths(walked, (path for path, _ in citations))
    overrides = _frozen_view(candidates, files)
    frozen = FunctionType(
        pre_exit_gate.inspect_workspace.__code__,
        {**vars(pre_exit_gate), **overrides},
    )
    base = frozen(roots, input_snapshot, "")
    sizes = {path: files[path][0] for path in base["checked_files"]}
    sizes.update({
        path: files[path][0]
        for path, member in citations if member and path in files
    })
    by_artifact = {
        finding.removeprefix("MISSING_OR_EMPTY: "): {finding}
        for finding in base["findings"] if base["checked_files"]
    }
    templates = input_snapshot.get("templates") or {}
    incomplete = False
    hashes = {}
    invalid_artifacts = set()
    archive_members = {}
    invalid_archive_members = {}
    clean_archive_members = {}
    unreadable_archive_members = {}
    empty_workbooks = []
    populated_workbooks = []

    def track_workbook(path, member, findings):
        if any(f.startswith(("INVALID_XLSX:", "UNVERIFIED_XLSX:")) for f in findings):
            return
        collection = empty_workbooks if any(f.startswith("EMPTY_XLSX:") for f in findings) else populated_workbooks
        collection.append([path, member])

    for path, size in sizes.items():
        ext = os.path.splitext(path)[1].lower()
        if not size or not workspace_file_read_limit(path):
            continue
        code = "UNVERIFIED_STRUCTURED_INPUT" if ext in STRUCTURED_EXTS else "UNVERIFIED_WORKBOOK_INPUT"
        try:
            raw = read(path)
        except _BoundedReadError:
            findings = [f"{code}: {path} (byte limit exceeded)"]
        except OSError:
            findings = [f"{code}: {path} (read failed)"]
        else:
            hashes[path] = hashlib.sha256(raw).hexdigest()
            if ext == ".xlsx":
                findings = inspect_xlsx_bytes(raw, path)
                track_workbook(path, None, findings)
            elif ext == ".zip":
                try:
                    findings, members, invalid, defective, unreadable = _inspect_zip_members(
                        raw, path, templates, track_workbook,
                    )
                except _BoundedReadError:
                    findings = [f"{code}: {path} (byte limit exceeded)"]
                except _ZIP_ERRORS as exc:
                    findings = [f"INVALID_ZIP: {path} ({exc})"]
                else:
                    archive_members[path] = sorted(members)
                    invalid_archive_members[path] = sorted(invalid)
                    clean_archive_members[path] = sorted(members - defective)
                    unreadable_archive_members[path] = sorted(unreadable)
            else:
                findings, invalid = _structured_issues(raw, path, ext, templates)
                if invalid:
                    invalid_artifacts.add(path)
        if findings:
            by_artifact.setdefault(path, set()).update(findings)
            unverified = any(f.startswith("UNVERIFIED_") for f in findings)
            incomplete |= unverified
            if unverified or any(f.startswith(f"INVALID_{ext[1:].upper()}: {path} (") for f in findings):
                invalid_artifacts.add(path)

    for path, member in citations:
        if path not in files or (member and member not in archive_members.get(path, ())):
            label = f"{path}::{member}" if member else path
            by_artifact.setdefault(path, set()).add(f"MISSING_OR_EMPTY: {label}")
    global_findings = set(base["findings"]) if not sizes and not by_artifact else set()
    display = sorted(global_findings | {f for items in by_artifact.values() for f in items})
    return {
        "findings": display[:MAX_FINDINGS],
        "repair_findings": [f for f in display if not f.startswith("UNVERIFIED_")][:MAX_FINDINGS],
        "defects": display,
        "total_findings": len(global_findings) + sum(map(len, by_artifact.values())),
        "checked_files": sorted(sizes),
        "file_sizes": sizes,
        "file_sha256": hashes,
        "defective_files": sorted(by_artifact),
        "invalid_artifacts": sorted(invalid_artifacts),
        "archive_members": archive_members,
        "empty_workbooks": empty_workbooks,
        "populated_workbooks": populated_workbooks,
        "invalid_archive_members": invalid_archive_members,
        "clean_archive_members": clean_archive_members,
        "unreadable_archive_members": unreadable_archive_members,
        "inspection_incomplete": incomplete,
        "gate_error": None,
    }


def inspect_deliverables_extended(
    roots: Sequence[str] = DEFAULT_ROOTS,
    input_snapshot: dict[str, Any] | None = None,
    final_reply: str = "",
) -> dict[str, Any]:
    walked, files, read = _local_view(roots, final_reply)
    return inspect_workspace_view(roots, walked, files, read, input_snapshot or {}, final_reply)


def captured_generation_matches(result: dict[str, Any], captured: dict[str, Any]) -> bool:
    hashes = result["file_sha256"]
    return all(
        path in captured and captured[path]["size_bytes"] == size
        and hashes.get(path, captured[path]["sha256"]) == captured[path]["sha256"]
        for path, size in result["file_sizes"].items()
    )


def compare_repair_outcome(
    before_result: dict[str, Any], after_result: dict[str, Any]
) -> dict[str, Any]:
    before_count = before_result["total_findings"]
    after_count = after_result["total_findings"]
    before_sizes = before_result["file_sizes"]
    after_sizes = after_result["file_sizes"]
    nonempty = {path for path, size in before_sizes.items() if size > 0}
    missing = sorted(before_sizes.keys() - after_sizes.keys())
    emptied = sorted(path for path in nonempty if after_sizes.get(path) == 0)
    clean = before_sizes.keys() - set(before_result["defective_files"])
    regressed = sorted(clean.intersection(after_result["defective_files"]))
    invalidated = set(after_result.get("invalid_artifacts", ())) & (
        nonempty - set(before_result.get("invalid_artifacts", ()))
    )
    before_members = before_result.get("archive_members", {})
    after_members = after_result.get("archive_members", {})
    before_invalid = before_result.get("invalid_archive_members", {})
    after_invalid = after_result.get("invalid_archive_members", {})
    before_clean = before_result.get("clean_archive_members", {})
    after_clean = after_result.get("clean_archive_members", {})
    before_unreadable = before_result.get("unreadable_archive_members", {})
    after_unreadable = after_result.get("unreadable_archive_members", {})
    member_regressions = any(
        set(members) - set(after_members.get(path, ()))
        or set(after_invalid.get(path, ())) - set(before_invalid.get(path, ()))
        or set(before_clean.get(path, ())) - set(after_clean.get(path, ()))
        or bool(
            (set(members) - set(before_unreadable.get(path, ())))
            & set(after_unreadable.get(path, ()))
        )
        for path, members in before_members.items()
    )
    emptied_workbooks = {tuple(book) for book in before_result.get("populated_workbooks", ())} & {
        tuple(book) for book in after_result.get("empty_workbooks", ())
    }
    accepted = False
    if before_result.get("gate_error") or after_result.get("gate_error"):
        reason = "post_repair_gate_error"
    elif after_result.get("inspection_incomplete"):
        reason = "post_repair_inspection_incomplete"
    elif missing:
        reason = "missing_deliverables"
    elif emptied:
        reason = "emptied_deliverables"
    elif regressed:
        reason = "regression_on_clean_file"
    elif invalidated or member_regressions or emptied_workbooks:
        reason = "deliverable_integrity_regression"
    elif not set(after_result["defects"]) <= set(before_result["defects"]):
        reason = "new_defects_introduced"
    elif after_count >= before_count:
        reason = "zero_progress"
    else:
        accepted = True
        reason = "all_defects_resolved" if after_count == 0 else "strict_improvement"
    return {
        "accepted": accepted,
        "should_rollback": not accepted,
        "reason": reason,
        "before_findings_count": before_count,
        "after_findings_count": after_count,
        "regressed_files": regressed,
        "missing_deliverables": missing,
        "emptied_deliverables": emptied,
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


