"""Multi-surface offline leakage and holdout linter (v2.2.1 CHK-11 / CHK-12).

Builds an irreversible salted SHA-256 hashed n-gram/token index from local task
files at runtime (never persisting raw gated text) and blocks holdout task IDs,
holdout instruction hashes, copied gated substrings, and task-specific hardcoding
across Idea Card metadata, prompt diffs/payloads, harness configs, and council
receipts.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import re
import sys
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Sequence

from ._common import (
    SCHEMA_VERSION,
    GarageError,
    atomic_write_json,
    sha256_text,
    strict_json_load_file,
    utc_now_iso,
)

LINTER_VERSION = "2.2.1-v1"

PROFILE_A_AUTHORING = "PROFILE_A_AUTHORING"
PROFILE_B_COUNCIL_OPS = "PROFILE_B_COUNCIL_OPS"
PROFILE_C_PUBLIC_SPEC = "PROFILE_C_PUBLIC_SPEC"
VALID_PROFILES = frozenset({PROFILE_A_AUTHORING, PROFILE_B_COUNCIL_OPS, PROFILE_C_PUBLIC_SPEC})

PUBLIC_SPEC_ALLOWED_TASK_IDS = frozenset(
    {
        "data-center-site-model",
        "roof-deck-design",
        "frame-extension-method",
    }
)

PUBLIC_SPEC_ALLOWED_PATHS = frozenset(
    {
        "/tests",
        "/logs/verifier",
        "/workspace/input",
        "/workspace/output",
    }
)

HOLDOUT_SCOPE_PERMITTED_DECISION_TYPES = frozenset(
    {
        "HOLDOUT_START_ZERO_USD",
        "HOLDOUT_START_PAID",
        "HOLDOUT_ROLLBACK_ZERO_USD",
        "HOLDOUT_INCONCLUSIVE_ADJUDICATION",
        "CAPTAIN_VOLUNTARY_ROLLBACK",
        "HOLDOUT_ABORT_BY_CAPTAIN",
        "POST_HOC_WAIVER_REVIEW",
    }
)

DEFAULT_BOILERPLATE_ALLOWLIST = frozenset(
    {
        "python",
        "json",
        "yaml",
        "csv",
        "markdown",
        "constraint",
        "constraints",
        "verify",
        "verification",
        "verifier",
        "metric",
        "metrics",
        "reward",
        "score",
        "schema",
        "output",
        "input",
        "workspace",
        "model",
        "prompt",
        "check",
        "checks",
        "result",
        "results",
        "error",
        "errors",
        "valid",
        "status",
        "summary",
        "table",
        "report",
        "design",
        "analysis",
        "unit",
        "units",
        "value",
        "values",
        "total",
        "mean",
        "pass",
        "fail",
        "true",
        "false",
        "null",
        "file",
        "files",
        "path",
        "data",
        "spec",
        "test",
        "tests",
    }
)

_CAMEL_BOUNDARY_RE = re.compile(r"([a-z0-9])([A-Z])|([A-Z]+)([A-Z][a-z])")
_WORD_RE = re.compile(r"[a-z0-9]+")
_IDENT_RE = re.compile(r"[A-Za-z0-9]+(?:[-_][A-Za-z0-9]+)*")
_FILENAME_RE = re.compile(r"(?<![A-Za-z0-9_.-])([A-Za-z0-9][A-Za-z0-9_.-]*\.[A-Za-z0-9]{1,8})(?![A-Za-z0-9_.-])")
_SHA256_HEX_RE = re.compile(r"\b[0-9a-fA-F]{64}\b")
_TESTS_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])(/tests(?:/[A-Za-z0-9_.-]+)*)")
_NUMERIC_CONST_RE = re.compile(
    r"(?<![A-Za-z0-9_])(\d{4,}(?:\.\d+)?|\d+(?:\.\d+)?\s*(?:mm|cm|km|kn|mpa|gpa|kw|mw|kv|hz|kg|lb|psi|psf|ksi|ft|deg|pa|bar))(?![A-Za-z0-9_])",
    re.IGNORECASE,
)
_VERIFIER_IMPORT_RE = re.compile(
    r"\b(?:import|from)\s+(?:tests?\b|verifier\b|test_outputs\b|grade\b|grader\b|eval_verifier\b)",
    re.IGNORECASE,
)


def _salted_hash(salt: str, category: str, normalized_token: str) -> str:
    return hashlib.sha256(f"{salt}|{category}|{normalized_token}".encode("utf-8")).hexdigest()


def normalize_for_tokens(text: str) -> str:
    """Normalize text with NFKC, camelCase/snake_case splitting, and lowercasing."""
    text = unicodedata.normalize("NFKC", text)
    text = _CAMEL_BOUNDARY_RE.sub(lambda m: f"{m.group(1) or m.group(3)} {m.group(2) or m.group(4)}", text)
    text = text.replace("_", " ").replace("-", " ")
    return text.lower()


def extract_word_tokens(text: str) -> list[tuple[str, int]]:
    """Return (word, char_offset) pairs after NFKC + camelCase/snake_case splitting."""
    norm = normalize_for_tokens(text)
    return [(m.group(0), m.start()) for m in _WORD_RE.finditer(norm)]


def _normalize_constant(raw: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", raw).lower())


def _normalize_identifier(raw: str) -> str:
    return unicodedata.normalize("NFKC", raw).strip().lower()


def _extract_ngrams(words: Sequence[tuple[str, int]], n: int) -> list[tuple[str, int]]:
    if len(words) < n:
        return []
    out: list[tuple[str, int]] = []
    for i in range(len(words) - n + 1):
        gram = " ".join(words[j][0] for j in range(i, i + n))
        out.append((gram, words[i][1]))
    return out


def build_leakage_index(
    *,
    task_sources: Sequence[dict[str, Any]],
    holdout_task_ids: Iterable[str] = (),
    holdout_instruction_sha256s: Iterable[str] = (),
    salt: str | None = None,
    ngram_size: int = 6,
    boilerplate_allowlist: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Build an irreversible salted SHA-256 leakage index with zero raw gated text.

    Each entry in `task_sources` may include:
      - task_id (str, required)
      - is_holdout (bool, optional; merged with holdout_task_ids)
      - instruction_text (str, optional) or instruction_path (str | Path, optional)
      - input_filenames (list[str], optional)
      - input_texts (list[str], optional)
      - test_filenames (list[str], optional)
      - test_texts (list[str], optional)
      - verifier_keys (list[str], optional)
      - numeric_constants (list[str], optional)
    """
    if ngram_size < 3:
        raise GarageError("INVALID_NGRAM_SIZE", f"ngram_size must be >= 3, got {ngram_size}")

    index_salt = salt or os.urandom(16).hex()
    allowlist = set(DEFAULT_BOILERPLATE_ALLOWLIST)
    if boilerplate_allowlist:
        allowlist.update(_normalize_identifier(x) for x in boilerplate_allowlist)

    holdout_id_set = {_normalize_identifier(t) for t in holdout_task_ids if str(t).strip()}
    holdout_inst_hashes = {str(h).strip().lower() for h in holdout_instruction_sha256s if str(h).strip()}

    holdout_task_id_hashes: set[str] = set()
    non_holdout_task_id_hashes: set[str] = set()
    gated_ngram_hashes: set[str] = set()
    input_filename_hashes: set[str] = set()
    test_filename_hashes: set[str] = set()
    verifier_key_hashes: set[str] = set()
    numeric_constant_hashes: set[str] = set()

    # Pre-hash any holdout_task_ids supplied solely via registry.
    for tid in holdout_id_set:
        holdout_task_id_hashes.add(_salted_hash(index_salt, "task_id", tid))
        holdout_task_id_hashes.add(_salted_hash(index_salt, "task_id_norm", normalize_for_tokens(tid).strip()))

    # Track numeric constants per task so only task-unique constants are indexed as task-specific.
    constant_to_tasks: dict[str, set[str]] = {}

    for src in task_sources:
        raw_tid = str(src.get("task_id", "")).strip()
        if not raw_tid:
            raise GarageError("INVALID_TASK_SOURCE", "Every task source must include non-empty task_id")
        tid = _normalize_identifier(raw_tid)
        is_holdout = bool(src.get("is_holdout", False)) or (tid in holdout_id_set)

        tid_hash = _salted_hash(index_salt, "task_id", tid)
        tid_norm_hash = _salted_hash(index_salt, "task_id_norm", normalize_for_tokens(tid).strip())
        if is_holdout:
            holdout_id_set.add(tid)
            holdout_task_id_hashes.add(tid_hash)
            holdout_task_id_hashes.add(tid_norm_hash)
        else:
            non_holdout_task_id_hashes.add(tid_hash)
            non_holdout_task_id_hashes.add(tid_norm_hash)

        inst_text = src.get("instruction_text")
        if inst_text is None and src.get("instruction_path"):
            inst_text = Path(src["instruction_path"]).read_text(encoding="utf-8")
        if isinstance(inst_text, str) and inst_text:
            inst_sha = sha256_text(inst_text)
            if is_holdout:
                holdout_inst_hashes.add(inst_sha)
            words = extract_word_tokens(inst_text)
            for gram, _ in _extract_ngrams(words, ngram_size):
                gated_ngram_hashes.add(_salted_hash(index_salt, "ngram", gram))
            for m in _NUMERIC_CONST_RE.finditer(inst_text):
                nc = _normalize_constant(m.group(1))
                constant_to_tasks.setdefault(nc, set()).add(tid)

        for extra_text in list(src.get("input_texts") or []) + list(src.get("test_texts") or []):
            if not extra_text:
                continue
            words = extract_word_tokens(str(extra_text))
            for gram, _ in _extract_ngrams(words, ngram_size):
                gated_ngram_hashes.add(_salted_hash(index_salt, "ngram", gram))
            for m in _NUMERIC_CONST_RE.finditer(str(extra_text)):
                nc = _normalize_constant(m.group(1))
                constant_to_tasks.setdefault(nc, set()).add(tid)

        for fname in src.get("input_filenames") or []:
            nf = _normalize_identifier(Path(str(fname)).name)
            if nf and nf not in allowlist:
                input_filename_hashes.add(_salted_hash(index_salt, "input_file", nf))

        for fname in src.get("test_filenames") or []:
            nf = _normalize_identifier(Path(str(fname)).name)
            if nf and nf not in allowlist:
                test_filename_hashes.add(_salted_hash(index_salt, "test_file", nf))

        for vkey in src.get("verifier_keys") or []:
            nv = _normalize_identifier(str(vkey))
            if nv and nv not in allowlist:
                verifier_key_hashes.add(_salted_hash(index_salt, "verifier_key", nv))
                verifier_key_hashes.add(_salted_hash(index_salt, "verifier_key", normalize_for_tokens(nv).strip()))

        for const in src.get("numeric_constants") or []:
            nc = _normalize_constant(str(const))
            if nc:
                constant_to_tasks.setdefault(nc, set()).add(tid)

    # Index task-unique numeric constants (appearing in strictly one task).
    for nc, tasks_with_const in constant_to_tasks.items():
        if len(tasks_with_const) == 1:
            numeric_constant_hashes.add(_salted_hash(index_salt, "num_const", nc))

    return {
        "schema_version": SCHEMA_VERSION,
        "index_format": "salted_sha256_v1",
        "linter_version": LINTER_VERSION,
        "built_utc": utc_now_iso(),
        "salt": index_salt,
        "ngram_size": ngram_size,
        "boilerplate_allowlist": sorted(allowlist),
        "holdout_task_id_hashes": sorted(holdout_task_id_hashes),
        "non_holdout_dev_task_id_hashes": sorted(non_holdout_task_id_hashes),
        "holdout_instruction_sha256s": sorted(holdout_inst_hashes),
        "gated_ngram_hashes": sorted(gated_ngram_hashes),
        "input_filename_hashes": sorted(input_filename_hashes),
        "test_filename_hashes": sorted(test_filename_hashes),
        "verifier_key_hashes": sorted(verifier_key_hashes),
        "numeric_constant_hashes": sorted(numeric_constant_hashes),
        "stats": {
            "tasks_indexed": len(task_sources),
            "holdout_task_id_hashes": len(holdout_task_id_hashes),
            "non_holdout_dev_task_id_hashes": len(non_holdout_task_id_hashes),
            "holdout_instruction_sha256s": len(holdout_inst_hashes),
            "gated_ngram_hashes": len(gated_ngram_hashes),
            "input_filename_hashes": len(input_filename_hashes),
            "test_filename_hashes": len(test_filename_hashes),
            "verifier_key_hashes": len(verifier_key_hashes),
            "numeric_constant_hashes": len(numeric_constant_hashes),
        },
    }


