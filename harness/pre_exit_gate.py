"""Task-neutral, read-only pre-submission deliverable gate (stdlib-only)."""
from __future__ import annotations
import csv, io, json, math, os, re, sys, zipfile
from pathlib import Path
from typing import Any, Callable
MAX_GATE_TURNS, GATE_TIMEOUT_S, MAX_FINDINGS, MAX_TMPL_BYTES = 1, 30, 20, 2 * 1024 * 1024
DEFAULT_ROOTS = ("/workspace", "/app", "/filesystem")
PRUNE_DIRS = {".git", "__pycache__", ".venv", "venv", "node_modules", ".pytest_cache", ".mypy_cache"}
SCRATCH_EXTS = {".py", ".sh", ".pyc", ".pyo", ".log", ".tmp", ".bak", ".swp"}
DELIV_DIRS = {"output", "outputs", "submission", "submissions"}
PLACEHOLDERS = {"nan", "inf", "-inf", "+inf", "infinity", "-infinity", "tbd", "todo", "fixme"}
CITED_RE = re.compile(r"(/(?:workspace|app|filesystem)/[^\s`'\"\)\],;:*<>]+\.[A-Za-z0-9]{1,8})")
def _is_scratch(fp: str) -> bool:
    return os.path.splitext(fp)[1].lower() in SCRATCH_EXTS and not (set(os.path.dirname(fp).replace("\\", "/").split("/")) & DELIV_DIRS)
def _walk(roots: list[str] | tuple[str, ...]):
    for root in roots:
        if root and os.path.isdir(root):
            for dp, dns, fns in os.walk(root):
                dns[:] = [d for d in dns if d not in PRUNE_DIRS and not d.startswith(".")]
                for fn in sorted(fns):
                    if not fn.startswith("."): yield os.path.join(dp, fn)
def snapshot_workspace(roots: list[str] | tuple[str, ...] = DEFAULT_ROOTS) -> dict[str, Any]:
    files, j_tmpls, c_tmpls = {}, {}, {}
    for fp in _walk(roots):
        try: st, rp = os.stat(fp), os.path.realpath(fp)
        except OSError: continue
        files[rp] = [st.st_size, st.st_mtime_ns, fp]
        ext = os.path.splitext(fp)[1].lower()
        if not (0 < st.st_size <= MAX_TMPL_BYTES) or ext not in (".json", ".csv", ".tsv"): continue
        try: raw = Path(fp).read_bytes()
        except OSError: continue
        name = os.path.basename(fp)
        if ext == ".json":
            try: obj = json.loads(raw.decode("utf-8"))
            except Exception: obj = None
            if isinstance(obj, dict) and len(obj) >= 2:
                j_tmpls[name] = {"keys": sorted(obj), "non_null": sorted(k for k, v in obj.items() if v is not None),
                                 "nested": {k: sorted(v) for k, v in obj.items() if isinstance(v, dict) and len(v) >= 2}}
        else:
            try:
                rows = [r for r in csv.reader(io.StringIO(raw.decode("utf-8-sig")), delimiter="\t" if ext == ".tsv" else ",") if any(c.strip() for c in r)]
                hdr = [c.strip() for c in rows[0]] if rows else []
                if len(hdr) >= 2 and all(hdr): c_tmpls[name] = hdr
            except Exception: pass
    return {"files": files, "templates": {"json": j_tmpls, "csv": c_tmpls}}
def _match_tmpl(dset: set[str], label: str, tmpls: dict[str, set[str]]) -> tuple[str, set[str]] | None:
    if len(dset) < 2: return None
    d_stem, best = os.path.splitext(os.path.basename(label.split("::")[-1]))[0].lower(), None
    for tname, tset in tmpls.items():
        if len(tset) < 2: continue
        inter, t_stem = dset & tset, os.path.splitext(tname)[0].lower()
        hint = (d_stem == t_stem) or any(w in t_stem for w in ("template", "schema", "example", "sample"))
        if len(inter) >= 2 and len(inter) / len(tset) >= 0.50 and (len(inter) / len(dset) >= 0.50 or hint):
            sc = len(inter) / len(dset | tset)
            if best is None or sc > best[0]: best = (sc, tname, tset)
    return (best[1], best[2]) if best else None
