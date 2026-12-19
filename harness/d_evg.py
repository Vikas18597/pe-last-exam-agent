"""Shared Deterministic Extended Verification Gate (D-EVG), pure Python 3.12 stdlib.

Composes strictly ON TOP of the SHA-256 frozen ``harness/pre_exit_gate.py``
without modifying it. Adds bounded pure-stdlib ``.xlsx`` integrity and
formula-error checks (including ``.xlsx`` members inside ``.zip`` deliverables),
strict monotonic repair comparison, and surgical repair prompt construction.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
import csv
from datetime import date, datetime
from functools import lru_cache, partial
import hashlib
import io
from itertools import groupby
import json
import math
import ntpath
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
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
MAX_DEFECT_IDENTITIES = 8192
MAX_FINDING_CHARS = 500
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
_CELL_REF = re.compile(r"([A-Za-z]{1,3})([1-9][0-9]{0,6})")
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
        if len(members) > MAX_ZIP_MEMBERS:
            self.close()
            raise _BoundedReadError("ZIP exceeds archive limits")
        self.duplicate_names = {name for name, count in
                                Counter(info.filename for info in members).items() if count > 1}


class _InvalidZipMember(zipfile.BadZipFile):
    pass


class _SpreadsheetXML(ET.TreeBuilder):
    def doctype(self, name, pubid, system):
        raise ValueError("DOCTYPE is not permitted in spreadsheet parts")


def _read_zip_member_bounded(
    zf: _BoundedZipFile,
    member: str | zipfile.ZipInfo,
    max_member_bytes: int,
    *budgets: list[int],
    collect: bool = True,
) -> bytes:
    info = zf.getinfo(member) if isinstance(member, str) else member
    if info.filename in zf.duplicate_names:
        raise _InvalidZipMember("duplicate member name")
    if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
        raise _InvalidZipMember("unsupported compression")
    if info.compress_type == zipfile.ZIP_STORED and info.compress_size != info.file_size:
        raise zipfile.BadZipFile(f"stored member {info.filename} has inconsistent lengths")
    if info.file_size > max_member_bytes:
        raise _BoundedReadError(
            f"member {info.filename} exceeds byte limit ({info.file_size} > {max_member_bytes})"
        )
    if any(info.file_size > budget[0] for budget in budgets):
        raise _BoundedReadError(
            f"expansion budget exhausted while reading {info.filename}"
        )
    for budget in budgets:
        budget[0] -= info.file_size
    buf = bytearray()
    total_read = 0
    crc = 0
    with zf.open(info, "r") as fh:
        decompress = (
            zlib.decompressobj(-zlib.MAX_WBITS) if info.compress_type == zipfile.ZIP_DEFLATED else None
        )
        remaining = info.compress_size
        while True:
            if decompress is None:
                chunk = fh.read(_READ_CHUNK_BYTES)
                if not chunk:
                    break
            else:
                data = decompress.unconsumed_tail
                if not data and remaining:
                    data = fh._fileobj.read(min(remaining, _READ_CHUNK_BYTES))
                    if not data:
                        raise zipfile.BadZipFile(f"truncated member {info.filename}")
                    remaining -= len(data)
                chunk = decompress.decompress(
                    data, min(_READ_CHUNK_BYTES, info.file_size - total_read + 1),
                )
                if decompress.eof and (remaining or decompress.unused_data):
                    raise zipfile.BadZipFile(f"trailing compressed data in {info.filename}")
                if not (chunk or data or decompress.eof):
                    raise zipfile.BadZipFile(f"incomplete compressed stream in {info.filename}")
            total_read += len(chunk)
            if total_read > info.file_size:
                raise zipfile.BadZipFile(f"member {info.filename} exceeds declared length")
            crc = zlib.crc32(chunk, crc)
            if collect:
                buf.extend(chunk)
            if decompress is not None and decompress.eof:
                break
    if total_read != info.file_size:
        raise zipfile.BadZipFile(f"member {info.filename} is shorter than declared length")
    if crc != info.CRC:
        raise zipfile.BadZipFile(f"CRC error in {info.filename}")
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


def _column_name(index: int) -> str:
    name = ""
    while index:
        index, letter = divmod(index - 1, 26)
        name = chr(ord("A") + letter) + name
    return name


def _xlsx_issues(raw: bytes, label: str, report, expansion: list[int] | None = None):
    """Pure-stdlib bounded ``.xlsx`` integrity and formula-error check."""
    budget = [MAX_XLSX_TOTAL_XML_BYTES]
    archive_budget = [MAX_DECOMPRESSED_BYTES] if expansion is None else expansion
    verified = set()
    part_digests = {}
    unreadable = set()
    present_sheets = set()
    populated_sheets = set()
    cached_formulas = set()
    uncached_formulas = set()
    invalid = None
    unverified = None
    part_invalid = False

    def unreadable_part(part, detail):
        unreadable.add(part)
        report(f"INVALID_XLSX: {label}!{part} ({detail})", ("INVALID_XLSX_PART_READ", part))

    try:
        def inspect_parts(zf):
            nonlocal invalid, unverified, part_invalid

            def read_part(part: str) -> bytes:
                try:
                    data = _read_zip_member_bounded(
                        zf, part, MAX_XLSX_MEMBER_XML_BYTES, budget, archive_budget,
                    )
                except _BoundedReadError:
                    raise
                except _InvalidZipMember as exc:
                    unreadable_part(part, str(exc))
                    raise
                except _ZIP_ERRORS:
                    unreadable_part(part, "CRC error")
                    raise _InvalidZipMember("CRC error") from None
                verified.add(part)
                part_digests[part] = hashlib.sha256(data).hexdigest()
                return data

            def parse_xml(data: bytes) -> ET.Element:
                try:
                    return ET.fromstring(data, parser=ET.XMLParser(target=_SpreadsheetXML()))
                except LookupError as exc:
                    raise ValueError(str(exc)) from exc

            def read_xml(part: str) -> ET.Element:
                return parse_xml(read_part(part))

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

            def content_type(part: str) -> str | None:
                part = part.lower()
                return overrides.get("/" + part, defaults.get(part.rsplit(".", 1)[-1]))

            def require_type(part: str, expected: str) -> None:
                if content_type(part) != expected:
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
            containers = wb_root.findall(ns + "sheets")
            if len(containers) != 1:
                raise ValueError("workbook must have exactly one sheets container")
            sheets = list(_element_children(containers[0], ns, ("sheet",), ("sheet",)))
            if len(sheets) > MAX_XLSX_SHEETS:
                raise _BoundedReadError("sheet limit exceeded")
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
            shared_strings: list[str] | None = []
            shared = [rel for rel in rels.values() if rel.get("Type") == rel_ns + "/sharedStrings"]
            if shared:
                part, data = rel_part, None
                try:
                    if len(shared) > 1:
                        raise ValueError("multiple shared string parts")
                    part = target_of(shared[0], workbook)
                    require_type(part, _XLSX_TYPE + "sharedStrings+xml")
                    data = read_part(part)
                    shared_root = parse_xml(data)
                    if shared_root.tag != ns + "sst":
                        raise ValueError("invalid shared strings part")
                    for item in _element_children(shared_root, ns, ("si", "extLst"), ("si",)):
                        if item.tag == ns + "si":
                            shared_strings.append(_rich_text(item, ns))
                        else:
                            _validate_extensions(item, ns)
                except _BoundedReadError as exc:
                    unverified = unverified or str(exc)
                    shared_strings = None
                except _InvalidZipMember:
                    shared_strings = None
                except (ET.ParseError, KeyError, ValueError) as exc:
                    part_invalid = True
                    shared_strings = None
                    report(f"INVALID_XLSX: {label}!{part} ({exc})", (
                        "INVALID_XLSX_SHARED_STRINGS", part, str(exc),
                        hashlib.sha256(data).hexdigest() if data is not None else None,
                    ))

            sheet_parts = set()

            def inspect_sheet(sname, kind, identity, ws_root):
                if ws_root.tag != ns + kind:
                    raise ValueError("invalid sheet part")
                if kind == "chartsheet":
                    return 0
                sheet_data = ws_root.findall(ns + "sheetData")
                if len(sheet_data) != 1 or (ws_root.text or "").strip() or any(
                    (child.tail or "").strip() for child in ws_root
                ):
                    raise ValueError("invalid worksheet part")
                required_parents = {
                    ns + "sheetData": ns + "worksheet",
                    ns + "row": ns + "sheetData",
                    ns + "c": ns + "row",
                    **{ns + tag: ns + "c" for tag in ("v", "f", "is")},
                }
                for parent in ws_root.iter():
                    for child in parent:
                        expected = required_parents.get(child.tag)
                        if expected is not None and (
                            parent.tag != expected
                            or (child.tag == ns + "sheetData" and parent is not ws_root)
                        ):
                            raise ValueError("misplaced worksheet data element")

                populated_cells = 0
                row_num = 0
                row_numbers = set()
                for row_elem in _element_children(sheet_data[0], ns, ("row",), ("row",)):
                    row_ref = row_elem.get("r")
                    if row_ref is not None and not re.fullmatch(r"[1-9][0-9]{0,6}", row_ref):
                        raise ValueError("invalid row index")
                    row_num = row_num + 1 if row_ref is None else int(row_ref)
                    if row_num > 1_048_576 or row_num in row_numbers:
                        raise ValueError("duplicate or invalid row index")
                    row_numbers.add(row_num)
                    col_num = 0
                    columns = set()
                    for cell in _element_children(row_elem, ns, ("c", "extLst"), ("c",)):
                        if cell.tag == ns + "extLst":
                            _validate_extensions(cell, ns)
                            continue
                        ref = cell.get("r")
                        if ref is None:
                            col_num += 1
                        else:
                            coordinate = _CELL_REF.fullmatch(ref)
                            if coordinate is None or int(coordinate[2]) != row_num:
                                raise ValueError("invalid cell coordinate")
                            col_num = 0
                            for letter in coordinate[1].upper():
                                col_num = col_num * 26 + ord(letter) - ord("A") + 1
                        if col_num > 16_384 or col_num in columns:
                            raise ValueError("duplicate or invalid cell coordinate")
                        columns.add(col_num)
                        cell_ref = f"{_column_name(col_num)}{row_num}"
                        cell_type = cell.attrib.get("t", "n")

                        children = {
                            child.tag.removeprefix(ns): child
                            for child in _element_children(cell, ns, ("f", "v", "is", "extLst"))
                        }
                        has_inline = "is" in children
                        if (has_inline and cell_type != "inlineStr") or (
                            cell_type == "inlineStr" and ("f" in children or "v" in children)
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
                                value = "" if shared_strings is None else shared_strings[int(value)].strip()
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
                            populated_cells += 1
                            populated_sheets.add(identity)
                        issue = issue or _classify_cell_value(value)
                        if issue:
                            report(
                                f"XLSX_DEFECT: {label}!{sname}!{cell_ref} ({issue})",
                                ("XLSX_DEFECT", sname, cell_ref, issue),
                            )
                        if "f" in children:
                            if issue or ("v" in children and (cell_type == "str" or raw_value.strip())):
                                cached_formulas.add((*identity, cell_ref))
                            else:
                                uncached_formulas.add((*identity, cell_ref))

                return populated_cells

            populated = 0
            for sheet in sheets:
                sname, rel_id = sheet.attrib["name"], sheet.attrib[f"{{{rel_ns}}}id"]
                rel, part, mapping, data = None, None, None, None
                try:
                    rel = rels[rel_id]
                    sheet_type = rel.get("Type")
                    if sheet_type not in (rel_ns + "/worksheet", rel_ns + "/chartsheet"):
                        raise ValueError("invalid sheet relationship")
                    kind = sheet_type.rsplit("/", 1)[1]
                    identity = (kind, sname.casefold())
                    present_sheets.add(identity)
                    part = target_of(rel, workbook)
                    if part.lower() in sheet_parts:
                        raise ValueError("multiple sheets reference the same part")
                    sheet_parts.add(part.lower())
                    mapping = content_type(part)
                    if mapping != _XLSX_TYPE + kind + "+xml":
                        raise ValueError("incorrect or missing part content type")
                    data = read_part(part)
                    populated += inspect_sheet(sname, kind, identity, parse_xml(data))
                except _BoundedReadError as exc:
                    unverified = unverified or str(exc)
                except _InvalidZipMember:
                    continue
                except (ET.ParseError, KeyError, *_ZIP_ERRORS) as exc:
                    part_invalid = True
                    digest = (part_digests[part] if data is not None else _identity_digest(
                        (workbook, rel_id, sorted(rel.attrib.items()) if rel is not None else None, mapping)
                    ))
                    report(f"INVALID_XLSX: {label}!{part or sname} ({exc})",
                           ("INVALID_XLSX_PART", part, sname, str(exc), digest))
            return populated

        with _BoundedZipFile(raw) as zf:
            populated = None
            try:
                populated = inspect_parts(zf)
            except _BoundedReadError as exc:
                unverified = str(exc)
            except _InvalidZipMember:
                pass
            except (ET.ParseError, KeyError, *_ZIP_ERRORS) as exc:
                invalid = str(exc)
            for name, info in sorted(zf.NameToInfo.items()):
                if name in verified or name in unreadable:
                    continue
                try:
                    _read_zip_member_bounded(zf, info, MAX_DECOMPRESSED_BYTES, archive_budget,
                                             collect=False)
                except _BoundedReadError as exc:
                    unverified = unverified or str(exc)
                except _InvalidZipMember as exc:
                    unreadable_part(name, str(exc))
                except _ZIP_ERRORS:
                    unreadable_part(name, "CRC error")
                else:
                    verified.add(name)
            if populated == 0 and not (invalid or unreadable or part_invalid or unverified):
                report(f"EMPTY_XLSX: {label}", ("EMPTY_XLSX",))
    except _BoundedReadError as exc:
        unverified = str(exc)
    except _ZIP_ERRORS as exc:
        invalid = str(exc)

    if invalid is not None:
        digest = (_identity_digest(sorted(part_digests.items())) if part_digests
                  else hashlib.sha256(raw).hexdigest())
        report(f"INVALID_XLSX: {label} ({invalid})", ("INVALID_XLSX", invalid, digest))
    if unverified is not None:
        report(f"UNVERIFIED_XLSX: {label} ({unverified})", ("UNVERIFIED_XLSX", unverified))
    return (invalid is not None or bool(unreadable) or part_invalid or unverified is not None,
            unreadable, present_sheets, populated_sheets, verified, cached_formulas, uncached_formulas)


def _structured_issues(raw, label, ext, templates, report):
    if ext == ".json":
        return _json_issues(raw, label, templates.get("json") or {}, report)
    return _csv_issues(raw, label, "\t" if ext == ".tsv" else ",", templates.get("csv") or {}, report)


def _json_issues(raw, label, templates, record):
    try:
        obj = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError) as exc:
        record(f"INVALID_JSON: {label} ({exc})", ("INVALID_JSON", str(exc)))
        return True

    def report(code, location, display, detail):
        record(f"{code}: {label}:{display} ({detail})", (code, location, detail))

    if obj in ({}, []):
        report("NULL_OR_NAN", (), "$", "empty root")
        return False
    pending = [iter([(obj, (), "$")])]
    while pending:
        item = next(pending[-1], None)
        if item is None:
            pending.pop()
            continue
        value, location, display = item
        if isinstance(value, float) and not math.isfinite(value):
            report("NULL_OR_NAN", location, display, "non-finite float")
        elif isinstance(value, str) and value.strip().lower() in PLACEHOLDERS:
            report("NULL_OR_NAN", location, display, f"placeholder {value.strip()!r}")
        elif isinstance(value, dict):
            pending.append(_json_children(value.items(), location, display))
        elif isinstance(value, list):
            pending.append(_json_children(enumerate(value), location, display))
    if isinstance(obj, dict) and templates:
        match = pre_exit_gate._match_tmpl(set(obj), label, {k: set(v["keys"]) for k, v in templates.items()})
        if match:
            name, keys = match
            info = templates[name]
            for key in keys - obj.keys():
                report("MISSING_KEY", (_json_key_identity(key),), _bounded_text(key), f"vs {name}")
            for key in info.get("non_null", []):
                if key in obj and obj[key] is None:
                    report("NULL_OR_NAN", (_json_key_identity(key),), f"$.{_bounded_text(key)}",
                           f"null for template key in {name}")
            for key, sub in (info.get("nested") or {}).items():
                child = obj.get(key)
                if isinstance(child, dict):
                    overlap = len(set(sub) & child.keys())
                    if overlap >= 2 and overlap / len(sub) >= 0.50:
                        for missing in set(sub) - child.keys():
                            report("MISSING_KEY", (_json_key_identity(key), _json_key_identity(missing)),
                                   f"{_bounded_text(key)}.{_bounded_text(missing)}", f"vs {name}")
    return False


def _json_children(items, location, display):
    for key, value in items:
        part = f"[{key}]" if isinstance(key, int) else f".{_bounded_text(key)}"
        yield value, (*location, _json_key_identity(key)), _bounded_text(display + part)


def _json_key_identity(key):
    return (_identity_digest(key),) if isinstance(key, str) and len(key) > MAX_FINDING_CHARS else key


def _identity_digest(value):
    return hashlib.sha256(json.dumps(value, separators=(",", ":")).encode("ascii")).hexdigest()


def _csv_issues(raw, label, delimiter, templates, report):
    try:
        text = raw.decode("utf-8-sig")
        if '"' in text:
            field = re.compile(rf'(?:"(?:[^"]++|"")*+"|[^{delimiter}"\r\n]*+)(?:[{delimiter}\r\n]|\Z)')
            pos = 0
            while pos < len(text):
                match = field.match(text, pos)
                if match is None:
                    raise csv.Error("malformed quoting")
                pos = match.end()
        rows = [
            row for row in csv.reader(io.StringIO(text, newline=""), delimiter=delimiter, strict=True)
            if any(cell.strip() for cell in row)
        ]
    except (ValueError, csv.Error) as exc:
        report(f"CSV_DEFECT: {label} (parse error: {exc})", ("CSV_PARSE", str(exc)))
        return True
    if len(rows) < 2:
        report(f"CSV_DEFECT: {label} (fewer than 2 non-empty rows)", ("CSV_EMPTY",))
        return False
    header = [c.strip() for c in rows[0]]
    header_identity = lru_cache(maxsize=128)(_identity_digest)
    for row_index, row in enumerate(rows[1:], start=2):
        if len(row) != len(header):
            report(
                f"CSV_DEFECT: {label} (ragged row {row_index}: {len(row)} cols != {len(header)})",
                ("CSV_RAGGED", row_index, len(row), len(header)),
            )
        for column, cell in enumerate(row, start=1):
            if cell.strip().lower() in PLACEHOLDERS:
                report(
                    f"CSV_DEFECT: {label} (placeholder/NaN at row {row_index} col {column})",
                    ("CSV_PLACEHOLDER", row_index, column,
                     header_identity(header[column - 1] if column <= len(header) else None)),
                )
    if templates:
        match = pre_exit_gate._match_tmpl(set(header), label, {k: set(v) for k, v in templates.items()})
        if match:
            name, keys = match
            for missing in keys - set(header):
                report(f"MISSING_KEY: {label}:{_bounded_text(missing)} (vs {name})",
                       ("MISSING_KEY", missing, name))
    return False


def _inspect_zip_members(raw, path, templates, track_workbook, cited_members, record):
    has_content = False
    all_members = set()
    inspected_members = set()
    invalid_members = set()
    defective_members = set()
    unreadable_members = set()
    unverified_members = set()

    def report(name, text, identity):
        defective_members.add(name)
        record(name, text, identity)

    with _BoundedZipFile(raw) as zf:
        budget = [MAX_DECOMPRESSED_BYTES]
        for name, info in sorted(zf.NameToInfo.items()):
            inspected_members.add(name)
            if not info.is_dir():
                all_members.add(name)
            visible = (
                not info.is_dir() and not posixpath.basename(name).startswith(".")
                and not name.startswith("__MACOSX/")
            )
            check_content = visible or (not info.is_dir() and name in cited_members)
            has_content |= check_content
            label = f"{path}::{name}"
            ext = posixpath.splitext(name)[1].lower()
            structured = ext in STRUCTURED_EXTS
            try:
                if check_content and info.file_size and (structured or ext == ".xlsx"):
                    data = _read_zip_member_bounded(zf, info, workspace_file_read_limit(name), budget)
                else:
                    _read_zip_member_bounded(zf, info, MAX_DECOMPRESSED_BYTES, budget, collect=False)
                    data = b""
            except _BoundedReadError as exc:
                unverified_members.add(name)
                report(name, f"UNVERIFIED_ZIP_MEMBER: {label} ({exc})", ("UNVERIFIED_ZIP_MEMBER",))
                continue
            except _ZIP_ERRORS as exc:
                reason = str(exc) if isinstance(exc, _InvalidZipMember) else "integrity check failed"
                report(name, f"INVALID_ZIP_MEMBER: {label} ({reason})",
                       ("INVALID_ZIP_MEMBER", reason))
                unreadable_members.add(name)
                invalid_members.add(name)
                continue
            if not check_content:
                continue
            if not info.file_size:
                report(name, f"MISSING_OR_EMPTY: {label}", ("MISSING_OR_EMPTY",))
                invalid = True
            elif structured:
                invalid = _structured_issues(data, label, ext, templates, partial(report, name))
            elif ext == ".xlsx":
                invalid, *inventory = _xlsx_issues(data, label, partial(report, name), budget)
                track_workbook(path, name, *inventory)
            else:
                continue
            if invalid:
                invalid_members.add(name)
    if not has_content and not defective_members:
        record(None, f"INVALID_ZIP: {path} (empty archive)", ("INVALID_ZIP", "empty archive"))
    return (
        all_members, inspected_members, invalid_members, defective_members,
        unreadable_members, unverified_members,
    )


_ARCHIVE_MEMBER_CITATION = re.compile(r"""([^\s`'"\)\],;:*<>]+)""")
_ARCHIVE_DELIMITER = re.compile(r"(?<=\.zip)::", re.IGNORECASE)
_CITATION_EXTENSION = re.compile(r"\.[A-Za-z0-9]{1,8}$")


def _canonical_citation_path(path: str, roots: Sequence[str]) -> str | None:
    if ".." in PurePosixPath(path.replace("\\", "/")).parts or ".." in PureWindowsPath(path).parts:
        return None
    for root in roots:
        windows = bool(ntpath.splitdrive(root)[0] or "\\" in root)
        path_module = ntpath if windows else posixpath
        canonical_root = path_module.normpath(root)
        canonical_path = path_module.normpath(path)
        separator = "\\" if windows else "/"
        if canonical_path == canonical_root or canonical_path.startswith(
            canonical_root.rstrip("/\\") + separator
        ):
            return canonical_path
    return None


def _citations(final_reply: str, roots: Sequence[str]) -> set[tuple[str, str]]:
    if not roots:
        raise ValueError("explicit non-empty workspace roots are required")
    prefixes = {
        re.escape(root.rstrip("/\\") + ("\\" if "\\" in root else "/"))
        for root in roots
    }
    prefix = "|".join(sorted(prefixes, key=lambda item: (-len(item), item)))
    pattern = re.compile(
        rf"""(?P<quote>[`'"])(?P<quoted>(?:{prefix})(?:(?!(?P=quote))[^\r\n])+)(?P=quote)(?![\w/\\])"""
        rf"""|(?<![\w./\\`'"])(?P<bare>(?:{prefix})[^\s`'"\)\],;:*<>]+\.[A-Za-z0-9]{{1,8}})"""
    )
    citations = set()
    for match in pattern.finditer(final_reply):
        quoted = match["quoted"]
        path = quoted or match["bare"]
        member = ""
        if quoted:
            parts = _ARCHIVE_DELIMITER.split(quoted, maxsplit=1)
            path = parts[0]
            if not _CITATION_EXTENSION.search(path):
                continue
            if len(parts) == 2:
                member = parts[1]
        elif path.lower().endswith(".zip") and final_reply.startswith("::", match.end()):
            found = _ARCHIVE_MEMBER_CITATION.match(final_reply, match.end() + 2)
            member = found[1].rstrip(".") if found else ""
        path = _canonical_citation_path(path, roots)
        if path and not pre_exit_gate._is_scratch(path) and "/.../" not in path:
            citations.add((path, member))
    return citations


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


def workspace_path_visible(path, roots):
    for root in roots:
        path_type = PurePosixPath if root.startswith("/") else PureWindowsPath
        leaf, base = path_type(path), path_type(root)
        if leaf != base and leaf.is_relative_to(base):
            *parents, name = leaf.relative_to(base).parts
            if not name.startswith(".") and not any(
                part.startswith(".") or part in pre_exit_gate.PRUNE_DIRS for part in parents
            ):
                return True
    return False


def _local_view(roots, final_reply, *, initial=False):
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
            dirs[:] = [d for d in dirs if d != ".git"
                       and (initial or not d.startswith(".") and d not in pre_exit_gate.PRUNE_DIRS)
                       and snapshot._entry_kind(folder / d) == "directory"]
            walked.extend(os.path.join(directory, name) for name in sorted(names)
                          if initial or not name.startswith("."))
    walked = list(dict.fromkeys(walked))
    files = {}
    normalized_roots = [str(root) for root in allowed]
    cited = sorted({path for path, _ in _citations(final_reply, normalized_roots)})
    for path in dict.fromkeys([*walked, *cited]):
        if ".git" in Path(path).parts:
            continue
        try:
            _, _, leaf = snapshot._match_root_and_check_regular(allowed, path)
            st = leaf.lstat()
        except (FileNotFoundError, ValueError):
            continue
        files[path] = [st.st_size, st.st_mtime_ns, os.path.normcase(leaf), True]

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

    return walked, files, read, normalized_roots


def snapshot_workspace(roots: Sequence[str]) -> dict[str, Any]:
    walked, files, read, normalized_roots = _local_view(roots, "", initial=True)
    frozen = FunctionType(
        pre_exit_gate.snapshot_workspace.__code__,
        {**vars(pre_exit_gate), **_frozen_view(
            sorted(path for path in walked if workspace_path_visible(path, normalized_roots)),
            files, snapshot_read=read,
        )},
    )
    result = frozen(list(roots))
    result["files"].update({info[2]: info[:3] for info in files.values()})
    return result


def inspect_workspace_view(roots, walked, files, read, input_snapshot, final_reply):
    citations = _citations(final_reply, roots)
    candidates = ordered_workspace_paths(walked, (path for path, _ in citations))
    initial_files = input_snapshot.get("files", {})
    overrides = _frozen_view(
        [path for path in candidates if path in files and (
            files[path][2] not in initial_files or workspace_path_visible(files[path][2], roots)
        )],
        files,
    )
    frozen = FunctionType(
        pre_exit_gate.inspect_workspace.__code__,
        {**vars(pre_exit_gate), **overrides},
    )
    base = frozen(roots, input_snapshot, "")
    deliverables = sorted(base["checked_files"])
    sizes = {path: files[path][0] for path in deliverables}
    direct_citations = {path for path, member in citations if not member}
    archive_citations = {}
    for path, member in citations:
        if member:
            archive_citations.setdefault(path, set()).add(member)
    checked = sizes.keys() | direct_citations
    inspection_sizes = sizes | {path: files[path][0] for path, member in citations
                                if path in files and (member or not files[path][0])}
    display = {False: set(), True: set()}
    examples = {}
    defects = Counter()
    defect_total = 0
    artifact_identity = lru_cache(maxsize=64)(_identity_digest)
    identity_overflow = set()
    unverified = 0
    defective_files = set()
    templates = input_snapshot.get("templates") or {}
    incomplete = False
    hashes = {}
    invalid_artifacts = set()
    archive_members = {}
    invalid_archive_members = {}
    clean_archive_members = {}
    unreadable_archive_members = {}
    inspected_archive_members = {}
    unverified_archive_members = {}
    unreadable_workbook_parts = []
    present_sheets = []
    populated_sheets = []
    readable_workbook_parts = []
    cached_formulas = []
    uncached_formulas = []

    def show(path, member, text, unverified=False):
        text = _bounded_text(text)
        source = (path, member)
        findings = display[unverified]
        if not unverified:
            if source in examples:
                examples[source] = min(text, examples[source])
            elif len(examples) < MAX_FINDINGS:
                examples[source] = text
            else:
                last = max(examples, key=examples.__getitem__)
                if text < examples[last]:
                    del examples[last]
                    examples[source] = text
        findings.add(text)
        if len(findings) > MAX_FINDINGS:
            findings.remove(max(findings))

    def record(path, member, text, identity):
        nonlocal incomplete, unverified, defect_total
        if identity[0].startswith("UNVERIFIED_"):
            incomplete = True
            unverified += 1
            show(path, member, text, unverified=True)
        else:
            defect_total += 1
            show(path, member, text)
            if len(defects) < MAX_DEFECT_IDENTITIES:
                defects[_identity_digest((artifact_identity((path, member)), identity))] += 1
            elif path not in identity_overflow:
                incomplete = True
                identity_overflow.add(path)
                show(path, None, f"UNVERIFIED_DEFECT_IDENTITIES: {path} (identity limit exceeded)",
                     unverified=True)
        if path is not None:
            defective_files.add(path)

    def track_workbook(path, member, unreadable, present, populated, readable, cached, uncached):
        unreadable_workbook_parts.extend([path, member, part] for part in sorted(unreadable))
        present_sheets.extend([path, member, *sheet] for sheet in sorted(present))
        populated_sheets.extend([path, member, *sheet] for sheet in sorted(populated))
        readable_workbook_parts.extend([path, member, part] for part in sorted(readable))
        for groups, cells in ((cached_formulas, cached), (uncached_formulas, uncached)):
            groups.extend([path, member, *sheet, [cell[-1] for cell in group]]
                          for sheet, group in groupby(sorted(cells), key=lambda cell: cell[:2]))

    def missing(path, member=None):
        label = f"{path}::{member}" if member else path
        record(path, member, f"MISSING_OR_EMPTY: {label}", ("MISSING_OR_EMPTY",))

    for path in candidates:
        if path not in inspection_sizes:
            continue
        size = inspection_sizes[path]
        ext = os.path.splitext(path)[1].lower()
        if not size:
            if path in checked:
                missing(path)
            continue
        if not workspace_file_read_limit(path):
            continue
        code = "UNVERIFIED_STRUCTURED_INPUT" if ext in STRUCTURED_EXTS else "UNVERIFIED_WORKBOOK_INPUT"
        issue = None
        try:
            raw = read(path)
        except _BoundedReadError:
            issue = (code, "byte limit exceeded")
        except OSError:
            issue = (code, "read failed")
        else:
            hashes[path] = hashlib.sha256(raw).hexdigest()
            if ext == ".xlsx":
                invalid, *inventory = _xlsx_issues(raw, path, partial(record, path, None))
                track_workbook(path, None, *inventory)
                if invalid:
                    invalid_artifacts.add(path)
            elif ext == ".zip":
                try:
                    (
                        all_members, inspected, invalid, defective,
                        unreadable, unverified_members,
                    ) = _inspect_zip_members(
                        raw, path, templates, track_workbook, archive_citations.get(path, ()),
                        partial(record, path),
                    )
                except _BoundedReadError:
                    issue = (code, "byte limit exceeded")
                except _ZIP_ERRORS as exc:
                    issue = ("INVALID_ZIP", str(exc))
                else:
                    archive_members[path] = sorted(all_members)
                    inspected_archive_members[path] = sorted(inspected)
                    invalid_archive_members[path] = sorted(invalid)
                    clean_archive_members[path] = sorted(all_members - defective - unverified_members)
                    unreadable_archive_members[path] = sorted(unreadable)
                    unverified_archive_members[path] = unverified_members
            else:
                if _structured_issues(raw, path, ext, templates, partial(record, path, None)):
                    invalid_artifacts.add(path)
        if issue is not None:
            record(path, None, f"{issue[0]}: {path} ({issue[1]})", issue)
            invalid_artifacts.add(path)

    for path, member in citations:
        if path not in files or (member and not files[path][0]):
            missing(path, member or None)
        elif member:
            if (path not in archive_members or member in unreadable_archive_members[path]
                    or member in unverified_archive_members[path]):
                record(path, member, f"UNVERIFIED_ZIP_CITATION: {path}::{member}",
                       ("UNVERIFIED_ZIP_CITATION",))
            elif member not in archive_members[path]:
                missing(path, member)
    if not sizes:
        for finding in base["findings"]:
            record(None, None, finding, ("NO_DELIVERABLES",))
    actionable = set(examples.values()) if identity_overflow else set()
    notice = ([_bounded_text(f"UNVERIFIED_DEFECT_IDENTITIES: {min(identity_overflow)} (identity limit exceeded)")]
              if identity_overflow else [])
    findings = (
        sorted(actionable) + notice
        + sorted(display[False] - actionable) + sorted(display[True] - set(notice))
    )[:MAX_FINDINGS]
    return {
        "findings": sorted(findings),
        "repair_findings": sorted(f for f in findings if f in actionable or f in display[False]),
        "defect_counts": dict(defects),
        "total_findings": defect_total + unverified,
        "checked_files": deliverables,
        "file_sizes": inspection_sizes,
        "file_sha256": hashes,
        "defective_files": sorted(defective_files),
        "workspace_roots": list(roots),
        "workspace_candidates": sorted(path for path in set(walked) & files.keys()
                                       if not pre_exit_gate._is_scratch(path)),
        "absent_citations": sorted({path for path, _ in citations} - files.keys()),
        "invalid_artifacts": sorted(invalid_artifacts),
        "archive_members": archive_members,
        "inspected_archive_members": inspected_archive_members,
        "present_sheets": present_sheets,
        "populated_sheets": populated_sheets,
        "cached_formulas": cached_formulas,
        "uncached_formulas": uncached_formulas,
        "invalid_archive_members": invalid_archive_members,
        "clean_archive_members": clean_archive_members,
        "unreadable_archive_members": unreadable_archive_members,
        "unreadable_workbook_parts": unreadable_workbook_parts,
        "readable_workbook_parts": readable_workbook_parts,
        "inspection_incomplete": incomplete,
        "gate_error": None,
    }


def inspect_deliverables_extended(
    roots: Sequence[str],
    input_snapshot: dict[str, Any],
    final_reply: str = "",
) -> dict[str, Any]:
    walked, files, read, normalized_roots = _local_view(roots, final_reply)
    return inspect_workspace_view(normalized_roots, walked, files, read, input_snapshot, final_reply)


def captured_generation_matches(result: dict[str, Any], captured: dict[str, Any]) -> bool:
    if captured.keys() & set(result["absent_citations"]):
        return False
    candidates = {path for path in captured if not pre_exit_gate._is_scratch(path)
                  and workspace_path_visible(path, result["workspace_roots"])}
    if candidates != set(result["workspace_candidates"]):
        return False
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
    before_inspected = before_result.get("inspected_archive_members", before_members)
    before_invalid = before_result.get("invalid_archive_members", {})
    after_invalid = after_result.get("invalid_archive_members", {})
    before_clean = before_result.get("clean_archive_members", {})
    after_clean = after_result.get("clean_archive_members", {})
    before_unreadable = before_result.get("unreadable_archive_members", {})
    after_unreadable = after_result.get("unreadable_archive_members", {})
    member_regressions = any(
        set(before_members.get(path, ())) - set(after_members.get(path, ()))
        or set(after_invalid.get(path, ())) - set(before_invalid.get(path, ()))
        or set(before_clean.get(path, ())) - set(after_clean.get(path, ()))
        or (
            set(members) - set(before_unreadable.get(path, ()))
        ) & set(after_unreadable.get(path, ()))
        for path, members in before_inspected.items()
    )
    sheet_regressions = any(
        set(map(tuple, before_result.get(key, ()))) - set(map(tuple, after_result.get(key, ())))
        for key in ("present_sheets", "populated_sheets")
    )
    lost_workbook_parts = (
        set(map(tuple, before_result.get("readable_workbook_parts", ())))
        - set(map(tuple, after_result.get("readable_workbook_parts", ())))
    )
    new_unreadable_parts = {tuple(part) for part in after_result.get("unreadable_workbook_parts", ())} - {
        tuple(part) for part in before_result.get("unreadable_workbook_parts", ())
    }
    before_defects = Counter(before_result.get("defect_counts", {}))
    after_defects = Counter(after_result.get("defect_counts", {}))
    cached = {tuple(group[:-1]): set(group[-1]) for group in before_result.get("cached_formulas", ())}
    lost_formula_caches = any(
        not cached[tuple(group[:-1])].isdisjoint(group[-1])
        for group in after_result.get("uncached_formulas", ()) if tuple(group[:-1]) in cached
    )
    accepted = False
    if before_result.get("gate_error") or after_result.get("gate_error"):
        reason = "post_repair_gate_error"
    elif after_result.get("inspection_incomplete") or lost_formula_caches:
        reason = "post_repair_inspection_incomplete"
    elif missing:
        reason = "missing_deliverables"
    elif emptied:
        reason = "emptied_deliverables"
    elif regressed:
        reason = "regression_on_clean_file"
    elif invalidated or member_regressions or sheet_regressions or lost_workbook_parts or new_unreadable_parts:
        reason = "deliverable_integrity_regression"
    elif not after_defects <= before_defects:
        reason = "new_defects_introduced"
    elif after_defects.total() >= before_defects.total():
        reason = "zero_progress"
    else:
        accepted = True
        reason = "all_defects_resolved" if not after_defects.total() else "strict_improvement"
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


def _bounded_text(text: str) -> str:
    return text if len(text) <= MAX_FINDING_CHARS else text[:MAX_FINDING_CHARS - 3] + "..."


def build_d_evg_repair_prompt(findings: Sequence[str]) -> str:
    """Builds a concise, surgical repair prompt listing only concrete D-EVG defects."""
    bounded = [_bounded_text(str(f).strip()) for f in findings if str(f).strip()][:MAX_FINDINGS]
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