@dataclass(frozen=True)
class LintViolation:
    """Sanitized violation receipt (counts/offsets/category only; never echoes gated text)."""

    category: str
    surface: str
    offset: int
    detail_code: str


@dataclass
class LintResult:
    passed: bool
    profile: str
    linter_version: str = LINTER_VERSION
    holdout_refs_count: int = 0
    uncalibrated_rubric_refs_count: int = 0
    gated_ngram_matches: int = 0
    denylist_matches: int = 0
    ast_scan_passed: bool = True
    violations: list[LintViolation] = field(default_factory=list)
    audited_utc: str = field(default_factory=utc_now_iso)
    auditor: str = "card_linter"

    def to_audit_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "holdout_refs_count": self.holdout_refs_count,
            "uncalibrated_rubric_refs_count": self.uncalibrated_rubric_refs_count,
            "gated_ngram_matches": self.gated_ngram_matches,
            "denylist_matches": self.denylist_matches,
            "ast_scan_passed": self.ast_scan_passed,
            "linter_profile": self.profile,
            "linter_version": self.linter_version,
            "audited_utc": self.audited_utc,
            "auditor": self.auditor,
            "violations": [
                {
                    "category": v.category,
                    "surface": v.surface,
                    "offset": v.offset,
                    "detail_code": v.detail_code,
                }
                for v in self.violations
            ],
        }


