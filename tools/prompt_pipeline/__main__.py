"""python -m tools.prompt_pipeline PROMPTS..."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Sequence

from tools.garage._common import utc_compact

from . import PipelineError
from .audit import audit
from .config import DEFAULT_CONFIG, describe, load_prompts, load_settings, tree_sha256
from .store import write_json
from .worker import ERRORS, start_detached


def _follow(log: Path, runner: subprocess.Popen[bytes]) -> int:
    """Copies the runner's log here until it ends. Stopping this stops nothing."""
    silent = True
    with open(log, "rb") as fh:
        while True:
            code = runner.poll()
            data = fh.read()
            if data:
                silent = False
                sys.stdout.buffer.write(data)
                sys.stdout.buffer.flush()
            if code is not None:
                if silent:
                    print(f"Stopped: the runner did not start. Private details: {log.with_name(ERRORS)}")
                return code
            time.sleep(0.2)


def main(argv: Sequence[str] | None = None) -> int:
    try:
        return _main(argv)
    except Exception as exc:  # its text could quote a private file
        print(f"Stopped: {type(exc).__name__}. The same command picks up started runs again.", file=sys.stderr)
        return 1


def _main(argv: Sequence[str] | None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m tools.prompt_pipeline",
        description="Runs a collection of prompts through the official practice evaluation. Never asks questions.",
        epilog="Exit codes: 0 all runs complete and all scores verified, 1 finished with failures or gaps, 2 not ready and nothing started.",
    )
    parser.add_argument("prompts", nargs="*", help="prompt files, folders of .txt/.md files, or .json lists")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument(
        "--model", metavar="ID",
        help="run the whole batch, baseline included, on this supported and approved model; "
        "without it, on the model the pinned entry declares",
    )
    parser.add_argument(
        "--repeat-label", default="", metavar="NAME",
        help="run a finished batch again on purpose; without it the same command resumes and starts nothing twice",
    )
    parser.add_argument(
        "--candidate-only", action="store_true",
        help="run exactly one new prompt exactly once, without the baseline; needs config.repeats 1 and an approval "
        "for one run. It shows no gain or loss and promotes nothing. The same command resumes and never submits a "
        "second run, even when the first never got going. A prompt run this way cannot join a paired batch later "
        "without --repeat-label, and one from a paired batch cannot be run this way",
    )
    parser.add_argument("--digest", type=Path, metavar="PATH", help="print the digest of a file or folder and exit")
    parser.add_argument(
        "--audit", action="store_true",
        help="prove every saved score again from the kept files alone, start nothing and exit",
    )
    args = parser.parse_args(argv)
    if args.model is not None and (args.digest or args.audit):
        parser.error("--model only applies to a batch; --audit already covers every model")
    if args.candidate_only and (args.digest or args.audit or args.repeat_label):
        parser.error("--candidate-only cannot be combined with --repeat-label, --digest or --audit")
    if args.digest:
        try:
            print(tree_sha256(args.digest))
        except (OSError, PipelineError):
            print("digest: the path is missing, empty or not readable", file=sys.stderr)
            return 2
        return 0

    if args.audit:
        code, report = audit(args.config)
        print(describe(report) if isinstance(report, list) else json.dumps(report, indent=2))
        return code

    problems: list[str] = []
    settings = load_settings(args.config, problems, args.model)
    prompts = load_prompts(args.prompts, settings.linter if settings else None, problems)
    if problems or settings is None:
        if settings:
            problems += settings.submission_blockers()
        print(describe(problems))
        return 2

    run_dir = settings.state_dir / "runners" / f"{utc_compact()}-{uuid.uuid4().hex[:8]}"
    write_json(
        run_dir / "request.json",
        {
            "config": str(args.config.resolve()),
            "label": args.repeat_label,
            "model": args.model,
            "candidate_only": args.candidate_only,
            "prompts": [{"name": p.name, "prompt": p.data.decode("utf-8")} for p in prompts],
        },
    )
    log = run_dir / "runner.log"
    runner = start_detached("tools.prompt_pipeline.runner", run_dir, log)
    try:
        return _follow(log, runner)
    except KeyboardInterrupt:
        print(f"\nThe batch keeps running. Log: {log}\nTo stop new runs, create {settings.state_dir / 'STOP'}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
