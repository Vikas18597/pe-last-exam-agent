"""Per-turn incremental ACP token usage and Stage-2 reference cost reconciliation.

Fixes the ``copilot --acp`` 1.0.127 telemetry bug where ``session/prompt`` response
``usage`` reports running session-cumulative totals across turns rather than per-turn
deltas. Supports explicit ``"cumulative"``, ``"per_turn"``, and ``"auto"`` accounting
modes, enforces ``sum(turn_delta) == session_total`` across every token counter and USD
cost with zero double-counting, and falls back safely on unexpected non-monotonic drops.
"""

from __future__ import annotations

from typing import Any, Sequence

SCHEMA_VERSION = "acp-telemetry-1.0.0"
VALID_ACCOUNTING_MODES = ("auto", "cumulative", "per_turn")

# Fixed competition Stage-2 reference pricing per 1M tokens (docs/competition-notes.md §5).
STAGE2_PRICING_BY_MODEL: dict[str, dict[str, float]] = {
    "gemini-4-hydrogen": {
        "uncached_input_per_m": 1.50,
        "cached_read_per_m": 0.075,
        "output_per_m": 7.50,
    },
    "gemini-4-neon": {
        "uncached_input_per_m": 3.00,
        "cached_read_per_m": 0.15,
        "output_per_m": 15.00,
    },
    "claude-opus-5.5": {
        "uncached_input_per_m": 4.00,
        "cached_read_per_m": 0.20,
        "output_per_m": 20.00,
    },
}

STAGE2_PRICING_ALIASES: dict[str, str] = {
    "claude-opus-5-5": "claude-opus-5.5",
}


def resolve_stage2_pricing(model: str | None = None) -> tuple[str, dict[str, float]]:
    """Return the canonical model ID and a copy of its Stage-2 reference rates.

    Accepts the exact IDs ``gemini-4-hydrogen``, ``gemini-4-neon``,
    ``claude-opus-5.5``, and alias ``claude-opus-5-5`` (canonicalized to
    ``claude-opus-5.5``), with or without one literal ``google-cloud/``
    prefix. Omitting ``model`` or passing ``None`` selects Hydrogen;
    unsupported strings raise ``ValueError``.
    """
    if model is None:
        model_id = "gemini-4-hydrogen"
    else:
        stripped = model.removeprefix("google-cloud/")
        model_id = STAGE2_PRICING_ALIASES.get(stripped, stripped)
    pricing = STAGE2_PRICING_BY_MODEL.get(model_id)
    if pricing is None:
        raise ValueError(
            f"Unsupported Stage-2 pricing model: {model!r} "
            f"(known: {sorted(STAGE2_PRICING_BY_MODEL)})"
        )
    return model_id, pricing.copy()


def _first_int(mapping: dict[str, Any], keys: tuple[str, ...]) -> int | None:
    """Return the first present counter, or None when it is absent or not a non-negative int."""
    for key in keys:
        if mapping.get(key) is not None:
            val = mapping[key]
            return val if type(val) is int and val >= 0 else None
    return None


def normalize_usage_payload(payload: dict[str, Any] | None) -> dict[str, int | None] | None:
    """Normalize reported camelCase or snake_case counters without deriving missing ones."""
    if not payload:
        return None
    counters = {
        "input_tokens": _first_int(payload, ("inputTokens", "input_tokens")),
        "cached_read_tokens": _first_int(
            payload, ("cachedReadTokens", "cacheReadTokens", "cached_read_tokens", "cache_read_tokens")
        ),
        "cached_write_tokens": _first_int(
            payload, ("cachedWriteTokens", "cacheWriteTokens", "cached_write_tokens", "cache_write_tokens")
        ),
        "output_tokens": _first_int(payload, ("outputTokens", "output_tokens")),
        "thought_tokens": _first_int(
            payload, ("thoughtTokens", "thought_tokens", "reasoningTokens", "reasoning_tokens")
        ),
        "total_tokens": _first_int(payload, ("totalTokens", "total_tokens")),
    }
    return counters if any(value is not None for value in counters.values()) else None


COUNTERS = (
    "input_tokens", "cached_read_tokens", "cached_write_tokens", "uncached_input_tokens",
    "output_tokens", "thought_tokens", "total_tokens", "total_prompt_input_tokens",
)


def _with_derived_counters(
    usages: Sequence[dict[str, int | None]], *, complete_missing_totals: bool = False,
) -> list[dict[str, int | None]]:
    conventions: set[str] = set()
    for usage in usages:
        inp, cached = usage["input_tokens"], usage["cached_read_tokens"]
        output, total = usage["output_tokens"], usage["total_tokens"]
        if inp is None or not cached:
            continue
        if cached > inp:
            conventions.add("exclusive")
        if output is not None and total == inp + output:
            conventions.add("inclusive")
        elif output is not None and total == inp + cached + output:
            conventions.add("exclusive")

    derive_total = complete_missing_totals or all(u["total_tokens"] is None for u in usages)
    convention = next(iter(conventions)) if len(conventions) == 1 else None
    completed = []
    for usage in usages:
        inp = usage["input_tokens"]
        cached, output = usage["cached_read_tokens"], usage["output_tokens"]
        if cached == 0:
            prompt = uncached = inp
        elif convention == "exclusive":
            prompt = inp + cached if inp is not None and cached is not None else None
            uncached = inp
        elif convention == "inclusive":
            prompt = inp
            uncached = inp - cached if inp is not None and cached is not None else None
        else:
            prompt = uncached = None
        total = usage["total_tokens"]
        if derive_total and total is None and None not in (prompt, output):
            total = prompt + output
        completed.append({
            **usage,
            "total_tokens": total,
            "total_prompt_input_tokens": prompt,
            "uncached_input_tokens": uncached,
        })
    return completed


