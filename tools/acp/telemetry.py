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


def _first_int(mapping: dict[str, Any], keys: tuple[str, ...]) -> int:
    for key in keys:
        if key in mapping and mapping[key] is not None:
            val = int(mapping[key])
            return max(0, val)
    return 0


def normalize_usage_payload(payload: dict[str, Any] | None) -> dict[str, int]:
    """Normalize camelCase or snake_case ACP usage dict into canonical integer counters."""
    if not isinstance(payload, dict):
        return {
            "input_tokens": 0,
            "cached_read_tokens": 0,
            "cached_write_tokens": 0,
            "output_tokens": 0,
            "thought_tokens": 0,
            "total_tokens": 0,
        }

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
    total_tok = _first_int(payload, ("totalTokens", "total_tokens"))
    if total_tok == 0 and (in_tok > 0 or out_tok > 0):
        total_tok = in_tok + out_tok

    return {
        "input_tokens": in_tok,
        "cached_read_tokens": cr_tok,
        "cached_write_tokens": cw_tok,
        "output_tokens": out_tok,
        "thought_tokens": thought_tok,
        "total_tokens": total_tok,
    }


def _prompt_input_breakdown(input_tokens: int, cached_read_tokens: int) -> tuple[int, int]:
    """Return (total_prompt_input_tokens, uncached_input_tokens) for a single usage record."""
    if input_tokens > 0 and cached_read_tokens <= input_tokens:
        total_prompt = input_tokens
        uncached = input_tokens - cached_read_tokens
    else:
        total_prompt = input_tokens + cached_read_tokens
        uncached = input_tokens
    return total_prompt, uncached


def compute_stage2_usd(
    input_tokens: int,
    cached_read_tokens: int,
    output_tokens: int,
    *,
    pricing: Stage2Pricing = DEFAULT_STAGE2_PRICING,
) -> tuple[float, int, int, int, int]:
    """Compute Stage-2 reference USD and breakdown (usd, total_prompt_in, uncached_in, cached_read, out)."""
    total_prompt_in, uncached_in = _prompt_input_breakdown(input_tokens, cached_read_tokens)
    usd = (
        uncached_in * pricing.uncached_input_per_m
        + cached_read_tokens * pricing.cached_read_per_m
        + output_tokens * pricing.output_per_m
    ) / 1_000_000.0
    return usd, total_prompt_in, uncached_in, cached_read_tokens, output_tokens


def _is_monotonic_pair(prev: dict[str, int], curr: dict[str, int]) -> bool:
    """Return True iff curr is a valid cumulative continuation of prev across every counter."""
    for field in (
        "input_tokens",
        "cached_read_tokens",
        "cached_write_tokens",
        "output_tokens",
        "thought_tokens",
    ):
        if curr[field] < prev[field]:
            return False

    prev_tot, prev_u = _prompt_input_breakdown(prev["input_tokens"], prev["cached_read_tokens"])
    curr_tot, curr_u = _prompt_input_breakdown(curr["input_tokens"], curr["cached_read_tokens"])
    if curr_tot < prev_tot or curr_u < prev_u:
        return False
    return True


