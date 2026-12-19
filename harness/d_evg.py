"""Shared Deterministic Extended Verification Gate (D-EVG), pure Python 3.12 stdlib.

Composes strictly ON TOP of the SHA-256 frozen ``harness/pre_exit_gate.py``
without modifying it. Adds bounded pure-stdlib ``.xlsx`` integrity and
formula-error checks (including ``.xlsx`` members inside ``.zip`` deliverables),
strict monotonic repair comparison, and surgical repair prompt construction.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime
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
_READ_CHUNK_BYTES = 65536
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


class _BoundedReadError(RuntimeError):
    """Raised when a ZIP/XML member exceeds safety byte bounds."""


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
                   and posixpath.splitext(info.filename)[1].lower() in (".json", ".csv", ".tsv")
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
        self.budget = [MAX_DECOMPRESSED_BYTES]

    def read(self, name, pwd=None):
        return _read_zip_member_bounded(self, name, MAX_DECOMPRESSED_BYTES, self.budget)

    def testzip(self):
        return next(self.failed_members(), None)

    def failed_members(self):
        for info in self.infolist():
            try:
                with self.open(info) as handle:
                    while handle.read(_READ_CHUNK_BYTES):
                        pass
            except (zipfile.BadZipFile, zlib.error, RuntimeError):
                yield info.filename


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


def _rich_text(root: ET.Element, ns: str) -> str:
    def children(element, order, repeated=()):
        if (element.text or "").strip():
            raise ValueError("unexpected text in rich string")
        last = -1
        for child in element:
            tag = child.tag.removeprefix(ns)
            if not child.tag.startswith(ns) or tag not in order:
                raise ValueError("unexpected rich string child")
            index = order.index(tag)
            if index < last or (index == last and tag not in repeated):
                raise ValueError("unexpected rich string child")
            if (child.tail or "").strip():
                raise ValueError("unexpected text after rich string child")
            last = index
        return list(element)

    def text(element):
        if len(element):
            raise ValueError("unexpected child inside rich string text")
        return element.text or ""

    parts = []
    for child in children(root, ("t", "r", "rPh", "phoneticPr"), ("r", "rPh")):
        if child.tag == ns + "t":
            parts.append(text(child))
        elif child.tag in (ns + "r", ns + "rPh"):
            order = ("rPr", "t") if child.tag == ns + "r" else ("t",)
            run = children(child, order)
            if not run or run[-1].tag != ns + "t":
                raise ValueError("rich string run is missing text")
            value = text(run[-1])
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
            overrides = {e.attrib["PartName"]: e.attrib["ContentType"] for e in types
                         if e.tag == _OPC_CT + "Override"}
            defaults = {e.attrib["Extension"]: e.attrib["ContentType"] for e in types
                        if e.tag == _OPC_CT + "Default"}

            def require_type(part: str, expected: str) -> None:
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
                shared_strings = [_rich_text(item, ns) for item in shared_root.findall(ns + "si")]

            total_populated_cells = 0
            for sheet in sheets:
                sname = sheet.attrib["name"]
                rel = rels[sheet.attrib[f"{{{rel_ns}}}id"]]
                sheet_type = rel.get("Type")
                if sheet_type not in (rel_ns + "/worksheet", rel_ns + "/chartsheet"):
                    raise ValueError("invalid sheet relationship")
                kind = sheet_type.rsplit("/", 1)[1]
                part = target_of(rel, workbook)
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

                        inline = cell.find(ns + "is")
                        cached = cell.find(ns + "v")
                        formula_element = cell.find(ns + "f")
                        issue = None
                        malformed = any(elem is not None and len(elem) for elem in (cached, formula_element))
                        if malformed:
                            issue = "unexpected child inside value or formula"
                        elif any(len(cell.findall(ns + tag)) > 1 for tag in ("v", "f", "is")):
                            issue = "duplicate cell element"
                        formula = "" if malformed or formula_element is None else (formula_element.text or "").strip()
                        raw_value = "" if malformed or cached is None else (cached.text or "")
                        value = raw_value.strip()
                        if issue:
                            total_populated_cells += bool(value or formula)
                            findings.append(f"XLSX_DEFECT: {label}!{sname}!{cell_ref} ({issue})")
                            continue
                        if cell_type not in {"n", "s", "inlineStr", "str", "b", "e", "d"}:
                            issue = "unknown cell type"
                        elif inline is not None and cell_type != "inlineStr":
                            issue = "unexpected inline string"
                        elif cell_type == "s":
                            try:
                                if not re.fullmatch(r"[0-9]+", value):
                                    raise ValueError
                                value = shared_strings[int(value)].strip()
                            except (IndexError, ValueError):
                                issue = "invalid sharedStrings index"
                        elif cell_type == "inlineStr":
                            if inline is None or cached is not None:
                                issue = "invalid inline string"
                            else:
                                value = _rich_text(inline, ns).strip()
                        elif cell_type == "b" and value not in {"0", "1"}:
                            issue = "invalid boolean cell"
                        elif cell_type == "e":
                            issue = f"formula error {value or 'unknown'}"
                        elif cell_type == "d":
                            try:
                                if "T" in value:
                                    datetime.fromisoformat(value)
                                else:
                                    date.fromisoformat(value)
                            except ValueError:
                                issue = "invalid date cell"
                        if value or formula:
                            total_populated_cells += 1
                        issue = issue or _classify_cell_value(value)
                        if not issue and cell_type == "n" and raw_value:
                            if not _NUMERIC.fullmatch(raw_value):
                                issue = "invalid numeric cell"
                            elif not math.isfinite(float(raw_value)):
                                issue = "non-finite float"
                        if issue:
                            findings.append(f"XLSX_DEFECT: {label}!{sname}!{cell_ref} ({issue})")

            if zf.testzip() is not None:
                raise zipfile.BadZipFile("CRC error")
            if total_populated_cells == 0:
                findings.append(f"EMPTY_XLSX: {label}")
    except _BoundedReadError as exc:
        return [f"UNVERIFIED_XLSX: {label} ({exc})"]
    except (ET.ParseError, KeyError, zipfile.BadZipFile, OSError, zlib.error, RuntimeError, ValueError) as exc:
        return [f"INVALID_XLSX: {label} ({exc})"]

    return sorted(dict.fromkeys(findings))


def _inspect_zip_xlsx_members(
    raw: bytes, path: str,
) -> tuple[dict[str, list[str]], set[str], set[str], set[str]]:
    workbook_findings = {}
    members_seen = set()
    invalid_members = set()
    defective_members = set()
    try:
        with _BoundedZipFile(raw) as zf:
            invalid_members.update(zf.failed_members())
            defective_members.update(invalid_members)
            members = sorted(
                (
                    zi
                    for zi in zf.infolist()
                    if not zi.is_dir()
                    and not os.path.basename(zi.filename).startswith(".")
                    and not zi.filename.startswith("__MACOSX/")
                ),
                key=lambda zi: zi.filename,
            )
            for zi in members:
                members_seen.add(zi.filename)
                if not zi.file_size:
                    invalid_members.add(zi.filename)
                    defective_members.add(zi.filename)
                    continue
                if os.path.splitext(zi.filename)[1].lower() != ".xlsx":
                    continue
                label = f"{path}::{zi.filename}"
                try:
                    issues = (
                        [f"INVALID_XLSX: {label} (unreadable ZIP member)"]
                        if zi.filename in invalid_members else inspect_xlsx_bytes(zf.read(zi), label)
                    )
                except _BoundedReadError:
                    raise
                except (zipfile.BadZipFile, zlib.error, RuntimeError) as exc:
                    issues = [f"INVALID_XLSX: {label} ({exc})"]
                workbook_findings[zi.filename] = issues
                if issues:
                    defective_members.add(zi.filename)
                if any(issue.startswith(("INVALID_XLSX:", "UNVERIFIED_XLSX:")) for issue in issues):
                    invalid_members.add(zi.filename)
    except _BoundedReadError:
        raise
    except (zipfile.BadZipFile, OSError, zlib.error, RuntimeError, ValueError):
        pass
    return workbook_findings, members_seen, invalid_members, defective_members


_ARTIFACT = re.compile(r"(/app/\.devg-[0-9]+/)")


def cited_paths(final_reply: str) -> list[str]:
    paths = {match.group(1).rstrip(".") for match in pre_exit_gate.CITED_RE.finditer(final_reply)}
    return sorted(path for path in paths if not pre_exit_gate._is_scratch(path) and "/.../" not in path)


def _frozen_view(walked, files, read, final_reply=""):
    aliases = {}
    paths = {}

    def alias_for(path):
        prefix = f"/app/.devg-{len(paths)}/"
        alias = prefix + path.replace("\\", "/").lstrip("/")
        paths[prefix] = path
        aliases[alias] = path
        return alias

    virtual_walk = [alias_for(path) for path in sorted(walked)]
    reply = "\n".join(alias_for(path) for path in cited_paths(final_reply))

    def get_stat(alias):
        fp = aliases[alias]
        if fp not in files:
            raise FileNotFoundError(fp)
        size, mtime, _, _ = files[fp]
        return SimpleNamespace(st_size=size, st_mtime_ns=mtime)

    def read_structured(alias):
        if get_stat(alias).st_size > MAX_STRUCTURED_BYTES:
            raise _BoundedReadError("structured file exceeds read bound")
        raw = read(aliases[alias])
        if len(raw) > MAX_STRUCTURED_BYTES:
            raise _BoundedReadError("structured file exceeds read bound")
        return raw

    overrides = {
        "MAX_FINDINGS": None,
        "_walk": lambda _roots: iter(virtual_walk),
        "os": SimpleNamespace(
            stat=get_stat,
            path=SimpleNamespace(
                basename=posixpath.basename, dirname=posixpath.dirname,
                splitext=posixpath.splitext,
                isfile=lambda alias: aliases.get(alias) in files,
                realpath=lambda alias: files[aliases[alias]][2],
            ),
        ),
        "Path": lambda alias: SimpleNamespace(read_bytes=lambda: read_structured(alias)),
        "zipfile": SimpleNamespace(ZipFile=lambda alias, mode: _BoundedZipFile(read(aliases[alias]))),
    }
    return overrides, aliases, paths, reply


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
        limit = min(MAX_XLSX_BYTES, MAX_WORKSPACE_READ_BYTES - total)
        try:
            raw = snapshot._read_regular_bounded(leaf, limit)
        except ValueError as exc:
            raise _BoundedReadError("workspace read exceeds limits") from exc
        total += len(raw)
        return raw

    return walked, files, read


def snapshot_workspace(roots: Sequence[str]) -> dict[str, Any]:
    walked, files, read = _local_view(roots, "")
    overrides, _, _, _ = _frozen_view(walked, files, read)
    frozen = FunctionType(
        pre_exit_gate.snapshot_workspace.__code__,
        {**vars(pre_exit_gate), **overrides},
    )
    result = frozen(list(roots))
    for path, stats in result["files"].items():
        stats[2] = path
    return result


def inspect_workspace_view(roots, walked, files, read, input_snapshot, final_reply):
    archive_bytes = {}
    source_read = read

    def read(path):
        if os.path.splitext(path)[1].lower() != ".zip":
            return source_read(path)
        if path not in archive_bytes:
            try:
                archive_bytes[path] = source_read(path)
            except (OSError, _BoundedReadError) as exc:
                archive_bytes[path] = exc
        raw = archive_bytes[path]
        if isinstance(raw, Exception):
            raise raw
        return raw

    overrides, aliases, paths, reply = _frozen_view(walked, files, read, final_reply)
    structured_findings = {}

    def track_structured(check):
        def tracked(raw, label, *args):
            out = args[-1]
            start = len(out)
            check(raw, label, *args)
            if len(out) > start:
                structured_findings[label] = out[start].startswith("INVALID_JSON:") or (
                    out[start].startswith(f"CSV_DEFECT: {label} (parse error:")
                )
        return tracked

    overrides.update(
        _check_json=track_structured(pre_exit_gate._check_json),
        _check_csv=track_structured(pre_exit_gate._check_csv),
    )
    frozen = FunctionType(
        pre_exit_gate.inspect_workspace.__code__,
        {**vars(pre_exit_gate), **overrides},
    )
    base = frozen(roots, input_snapshot, reply)
    sizes = {aliases[alias]: files[aliases[alias]][0] for alias in base["checked_files"]}
    checked_aliases = {aliases[alias]: alias for alias in base["checked_files"]}
    by_artifact: dict[str, set[str]] = {}
    global_findings = set()
    for finding in base["findings"]:
        code, _, detail = finding.partition(": ")
        match = _ARTIFACT.match(detail)
        if match is None:
            global_findings.add(finding)
            continue
        path = paths[match[0]]
        alias = match[0] + path.replace("\\", "/").lstrip("/")
        text = f"{code}: {path}{detail[len(alias):]}"
        by_artifact.setdefault(path, set()).add(text)

    incomplete = False
    invalid_artifacts = {
        path for path, alias in checked_aliases.items() if structured_findings.get(alias)
    } | {
        path for path, issues in by_artifact.items()
        if any(issue.startswith(f"INVALID_ZIP: {path} (") for issue in issues)
    }
    archive_members = {}
    invalid_archive_members = {}
    clean_archive_members = {}
    empty_workbooks = []
    populated_workbooks = []

    def track_workbook(path, member, findings):
        if any(f.startswith(("INVALID_XLSX:", "UNVERIFIED_XLSX:")) for f in findings):
            return
        collection = empty_workbooks if any(f.startswith("EMPTY_XLSX:") for f in findings) else populated_workbooks
        collection.append([path, member])

    for path, size in sizes.items():
        ext = os.path.splitext(path)[1].lower()
        if not size or ext not in (".xlsx", ".zip"):
            continue
        try:
            raw = read(path)
            if ext == ".xlsx":
                findings = inspect_xlsx_bytes(raw, path)
                track_workbook(path, None, findings)
            else:
                books, members, invalid, defective = _inspect_zip_xlsx_members(raw, path)
                findings = []
                for name, issues in books.items():
                    track_workbook(path, name, issues)
                    findings.extend(issues)
                for member in members:
                    label = f"{checked_aliases[path]}::{member}"
                    if label in structured_findings:
                        defective.add(member)
                        if structured_findings[label]:
                            invalid.add(member)
                archive_members[path] = sorted(members)
                invalid_archive_members[path] = sorted(invalid)
                clean_archive_members[path] = sorted(members - defective)
        except _BoundedReadError:
            if ext == ".zip" and path in by_artifact:
                by_artifact[path] = {f for f in by_artifact[path] if not f.startswith("INVALID_ZIP:")}
            findings = [f"UNVERIFIED_WORKBOOK_INPUT: {path} (byte limit exceeded)"]
        except OSError:
            findings = [f"UNVERIFIED_WORKBOOK_INPUT: {path} (read failed)"]
        if findings:
            by_artifact.setdefault(path, set()).update(findings)
            incomplete |= any(f.startswith("UNVERIFIED_") for f in findings)
            if (ext == ".xlsx" and any(f.startswith("INVALID_XLSX:") for f in findings)
                    or any(f.startswith("UNVERIFIED_") for f in findings)):
                invalid_artifacts.add(path)

    display = sorted(global_findings | {f for items in by_artifact.values() for f in items})
    return {
        "findings": display[:MAX_FINDINGS],
        "repair_findings": [f for f in display if not f.startswith("UNVERIFIED_")][:MAX_FINDINGS],
        "total_findings": len(global_findings) + sum(map(len, by_artifact.values())),
        "checked_files": sorted(sizes),
        "file_sizes": sizes,
        "defective_files": sorted(by_artifact),
        "invalid_artifacts": sorted(invalid_artifacts),
        "archive_members": archive_members,
        "empty_workbooks": empty_workbooks,
        "populated_workbooks": populated_workbooks,
        "invalid_archive_members": invalid_archive_members,
        "clean_archive_members": clean_archive_members,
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
    member_regressions = any(
        set(members) - set(after_members.get(path, ()))
        or set(after_invalid.get(path, ())) - set(before_invalid.get(path, ()))
        or set(before_clean.get(path, ())) - set(after_clean.get(path, ()))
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


