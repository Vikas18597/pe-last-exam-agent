"""Runs prompts on competition questions through the official kit's eval/run.py.

    python3 tools/run_prompts.py PROMPT.txt ... --kit ../ple --questions a,b \\
        --tasks-dir DIR --model claude-opus-5.5 \\
        --model-base-url http://localhost:8765/v1 --env-file key.env --out NEW_DIR

Each prompt gets NEW_DIR/<prompt>/entry (a private copy of this repo's current
commit) and NEW_DIR/<prompt>/run (the kit's output, saved answers included).
The kit does the retries and the grading.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
KIT_PYTHON = ["uv", "run", "python"]
ENTRY_NAME = "pe-last-exam-agent"  # submission.yaml's name; the kit names the harness log after it
# The kit's own main program, stopped where it would hand the questions to the agent. Its reasons
# stay out of the "check:" lines when an image fails, because they can quote the question's files.
CHECK = """
import pathlib, sys
sys.path.insert(0, "eval")
import run
def stop(agent, wanted, task_dirs, *rest, **more):
    try:
        for task in wanted:
            print("check: image ready,", run.task_image(task_dirs[task]), flush=True)
            cpus, memory = run.task_resources(task_dirs[task])
            print(f"check: {task} takes {cpus} CPUs and {memory} MB", flush=True)
    except run.ImageNotBuilt:
        sys.exit("a question's image does not build")
    if len(wanted) != len(task_dirs) or not wanted:
        sys.exit("a question cannot run")
    print("check: the kit would run", run.default_trials([task_dirs[t] for t in wanted]), "at once", flush=True)
    print("check: ready, stopped before the agent starts on", *wanted, flush=True)
    sys.exit(0)
run.run_attempts = stop
try:
    code = run.main(sys.argv[1:]) or "a question cannot run"
except SystemExit as end:
    code = end.code
if code:
    print("check: NOT READY,", str(code)[:400], flush=True)