def _check_json(raw: bytes, label: str, j_tmpls: dict[str, Any], out: list[str]) -> None:
    try: obj = json.loads(raw.decode("utf-8"))
    except Exception as exc: out.append(f"INVALID_JSON: {label} ({exc})"); return
    if obj in ({}, []): out.append(f"NULL_OR_NAN: {label}:$ (empty root)"); return
    def walk(v: Any, path: str) -> None:
        if isinstance(v, float) and (math.isnan(v) or math.isinf(v)): out.append(f"NULL_OR_NAN: {label}:{path} (non-finite float)")
        elif isinstance(v, str) and v.strip().lower() in PLACEHOLDERS: out.append(f"NULL_OR_NAN: {label}:{path} (placeholder {v.strip()!r})")
        elif isinstance(v, dict): [walk(val, f"{path}.{k}") for k, val in v.items()]
        elif isinstance(v, list): [walk(val, f"{path}[{i}]") for i, val in enumerate(v)]
    walk(obj, "$")
    if isinstance(obj, dict) and j_tmpls:
        m = _match_tmpl(set(obj), label, {k: set(v["keys"]) for k, v in j_tmpls.items()})
        if m:
            tname, tset = m; tinfo = j_tmpls[tname]
            [out.append(f"MISSING_KEY: {label}:{mk} (vs {tname})") for mk in sorted(tset - set(obj))]
            [out.append(f"NULL_OR_NAN: {label}:$.{nk} (null for template key in {tname})") for nk in sorted(set(tinfo.get("non_null", [])) & set(obj)) if obj[nk] is None]
            for pk, sub in (tinfo.get("nested") or {}).items():
                if isinstance(obj.get(pk), dict) and len(set(sub) & set(obj[pk])) >= 2 and len(set(sub) & set(obj[pk])) / len(sub) >= 0.50:
                    [out.append(f"MISSING_KEY: {label}:{pk}.{mk} (vs {tname})") for mk in sorted(set(sub) - set(obj[pk]))]
def _check_csv(raw: bytes, label: str, delim: str, c_tmpls: dict[str, list[str]], out: list[str]) -> None:
    try: rows = [r for r in csv.reader(io.StringIO(raw.decode("utf-8-sig")), delimiter=delim) if any(c.strip() for c in r)]
    except Exception as exc: out.append(f"CSV_DEFECT: {label} (parse error: {exc})"); return
    if len(rows) < 2: out.append(f"CSV_DEFECT: {label} (fewer than 2 non-empty rows)"); return
    hdr = [c.strip() for c in rows[0]]
    for idx, row in enumerate(rows[1:], start=2):
        if len(row) != len(hdr): out.append(f"CSV_DEFECT: {label} (ragged row {idx}: {len(row)} cols != {len(hdr)})"); break
        [out.append(f"CSV_DEFECT: {label} (placeholder/NaN at row {idx} col {hdr[ci] or ci})") for ci, cell in enumerate(row) if cell.strip().lower() in PLACEHOLDERS]
    if c_tmpls:
        m = _match_tmpl(set(hdr), label, {k: set(v) for k, v in c_tmpls.items()})
        if m: [out.append(f"MISSING_KEY: {label}:{mc} (vs {m[0]})") for mc in sorted(m[1] - set(hdr))]