class LeakageLinter:
    """Offline read-only linter consuming a salted SHA-256 hashed leakage index."""

    def __init__(self, index: dict[str, Any]) -> None:
        if index.get("index_format") != "salted_sha256_v1":
            raise GarageError("INVALID_LEAKAGE_INDEX", f"Unsupported index_format: {index.get('index_format')!r}")
        self.salt = str(index["salt"])
        self.ngram_size = int(index.get("ngram_size", 6))
        self.allowlist = frozenset(index.get("boilerplate_allowlist") or DEFAULT_BOILERPLATE_ALLOWLIST)
        self.holdout_task_id_hashes = frozenset(index.get("holdout_task_id_hashes") or ())
        self.non_holdout_dev_task_id_hashes = frozenset(index.get("non_holdout_dev_task_id_hashes") or ())
        self.holdout_instruction_sha256s = frozenset(
            str(h).lower() for h in (index.get("holdout_instruction_sha256s") or ())
        )
        self.gated_ngram_hashes = frozenset(index.get("gated_ngram_hashes") or ())
        self.input_filename_hashes = frozenset(index.get("input_filename_hashes") or ())
        self.test_filename_hashes = frozenset(index.get("test_filename_hashes") or ())
        self.verifier_key_hashes = frozenset(index.get("verifier_key_hashes") or ())
        self.numeric_constant_hashes = frozenset(index.get("numeric_constant_hashes") or ())

    @classmethod
    def from_file(cls, path: str | Path) -> "LeakageLinter":
        return cls(strict_json_load_file(path))

    def is_holdout_task_id(self, task_id: str) -> bool:
        tid = _normalize_identifier(task_id)
        if not tid:
            return False
        return (
            _salted_hash(self.salt, "task_id", tid) in self.holdout_task_id_hashes
            or _salted_hash(self.salt, "task_id_norm", normalize_for_tokens(tid).strip()) in self.holdout_task_id_hashes
        )

    def is_non_holdout_dev_task_id(self, task_id: str) -> bool:
        tid = _normalize_identifier(task_id)
        if not tid:
            return False
        return (
            _salted_hash(self.salt, "task_id", tid) in self.non_holdout_dev_task_id_hashes
            or _salted_hash(self.salt, "task_id_norm", normalize_for_tokens(tid).strip())
            in self.non_holdout_dev_task_id_hashes
        )

    def is_holdout_instruction_hash(self, digest: str) -> bool:
        return str(digest).strip().lower() in self.holdout_instruction_sha256s

    def _scan_text_into(
        self,
        text: str,
        *,
        surface: str,
        profile: str,
        violations: list[LintViolation],
        counters: dict[str, int],
        permitted_holdout_ids: frozenset[str] = frozenset(),
        is_code_or_config: bool = False,
    ) -> None:
        if not text:
            return

        # 1. Exact holdout instruction SHA-256 hashes anywhere in text.
        for m in _SHA256_HEX_RE.finditer(text):
            if m.group(0).lower() in self.holdout_instruction_sha256s:
                counters["holdout_refs_count"] += 1
                violations.append(LintViolation("HOLDOUT_INSTRUCTION_HASH", surface, m.start(), "SHA256_MATCH"))

        # 2. Gated >= N-word contiguous n-grams (all profiles).
        words = extract_word_tokens(text)
        for gram, offset in _extract_ngrams(words, self.ngram_size):
            if _salted_hash(self.salt, "ngram", gram) in self.gated_ngram_hashes:
                counters["gated_ngram_matches"] += 1
                violations.append(LintViolation("GATED_NGRAM_MATCH", surface, offset, f"NGRAM_{self.ngram_size}"))

        # 3. /tests paths (universal except exact public generic dirs in PROFILE_C_PUBLIC_SPEC).
        for m in _TESTS_PATH_RE.finditer(text):
            path_lit = m.group(1)
            if profile == PROFILE_C_PUBLIC_SPEC and path_lit in PUBLIC_SPEC_ALLOWED_PATHS:
                continue
            counters["denylist_matches"] += 1
            violations.append(LintViolation("PROHIBITED_TESTS_PATH", surface, m.start(), "TESTS_PATH_LITERAL"))

        # 4. Indexed task-specific input and test filenames (all profiles).
        for m in _FILENAME_RE.finditer(text):
            fname = _normalize_identifier(m.group(1))
            if fname in self.allowlist:
                continue
            if _salted_hash(self.salt, "input_file", fname) in self.input_filename_hashes:
                counters["denylist_matches"] += 1
                violations.append(LintViolation("TASK_INPUT_FILENAME", surface, m.start(), "INDEXED_INPUT_FILENAME"))
            elif _salted_hash(self.salt, "test_file", fname) in self.test_filename_hashes:
                counters["denylist_matches"] += 1
                violations.append(LintViolation("TASK_TEST_FILENAME", surface, m.start(), "INDEXED_TEST_FILENAME"))

        # 5. Task-unique >= 4-digit numeric constants / unit-value pairs (all profiles).
        for m in _NUMERIC_CONST_RE.finditer(text):
            nc = _normalize_constant(m.group(1))
            if _salted_hash(self.salt, "num_const", nc) in self.numeric_constant_hashes:
                counters["denylist_matches"] += 1
                violations.append(LintViolation("TASK_UNIQUE_CONSTANT", surface, m.start(), "INDEXED_NUMERIC_CONSTANT"))

        # 6. Identifiers: holdout task IDs, non-holdout dev task IDs, verifier check/metric keys.
        for m in _IDENT_RE.finditer(text):
            raw_tok = m.group(0)
            ident = _normalize_identifier(raw_tok)
            if ident in self.allowlist:
                continue

            if self.is_holdout_task_id(ident):
                if profile == PROFILE_C_PUBLIC_SPEC and ident in PUBLIC_SPEC_ALLOWED_TASK_IDS:
                    pass
                elif profile == PROFILE_B_COUNCIL_OPS and ident in permitted_holdout_ids:
                    pass
                else:
                    counters["holdout_refs_count"] += 1
                    violations.append(LintViolation("HOLDOUT_TASK_ID", surface, m.start(), "INDEXED_HOLDOUT_ID"))
                    continue

            if self.is_non_holdout_dev_task_id(ident):
                if profile == PROFILE_A_AUTHORING:
                    counters["denylist_matches"] += 1
                    violations.append(LintViolation("DEV_TASK_ID_HARDCODE", surface, m.start(), "INDEXED_DEV_TASK_ID"))
                    continue
                if profile == PROFILE_C_PUBLIC_SPEC and ident not in PUBLIC_SPEC_ALLOWED_TASK_IDS:
                    counters["denylist_matches"] += 1
                    violations.append(LintViolation("DEV_TASK_ID_PUBLIC_SPEC", surface, m.start(), "NON_PUBLIC_TASK_ID"))
                    continue

            if (
                _salted_hash(self.salt, "verifier_key", ident) in self.verifier_key_hashes
                or _salted_hash(self.salt, "verifier_key", normalize_for_tokens(ident).strip())
                in self.verifier_key_hashes
            ):
                counters["denylist_matches"] += 1
                violations.append(LintViolation("VERIFIER_KEY_HARDCODE", surface, m.start(), "INDEXED_VERIFIER_KEY"))

        # 7. Code / config AST & regex scan for verifier imports or hardcoded task/test strings.
        if is_code_or_config:
            self._scan_code_surface(text, surface=surface, violations=violations, counters=counters)

    def _scan_code_surface(
        self,
        text: str,
        *,
        surface: str,
        violations: list[LintViolation],
        counters: dict[str, int],
    ) -> None:
        for m in _VERIFIER_IMPORT_RE.finditer(text):
            counters["ast_failed"] += 1
            counters["denylist_matches"] += 1
            violations.append(LintViolation("VERIFIER_IMPORT", surface, m.start(), "REGEX_VERIFIER_IMPORT"))

        try:
            tree = ast.parse(text)
        except SyntaxError:
            return

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".", 1)[0].lower()
                    if top in {"tests", "test", "verifier", "test_outputs", "grader"}:
                        counters["ast_failed"] += 1
                        counters["denylist_matches"] += 1
                        violations.append(
                            LintViolation("VERIFIER_IMPORT", surface, getattr(node, "lineno", 0), "AST_IMPORT")
                        )
            elif isinstance(node, ast.ImportFrom):
                mod = (node.module or "").split(".", 1)[0].lower()
                if mod in {"tests", "test", "verifier", "test_outputs", "grader"}:
                    counters["ast_failed"] += 1
                    counters["denylist_matches"] += 1
                    violations.append(
                        LintViolation("VERIFIER_IMPORT", surface, getattr(node, "lineno", 0), "AST_IMPORT_FROM")
                    )
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                s = node.value
                if "/tests" in s or "\\tests" in s:
                    counters["ast_failed"] += 1
                    counters["denylist_matches"] += 1
                    violations.append(
                        LintViolation("HARDCODED_TESTS_STRING", surface, getattr(node, "lineno", 0), "AST_TESTS_LITERAL")
                    )
                for m in _IDENT_RE.finditer(s):
                    ident = _normalize_identifier(m.group(0))
                    if self.is_holdout_task_id(ident) or self.is_non_holdout_dev_task_id(ident):
                        counters["ast_failed"] += 1
                        counters["denylist_matches"] += 1
                        violations.append(
                            LintViolation(
                                "HARDCODED_TASK_ID_IN_CODE", surface, getattr(node, "lineno", 0), "AST_TASK_ID"
                            )
                        )

    def lint_text(
        self,
        text: str,
        *,
        profile: str = PROFILE_A_AUTHORING,
        surface: str = "text",
        permitted_holdout_ids: Iterable[str] = (),
        is_code_or_config: bool = False,
        auditor: str = "card_linter",
    ) -> LintResult:
        if profile not in VALID_PROFILES:
            raise GarageError("INVALID_LINTER_PROFILE", f"Unknown linter profile: {profile!r}")
        violations: list[LintViolation] = []
        counters = {
            "holdout_refs_count": 0,
            "uncalibrated_rubric_refs_count": 0,
            "gated_ngram_matches": 0,
            "denylist_matches": 0,
            "ast_failed": 0,
        }
        permitted = frozenset(_normalize_identifier(x) for x in permitted_holdout_ids)
        self._scan_text_into(
            text,
            surface=surface,
            profile=profile,
            violations=violations,
            counters=counters,
            permitted_holdout_ids=permitted,
            is_code_or_config=is_code_or_config,
        )
        passed = len(violations) == 0 and counters["ast_failed"] == 0
        return LintResult(
            passed=passed,
            profile=profile,
            holdout_refs_count=counters["holdout_refs_count"],
            uncalibrated_rubric_refs_count=counters["uncalibrated_rubric_refs_count"],
            gated_ngram_matches=counters["gated_ngram_matches"],
            denylist_matches=counters["denylist_matches"],
            ast_scan_passed=(counters["ast_failed"] == 0),
            violations=violations,
            auditor=auditor,
        )

    def lint_card(
        self,
        card: dict[str, Any],
        *,
        full_payload_text: str = "",
        diff_text: str = "",
        profile: str = PROFILE_A_AUTHORING,
        uncalibrated_rubric_task_ids: Iterable[str] = (),
        auditor: str = "card_linter",
    ) -> LintResult:
        """Lint Idea Card metadata, structural cell refs, diff, and full assembled payload."""
        if profile not in VALID_PROFILES:
            raise GarageError("INVALID_LINTER_PROFILE", f"Unknown linter profile: {profile!r}")
        if card.get("author_actor") and auditor == card.get("author_actor"):
            raise GarageError("AUDITOR_EQUALS_AUTHOR", "Leakage auditor must differ from card author_actor")

        violations: list[LintViolation] = []
        counters = {
            "holdout_refs_count": 0,
            "uncalibrated_rubric_refs_count": 0,
            "gated_ngram_matches": 0,
            "denylist_matches": 0,
            "ast_failed": 0,
        }
        uncal_rubric = frozenset(_normalize_identifier(t) for t in uncalibrated_rubric_task_ids)

        # 1. Structural cell lists: block holdouts and uncalibrated rubric tasks.
        cell_fields = [
            ("target_cells", card.get("target_cells") or []),
            ("guard_cells", card.get("guard_cells") or []),
            ("effective_validation_scope", card.get("effective_validation_scope") or []),
        ]
        fresh_cell = card.get("fresh_validation_cell")
        if fresh_cell is not None:
            cell_fields.append(("fresh_validation_cell", [fresh_cell]))

        for field_name, cells in cell_fields:
            for idx, cell in enumerate(cells):
                task_id = cell[1] if isinstance(cell, (list, tuple)) and len(cell) == 2 else str(cell)
                norm_tid = _normalize_identifier(str(task_id))
                if self.is_holdout_task_id(norm_tid):
                    counters["holdout_refs_count"] += 1
                    violations.append(LintViolation("HOLDOUT_CELL_REF", field_name, idx, "STRUCTURAL_HOLDOUT"))
                if norm_tid in uncal_rubric:
                    counters["uncalibrated_rubric_refs_count"] += 1
                    violations.append(LintViolation("UNCALIBRATED_RUBRIC_REF", field_name, idx, "CHK8_DISABLED"))

        # Check explicit instruction_sha256 references if present in metadata.
        for key in ("instruction_sha256", "task_instruction_sha256"):
            val = card.get(key)
            if isinstance(val, str) and self.is_holdout_instruction_hash(val):
                counters["holdout_refs_count"] += 1
                violations.append(LintViolation("HOLDOUT_INSTRUCTION_HASH", key, 0, "METADATA_HASH_MATCH"))

        # 2. Free-text card metadata surfaces.
        free_text_fields = {
            "change_summary": card.get("change_summary") or "",
            "diff_summary": card.get("diff_summary") or "",
            "revision_rationale": card.get("revision_rationale") or "",
            "falsification_condition": (card.get("predicted_effect") or {}).get("falsification_condition") or "",
            "disposition_reason": card.get("disposition_reason") or "",
            "override_reason": card.get("override_reason") or "",
            "regression_waiver_reason": card.get("regression_waiver_reason") or "",
        }
        for fname, fval in free_text_fields.items():
            if isinstance(fval, str) and fval:
                self._scan_text_into(fval, surface=fname, profile=profile, violations=violations, counters=counters)

        # 3. Both diff text AND full assembled payload text (catching cross-boundary spans).
        is_code = card.get("change_type") == "harness_tool_setup"
        if diff_text:
            self._scan_text_into(
                diff_text,
                surface="payload_diff",
                profile=profile,
                violations=violations,
                counters=counters,
                is_code_or_config=is_code,
            )
        if full_payload_text:
            self._scan_text_into(
                full_payload_text,
                surface="full_payload",
                profile=profile,
                violations=violations,
                counters=counters,
                is_code_or_config=is_code,
            )

        passed = len(violations) == 0 and counters["ast_failed"] == 0
        return LintResult(
            passed=passed,
            profile=profile,
            holdout_refs_count=counters["holdout_refs_count"],
            uncalibrated_rubric_refs_count=counters["uncalibrated_rubric_refs_count"],
            gated_ngram_matches=counters["gated_ngram_matches"],
            denylist_matches=counters["denylist_matches"],
            ast_scan_passed=(counters["ast_failed"] == 0),
            violations=violations,
            auditor=auditor,
        )

    def lint_council_artifact(
        self,
        text: str,
        *,
        decision_type: str,
        scope_holdout_task_ids: Iterable[str] = (),
        surface: str = "council_artifact",
        auditor: str = "card_linter",
    ) -> LintResult:
        """Lint a 3-Model Council prompt, member response, or synthesis/dissent receipt."""
        if decision_type == "SPEC_REVISION":
            profile = PROFILE_C_PUBLIC_SPEC
            permitted: Iterable[str] = ()
        else:
            profile = PROFILE_B_COUNCIL_OPS
            permitted = scope_holdout_task_ids if decision_type in HOLDOUT_SCOPE_PERMITTED_DECISION_TYPES else ()
        return self.lint_text(
            text,
            profile=profile,
            surface=surface,
            permitted_holdout_ids=permitted,
            is_code_or_config=False,
            auditor=auditor,
        )


