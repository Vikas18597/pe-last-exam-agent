"""PLE Stage-2 submission server entry point (Wave 11 RETAIN_HYDROGEN baseline)."""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "third_party" / "ple"))

import taskbridge  # noqa: E402

from harness.agent import make_handler, verify_frozen_artifacts  # noqa: E402
from harness.config import Settings  # noqa: E402
from harness.model_client import OpenAIModelClient  # noqa: E402


def main() -> None:
    verify_frozen_artifacts()
    settings = Settings.from_env(os.environ)
    client = OpenAIModelClient()
    taskbridge.run(make_handler(client, settings))


if __name__ == "__main__":
    main()