sys.exit(1 if code else 0)
"""
PROMPT, PIN, MANIFEST = "harness/prompts/system_baseline.txt", "harness/agent.py", "submission.yaml"
HOLDOUTS = {"roof-deck-design", "frame-extension-method"}
GOOGLE, ADAPTER = "google-cloud/", "openai-compatible/"
# The kit refuses a local address in the manifest; --model-base-url replaces this one.
PLACEHOLDER = "https://local-adapter-placeholder.invalid/v1"


def git(repo: Path, *args: str) -> str:
    done = subprocess.run(["git", "-C", str(repo), *args], check=True, stdout=subprocess.PIPE, text=True)
    return done.stdout.strip()


def with_model(manifest: str, model: str) -> str:
    """The manifest naming `model`, with an address only for an adapter model."""
    lines = [line for line in manifest.splitlines() if not re.match(r"model_base_url\s*:", line)]
    found = [i for i, line in enumerate(lines) if re.match(r"model_api\s*:", line)]
    if len(found) != 1:
        sys.exit(f"{MANIFEST} must have exactly one model_api line")
    address = [] if model.startswith(GOOGLE) else [f"model_base_url: {PLACEHOLDER}"]
    lines[found[0] : found[0] + 1] = [f"model_api: {model}", *address]
    return "\n".join(lines) + "\n"


def build_entry(target: Path, commit: str, prompt: bytes, model: str) -> None:
    git(REPO, "clone", "--quiet", "--no-checkout", str(REPO), str(target))
    git(target, "config", "core.autocrlf", "false")
    git(target, "checkout", "--quiet", "--detach", commit)
    old, new = (hashlib.sha256(data).hexdigest().encode() for data in ((target / PROMPT).read_bytes(), prompt))
    code = (target / PIN).read_bytes()
    if code.count(old) != 1:
        sys.exit(f"{PIN} must hold the SHA-256 of {PROMPT} exactly once")
    (target / PROMPT).write_bytes(prompt)
    (target / PIN).write_bytes(code.replace(old, new))
    manifest = (target / MANIFEST).read_bytes().decode()
    (target / MANIFEST).write_bytes(with_model(manifest, model).encode())
    # The unchanged prompt on the entry's own model stays at the original commit.
    if git(target, "status", "--porcelain"):
        git(
            target, "-c", "user.name=run-prompts", "-c", "user.email=run-prompts@localhost",
            "-c", "commit.gpgsign=false", "-c", f"core.hooksPath={os.devnull}",
            "commit", "--quiet", "-a", "-m", f"Prompt {new.decode()[:12]} on {model}",
        )


def read_scores(run: Path, questions: list[str]) -> dict[str, float | None]:
    """Score per question; None when the kit has no measurement for it."""
    try:
        tasks = json.loads((run / "results.json").read_text(encoding="utf-8"))["tasks"]
    except FileNotFoundError:
        tasks = []
    scores = {task["id"]: task["score"] for task in tasks if task["measured"] is True}
    return {question: scores.get(question) for question in questions}


def count_run(run: Path, task: dict) -> dict[str, float | bool | None]:
    """What one run did, as numbers only: the log also holds text about the question."""
    trial = run / task["trial"] if task.get("trial") else None
    log = trial / "agent" / f"{ENTRY_NAME}.txt" if trial else None
    text = log.read_text(encoding="utf-8", errors="replace") if log and log.is_file() else None
    files = trial / "deliverables" / "files" if trial else None

    def lines(event: str) -> int | None:
        return None if text is None else len(re.findall(rf"^harness: {event}", text, re.MULTILINE))

    wrapped, exhausted = lines("wrap_up_started: reason="), lines("wrap_up_exhausted: ")
    return {
        "minutes": round(task["seconds"] / 60, 1) if task.get("seconds") is not None else None,
        "turns": lines(r"turn \d+: in="),
        "replies_cut": lines("output_limit_cut: case="),
        "wrap_up": None if wrapped is None else wrapped > 0,
        "wrap_up_exhausted": None if exhausted is None else exhausted > 0,
        "files_saved": sum(path.is_file() for path in files.rglob("*")) if files and files.is_dir() else None,
    }


def read_counts(run: Path) -> dict[str, dict]:
    try:
        tasks = json.loads((run / "results.json").read_text(encoding="utf-8"))["tasks"]
    except FileNotFoundError:
        tasks = []
    return {task["id"]: count_run(run, task) for task in tasks}


def summarize(scores: dict[str, dict[str, float | None]], questions: list[str]) -> dict:
    shared = [q for q in questions if all(row[q] is not None for row in scores.values())]
    means = {name: sum(row[q] for q in shared) / len(shared) if shared else None for name, row in scores.items()}
    return {"scores": scores, "questions_in_mean": shared, "means": means}


def table(summary: dict, questions: list[str]) -> str:
    def show(value: float | None) -> str:
        return "not measured" if value is None else f"{value:.4f}"

    names = list(summary["scores"])
    rows = [["question", *names]]
    rows += [[q, *(show(summary["scores"][name][q]) for name in names)] for q in questions]
    label = f"mean of {len(summary['questions_in_mean'])} shared"
    rows.append([label, *(show(summary["means"][name]) for name in names)])
    widths = [max(map(len, column)) for column in zip(*rows)]
    return "\n".join("  ".join(cell.ljust(width) for cell, width in zip(row, widths)).rstrip() for row in rows)


def read_args(argv: list[str] | None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("prompts", nargs="+", type=Path, help="prompt files; the file name names the prompt")
    ap.add_argument("--kit", required=True, type=Path, help="google-research/ple checkout")
    ap.add_argument("--questions", required=True, help="comma-separated question ids")
    ap.add_argument("--tasks-dir", required=True, type=Path)
    ap.add_argument("--model", required=True, help="google-cloud/<id>, or the adapter's model")
    ap.add_argument("--model-base-url", help="the adapter's address, for example http://localhost:8765/v1")
    ap.add_argument("--env-file", required=True, type=Path, help="holds the key; only the kit reads it")
    ap.add_argument("--trials", type=int, default=1, help="questions run at once")
    ap.add_argument("--attempts", type=int, default=1, help="the kit's runs per question on evaluator faults")
    ap.add_argument("--out", required=True, type=Path, help="a folder that does not exist yet")
    ap.add_argument("--allow-holdouts", action="store_true", help="only for the final entry's run")
    ap.add_argument("--check", action="store_true", help="do all the kit does before the agent starts, then stop")
    ap.add_argument("--dry-run", action="store_true", help="build the copies and print the commands only")
    a = ap.parse_args(argv)

    a.questions = list(dict.fromkeys(q.strip() for q in a.questions.split(",") if q.strip()))
    held = HOLDOUTS.intersection(a.questions)
    if not a.questions:
        ap.error("--questions is empty")
    if held and not a.allow_holdouts:
        ap.error(f"held back from prompt tuning: {', '.join(sorted(held))}")
    if not a.model.startswith(GOOGLE):
        a.model = ADAPTER + a.model.removeprefix(ADAPTER)
    if not re.fullmatch(r"[a-z-]+/[A-Za-z0-9._-]+", a.model):
        ap.error("--model must be google-cloud/<id> or a plain model name")
    if a.model.startswith(GOOGLE) == bool(a.model_base_url):
        ap.error("--model-base-url is required for an adapter model and refused for a google-cloud one")
    names = [path.stem for path in a.prompts]
    if len(set(names)) != len(names) or not all(re.fullmatch(r"\w[\w.-]*", name) for name in names):
        ap.error("prompt file names must be different and use only letters, digits, dot, dash and underscore")
    for name in ("kit", "tasks_dir", "env_file", "out"):
        setattr(a, name, getattr(a, name).resolve())
    if not (a.kit / "eval" / "run.py").is_file():
        ap.error("--kit has no eval/run.py")
    if a.out.exists():
        ap.error("--out exists already; an earlier run is never repeated or continued")
    return a


def main(argv: list[str] | None = None) -> int:
    a = read_args(argv)
    # Git stores the prompt with LF line endings, so the pin must be taken from those bytes.
    prompts = {path.stem: path.read_bytes().replace(b"\r\n", b"\n") for path in a.prompts}
    if not all(data.decode("utf-8").strip() for data in prompts.values()):
        sys.exit("a prompt file is empty")
    commit = git(REPO, "rev-parse", "HEAD")
    a.out.mkdir(parents=True)
    commands = {}
    for name, data in prompts.items():
        entry = a.out / name / "entry"
        build_entry(entry, commit, data, a.model)
        commands[name] = [
            *KIT_PYTHON, *(["-c", CHECK] if a.check else ["eval/run.py"]), str(entry), "--tasks", ",".join(a.questions),
            "--tasks-dir", str(a.tasks_dir), "--trials", str(a.trials), "--attempts", str(a.attempts),
            "--env-file", str(a.env_file), "--out", str(a.out / name / "run"),
            *(["--model-base-url", a.model_base_url] if a.model_base_url else []),
        ]
    scores = {name: dict.fromkeys(a.questions) for name in prompts}
    summary, counts, ready = {}, {}, []
    for name, command in commands.items():
        if not a.check:
            print(f"{name}: cd {shlex.quote(str(a.kit))} && {shlex.join(command)}", flush=True)
        if a.dry_run:
            continue
        # The kit also exits 1 when only its artifact check complains, so results.json decides.
        code = subprocess.run(command, cwd=a.kit, stdin=subprocess.DEVNULL, check=False).returncode
        print(f"{name}: the kit exited {code}", flush=True)
        ready.append(code == 0)
        scores[name] = read_scores(a.out / name / "run", a.questions)
        counts[name] = read_counts(a.out / name / "run")
        # The kit grades a run even when the model never answered; that 0 says nothing about the prompt.
        silent = [q for q, count in counts[name].items() if count["turns"] == 0]
        scores[name].update(dict.fromkeys(silent))
        summary = {"entry_commit": commit, "model": a.model, **summarize(scores, a.questions), "counts": counts}
        (a.out / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
        if silent:
            print(f"{name}: the model never answered on {', '.join(silent)}; no further prompt is started", flush=True)
            break
    if a.dry_run:
        return 0
    if a.check:
        return int(not all(ready))
    print("\n" + table(summary, a.questions))
    return int(any(value is None for row in scores.values() for value in row.values()))


if __name__ == "__main__":
    sys.exit(main())