def _cli(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="PLE Garage offline leakage & holdout linter (v2.2.1).")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_build = sub.add_parser("build-index", help="Build irreversible hashed leakage index from local task manifest.")
    p_build.add_argument("--sources", required=True, help="JSON file containing {task_sources, holdout_task_ids, ...}")
    p_build.add_argument("--out", required=True, help="Output path for salted SHA-256 leakage index JSON.")
    p_build.add_argument("--ngram-size", type=int, default=6)

    p_text = sub.add_parser("lint-text", help="Lint a text or prompt file against a hashed leakage index.")
    p_text.add_argument("--index", required=True)
    p_text.add_argument("--file", required=True)
    p_text.add_argument("--profile", default=PROFILE_A_AUTHORING, choices=sorted(VALID_PROFILES))
    p_text.add_argument("--code", action="store_true", help="Enable AST/regex code-surface checks.")

    p_card = sub.add_parser("lint-card", help="Lint an Idea Card JSON + optional payload/diff files.")
    p_card.add_argument("--index", required=True)
    p_card.add_argument("--card", required=True)
    p_card.add_argument("--payload", default=None)
    p_card.add_argument("--diff", default=None)
    p_card.add_argument("--profile", default=PROFILE_A_AUTHORING, choices=sorted(VALID_PROFILES))

    args = parser.parse_args(argv)
    if args.cmd == "build-index":
        spec = strict_json_load_file(args.sources)
        idx = build_leakage_index(
            task_sources=spec.get("task_sources") or [],
            holdout_task_ids=spec.get("holdout_task_ids") or [],
            holdout_instruction_sha256s=spec.get("holdout_instruction_sha256s") or [],
            salt=spec.get("salt"),
            ngram_size=args.ngram_size,
            boilerplate_allowlist=spec.get("boilerplate_allowlist"),
        )
        atomic_write_json(args.out, idx)
        print(json.dumps({"status": "ok", "out": args.out, "stats": idx["stats"]}, indent=2))
        return 0

    linter = LeakageLinter.from_file(args.index)
    if args.cmd == "lint-text":
        res = linter.lint_text(
            Path(args.file).read_text(encoding="utf-8"),
            profile=args.profile,
            surface=Path(args.file).name,
            is_code_or_config=args.code,
        )
        print(json.dumps(res.to_audit_dict(), indent=2))
        return 0 if res.passed else 1

    if args.cmd == "lint-card":
        card = strict_json_load_file(args.card)
        payload_text = Path(args.payload).read_text(encoding="utf-8") if args.payload else ""
        diff_text = Path(args.diff).read_text(encoding="utf-8") if args.diff else ""
        res = linter.lint_card(card, full_payload_text=payload_text, diff_text=diff_text, profile=args.profile)
        print(json.dumps(res.to_audit_dict(), indent=2))
        return 0 if res.passed else 1

    return 2


if __name__ == "__main__":
    sys.exit(_cli())
