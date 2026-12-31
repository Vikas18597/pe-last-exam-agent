"""Runs prompts on competition questions through the official kit's eval/run.py.

    python3 tools/run_prompts.py PROMPT.txt ... --kit ../ple --questions a,b \\
        --tasks-dir DIR --model claude-opus-5.5 \\
        --model-base-url http://localhost:8765/v1 --env-file key.env --out NEW_DIR

Each prompt gets NEW_DIR/<prompt>/entry (a private copy of this repo's current
commit) and NEW_DIR/<prompt>/run (the kit's output, saved answers included).
The kit does the retries and the grading. With --together every prompt runs at the
same time; to try a prompt twice in one session, give a copy under another name.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import time
from datetime import datetime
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
MOST_AT_ONCE = 12  # each run takes two Docker networks, and the default address pool ran out at 14 runs
LOW_MEMORY_MB = 3072
POLL_SECONDS, RECORD_SECONDS, SETTLE_SECONDS = 10, 60, 60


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


def when(stamp: str) -> datetime:
    return datetime.fromisoformat(stamp.replace("Z", "+00:00"))


def count_run(run: Path, task: dict) -> dict[str, float | bool | None]:
    """What one run did, as numbers only: the log also holds text about the question."""
    trial = run / task["trial"] if task.get("trial") else None
    log = trial / "agent" / f"{ENTRY_NAME}.txt" if trial else None
    text = log.read_text(encoding="utf-8", errors="replace") if log and log.is_file() else None
    files = trial / "deliverables" / "files" if trial else None

    def lines(event: str) -> int | None:
        return None if text is None else len(re.findall(rf"^harness: {event}", text, re.MULTILINE))

    wrapped, exhausted = lines("wrap_up_started: reason="), lines("wrap_up_exhausted: ")
    try:
        result = json.loads((trial / "result.json").read_text(encoding="utf-8")) if trial else {}
    except (OSError, ValueError):
        result = {}
    grading = result.get("verifier") or {}
    start, end = (grading.get(key) for key in ("started_at", "finished_at"))
    return {
        "minutes": round(task["seconds"] / 60, 1) if task.get("seconds") is not None else None,
        "turns": lines(r"turn \d+: in="),
        "replies_cut": lines("output_limit_cut: case="),
        "wrap_up": None if wrapped is None else wrapped > 0,
        "wrap_up_exhausted": None if exhausted is None else exhausted > 0,
        "files_saved": sum(path.is_file() for path in files.rglob("*")) if files and files.is_dir() else None,
        "grading_seconds": round((when(end) - when(start)).total_seconds(), 1) if start and end else None,
        "error": (result.get("exception_info") or {}).get("exception_type"),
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


def free_memory_mb() -> int:
    return int(re.search(r"^MemAvailable:\s+(\d+)", Path("/proc/meminfo").read_text(), re.MULTILINE)[1]) // 1024


def containers(out: Path) -> tuple[list[tuple[str, str, str]], int]:
    """This session's solving containers, newest first, as (id, prompt, question), and the number of graders."""
    label = '{{.Label "com.docker.compose.project.working_dir"}}'
    shown = subprocess.run(
        ["docker", "ps", "--format", "{{.ID}}|{{.Names}}|" + label], capture_output=True, text=True, timeout=30, check=True,
    ).stdout
    solving, graders = [], 0
    for ident, name, folder in (line.split("|", 2) for line in shown.splitlines()):
        if name.endswith("__env-main-1") and Path(folder).is_relative_to(out):
            prompt, _, _, question = Path(folder).relative_to(out).parts[:4]  # <prompt>/run/tasks/<question>/environment
            solving.append((ident, prompt, question))
        graders += "__verifier__" in name and name.endswith("-main-1")
    return solving, graders


def run_together(commands: dict[str, list[str]], kit: Path, out: Path, finished, stopped: list[tuple[str, str]]) -> None:
    """Runs every command at once and calls finished(name, exit code) as each ends.

    Writes one line a minute to machine.jsonl. When memory runs low it stops the newest run only
    and adds its (prompt, question) to stopped.
    """
    recorded = settled = 0.0
    # Each kit gets its own session, so a stop signal reaches it once, from here: a second one would cut its cleanup short.
    children: dict[str, subprocess.Popen] = {}
    before = signal.signal(signal.SIGTERM, signal.default_int_handler)
    try:
        for name, command in commands.items():
            children[name] = subprocess.Popen(command, cwd=kit, stdin=subprocess.DEVNULL, start_new_session=True)
        waiting = dict(children)
        while waiting:
            for name in [name for name, child in waiting.items() if child.poll() is not None]:
                finished(name, waiting.pop(name).returncode)
            if not waiting:
                break
            now = time.monotonic()
            try:
                free = free_memory_mb()
                low = free < LOW_MEMORY_MB and now >= settled
                if low or now >= recorded:
                    solving, graders = containers(out)
                    row = {"time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "free_mb": free,
                           "load": round(os.getloadavg()[0], 2), "solving": len(solving), "grading": graders}
                    with (out / "machine.jsonl").open("a", encoding="utf-8") as log:
                        log.write(json.dumps(row) + "\n")
                    recorded = now + RECORD_SECONDS
                    if low and solving:
                        ident, prompt, question = solving[0]
                        stopped.append((prompt, question))
                        print(f"LOW MEMORY, {free} MB free: stopping the newest run, {prompt} on {question}", flush=True)
                        subprocess.run(["docker", "kill", ident], stdout=subprocess.DEVNULL, timeout=60, check=False)
                        settled = now + SETTLE_SECONDS
            except Exception as error:  # a failed look at the machine must never end the runs
                print(f"the machine could not be checked: {type(error).__name__}", flush=True)
            time.sleep(POLL_SECONDS)
    finally:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        for child in children.values():
            if child.poll() is None:
                child.terminate()
        for child in children.values():
            child.wait()
        signal.signal(signal.SIGTERM, before)


