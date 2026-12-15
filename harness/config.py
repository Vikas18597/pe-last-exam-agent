"""Runtime configuration for the Stage-2 harness."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from harness.model_rules import effort_for

DEFAULT_MODEL = "gemini-4-hydrogen"
DEFAULT_EFFORT = "high"
DEFAULT_MAX_OUTPUT_TOKENS = 32_000
DEFAULT_WRAP_UP_SEC = 240.0
DEFAULT_EXEC_TIMEOUT_SEC = 120


@dataclass(frozen=True)
class Settings:
    """Immutable per-server settings loaded from environment variables."""

    model: str = DEFAULT_MODEL
    effort: str = DEFAULT_EFFORT
    max_output_tokens: int = DEFAULT_MAX_OUTPUT_TOKENS
    wrap_up_sec: float = DEFAULT_WRAP_UP_SEC
    exec_timeout_sec: int = DEFAULT_EXEC_TIMEOUT_SEC

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> Settings:
        model = (env.get("MODEL_NAME") or DEFAULT_MODEL).strip() or DEFAULT_MODEL
        effort = effort_for(model, env.get("REASONING_EFFORT", DEFAULT_EFFORT))

        return cls(
            model=model,
            effort=effort,
        )
