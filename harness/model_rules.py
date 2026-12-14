"""Per-model request shaping and deterministic prompt-caching rules.

Matches PLE `kit/model_proxy` and upstream `docs/models.md`:
- Vertex AI Gemini (`gemini-4-hydrogen`) and OpenAI cache static prefixes
  automatically whenever the prefix `(model, tools, messages[:k])` is 100%
  byte-identical across turns (`implicit_prefix` mode).
- Claude requires explicit `cache_control: {"type": "ephemeral"}` breakpoints
  on the static system prompt and newest non-assistant message (`breakpoints`
  mode; assistant turns stay untouched so signed thinking blocks survive).
- Gemini clamps `xhigh`/`max` reasoning_effort to `"high"`.
- Only `"function"` tools are ever emitted (`kit/model_proxy` rejects
  provider-hosted tools with HTTP 400).
"""

from __future__ import annotations

import copy
import hashlib
import json
from typing import Any

EPHEMERAL_CACHE_CONTROL = {"type": "ephemeral"}


def family(model: str) -> str:
    low = model.lower()
    if "claude" in low:
        return "claude"
    if "gemini" in low or "gemma" in low:
        return "gemini"
    if "gpt-" in low or low.startswith("gpt"):
        return "gpt"
    if "glm-" in low:
        return "glm"
    if "deepseek" in low:
        return "deepseek"
    if "qwen" in low:
        return "qwen"
    return "other"


def effort_for(model: str, requested: str | None = None) -> str | None:
    """Returns a proxy-valid `reasoning_effort` value for `model`."""
    fam = family(model)
    if requested is None:
        if fam == "gemini":
            return "high"
        if fam in ("claude", "glm", "deepseek") or "gpt-6" in model.lower():
            return "max"
        return "high"

    cleaned = requested.strip().lower()
    if cleaned in ("", "none", "off"):
        return None
    if fam == "gemini" and cleaned in ("xhigh", "max"):
        return "high"
    return cleaned


def cache_mode_for(model: str, policy: str = "auto") -> str:
    """Resolves prompt-caching mode: `breakpoints`, `implicit_prefix`, or `off`."""
    normalized = (policy or "auto").strip().lower()
    if normalized == "always":
        return "breakpoints"
    if normalized == "off":
        return "off"
    if family(model) == "claude":
        return "breakpoints"
    return "implicit_prefix"


def _strip_cache_control(msg: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(msg)
    out.pop("cache_control", None)
    content = out.get("content")
    if isinstance(content, list):
        cleaned_blocks = []
        for block in content:
            if isinstance(block, dict):
                b = dict(block)
                b.pop("cache_control", None)
                cleaned_blocks.append(b)
            else:
                cleaned_blocks.append(block)
        out["content"] = cleaned_blocks
    return out


def _mark_cache_control(msg: dict[str, Any]) -> dict[str, Any]:
    out = _strip_cache_control(msg)
    content = out.get("content")
    if isinstance(content, str):
        out["content"] = [
            {
                "type": "text",
                "text": content,
                "cache_control": dict(EPHEMERAL_CACHE_CONTROL),
            }
        ]
    elif isinstance(content, list) and content:
        last = content[-1]
        if isinstance(last, dict):
            content[-1] = {
                **last,
                "cache_control": dict(EPHEMERAL_CACHE_CONTROL),
            }
        else:
            out["cache_control"] = dict(EPHEMERAL_CACHE_CONTROL)
    else:
        out["cache_control"] = dict(EPHEMERAL_CACHE_CONTROL)
    return out


def _prepare_messages(
    messages: list[dict[str, Any]], *, mode: str
) -> list[dict[str, Any]]:
    """Prepares messages while keeping assistant turns 100% verbatim."""
    prepared: list[dict[str, Any]] = []
    for msg in messages:
        if msg.get("role") == "assistant":
            # Never alter assistant messages: preserves Gemini thought
            # signatures (`extra_content`) and Claude signed thinking blocks.
            prepared.append(copy.deepcopy(msg))
        else:
            prepared.append(_strip_cache_control(msg))

    if mode != "breakpoints" or not prepared:
        return prepared

    # Breakpoint 1: static system prompt (always byte-identical across turns).
    if prepared[0].get("role") == "system":
        prepared[0] = _mark_cache_control(prepared[0])

    # Breakpoint 2: newest non-assistant message (tool result or user turn).
    for idx in range(len(prepared) - 1, 0, -1):
        if prepared[idx].get("role") != "assistant":
            prepared[idx] = _mark_cache_control(prepared[idx])
            break

    return prepared


def _function_tools_only(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Filters to client-defined function tools only (proxy forbids provider tools)."""
    return [
        copy.deepcopy(t)
        for t in tools
        if isinstance(t, dict) and t.get("type") == "function"
    ]


def build_request(
    model: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]],
    *,
    effort: str | None = None,
    wrap_up: bool = False,
    max_output_tokens: int = 32_000,
    cache_policy: str = "auto",
) -> dict[str, Any]:
    """Builds a deterministic, cache-friendly Chat Completions request."""
    mode = cache_mode_for(model, cache_policy)
    req: dict[str, Any] = {
        "model": model,
        "messages": _prepare_messages(messages, mode=mode),
        "max_completion_tokens": max_output_tokens,
    }
    clean_tools = _function_tools_only(tools)
    if clean_tools:
        # Keep `tools` present even during wrap-up so the static prompt prefix
        # stays cached; only toggle `tool_choice` to `"none"`.
        req["tools"] = clean_tools
        req["tool_choice"] = "none" if wrap_up else "auto"

    resolved_effort = effort_for(model, effort)
    if resolved_effort is not None:
        req["reasoning_effort"] = resolved_effort

    return req


def cache_prefix_digest(
    request: dict[str, Any], *, message_count: int | None = None
) -> str:
    """Returns a SHA-256 digest of the cacheable request prefix.

    Covers `(model, tools, messages[:message_count])` with canonical JSON so
    multi-turn prefix immutability can be asserted deterministically.
    """
    msgs = request.get("messages") or []
    prefix_msgs = msgs if message_count is None else msgs[:message_count]
    payload = {
        "model": request.get("model"),
        "tools": request.get("tools", []),
        "messages": prefix_msgs,
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def fingerprint(request: dict[str, Any]) -> str:
    """Returns a canonical SHA-256 of the entire outgoing model request."""
    canonical = json.dumps(request, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