def read_args(argv: list[str] | None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("prompts", nargs="+", type=Path, help="prompt files; the file name names the prompt")
    ap.add_argument("--kit", required=True, type=Path, help="google-research/ple checkout")
    ap.add_argument("--questions", required=True, help="comma-separated question ids")
    ap.add_argument("--tasks-dir", required=True, type=Path)
    ap.add_argument("--model", required=True, help="google-cloud/<id>, or the adapter's model")
    ap.add_argument("--model-base-url", help="the adapter's address, for example http://localhost:8765/v1")
    ap.add_argument("--env-file", required=True, type=Path, help="holds the key; only the kit reads it")
    ap.add_argument("--trials", type=int, default=1, help="questions run at once, for each prompt")
    ap.add_argument("--together", action="store_true", help="build the images, then run all prompts at the same time")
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
    if a.together and a.trials < len(a.questions):
        ap.error("--together starts every question at once, so --trials must be at least the number of questions")
    if a.together and len(names) * len(a.questions) > MOST_AT_ONCE:
        ap.error(f"--together can start {MOST_AT_ONCE} runs at most")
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
    commands, checks = {}, {}
    for name, data in prompts.items():
        entry = a.out / name / "entry"
        build_entry(entry, commit, data, a.model)
        for made, start, out in ((commands, ["eval/run.py"], "run"), (checks, ["-c", CHECK], "check")):
            made[name] = [
                *KIT_PYTHON, *start, str(entry), "--tasks", ",".join(a.questions),
                "--tasks-dir", str(a.tasks_dir), "--trials", str(a.trials), "--attempts", str(a.attempts),
                "--env-file", str(a.env_file), "--out", str(a.out / name / out),
                *(["--model-base-url", a.model_base_url] if a.model_base_url else []),
            ]
    scores = {name: dict.fromkeys(a.questions) for name in prompts}
    counts: dict[str, dict] = {}
    stopped: list[tuple[str, str]] = []

    def save() -> None:
        for name, question in stopped:
            scores[name][question] = None
        summary = {"entry_commit": commit, "model": a.model, **summarize(scores, a.questions), "counts": counts}
        if a.together:
            summary["stopped_low_memory"] = [f"{name}/{question}" for name, question in stopped]
        (a.out / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")

    def finished(name: str, code: int) -> bool:
        """Saves what this prompt scored; False when the model never answered one of its runs."""
        # The kit also exits 1 when only its artifact check complains, so results.json decides.
        print(f"{name}: the kit exited {code}", flush=True)
        scores[name] = read_scores(a.out / name / "run", a.questions)
        counts[name] = read_counts(a.out / name / "run")
        # The kit grades a run even when the model never answered; that 0 says nothing about the prompt.
        silent = [q for q, count in counts[name].items() if count["turns"] == 0]
        scores[name].update(dict.fromkeys(silent))
        save()
        if silent:
            print(f"{name}: the model never answered on {', '.join(silent)}{'' if a.together else '; no further prompt is started'}", flush=True)
        return not silent

    def ready() -> bool:
        """Builds every image, one prompt after another, and stops short of the agent."""
        codes = [subprocess.run(checks[name], cwd=a.kit, stdin=subprocess.DEVNULL, check=False).returncode for name in checks]
        return not any(codes)

    if a.check:
        save()
        return int(not ready())
    for name, command in commands.items():
        print(f"{name}: cd {shlex.quote(str(a.kit))} && {shlex.join(command)}", flush=True)
    if a.dry_run:
        return 0
    if a.together:
        save()
        if not ready():
            sys.exit("not ready, so no run was started")
        run_together(commands, a.kit, a.out, finished, stopped)
    else:
        for name, command in commands.items():
            if not finished(name, subprocess.run(command, cwd=a.kit, stdin=subprocess.DEVNULL, check=False).returncode):
                break
    print("\n" + table({"scores": scores, **summarize(scores, a.questions)}, a.questions))
    return int(any(value is None for row in scores.values() for value in row.values()))


if __name__ == "__main__":
    sys.exit(main())
