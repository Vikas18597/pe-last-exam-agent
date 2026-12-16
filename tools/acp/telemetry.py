"""Per-turn incremental ACP token usage and Stage-2 reference cost reconciliation.

Fixes the ``copilot --acp`` 1.0.127 telemetry bug where ``session/prompt`` response
``usage`` reports running session-cumulative totals across turns rather than per-turn
deltas. Supports explicit ``"cumulative"``, ``"per_turn"``, and ``"auto"`` accounting
modes, enforces ``sum(turn_delta) == session_total`` across every token counter and USD
cost with zero double-counting, and falls back safely on unexpected non-monotonic drops.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Sequence

SCHEMA_VERSION = "acp-telemetry-1.0.0"
VALID_ACCOUNTING_MODES = ("auto", "cumulative", "per_turn")


@dataclass(frozen=True)
class Stage2Pricing:
    """Reference Stage-2 USD rates per 1,000,000 tokens (default: gemini-4-hydrogen)."""

    uncached_input_per_m: float = 1.50
    cached_read_per_m: float = 0.075
    output_per_m: float = 7.50

    def to_dict(self) -> dict[str, float]:
        return {
            "uncached_input_per_m": float(self.uncached_input_per_m),
            "cached_read_per_m": float(self.cached_read_per_m),
            "output_per_m": float(self.output_per_m),
        }


DEFAULT_STAGE2_PRICING = Stage2Pricing()


def _first_int(mapping: dict[str, Any], keys: tuple[str, ...]) -> int | None:
    """Return the first present counter, or None when it is absent or not a non-negative int."""
    for key in keys:
        if mapping.get(key) is not None:
            val = mapping[key]
            return val if type(val) is int and val >= 0 else None
    return None


def normalize_usage_payload(payload: dict[str, Any] | None) -> dict[str, int | None] | None:
    """Normalize camelCase or snake_case ACP usage dict into canonical counters.

    Counters absent from the payload stay ``None``; they are never synthesized as zero.
    """
    if not payload or not any(payload.get(key) is not None for key in USAGE_KEYS):
        return None

    in_tok = _first_int(payload, ("inputTokens", "input_tokens"))
    cr_tok = _first_int(
        payload,
        ("cachedReadTokens", "cacheReadTokens", "cached_read_tokens", "cache_read_tokens"),
    )
    cw_tok = _first_int(
        payload,
        ("cachedWriteTokens", "cacheWriteTokens", "cached_write_tokens", "cache_write_tokens"),
    )
    out_tok = _first_int(payload, ("outputTokens", "output_tokens"))
    thought_tok = _first_int(
        payload,
        ("thoughtTokens", "thought_tokens", "reasoningTokens", "reasoning_tokens"),
    )
    total_keys = ("totalTokens", "total_tokens")
    total_tok = _first_int(payload, total_keys)
    if not any(payload.get(key) is not None for key in total_keys) and None not in (in_tok, out_tok):
        total_tok = in_tok + out_tok
    if any(payload.get(key) is not None for key in ("total_prompt_input_tokens", "uncached_input_tokens")):
        prompt = _first_int(payload, ("total_prompt_input_tokens",))
        uncached = _first_int(payload, ("uncached_input_tokens",))
    elif None not in (in_tok, cr_tok):
        prompt, uncached = _prompt_input_breakdown(in_tok, cr_tok)
    else:
        prompt = uncached = None

    return {
        "input_tokens": in_tok,
        "cached_read_tokens": cr_tok,
        "cached_write_tokens": cw_tok,
        "output_tokens": out_tok,
        "thought_tokens": thought_tok,
        "total_tokens": total_tok,
        "total_prompt_input_tokens": prompt,
        "uncached_input_tokens": uncached,
    }


USAGE_KEYS = (
    "inputTokens", "input_tokens", "cachedReadTokens", "cacheReadTokens",
    "cached_read_tokens", "cache_read_tokens", "cachedWriteTokens", "cacheWriteTokens",
    "cached_write_tokens", "cache_write_tokens", "outputTokens", "output_tokens",
    "thoughtTokens", "thought_tokens", "reasoningTokens", "reasoning_tokens",
    "totalTokens", "total_tokens",
)
COUNTERS = (
    "input_tokens", "cached_read_tokens", "cached_write_tokens", "uncached_input_tokens",
    "output_tokens", "thought_tokens", "total_tokens", "total_prompt_input_tokens",
)


def _prompt_input_breakdown(input_tokens: int, cached_read_tokens: int) -> tuple[int, int]:
    """Return (total_prompt_input_tokens, uncached_input_tokens) for a single usage record."""
    if input_tokens > 0 and cached_read_tokens <= input_tokens:
        total_prompt = input_tokens
        uncached = input_tokens - cached_read_tokens
    else:
        total_prompt = input_tokens + cached_read_tokens
        uncached = input_tokens
    return total_prompt, uncached


def _stage2_usd(counters: dict[str, int | None] | None, pricing: Stage2Pricing) -> float | None:
    if counters is None:
        return None
    priced = (counters["uncached_input_tokens"], counters["cached_read_tokens"], counters["output_tokens"])
    if None in priced:
        return None
    return (
        priced[0] * pricing.uncached_input_per_m
        + priced[1] * pricing.cached_read_per_m
        + priced[2] * pricing.output_per_m
    ) / 1_000_000.0


def _cache_read_ratio(counters: dict[str, int | None] | None) -> float | None:
    if counters is None:
        return None
    cached, prompt = counters["cached_read_tokens"], counters["total_prompt_input_tokens"]
    return round(cached / prompt, 4) if cached is not None and prompt else None


def _build_turn_record(
    *,
    turn_index: int,
    executed: bool,
    raw_usage: dict[str, int | None] | None,
    delta: dict[str, int | None] | None,
    pricing: Stage2Pricing,
) -> dict[str, Any]:
    return {
        "turn_index": turn_index,
        "executed": executed,
        "raw_usage": raw_usage,
        **{f"delta_{field}": delta[field] if delta is not None else None for field in COUNTERS},
        "delta_cache_read_ratio": _cache_read_ratio(delta),
        "delta_stage2_usd": _stage2_usd(delta, pricing),
    }


def reconcile_session_usage(
    turn_payloads: Sequence[dict[str, Any] | None],
    *,
    accounting_mode: str = "auto",
    pricing: Stage2Pricing = DEFAULT_STAGE2_PRICING,
    executed_flags: Sequence[bool] | None = None,
) -> dict[str, Any]:
    """Reconcile raw per-turn ACP usage payloads into exact per-turn deltas and session totals.

    Args:
        turn_payloads: Sequence of raw usage dicts (one per turn, 1-indexed in output).
        accounting_mode: ``"auto"`` (monotonic cumulative detection with safe per-turn
            fallback), ``"cumulative"`` (subtract prior cumulative turn, falling back to
            per-turn if a non-monotonic drop is observed), or ``"per_turn"`` (treat each
            turn payload as already incremental).
        pricing: Stage-2 USD pricing schedule.
        executed_flags: Optional sequence of booleans aligned with ``turn_payloads``.
            Skipped turns (``False``) emit zero deltas and do not participate in
            monotonicity checks.

    Returns:
        Canonical reconciliation dictionary with ``usage_accounting_mode``, per-turn
        ``turns`` (including raw usage and ``delta_*`` fields), ``session_total_*``
        fields, ``added_token_cost_pct``, and ``reconciliation_verified``.
    """
    if accounting_mode not in VALID_ACCOUNTING_MODES:
        raise ValueError(
            f"Unsupported accounting_mode: {accounting_mode!r} "
            f"(expected one of {VALID_ACCOUNTING_MODES})"
        )
    if executed_flags is not None and len(executed_flags) != len(turn_payloads):
        raise ValueError("executed_flags length must match turn_payloads length")

    flags = (
        [bool(f) for f in executed_flags]
        if executed_flags is not None
        else [True] * len(turn_payloads)
    )
    normalized = [normalize_usage_payload(p) for p in turn_payloads]
    observed = [(i, raw) for i, raw in enumerate(normalized) if flags[i] and raw is not None]
    missing = [i + 1 for i, flag in enumerate(flags) if flag and normalized[i] is None]
    notes = [f"missing_usage_turn_{i}" for i in missing]
    if missing:
        resolved_mode = "incomplete"
    elif not observed:
        resolved_mode = "none"
    elif accounting_mode == "per_turn":
        resolved_mode = "per_turn"
    else:
        resolved_mode = "cumulative"
        for (_, prev), (i, curr) in zip(observed, observed[1:]):
            if any(
                prev[field] is not None and curr[field] is not None and curr[field] < prev[field]
                for field in COUNTERS
            ):
                resolved_mode = "per_turn_fallback"
                notes.append(f"non_monotonic_turn_{i + 1}_fallback_to_per_turn")
                break

    turns: list[dict[str, Any]] = []
    zero: dict[str, int | None] = dict.fromkeys(COUNTERS, 0)
    prev_cum = zero
    for idx, (raw, executed) in enumerate(zip(normalized, flags)):
        if not executed:
            delta = zero
        elif missing or raw is None:
            delta = None
        elif resolved_mode == "cumulative":
            delta = {
                field: raw[field] - prev_cum[field]
                if raw[field] is not None and prev_cum[field] is not None else None
                for field in COUNTERS
            }
            prev_cum = raw
        else:
            delta = raw

        turns.append(
            _build_turn_record(
                turn_index=idx + 1,
                executed=executed,
                raw_usage=raw,
                delta=delta,
                pricing=pricing,
            )
        )

    totals: dict[str, int | None] | None = None
    if not missing:
        totals = {}
        for field in COUNTERS:
            values = [t[f"delta_{field}"] for t in turns]
            totals[field] = None if None in values else sum(values)
        notes.extend(f"unknown_counter_{field}" for field in COUNTERS if totals[field] is None)
    tot_usd = _stage2_usd(totals, pricing)

    # Strict incremental added cost: post-Turn-1 incremental USD / Turn-1 incremental USD.
    executed_turns = [t for t in turns if t["executed"]]
    executed_usd = [t["delta_stage2_usd"] for t in executed_turns]
    if None in executed_usd:
        added_token_cost_pct = None
    elif len(executed_usd) < 2:
        added_token_cost_pct = 0.0
    elif executed_usd[0] > 0.0:
        added_token_cost_pct = round(100.0 * sum(executed_usd[1:]) / executed_usd[0], 2)
    else:
        added_token_cost_pct = None

    reconciliation_verified = (
        totals is not None
        and None not in totals.values()
        and tot_usd is not None
        and all(
            t["delta_stage2_usd"] >= 0.0 and all(t[f"delta_{field}"] >= 0 for field in COUNTERS)
            for t in turns
        )
        and abs(sum(t["delta_stage2_usd"] for t in turns) - tot_usd) <= 1e-9
    )
    if resolved_mode == "cumulative":
        reconciliation_verified = reconciliation_verified and totals == observed[-1][1]

    result: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "requested_usage_accounting_mode": accounting_mode,
        "usage_accounting_mode": resolved_mode,
        "non_monotonic_fallback": resolved_mode == "per_turn_fallback",
        "accounting_notes": notes,
        "pricing": pricing.to_dict(),
        "turns": turns,
        **{
            f"session_total_{field}": totals[field] if totals is not None else None
            for field in COUNTERS
            if field != "total_tokens"
        },
        "session_total_tokens": totals["total_tokens"] if totals is not None else None,
        "session_total_cache_read_ratio": _cache_read_ratio(totals),
        "session_total_stage2_usd": tot_usd,
        "added_token_cost_pct": added_token_cost_pct,
        "reconciliation_verified": reconciliation_verified,
    }
    for t in turns:
        prefix = f"turn_{t['turn_index']}_delta_"
        for field in (*COUNTERS, "cache_read_ratio", "stage2_usd"):
            result[f"{prefix}{field}"] = t[f"delta_{field}"]

    return result
