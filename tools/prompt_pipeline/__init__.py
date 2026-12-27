"""Local prompt-only practice pipeline around the official evaluator."""

from __future__ import annotations


class PipelineError(Exception):
    """A fail-closed stop with a stable reason code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
