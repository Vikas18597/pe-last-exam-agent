"""Builds an isolated copy of the entry and the official checkout for one run.

Only the prompt file and its one hash pin change, and only inside the copy. The
repository's own frozen files are never written.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from tools.garage._common import sha256_file

from . import PipelineError
from .config import PIN_PATH, PROMPT_PATH, Prompt, git

_COMMIT_ENV = {
    f"GIT_{who}_{what}": value
    for who in ("AUTHOR", "COMMITTER")
    for what, value in (
        ("NAME", "prompt-pipeline"),
        ("EMAIL", "prompt-pipeline@localhost"),
        ("DATE", "2000-01-01T00:00:00Z"),
    )
}


def clone_at(source: Path, revision: str, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    git("clone", "--quiet", "--shared", "--no-checkout", "--", str(source), str(target), cwd=target.parent)
    # Persist it: later status checks must see the same bytes as this checkout.
    git("config", "core.autocrlf", "false", cwd=target)
    git("checkout", "--quiet", "--detach", revision, cwd=target)


def head(repo: Path) -> str:
    return git("rev-parse", "HEAD", cwd=repo).decode().strip()


def build_entry(source: Path, revision: str, target: Path, baseline: Prompt, prompt: Prompt) -> str:
    """Returns the commit of the packaged entry. Same inputs give the same commit."""
    clone_at(source, revision, target)
    if prompt.sha256 == baseline.sha256:
        return head(target)
    prompt_file, pin_file = target / PROMPT_PATH, target / PIN_PATH
    pins = pin_file.read_bytes()
    if sha256_file(prompt_file) != baseline.sha256 or pins.count(baseline.sha256.encode()) != 1:
        raise PipelineError("package_mismatch", "the packaged entry does not carry the frozen prompt")
    prompt_file.write_bytes(prompt.data)
    pin_file.write_bytes(pins.replace(baseline.sha256.encode(), prompt.sha256.encode()))
    done = subprocess.run(
        [
            "git", "-c", "commit.gpgsign=false", "-c", f"core.hooksPath={os.devnull}",
            "commit", "--quiet", "--no-verify", "-m", f"Practice prompt {prompt.sha256}",
            "--", PROMPT_PATH, PIN_PATH,
        ],
        cwd=target, stdin=subprocess.DEVNULL, capture_output=True, check=False,
        env={**os.environ, **_COMMIT_ENV},
    )
    if done.returncode:
        raise PipelineError("package_failed", f"git commit exited {done.returncode}")
    changed = git("diff", "--name-only", revision, "HEAD", cwd=target).decode().split()
    if sorted(changed) != sorted([PROMPT_PATH, PIN_PATH]):
        raise PipelineError("package_mismatch", "packaging changed more than the prompt and its pin")
    return head(target)


def is_unchanged(repo: Path, commit: str) -> bool:
    try:
        return head(repo) == commit and not git("status", "--porcelain", "--untracked-files=no", cwd=repo)
    except (OSError, PipelineError):
        return False
