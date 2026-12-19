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

from dataclasses import dataclass, field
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
MAX_KNOWN_FILES_CHARS = 512
ELIDED_MARKER = "elided; re-read with read_file if needed"
KNOWN_FILES_MARKER = "[known_files:"

_EXIT_CODE_RE = re.compile(r"^exit code (-?\d+)\b")


@dataclass(frozen=True)
class ElisionResult:
    """Summary of one deterministic elision pass."""

    stage: int
    elided_count: int
    freed_chars: int


@dataclass
class ElisionState:
    elided_indices: set[int] = field(default_factory=set)
    written_paths: set[str] = field(default_factory=set)
    known_files_anchor: tuple[int, str] | None = None

    def refresh_known_files(self, messages: list[dict[str, Any]]) -> int:
        if self.known_files_anchor is None:
            return 0
        index, placeholder = self.known_files_anchor
        prefix = f"\n{KNOWN_FILES_MARKER} "
        paths: list[str] = []
        remaining = MAX_KNOWN_FILES_CHARS - len(prefix) - 1
        for path in sorted(self.written_paths):
            cost = len(path) + (2 if paths else 0)
            if cost <= remaining:
                paths.append(path)
                remaining -= cost
        content = placeholder
        if paths:
            content += prefix + ", ".join(paths) + "]"
        elif self.written_paths:
            content += prefix + "(paths exceed display budget)]"
        previous = messages[index]["content"]
        messages[index]["content"] = content
        return len(previous) - len(content)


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
    return ""


def _build_placeholder(
    tool_name: str,
    hint: str,
    orig_chars: int,
) -> str:
    parts = [f"tool={tool_name}"]
    if hint:
        parts.append(hint)
    parts.append(f"orig_chars={orig_chars}")
    return f"[{' '.join(parts)}; {ELIDED_MARKER}]"


def _scan_history(
    messages: list[dict[str, Any]],
) -> tuple[
    dict[str, _ToolCallMeta],
    list[tuple[int, int]],
    int,
]:
    """Maps tool calls and tool-message turn indices."""
    call_meta: dict[str, _ToolCallMeta] = {}
    tool_turns: list[tuple[int, int]] = []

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

    return call_meta, dense_tool_turns, len(unique_turns)


def elide_messages_in_place(
    messages: list[dict[str, Any]],
    *,
    stage: int,
    state: ElisionState,
) -> ElisionResult:
    """Applies deterministic elision at `stage` (1, 2, or 3) in place."""
    if stage not in (1, 2, 3):
        raise ValueError(f"elision stage must be 1, 2, or 3 (got {stage!r})")
    call_meta, tool_turns, total_turns = _scan_history(messages)

    keep_turns = {
        1: STAGE_1_KEEP_TURNS,
        2: STAGE_2_KEEP_TURNS,
        3: STAGE_3_KEEP_TURNS,
    }[stage]
    cutoff_turn = max(0, total_turns - keep_turns)

    error_msg_indices = [
        msg_idx
        for msg_idx, _ in tool_turns
        if msg_idx not in state.elided_indices
        and is_error_tool_output(messages[msg_idx].get("content"))
    ]
    if stage == 1:
        preserved_errors = set(error_msg_indices[-STAGE_1_KEEP_ERRORS:])
    elif stage == 2:
        preserved_errors = set(error_msg_indices[-STAGE_2_KEEP_ERRORS:])
    else:
        preserved_errors = set()

    elided_count = 0
    freed = 0
    for msg_idx, turn_idx in tool_turns:
        if turn_idx >= cutoff_turn or msg_idx in preserved_errors:
            continue
        msg = messages[msg_idx]
        content = msg.get("content")
        if not isinstance(content, str):
            continue
        if msg_idx not in state.elided_indices:
            if stage == 1 and len(content) < STAGE_1_SHORT_CHARS:
                continue
            meta = call_meta.get(str(msg.get("tool_call_id") or ""))
            placeholder = _build_placeholder(
                meta.tool_name if meta else "unknown", meta.hint if meta else "", len(content)
            )
            if len(placeholder) >= len(content):
                if stage == 1:
                    continue
                placeholder = "[elided]" if len(content) > len("[elided]") else ""
            freed += len(content) - len(placeholder)
            msg["content"] = placeholder
            state.elided_indices.add(msg_idx)
            elided_count += 1
        if stage == 3 and state.known_files_anchor is None:
            state.known_files_anchor = (msg_idx, msg["content"])

    if stage == 3:
        freed += state.refresh_known_files(messages)
    return ElisionResult(
        stage=stage,
        elided_count=elided_count,
        freed_chars=max(0, freed),
    )
