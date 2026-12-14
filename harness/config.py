"""Runtime configuration for the Stage-2 harness."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

DEFAULT_MODEL = "gemini-4-hydrogen"
DEFAULT_EFFORT = "high"
DEFAULT_MAX_OUTPUT_TOKENS = 32_000
DEFAULT_WRAP_UP_SEC = 240.0
DEFAULT_EXEC_TIMEOUT_SEC = 120
VALID_GATE_MODES = frozenset({"enforce", "shadow"})
VALID_CACHE_POLICIES = frozenset({"auto", "always", "off"})


def _parse_bool(raw: str | None, default: bool) -> bool:
    if raw is None or not raw.strip():
        return default
    val = raw.strip().lower()
    if val in ("1", "true", "yes", "on"):
        return True
    if val in ("0", "false", "no", "off"):
        return False
    return default


def _parse_int(raw: str | None, default: int, *, minimum: int = 1) -> int:
    if raw is None or not raw.strip():
        return default
    try:
        val = int(raw.strip())
    except ValueError:
        return default
    return max(minimum, val)


def _parse_optional_int(raw: str | None) -> int | None:
    if raw is None or not raw.strip():
        return None
    try:
        val = int(raw.strip())
    except ValueError:
        return None
    return val if val > 0 else None


def _parse_float(raw: str | None, default: float, *, minimum: float = 0.0) -> float:
    if raw is None or not raw.strip():
        return default
    try:
        val = float(raw.strip())
    except ValueError:
        return default
    return max(minimum, val)


@dataclass(frozen=True)
class Settings:
    """Immutable per-server settings loaded from environment variables."""

    model: str = DEFAULT_MODEL
    effort: str | None = DEFAULT_EFFORT
    max_output_tokens: int = DEFAULT_MAX_OUTPUT_TOKENS
    wrap_up_sec: float = DEFAULT_WRAP_UP_SEC
    max_turns: int | None = None
    exec_timeout_sec: int = DEFAULT_EXEC_TIMEOUT_SEC
    pre_exit_gate: bool = True
    pre_exit_gate_mode: str = "enforce"
    prompt_cache_control: str = "auto"

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> Settings:
        model = (env.get("MODEL_NAME") or DEFAULT_MODEL).strip() or DEFAULT_MODEL
        effort_raw = env.get("REASONING_EFFORT")
        if effort_raw is None:
            effort: str | None = DEFAULT_EFFORT
        else:
            cleaned = effort_raw.strip().lower()
            effort = None if cleaned in ("", "none", "off") else cleaned

        gate_mode = (env.get("PRE_EXIT_GATE_MODE") or "enforce").strip().lower()
        if gate_mode not in VALID_GATE_MODES:
            gate_mode = "enforce"

        cache_policy = (env.get("PROMPT_CACHE_CONTROL") or "auto").strip().lower()
        if cache_policy not in VALID_CACHE_POLICIES:
            cache_policy = "auto"

        return cls(
            model=model,
            effort=effort,
            max_output_tokens=_parse_int(
                env.get("MAX_OUTPUT_TOKENS"), DEFAULT_MAX_OUTPUT_TOKENS
            ),
            wrap_up_sec=_parse_float(env.get("WRAP_UP_SEC"), DEFAULT_WRAP_UP_SEC),
            max_turns=_parse_optional_int(env.get("MAX_TURNS")),
            exec_timeout_sec=_parse_int(
                env.get("EXEC_TIMEOUT_SEC"), DEFAULT_EXEC_TIMEOUT_SEC
            ),
            pre_exit_gate=_parse_bool(env.get("PRE_EXIT_GATE"), True),
            pre_exit_gate_mode=gate_mode,
            prompt_cache_control=cache_policy,
        )