def inspect_workspace(roots: list[str] | tuple[str, ...], input_snapshot: dict[str, Any], final_reply: str = "") -> dict[str, Any]:
    prev, tmpls = (input_snapshot or {}).get("files") or {}, (input_snapshot or {}).get("templates") or {}
    j_tmpls, c_tmpls = tmpls.get("json") or {}, tmpls.get("csv") or {}
    findings, checked, seen, cited_missing = [], [], set(), []
    for fp in _walk(roots):
        try: st, rp = os.stat(fp), os.path.realpath(fp)
        except OSError: continue
        if rp in seen or _is_scratch(fp) or (rp in prev and prev[rp][0] == st.st_size and prev[rp][1] == st.st_mtime_ns): continue
        seen.add(rp); checked.append((fp, st.st_size))
    for m in CITED_RE.finditer(final_reply or ""):
        cp = m.group(1).rstrip(".")
        if _is_scratch(cp) or "/.../" in cp: continue
        if not os.path.isfile(cp): cited_missing.append(cp); continue
        st, rp = os.stat(cp), os.path.realpath(cp)
        if rp not in seen and not (rp in prev and prev[rp][0] == st.st_size and prev[rp][1] == st.st_mtime_ns): seen.add(rp); checked.append((cp, st.st_size))
    known_names = {os.path.basename(fp).lower() for fp, sz in checked if sz > 0}
    for fp, sz in checked:
        if sz == 0: findings.append(f"MISSING_OR_EMPTY: {fp}"); continue
        ext = os.path.splitext(fp)[1].lower()
        if ext == ".zip":
            try:
                with zipfile.ZipFile(fp, "r") as zf:
                    if zf.testzip() is not None: findings.append(f"INVALID_ZIP: {fp} (CRC error)"); continue
                    mems = [zi for zi in zf.infolist() if not zi.is_dir() and not os.path.basename(zi.filename).startswith(".") and not zi.filename.startswith("__MACOSX/")]
                    if not mems: findings.append(f"INVALID_ZIP: {fp} (empty archive)"); continue
                    for zi in mems:
                        lbl, mext = f"{fp}::{zi.filename}", os.path.splitext(zi.filename)[1].lower()
                        if zi.file_size == 0: findings.append(f"MISSING_OR_EMPTY: {lbl}"); continue
                        known_names.add(os.path.basename(zi.filename).lower())
                        if mext == ".json": _check_json(zf.read(zi), lbl, j_tmpls, findings)
                        elif mext in (".csv", ".tsv"): _check_csv(zf.read(zi), lbl, "\t" if mext == ".tsv" else ",", c_tmpls, findings)
            except Exception as exc: findings.append(f"INVALID_ZIP: {fp} ({exc})")
        elif ext == ".json": _check_json(Path(fp).read_bytes(), fp, j_tmpls, findings)
        elif ext in (".csv", ".tsv"): _check_csv(Path(fp).read_bytes(), fp, "\t" if ext == ".tsv" else ",", c_tmpls, findings)
    [findings.append(f"MISSING_OR_EMPTY: {cp}") for cp in cited_missing if os.path.basename(cp).lower() not in known_names]
    if not checked and not findings: findings.append("MISSING_OR_EMPTY: no newly created or modified deliverable files found")
    return {"findings": findings[:MAX_FINDINGS], "total_findings": len(findings), "checked_files": [c[0] for c in checked]}
def extract_transcript_telemetry(transcript_text: str) -> dict[str, Any]:
    tr_r, tr_b, wr, rd = 0, 0, [], set()
    for line in (transcript_text or "").splitlines():
        try: ev = json.loads(line)
        except ValueError: continue
        t, d = ev.get("type"), ev.get("data") or {}
        if t == "tool.execution_start" and isinstance(d.get("arguments"), dict) and d["arguments"].get("path"):
            if d.get("toolName") == "taskbox-write_file": wr.append(d["arguments"]["path"])
            elif d.get("toolName") == "taskbox-read_file": rd.add(d["arguments"]["path"])
        elif t == "tool.execution_complete" and "characters truncated" in str(d.get("result") or ""):
            if d.get("toolName") == "taskbox-read_file": tr_r += 1
            else: tr_b += 1
    return {"truncated_read_calls": tr_r, "truncated_bash_calls": tr_b, "unverified_writes": sorted(set(wr) - rd)}
def run_pre_exit_gate(exec_readonly_fn: Callable[[dict[str, Any], int], dict[str, Any]], input_snapshot: dict[str, Any], final_reply: str, gate_turns_used: int, mode: str = "enforce", roots: tuple[str, ...] = DEFAULT_ROOTS) -> tuple[bool, list[str], str | None, dict[str, Any]]:
    if gate_turns_used >= MAX_GATE_TURNS: return True, [], None, {"skipped": "max_gate_turns_reached"}
    try:
        res = exec_readonly_fn({"action": "inspect", "roots": list(roots), "input_snapshot": input_snapshot, "final_reply": final_reply}, GATE_TIMEOUT_S)
        findings = list(res.get("findings") or [])[:MAX_FINDINGS]
        meta = {"checked_files": res.get("checked_files") or [], "total_findings": res.get("total_findings", len(findings)), "gate_error": None}
    except Exception as exc: return True, [], None, {"checked_files": [], "total_findings": 0, "gate_error": f"{type(exc).__name__}: {exc}"}
    if not findings or mode == "shadow": return True, findings, None, meta
    prompt = ("Automated read-only pre-submission check found these concrete deliverable defects:\n" + "\n".join(f"- {f}" for f in findings)
              + "\n\nFix ONLY these issues and re-verify the modified file(s). Do not rewrite or alter already-valid deliverables or feasible design parameters unless required to fix a listed defect. Then provide your final summary reply without calling a tool.")
    return False, findings, prompt, meta
if __name__ == "__main__":
    req = json.loads(sys.stdin.read() or "{}")
    print(json.dumps(snapshot_workspace(req.get("roots") or DEFAULT_ROOTS) if req.get("action") == "snapshot" else inspect_workspace(req.get("roots") or DEFAULT_ROOTS, req.get("input_snapshot") or {}, req.get("final_reply") or "")))
