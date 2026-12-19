"""Runtime configuration for the Stage-2 harness."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from harness.model_rules import effort_for

DEFAULT_MODEL = "gemini-4-neon"
DEFAULT_EFFORT = "high"
DEFAULT_MAX_OUTPUT_TOKENS = 32_000
DEFAULT_WRAP_UP_SEC = 240.0
DEFAULT_EXEC_TIMEOUT_SEC = 120
DEFAULT_CONTEXT_BUDGET_TOKENS = 1_000_000

_TRUTHY_VALUES = frozenset({"1", "true", "yes", "on"})


def _parse_bool_env(raw: str | None) -> bool:
    if raw is None:
        return False
    return raw.strip().lower() in _TRUTHY_VALUES


def _parse_context_budget(raw: str | None) -> int:
    if raw is None or not raw.strip():
        return DEFAULT_CONTEXT_BUDGET_TOKENS
    try:
        value = int(raw.strip())
    except ValueError as exc:
        raise ValueError(
            f"invalid HARNESS_CONTEXT_BUDGET_TOKENS: {raw!r}"
        ) from exc
    if value <= 0:
        raise ValueError(
            f"HARNESS_CONTEXT_BUDGET_TOKENS must be positive: {raw!r}"
        )
    return value


@dataclass(frozen=True)
class Settings:
    """Immutable per-server settings loaded from environment variables."""

    model: str = DEFAULT_MODEL
    effort: str = DEFAULT_EFFORT
    max_output_tokens: int = DEFAULT_MAX_OUTPUT_TOKENS
    wrap_up_sec: float = DEFAULT_WRAP_UP_SEC
    exec_timeout_sec: int = DEFAULT_EXEC_TIMEOUT_SEC
    enable_overflow_elision: bool = False
    enable_surgical_tools: bool = False
    enable_time_pacing: bool = False
    context_budget_tokens: int = DEFAULT_CONTEXT_BUDGET_TOKENS

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> Settings:
        model = (env.get("MODEL_NAME") or DEFAULT_MODEL).strip() or DEFAULT_MODEL
        effort = effort_for(model, env.get("REASONING_EFFORT", DEFAULT_EFFORT))

        return cls(
            model=model,
            effort=effort,
            enable_overflow_elision=_parse_bool_env(
                env.get("HARNESS_OVERFLOW_ELISION")
            ),
            enable_surgical_tools=_parse_bool_env(
                env.get("HARNESS_SURGICAL_TOOLS")
            ),
            enable_time_pacing=_parse_bool_env(
                env.get("HARNESS_TIME_PACING")
            ),
            context_budget_tokens=_parse_context_budget(
                env.get("HARNESS_CONTEXT_BUDGET_TOKENS")
            ),
        )