def _stage2_usd(
    counters: dict[str, int | None] | None,
    *,
    pricing: dict[str, float] | None,
) -> float | None:
    if counters is None or pricing is None:
        return None
    priced = (counters["uncached_input_tokens"], counters["cached_read_tokens"], counters["output_tokens"])
    if None in priced:
        return None
    return (
        priced[0] * pricing["uncached_input_per_m"]
        + priced[1] * pricing["cached_read_per_m"]
        + priced[2] * pricing["output_per_m"]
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
    pricing: dict[str, float] | None,
) -> dict[str, Any]:
    return {
        "turn_index": turn_index,
        "executed": executed,
        "raw_usage": raw_usage,
        **{f"delta_{field}": delta[field] if delta is not None else None for field in COUNTERS},
        "delta_cache_read_ratio": _cache_read_ratio(delta),
        "delta_stage2_usd": _stage2_usd(delta, pricing=pricing),
    }


def reconcile_session_usage(
    turn_payloads: Sequence[dict[str, Any] | None],
    *,
    accounting_mode: str = "auto",
    executed_flags: Sequence[bool] | None = None,
    model: str | None = None,
) -> dict[str, Any]:
    """Reconcile raw per-turn ACP usage payloads into exact per-turn deltas and session totals.

    Args:
        turn_payloads: Sequence of raw usage dicts (one per turn, 1-indexed in output).
        accounting_mode: ``"auto"`` (monotonic cumulative detection with safe per-turn
            fallback), ``"cumulative"`` (subtract prior cumulative turn, falling back to
            per-turn if a non-monotonic drop is observed), or ``"per_turn"`` (treat each
            turn payload as already incremental).
        executed_flags: Optional sequence of booleans aligned with ``turn_payloads``.
            Skipped turns (``False``) emit zero deltas and do not participate in
            monotonicity checks.
        model: Stage-2 pricing ID, resolved by ``resolve_stage2_pricing``.
            Model selection does not change token counters.

    Returns:
        Canonical reconciliation dictionary with ``usage_accounting_mode``, per-turn
        ``turns`` (including raw usage and ``delta_*`` fields), ``session_total_*``
        fields, ``added_token_cost_pct``, and ``reconciliation_verified``.
        ``pricing_model`` is the canonical ID, and ``pricing`` gives the rates
        per million tokens used for both turn and session reference costs.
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
    reported = [normalize_usage_payload(p) if flag else None for p, flag in zip(turn_payloads, flags)]
    derived = iter(_with_derived_counters([usage for usage in reported if usage is not None]))
    normalized = [next(derived) if usage is not None else None for usage in reported]
    return _reconcile_usage(reported, normalized, flags, accounting_mode, model=model)


def _reconcile_usage(
    reported: Sequence[dict[str, int | None] | None],
    normalized: Sequence[dict[str, int | None] | None],
    flags: Sequence[bool],
    accounting_mode: str,
    *,
    model: str | None = None,
    allow_unpriced_model: bool = False,
) -> dict[str, Any]:
    pricing_model: str | None
    pricing: dict[str, float] | None
    try:
        pricing_model, pricing = resolve_stage2_pricing(model)
    except ValueError:
        if not allow_unpriced_model:
            raise
        pricing_model, pricing = None, None
    observed = [(i, raw) for i, raw in enumerate(reported) if raw is not None]
    missing = [i + 1 for i, flag in enumerate(flags) if flag and reported[i] is None]
    notes = [f"missing_usage_turn_{i}" for i in missing]
    if pricing is None:
        notes.append("unsupported_stage2_pricing_model")
    if missing:
        resolved_mode = "incomplete"
    elif not observed:
        resolved_mode = "none"
    elif accounting_mode == "per_turn":
        resolved_mode = "per_turn"
    else:
        resolved_mode = "cumulative"
        prior: dict[str, int] = {}
        for i, usage in observed:
            if any(value is not None and value < prior.get(field, 0) for field, value in usage.items()):
                resolved_mode = "per_turn_fallback"
                notes.append(f"non_monotonic_turn_{i + 1}_fallback_to_per_turn")
                break
            prior.update((field, value) for field, value in usage.items() if value is not None)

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
                field: raw[field] - prev_cum[field] if (
                    raw[field] is not None and prev_cum[field] is not None and raw[field] >= prev_cum[field]
                ) else None
                for field in COUNTERS
            }
            prev_cum = raw
        else:
            delta = raw

        turns.append(
            _build_turn_record(
                turn_index=idx + 1,
                executed=executed,
                raw_usage=reported[idx],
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
    tot_usd = _stage2_usd(totals, pricing=pricing)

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
        reconciliation_verified = reconciliation_verified and totals == normalized[observed[-1][0]]

    result: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "requested_usage_accounting_mode": accounting_mode,
        "usage_accounting_mode": resolved_mode,
        "non_monotonic_fallback": resolved_mode == "per_turn_fallback",
        "accounting_notes": notes,
        "pricing_model": pricing_model,
        "pricing": pricing,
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
