"""Deterministic staged tool-output elision for context-overflow recovery.

Implements three purely deterministic elision stages with zero LLM calls and
zero summarization:
- Stage 1 (soft, >= 70% budget or 1st reactive 400): elides `role="tool"`
  bodies older than the last 4 assistant-tool turns, preserving recent error
  outputs and short outputs (< 500 chars).
- Stage 2 (aggressive, >= 85% budget or 2nd reactive 400): elides `role="tool"`
  bodies older than the last 2 assistant-tool turns, still preserving the
  newest error output if any.
- Stage 3 (emergency, >= 95% budget or 3rd reactive 400): elides all
  `role="tool"` bodies except the newest assistant-tool turn's outputs and
  retains a compact deterministic list of known created/edited paths.

Invariants preserved at every stage:
- `messages[0]` (system prompt) and `messages[1]` (task instruction) stay
  100% verbatim.
- Every `role="assistant"` message stays 100% verbatim (preserving Gemini
  `extra_content` / thought signatures and Claude signed thinking blocks).
- Every `role="tool"` message keeps its exact `tool_call_id`.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass
import json
import re
from typing import Any

STAGE_1_RATIO = 0.70
STAGE_2_RATIO = 0.85
STAGE_3_RATIO = 0.95

STAGE_1_KEEP_TURNS = 4
STAGE_2_KEEP_TURNS = 2
STAGE_3_KEEP_TURNS = 1

STAGE_1_SHORT_CHARS = 500
STAGE_1_KEEP_ERRORS = 2
STAGE_2_KEEP_ERRORS = 1

MAX_HINT_CHARS = 80
MAX_KNOWN_FILES = 50
ELIDED_MARKER = "elided; re-read with read_file if needed"
KNOWN_FILES_MARKER = "[known_files:"

_EXIT_CODE_RE = re.compile(r"^exit code (-?\d+)\b")


@dataclass(frozen=True)
class ElisionResult:
    """Summary of one deterministic elision pass."""

    stage: int
    elided_count: int
    freed_chars: int
    known_files: tuple[str, ...] = ()


@dataclass(frozen=True)
class _ToolCallMeta:
    tool_name: str
    hint: str
    turn_index: int


def proactive_stage_for(estimated_tokens: int, budget_tokens: int) -> int:
    """Returns the proactive elision stage (0..3) for the given token ratio."""
    if budget_tokens <= 0 or estimated_tokens <= 0:
        return 0
    ratio = estimated_tokens / budget_tokens
    if ratio >= STAGE_3_RATIO:
        return 3
    if ratio >= STAGE_2_RATIO:
        return 2
    if ratio >= STAGE_1_RATIO:
        return 1
    return 0


def message_char_length(messages: list[dict[str, Any]]) -> int:
    """Computes deterministic character count across conversation messages."""
    total = 0
    for msg in messages:
        content = msg.get("content")
        if isinstance(content, str):
            total += len(content)
        elif isinstance(content, list):
            for block in content:
                if isinstance(block, dict):
                    text = block.get("text")
                    if isinstance(text, str):
                        total += len(text)
        tool_calls = msg.get("tool_calls")
        if isinstance(tool_calls, list):
            for call in tool_calls:
                fn = call.get("function") if isinstance(call, dict) else None
                if isinstance(fn, dict):
                    name = fn.get("name")
                    if isinstance(name, str):
                        total += len(name)
                    args = fn.get("arguments")
                    if isinstance(args, str):
                        total += len(args)
                    elif isinstance(args, dict):
                        total += len(json.dumps(args, sort_keys=True))
    return total


def estimate_messages_tokens(messages: list[dict[str, Any]]) -> int:
    """Conservative char-based token estimate (~4 chars per token)."""
    return message_char_length(messages) // 4


def is_error_tool_output(content: Any) -> bool:
    """Returns True when a tool message body represents a tool or command error."""
    if not isinstance(content, str):
        return False
    stripped = content.lstrip()
    if not stripped:
        return False
    if stripped.lower().startswith("error:"):
        return True
    first_line = stripped.splitlines()[0]
    match = _EXIT_CODE_RE.match(first_line)
    if match and int(match.group(1)) != 0:
        return True
    if "timed out after" in first_line:
        return True
    return False


def _parse_call_args(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except ValueError:
            return {}
        if isinstance(parsed, dict):
            return parsed
    return {}


def _extract_hint(tool_name: str, args: dict[str, Any]) -> str:
    if tool_name in ("read_file", "write_file", "edit_file"):
        path = args.get("path")
        if isinstance(path, str) and path.strip():
            cleaned = path.strip()
            if len(cleaned) > MAX_HINT_CHARS:
                cleaned = cleaned[: MAX_HINT_CHARS - 3] + "..."
            return f"path={cleaned}"
    elif tool_name == "bash":
        cmd = args.get("command")
        if isinstance(cmd, str) and cmd.strip():
            first = " ".join(cmd.strip().splitlines()[0].split())
            if len(first) > MAX_HINT_CHARS:
                first = first[: MAX_HINT_CHARS - 3] + "..."
            return f"cmd={first}"
    elif tool_name == "mcp_call_tool":
        server = args.get("server")
        tool = args.get("tool")
        if isinstance(server, str) and isinstance(tool, str):
            return f"mcp={server}/{tool}"
    elif tool_name == "mcp_list_tools":
        server = args.get("server")
        if isinstance(server, str) and server.strip():
            return f"mcp={server.strip()}"
    return ""


def _build_placeholder(
    tool_name: str,
    hint: str,
    orig_chars: int,
    *,
    known_files: tuple[str, ...] = (),
) -> str:
    parts = [f"tool={tool_name}"]
    if hint:
        parts.append(hint)
    parts.append(f"orig_chars={orig_chars}")
    header = f"[{' '.join(parts)}; {ELIDED_MARKER}]"
    if known_files:
        shown = known_files[:MAX_KNOWN_FILES]
        suffix = f" (+{len(known_files) - len(shown)} more)" if len(known_files) > len(shown) else ""
        return f"{header}\n{KNOWN_FILES_MARKER} {', '.join(shown)}{suffix}]"
    return header


def _scan_history(
    messages: list[dict[str, Any]],
) -> tuple[
    dict[str, _ToolCallMeta],
    list[tuple[int, int]],
    int,
    tuple[str, ...],
]:
    """Maps tool calls, tool-message turn indices, total tool turns, and written paths."""
    call_meta: dict[str, _ToolCallMeta] = {}
    tool_turns: list[tuple[int, int]] = []
    written_paths: set[str] = set()

    next_turn_idx = 0
    fallback_turn_idx: int | None = None
    in_tool_block = False

    for msg_idx in range(2, len(messages)):
        msg = messages[msg_idx]
        role = msg.get("role")
        if role == "assistant":
            in_tool_block = False
            calls = msg.get("tool_calls")
            if isinstance(calls, list) and calls:
                turn_idx = next_turn_idx
                next_turn_idx += 1
                for call in calls:
                    if not isinstance(call, dict):
                        continue
                    call_id = str(call.get("id") or "")
                    fn = call.get("function")
                    if not isinstance(fn, dict):
                        continue
                    tool_name = str(fn.get("name") or "unknown")
                    args = _parse_call_args(fn.get("arguments"))
                    hint = _extract_hint(tool_name, args)
                    if tool_name in ("write_file", "edit_file"):
                        path = args.get("path")
                        if isinstance(path, str) and path.strip():
                            written_paths.add(path.strip())
                    if call_id:
                        call_meta[call_id] = _ToolCallMeta(
                            tool_name=tool_name,
                            hint=hint,
                            turn_index=turn_idx,
                        )
        elif role == "tool":
            call_id = str(msg.get("tool_call_id") or "")
            meta = call_meta.get(call_id)
            if meta is not None:
                t_idx = meta.turn_index
            else:
                if not in_tool_block:
                    fallback_turn_idx = next_turn_idx
                    next_turn_idx += 1
                t_idx = fallback_turn_idx if fallback_turn_idx is not None else 0
            in_tool_block = True
            tool_turns.append((msg_idx, t_idx))
        else:
            in_tool_block = False

    # Normalize turn numbering to dense chronological indices across turns that
    # actually have tool outputs.
    unique_turns = sorted({t_idx for _, t_idx in tool_turns})
    dense_map = {raw: dense for dense, raw in enumerate(unique_turns)}
    dense_tool_turns = [(msg_idx, dense_map[t_idx]) for msg_idx, t_idx in tool_turns]

    return call_meta, dense_tool_turns, len(unique_turns), tuple(sorted(written_paths))


def elide_messages_in_place(
    messages: list[dict[str, Any]],
    *,
    stage: int,
) -> ElisionResult:
    """Applies deterministic elision at `stage` (1, 2, or 3) in place."""
    if stage not in (1, 2, 3):
        raise ValueError(f"elision stage must be 1, 2, or 3 (got {stage!r})")
    if len(messages) <= 2:
        return ElisionResult(stage=stage, elided_count=0, freed_chars=0)

    call_meta, tool_turns, total_turns, known_files = _scan_history(messages)
    if total_turns == 0:
        return ElisionResult(
            stage=stage,
            elided_count=0,
            freed_chars=0,
            known_files=known_files,
        )

    keep_turns = {
        1: STAGE_1_KEEP_TURNS,
        2: STAGE_2_KEEP_TURNS,
        3: STAGE_3_KEEP_TURNS,
    }[stage]
    cutoff_turn = max(0, total_turns - keep_turns)

    error_msg_indices = [
        msg_idx
        for msg_idx, _ in tool_turns
        if is_error_tool_output(messages[msg_idx].get("content"))
    ]
    if stage == 1:
        preserved_errors = set(error_msg_indices[-STAGE_1_KEEP_ERRORS:])
    elif stage == 2:
        preserved_errors = set(error_msg_indices[-STAGE_2_KEEP_ERRORS:])
    else:
        preserved_errors = set()

    candidate_indices: list[int] = []
    for msg_idx, turn_idx in tool_turns:
        if turn_idx >= cutoff_turn:
            continue
        if msg_idx in preserved_errors:
            continue
        content = messages[msg_idx].get("content")
        if not isinstance(content, str):
            continue
        if stage == 1 and len(content) < STAGE_1_SHORT_CHARS:
            continue
        candidate_indices.append(msg_idx)

    if not candidate_indices:
        return ElisionResult(
            stage=stage,
            elided_count=0,
            freed_chars=0,
            known_files=known_files,
        )

    elided_count = 0
    total_before = 0
    total_after = 0
    last_elided_idx: int | None = None

    for msg_idx in candidate_indices:
        msg = messages[msg_idx]
        content = msg.get("content")
        if not isinstance(content, str):
            continue
        if ELIDED_MARKER in content:
            last_elided_idx = msg_idx
            continue

        call_id = str(msg.get("tool_call_id") or "")
        meta = call_meta.get(call_id)
        tool_name = meta.tool_name if meta is not None else "unknown"
        hint = meta.hint if meta is not None else ""
        placeholder = _build_placeholder(tool_name, hint, len(content))
        if len(placeholder) >= len(content):
            continue
        total_before += len(content)
        total_after += len(placeholder)
        msg["content"] = placeholder
        elided_count += 1
        last_elided_idx = msg_idx

    if stage == 3 and known_files and last_elided_idx is not None:
        has_known_files = any(
            isinstance(messages[i].get("content"), str)
            and KNOWN_FILES_MARKER in messages[i]["content"]
            for i in candidate_indices
        )
        if not has_known_files:
            shown = known_files[:MAX_KNOWN_FILES]
            suffix = (
                f" (+{len(known_files) - len(shown)} more)"
                if len(known_files) > len(shown)
                else ""
            )
            files_line = f"\n{KNOWN_FILES_MARKER} {', '.join(shown)}{suffix}]"
            messages[last_elided_idx]["content"] += files_line
            total_after += len(files_line)

    freed = max(0, total_before - total_after)
    return ElisionResult(
        stage=stage,
        elided_count=elided_count,
        freed_chars=freed,
        known_files=known_files,
    )


def elide_messages(
    messages: list[dict[str, Any]],
    *,
    stage: int,
) -> tuple[list[dict[str, Any]], ElisionResult]:
    """Pure variant returning a deep-copied elided message list and result."""
    copied = copy.deepcopy(messages)
    result = elide_messages_in_place(copied, stage=stage)
    return copied, result
