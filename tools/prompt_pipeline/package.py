"""Builds an isolated copy of the entry and the official checkout for one run.

Only the prompt file, its one hash pin and, when the batch runs on another model,
the manifest's model and model address change, and only inside the copy. The
repository's own frozen files are never written.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from tools.garage._common import sha256_file

from . import PipelineError
from .config import MANIFEST_PATH, PIN_PATH, PROMPT_PATH, Prompt, git
from .models import address_accepted, declared_model, with_model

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


def _set_prompt(target: Path, baseline: Prompt, prompt: Prompt) -> None:
    prompt_file, pin_file = target / PROMPT_PATH, target / PIN_PATH
    pins = pin_file.read_bytes()
    if sha256_file(prompt_file) != baseline.sha256 or pins.count(baseline.sha256.encode()) != 1:
        raise PipelineError("package_mismatch", "the packaged entry does not carry the frozen prompt")
    prompt_file.write_bytes(prompt.data)
    pin_file.write_bytes(pins.replace(baseline.sha256.encode(), prompt.sha256.encode()))


def build_entry(
    source: Path, revision: str, target: Path, baseline: Prompt, prompt: Prompt, model: str, address: str
) -> str:
    """Returns the commit of the packaged entry. Same inputs give the same commit."""
    clone_at(source, revision, target)
    manifest_file = target / MANIFEST_PATH
    manifest = manifest_file.read_bytes().decode("utf-8")
    message = f"Practice prompt {prompt.sha256}"
    edited = []
    if prompt.sha256 != baseline.sha256:
        _set_prompt(target, baseline, prompt)
        edited += [PROMPT_PATH, PIN_PATH]
    packaged = with_model(manifest, model, address)
    if declared_model(packaged) != model or not address_accepted(packaged, model):
        raise PipelineError("package_mismatch", "the packaged entry does not declare the chosen model and address")
    if packaged != manifest:
        manifest_file.write_bytes(packaged.encode("utf-8"))
        message += f" on {model}"
        edited.append(MANIFEST_PATH)
    if not edited:
        return head(target)
    done = subprocess.run(
        [
            "git", "-c", "commit.gpgsign=false", "-c", f"core.hooksPath={os.devnull}",
            "commit", "--quiet", "--no-verify", "-m", message, "--", *edited,
        ],
        cwd=target, stdin=subprocess.DEVNULL, capture_output=True, check=False,
        env={**os.environ, **_COMMIT_ENV},
    )
    if done.returncode:
        raise PipelineError("package_failed", f"git commit exited {done.returncode}")
    changed = git("diff", "--name-only", revision, "HEAD", cwd=target).decode().split()
    if sorted(changed) != sorted(edited):
        raise PipelineError("package_mismatch", "packaging changed more than the prompt, its pin and the manifest")
    return head(target)


def is_unchanged(repo: Path, commit: str) -> bool:
    try:
        return head(repo) == commit and not git("status", "--porcelain", "--untracked-files=no", cwd=repo)
    except (OSError, PipelineError):
        return False
