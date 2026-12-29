"""Runs one checked batch to its end, independent of whoever asked for it."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from tools.garage._common import GarageError, strict_json_load_file

from . import PipelineError
from .config import Prompt, describe, load_settings
from .controller import Controller


def main(run_dir: Path) -> int:
    (run_dir / "pid").write_text(str(os.getpid()), encoding="ascii")
    request = strict_json_load_file(run_dir / "request.json")
    prompts = [Prompt(row["name"], row["prompt"].encode("utf-8")) for row in request["prompts"]]
    problems: list[str] = []
    settings = load_settings(Path(request["config"]), problems, request["model"])
    if problems or settings is None:
        print(describe(problems))
        return 2
    controller = Controller(settings, prompts, request["label"], request["candidate_only"])
    try:
        code, result = controller.run()
    except (PipelineError, GarageError, OSError) as exc:
        print(f"Stopped: {exc}. The same command picks up started runs again.")
        return 1
    if isinstance(result, list):
        print(describe(result))
        return code
    print(json.dumps(result, indent=2))
    print(f"summary: {controller.summary_path}")
    return code


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    raise SystemExit(main(Path(sys.argv[1])))