def _build_turn_record(
    *,
    turn_index: int,
    executed: bool,
    raw_usage: dict[str, int],
    delta_in: int,
    delta_cr: int,
    delta_cw: int,
    delta_out: int,
    delta_thought: int,
    pricing: Stage2Pricing,
) -> dict[str, Any]:
    usd, total_prompt_in, uncached_in, _cr, _out = compute_stage2_usd(
        delta_in, delta_cr, delta_out, pricing=pricing
    )
    cache_ratio = round(delta_cr / total_prompt_in, 4) if total_prompt_in > 0 else None
    return {
        "turn_index": turn_index,
        "executed": executed,
        "raw_usage": dict(raw_usage),
        "delta_input_tokens": delta_in,
        "delta_cached_read_tokens": delta_cr,
        "delta_cached_write_tokens": delta_cw,
        "delta_uncached_input_tokens": uncached_in,
        "delta_output_tokens": delta_out,
        "delta_thought_tokens": delta_thought,
        "delta_total_tokens": delta_in + delta_out,
        "delta_total_prompt_input_tokens": total_prompt_in,
        "delta_cache_read_ratio": cache_ratio,
        "delta_stage2_usd": usd,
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
    executed_indices = [idx for idx, flag in enumerate(flags) if flag]

    non_monotonic_fallback = False
    notes: list[str] = []

    if not executed_indices:
        resolved_mode = "none"
    elif accounting_mode == "per_turn":
        resolved_mode = "per_turn"
    else:
        # Both "auto" and "cumulative" verify monotonicity across executed turns so an
        # unexpected non-monotonic drop never produces negative deltas or corrupt totals.
        monotonic = True
        for pos in range(1, len(executed_indices)):
            prev_raw = normalized[executed_indices[pos - 1]]
            curr_raw = normalized[executed_indices[pos]]
            if not _is_monotonic_pair(prev_raw, curr_raw):
                monotonic = False
                notes.append(
                    f"non_monotonic_turn_{executed_indices[pos] + 1}_fallback_to_per_turn"
                )
                break
        if monotonic:
            resolved_mode = "cumulative"
        else:
            resolved_mode = "per_turn_fallback"
            non_monotonic_fallback = True

    turns: list[dict[str, Any]] = []
    prev_cum: dict[str, int] | None = None

    for idx, (raw, executed) in enumerate(zip(normalized, flags)):
        turn_index = idx + 1
        if not executed:
            turns.append(
                _build_turn_record(
                    turn_index=turn_index,
                    executed=False,
                    raw_usage=raw,
                    delta_in=0,
                    delta_cr=0,
                    delta_cw=0,
                    delta_out=0,
                    delta_thought=0,
                    pricing=pricing,
                )
            )
            continue

        if resolved_mode == "cumulative":
            if prev_cum is None:
                d_in = raw["input_tokens"]
                d_cr = raw["cached_read_tokens"]
                d_cw = raw["cached_write_tokens"]
                d_out = raw["output_tokens"]
                d_thought = raw["thought_tokens"]
            else:
                d_in = raw["input_tokens"] - prev_cum["input_tokens"]
                d_cr = raw["cached_read_tokens"] - prev_cum["cached_read_tokens"]
                d_cw = raw["cached_write_tokens"] - prev_cum["cached_write_tokens"]
                d_out = raw["output_tokens"] - prev_cum["output_tokens"]
                d_thought = raw["thought_tokens"] - prev_cum["thought_tokens"]
            prev_cum = raw
        else:
            d_in = raw["input_tokens"]
            d_cr = raw["cached_read_tokens"]
            d_cw = raw["cached_write_tokens"]
            d_out = raw["output_tokens"]
            d_thought = raw["thought_tokens"]

        turns.append(
            _build_turn_record(
                turn_index=turn_index,
                executed=True,
                raw_usage=raw,
                delta_in=d_in,
                delta_cr=d_cr,
                delta_cw=d_cw,
                delta_out=d_out,
                delta_thought=d_thought,
                pricing=pricing,
            )
        )

    tot_in = sum(t["delta_input_tokens"] for t in turns)
    tot_cr = sum(t["delta_cached_read_tokens"] for t in turns)
    tot_cw = sum(t["delta_cached_write_tokens"] for t in turns)
    tot_u = sum(t["delta_uncached_input_tokens"] for t in turns)
    tot_out = sum(t["delta_output_tokens"] for t in turns)
    tot_thought = sum(t["delta_thought_tokens"] for t in turns)
    tot_prompt_in = sum(t["delta_total_prompt_input_tokens"] for t in turns)
    tot_tokens = tot_in + tot_out
    tot_cache_ratio = round(tot_cr / tot_prompt_in, 4) if tot_prompt_in > 0 else None
    tot_usd = (
        tot_u * pricing.uncached_input_per_m
        + tot_cr * pricing.cached_read_per_m
        + tot_out * pricing.output_per_m
    ) / 1_000_000.0

    # Strict incremental added cost: post-Turn-1 incremental USD / Turn-1 incremental USD.
    executed_turns = [t for t in turns if t["executed"]]
    if len(executed_turns) >= 2 and executed_turns[0]["delta_stage2_usd"] > 0.0:
        followup_usd = sum(t["delta_stage2_usd"] for t in executed_turns[1:])
        added_token_cost_pct = round(
            100.0 * followup_usd / executed_turns[0]["delta_stage2_usd"], 2
        )
    else:
        added_token_cost_pct = 0.0

    sum_delta_usd = sum(t["delta_stage2_usd"] for t in turns)
    reconciliation_verified = (
        all(
            t["delta_input_tokens"] >= 0
            and t["delta_cached_read_tokens"] >= 0
            and t["delta_cached_write_tokens"] >= 0
            and t["delta_uncached_input_tokens"] >= 0
            and t["delta_output_tokens"] >= 0
            and t["delta_thought_tokens"] >= 0
            and t["delta_stage2_usd"] >= 0.0
            for t in turns
        )
        and abs(sum_delta_usd - tot_usd) <= 1e-9
    )
    if resolved_mode == "cumulative" and executed_indices:
        last_raw = normalized[executed_indices[-1]]
        reconciliation_verified = reconciliation_verified and (
            tot_in == last_raw["input_tokens"]
            and tot_cr == last_raw["cached_read_tokens"]
            and tot_cw == last_raw["cached_write_tokens"]
            and tot_out == last_raw["output_tokens"]
            and tot_thought == last_raw["thought_tokens"]
        )

    result: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "requested_usage_accounting_mode": accounting_mode,
        "usage_accounting_mode": resolved_mode,
        "non_monotonic_fallback": non_monotonic_fallback,
        "accounting_notes": notes,
        "pricing": pricing.to_dict(),
        "turns": turns,
        "session_total_input_tokens": tot_in,
        "session_total_cached_read_tokens": tot_cr,
        "session_total_cached_write_tokens": tot_cw,
        "session_total_uncached_input_tokens": tot_u,
        "session_total_output_tokens": tot_out,
        "session_total_thought_tokens": tot_thought,
        "session_total_tokens": tot_tokens,
        "session_total_prompt_input_tokens": tot_prompt_in,
        "session_total_cache_read_ratio": tot_cache_ratio,
        "session_total_stage2_usd": tot_usd,
        "added_token_cost_pct": added_token_cost_pct,
        "reconciliation_verified": reconciliation_verified,
    }
    for t in turns:
        prefix = f"turn_{t['turn_index']}_delta_"
        result[f"{prefix}input_tokens"] = t["delta_input_tokens"]
        result[f"{prefix}cached_read_tokens"] = t["delta_cached_read_tokens"]
        result[f"{prefix}cached_write_tokens"] = t["delta_cached_write_tokens"]
        result[f"{prefix}uncached_input_tokens"] = t["delta_uncached_input_tokens"]
        result[f"{prefix}output_tokens"] = t["delta_output_tokens"]
        result[f"{prefix}thought_tokens"] = t["delta_thought_tokens"]
        result[f"{prefix}cache_read_ratio"] = t["delta_cache_read_ratio"]
        result[f"{prefix}stage2_usd"] = t["delta_stage2_usd"]

    return result
