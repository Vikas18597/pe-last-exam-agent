"""Offline stand-ins for everything outside the prompt pipeline.

`Lab` builds a throwaway world: a git checkout that plays the official
evaluator, a docker command that keeps containers in files, and a memory probe.
Each records what it was asked to do. The pipeline code itself is never faked.
All task content here is invented.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from tools.garage._common import sha256_file
from tools.garage.card_linter import build_leakage_index
from tools.prompt_pipeline.config import tree_sha256
from tools.prompt_pipeline.store import when_free

REPO_ROOT = Path(__file__).resolve().parents[1]
TASK = "invented-bracket-task"
HOLDOUT = "invented-holdout-task"
MODEL = "google-cloud/gemini-4-neon"
OPUS = "openai-compatible/claude-opus-5.5"
OPUS_SERVED = "claude-opus-5.5"
ADAPTER_URL = "https://adapter.invalid/v1"
PROXY_URL = "http://proxy.invalid:9000/models"
# /tmp can be memory-only on Linux, which the pipeline refuses for its state.
DISK = "/var/tmp" if os.path.isdir("/var/tmp") else None
FROZEN_PROMPT = REPO_ROOT / "harness" / "prompts" / "system_baseline.txt"

# Plays google-research/ple's eval/run.py. What it does is set by the packaged
# prompt: the text after "FIXTURE:" is looked up in behavior.json.
FAKE_RUN = '''
import argparse, hashlib, json, os, pathlib, re, subprocess, sys, time, tomllib, uuid, yaml
from urllib.parse import urlsplit
p = argparse.ArgumentParser()
p.add_argument("entry", type=pathlib.Path)
for flag in ("--tasks", "--trials", "--attempts", "--env-file", "--model-base-url", "--tasks-dir"):
    p.add_argument(flag)
a = p.parse_args()
# Like the official runner: the manifest must be valid before any flag can replace its address.
manifest = yaml.safe_load((a.entry / "submission.yaml").read_text(encoding="utf-8"))
own_address = manifest.get("model_base_url")
if manifest["model_api"].startswith("openai-compatible/"):
    own = urlsplit(own_address or "")
    if own.scheme != "https" or not re.search("[.][a-z][a-z0-9-]*$", own.hostname or ""):
        sys.exit("submission.yaml is not valid: model_base_url")
elif own_address:
    sys.exit("submission.yaml is not valid: model_base_url")
tasks_dir = pathlib.Path(a.tasks_dir).resolve()
if not (tasks_dir / a.tasks / "task.toml").is_file():
    sys.exit("no such task")
if tomllib.loads((tasks_dir / a.tasks / "task.toml").read_text(encoding="utf-8"))["metadata"]["grading"] != "checks":
    sys.exit("this task asks a judge")
world = pathlib.Path(os.environ["FAKE_WORLD"])
prompt = (a.entry / "harness/prompts/system_baseline.txt").read_bytes()
pin = hashlib.sha256(prompt).hexdigest() in (a.entry / "harness/agent.py").read_text(encoding="utf-8")
key = re.search(rb"FIXTURE:([a-z0-9-]+)", prompt)
key = key.group(1).decode() if key else "baseline"
do = {"score": 0.5, "seconds": 0.3, **json.loads((world / "behavior.json").read_text()).get(key, {})}
trial = f"{a.tasks}__{uuid.uuid4().hex[:7].upper()}"
name = trial.lower() + "__env-main-1"
changed = subprocess.run(["git", "log", "--format=", "--name-only", "--grep=^Practice "], cwd=a.entry,
                         capture_output=True, text=True, check=True).stdout.split()
# Like the official runner: the key file wins over the environment.
keys = dict(line.split("=", 1) for line in pathlib.Path(a.env_file).read_text().split())
if a.model_base_url and not re.match("https?://[^/]", a.model_base_url):
    sys.exit("--model-base-url is not an http(s) URL with a host")
address = a.model_base_url or own_address
if manifest["model_api"].startswith("google-cloud/"):
    if a.model_base_url:
        sys.exit("--model-base-url is not for this provider")
    address = {**os.environ, **keys}["MODEL_PROXY_URL"]
event = {"model_api": manifest["model_api"], "address": address, "own_address": own_address,
         "effort": manifest["env"]["REASONING_EFFORT"], "changed": sorted(changed),
         "key": key, "trial": trial, "pid": os.getpid(), "pinned": pin, "argv": sys.argv[2:],
         "stdin": sys.stdin.read(), "offline": os.environ.get("HF_HUB_OFFLINE")}
def log(kind):
    record = world / "calls" / f"{time.time_ns()}-{kind}-{trial}.json"
    part = record.with_suffix(".part")  # tests poll these records, so one appears only when complete
    part.write_text(json.dumps({**event, "kind": kind, "at": time.time()}))
    part.replace(record)
log("start")
run = pathlib.Path("runs") / "invented-20260101"
out = run / "attempt1" / "jobs" / "dev" / trial
(out / "verifier").mkdir(parents=True)
(world / "containers" / name).write_text("100MiB")
hold = world / "hold"
time.sleep(do["seconds"])
while do.get("hold") and hold.exists():
    time.sleep(0.05)
if do.get("stderr"):
    print(do["stderr"], file=sys.stderr)
if not do.get("leak"):
    (world / "containers" / name).unlink(missing_ok=True)
log("end")
if do.get("rc"):
    sys.exit(do["rc"])
score = do["score"]
met = min(8, round(score * 20))
design = (score - 0.4 * met / 8) / 0.6
apart = min(design, 1 - design) / 2
items = [{"met": met, "of": 8, "hard_ok": True, "value": 0.2 + 0.8 * d, "plain": 0.2}
         for d in (design - apart, design + apart)]
if "value" in do:
    items[0]["value"] = do["value"]
for item in items:
    item["checks"] = {f"check-{n}": n < item["met"] for n in range(item.pop("of"))}
    del item["met"]
items = {f"design-{n}": item for n, item in enumerate(items)}
if do.get("omits"):
    del items[do["omits"]]
grade = {"designs": items, "note": "invented pretend note"}
if do.get("totals_only"):
    grade = {"total": score}
else:
    (out / "verifier/metrics.json").write_text(json.dumps(
        {"valid": 1.0, "mean_p": met / 8, "hard_pass_rate": 1.0, "mean_objective": design}))
    (out / "verifier/reward.txt").write_text(str(score))
(out / "verifier/grade.json").write_text(json.dumps(grade))
if do.get("grader_failed"):
    (out / "verifier/GRADER_FAILED.txt").write_text("invented")
rewards = {} if do.get("partial") else {"reward": score, **do.get("extra", {})}
(out / "result.json").write_text(json.dumps({
    "id": do.get("result_id") or str(uuid.uuid4()), "task_name": do.get("task", a.tasks), "trial_name": trial,
    "agent_result": {"metadata": {"models": [m for m in [do.get("served", "gemini-4-neon")] if m]}},
    "verifier_result": {"rewards": rewards},
    "exception_info": {"exception_type": do["exception"], "exception_message": do.get("message", "invented")}
                      if do.get("exception") else None,
}))
# Like the official runner: only these exceptions are the solver's own doing, and it exits
# with 1 when a task was not measured or its artifacts could not be used.
own_doing = do.get("exception") in (None, "AgentTimeoutError", "NonZeroAgentExitCodeError", "AgentSafetyRefusalError",
                                    "OutputTokenExceededError", "ContextWindowExceededError")
measured = own_doing and not do.get("grader_failed") and not do.get("partial")
row = {"id": a.tasks, "score": round(score, 6) if measured else 0.0, "reward": round(score, 6) if measured else None,
       "measured": measured, "kind": "harness" if do.get("exception") else "ok",
       "trial": os.path.relpath(out, run), **do.get("row", {})}
record = {"tasks_dir": do.get("recorded_dir", str(tasks_dir)), "complete": measured, "tasks": [row]}
if not do.get("records", True):
    del record["tasks_dir"]
if not do.get("no_record"):
    (run / "results.json").write_text(json.dumps(record))
if do.get("edits_input"):
    (tasks_dir / a.tasks / "instruction.md").write_text("changed")
if do.get("block_proof"):
    attempt = pathlib.Path.cwd().parents[2]
    (attempt.parents[1] / "proof").mkdir(exist_ok=True)
    (attempt.parents[1] / "proof" / attempt.name).write_text("in the way")
usable = measured and not do.get("no_deliverable")
if usable:
    (a.entry / "artifacts").mkdir()
sys.exit(do.get("exit", 0 if usable else 1))
'''

RULES = """Items score `s = 0.4 p + 0.6 G O'`, where
`O' = clip((O - O_naive) / (1 - O_naive), 0, 1)`.
"""

FAKE_KIT = '''
import pathlib, sys
sys.exit(0 if sys.argv[1] == "artifacts" and (pathlib.Path(sys.argv[2]) / "artifacts").is_dir() else 1)
'''

FAKE_DOCKER = '''
import json, pathlib, sys, time
world = pathlib.Path(__file__).parent
if sys.argv[1] == "ps" and (world / "late-list").exists() and any(world.parent.glob("state/attempts/*/*/request.json")):
    while not any((world / "containers").iterdir()):
        time.sleep(0.05)
names = sorted(p.name for p in (world / "containers").iterdir())
if sys.argv[1] == "ps":
    print("\\n".join(names))
elif sys.argv[1] == "stats":
    print("\\n".join(f"{n}\\t100MiB / 8GiB" for n in names if n in sys.argv))
elif sys.argv[1] == "stop":
    with open(world / "stopped.log", "a") as fh:
        fh.write(sys.argv[2] + "\\n")
    (world / "containers" / sys.argv[2]).unlink()
'''

FAKE_PROBE = '''
import pathlib
print((pathlib.Path(__file__).parent / "memory.json").read_text())
'''


def _git(*args: str, cwd: Path) -> str:
    return subprocess.run(
        ["git", "-c", "core.autocrlf=false", "-c", "user.name=t", "-c", "user.email=t@localhost",
         "-c", "commit.gpgsign=false", *args],
        cwd=cwd, check=True, capture_output=True, text=True, stdin=subprocess.DEVNULL,
    ).stdout.strip()


def _repo(path: Path, files: dict[str, bytes], origin: str | None = None) -> str:
    for name, data in files.items():
        (path / name).parent.mkdir(parents=True, exist_ok=True)
        (path / name).write_bytes(data)
    _git("init", "--quiet", cwd=path)
    _git("add", "-A", cwd=path)
    _git("commit", "--quiet", "-m", "fixture", cwd=path)
    if origin:
        _git("remote", "add", "origin", origin, cwd=path)
    return _git("rev-parse", "HEAD", cwd=path)


class Lab:
    """`evidence="practice"` tests comparison logic; the scores are still invented."""

    def __init__(self, evidence: str = "practice", **behavior: dict[str, Any]) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="pp-", dir=DISK)).resolve()
        self.world = self.root / "world"
        (self.world / "calls").mkdir(parents=True)
        (self.world / "containers").mkdir()
        self.state = self.root / "state"
        self.set_behavior(**behavior)
        self.set_memory()
        for name, text in (("docker.py", FAKE_DOCKER), ("probe.py", FAKE_PROBE)):
            (self.world / name).write_text(text, encoding="utf-8")

        entry_files = {
            name: (REPO_ROOT / name).read_bytes().replace(b"\r\n", b"\n")
            for name in ("submission.yaml", "harness/agent.py", "harness/prompts/system_baseline.txt")
        }
        entry = _repo(self.root / "entry-src", entry_files)
        scorer = _repo(
            self.root / "ple-src",
            {
                "docs/rules.md": RULES.encode(), "eval/run.py": FAKE_RUN.encode(),
                "kit/__main__.py": FAKE_KIT.encode(), ".gitignore": b"runs/\n__pycache__/\n",
            },
            origin="https://github.com/google-research/ple.git",
        )
        instruction = "Invented fixture: size a pretend bracket for a pretend shelf in a pretend room."
        self.task = self.root / "input" / TASK
        self.task.mkdir(parents=True)
        (self.task / "instruction.md").write_text(instruction, encoding="utf-8")
        (self.task / "task.toml").write_text('[metadata]\ngrading = "checks"\n', encoding="utf-8")
        (self.task / "tests").mkdir()
        (self.task / "tests" / "grader.py").write_text("# invented grader\n", encoding="utf-8")
        checks = {f"check-{n}": n == 0 for n in range(8)}
        index = build_leakage_index(
            task_sources=[
                {"task_id": TASK, "is_holdout": False, "instruction_text": instruction},
                {"task_id": HOLDOUT, "is_holdout": True, "instruction_text": "Another invented text."},
            ]
        )
        self._write("index.json", index)
        for name in ("route.env", "adapter.env"):
            (self.root / name).write_text("INVENTED_KEY=none\n", encoding="utf-8")
        self.config = {
            "evidence": evidence,
            "authorization": "authorization.json",
            "state_dir": "state",
            "entry": {"repo": "entry-src", "revision": entry},
            "model": {"id": MODEL, "served_as": "gemini-4-neon", "reasoning_effort": "high"},
            "task": {"id": TASK, "grading": "checks", "score_weights": [0.4, 0, 0.6], "verifier_peak_mib": 650},
            "input": {
                "source": "invented/fixture", "revision": "r1", "path": f"input/{TASK}",
                "sha256": tree_sha256(self.task), "instruction": "instruction.md",
            },
            "leakage_index": {"path": "index.json", "sha256": sha256_file(self.root / "index.json")},
            "scorer": {
                "checkout": "ple-src", "revision": scorer, "launcher": [sys.executable],
                "env": {"FAKE_WORLD": str(self.world)},
                "result_glob": "official/runs/*/attempt*/jobs/dev/*/result.json",
                "served_models_pointer": "/agent_result/metadata/models",
                "score_map": {
                    "file": "verifier/grade.json", "items": "/designs", "checks": "/checks", "registered": None,
                    "gate": None, "objective": "/value", "naive_objective": "/plain",
                    "expected": {
                        "forfeits_fail_gate": "no_forfeits", "answers": "true-or-false", "saved_decimals": None,
                        "items": {"design-0": checks, "design-1": checks},
                        "source": {
                            "input_sha256": tree_sha256(self.task), "scorer_revision": scorer,
                            "files": {"tests/grader.py": sha256_file(self.task / "tests" / "grader.py")},
                        },
                    },
                },
            },
            "route": {"env_file": "route.env", "model_base_url": PROXY_URL},
            "repeats": 1,
            "limits": {
                "max_active": 2, "run_timeout_sec": 120, "batch_wall_sec": 600, "admission_wait_sec": 0,
                "lock_wait_sec": 60, "claim_grace_sec": 15, "poll_sec": 0.05,
            },
            "budget": {"meter": "invented-meter", "credits_per_attempt": 1},
            "resources": {
                "probe": [sys.executable, str(self.world / "probe.py")],
                "docker": [sys.executable, str(self.world / "docker.py")], "min_free_disk_mib": 1,
            },
        }
        self.authorization = {
            "decision": "approved", "approved_by": "fixture", "reference": "fixture-1",
            "expires_utc": "2999-01-01T00:00:00Z", "evidence": evidence,
            "entry_revision": entry, "scorer_revision": scorer,
            "input_source": "invented/fixture", "input_revision": "r1",
            "task_ids": [TASK], "models": {MODEL: PROXY_URL}, "max_repeats": 5, "max_active": 2,
            "max_attempts": 50, "max_credits": 50, "meter": "invented-meter",
            "gates": {g: "confirmed" for g in ("data-permission", "runtime-location", "model-access-budget")},
        }
        self.save()

    def allow_opus(self, address: str = ADAPTER_URL) -> None:
        """Sets up and approves Opus next to the default; the entry still names the default."""
        self.config["models"] = {
            OPUS: {"served_as": OPUS_SERVED, "env_file": "adapter.env", "model_base_url": address},
        }
        self.authorization["models"] = {MODEL: PROXY_URL, OPUS: address}
        self.save()

    def declare_in_entry(self, model_lines: str) -> None:
        """Pins an entry revision with these lines in place of its model line."""
        source = self.root / "entry-src"
        manifest = source / "submission.yaml"
        old, line = manifest.read_bytes(), f"model_api: {MODEL}\n".encode()
        assert old.count(line) == 1
        manifest.write_bytes(old.replace(line, model_lines.encode()))
        _git("commit", "--quiet", "-am", "other model", cwd=source)
        revision = _git("rev-parse", "HEAD", cwd=source)
        self.config["entry"]["revision"] = self.authorization["entry_revision"] = revision
        self.save()

    def drop_scoring_rule(self) -> None:
        """Pins an official revision that no longer documents how scores are made."""
        source = self.root / "ple-src"
        (source / "docs" / "rules.md").write_text("Scores are made in some other way.\n", encoding="utf-8")
        _git("commit", "--quiet", "-am", "other rule", cwd=source)
        revision = _git("rev-parse", "HEAD", cwd=source)
        self.config["scorer"]["revision"] = self.authorization["scorer_revision"] = revision
        self.expected["source"]["scorer_revision"] = revision
        self.save()

    @property
    def expected(self) -> dict[str, Any]:
        return self.config["scorer"]["score_map"]["expected"]

    def pin_input(self) -> None:
        """Approves the task folder as it is now, with a list made for exactly that."""
        self.config["input"]["sha256"] = self.expected["source"]["input_sha256"] = tree_sha256(self.task)

    def _write(self, name: str, value: Any) -> None:
        (self.root / name).write_text(json.dumps(value), encoding="utf-8")

    def save(self) -> None:
        self._write("config.json", self.config)
        self._write("authorization.json", self.authorization)

    def set_behavior(self, **behavior: dict[str, Any]) -> None:
        self._write("world/behavior.json", {k.replace("_", "-"): v for k, v in behavior.items()})

    def set_memory(self, **changes: float) -> None:
        self._write(
            "world/memory.json",
            {"host_avail_mib": 32000, "commit_limit_mib": 64000, "commit_used_mib": 8000,
             "docker_avail_mib": 32000, **changes},
        )

    def prompt(self, key: str, name: str | None = None) -> str:
        path = self.root / "prompts" / f"{name or key}.txt"
        path.parent.mkdir(exist_ok=True)
        path.write_text(f"You are a careful engineer. FIXTURE:{key}\n", encoding="utf-8")
        return str(path)

    def command(self, *prompts: str) -> list[str]:
        return [sys.executable, "-m", "tools.prompt_pipeline", *prompts, "--config", str(self.root / "config.json")]

    def run(self, *prompts: str, timeout: float = 300) -> subprocess.CompletedProcess[str]:
        """The real command, with no input available to it."""
        return subprocess.run(
            self.command(*prompts), cwd=REPO_ROOT, stdin=subprocess.DEVNULL,
            capture_output=True, text=True, timeout=timeout, check=False,
        )

    def audit(self) -> tuple[int, dict[str, Any]]:
        done = self.run("--audit")
        return done.returncode, json.loads(done.stdout)

    def start(self, *prompts: str) -> subprocess.Popen[bytes]:
        return subprocess.Popen(
            self.command(*prompts), cwd=REPO_ROOT, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )

    def calls(self, kind: str = "start") -> list[dict[str, Any]]:
        records = sorted((self.world / "calls").glob(f"*-{kind}-*.json"))
        return [json.loads(when_free(record.read_text)) for record in records]

    def keys(self) -> list[str]:
        return sorted(call["key"] for call in self.calls())

    def peak(self) -> int:
        """Most official runs that were ever going at once."""
        steps = [(c["at"], 1) for c in self.calls()] + [(c["at"], -1) for c in self.calls("end")]
        active = peak = 0
        for _, step in sorted(steps):
            active += step
            peak = max(peak, active)
        return peak

    def hold(self) -> None:
        (self.world / "hold").touch()

    def let_go(self) -> None:
        (self.world / "hold").unlink(missing_ok=True)

    def stopped(self) -> list[str]:
        log = self.world / "stopped.log"
        return log.read_text().split() if log.exists() else []

    def summary(self) -> dict[str, Any]:
        newest = max((self.state / "batches").glob("*/summary.json"), key=lambda p: p.stat().st_mtime_ns)
        return json.loads(newest.read_text(encoding="utf-8"))

    def events(self) -> list[dict[str, Any]]:
        ledger = self.state / "ledger.jsonl"
        lines = ledger.read_text(encoding="utf-8").splitlines() if ledger.exists() else []
        return [json.loads(line) for line in lines]

    def runner_pids(self) -> list[int]:
        return [int(p.read_text()) for p in (self.state / "runners").glob("*/pid")]

    def close(self) -> None:
        self.let_go()
        for _ in range(100):
            shutil.rmtree(self.root, onerror=_force)
            if not self.root.exists():
                return
            time.sleep(0.1)


def _force(func: Any, path: str, _: Any) -> None:
    try:
        os.chmod(path, 0o700)
        func(path)
    except OSError:
        pass


def wait_for(check: Any, seconds: float = 120) -> None:
    deadline = time.monotonic() + seconds
    while not check():
        if time.monotonic() > deadline:
            raise AssertionError("timed out waiting for the fixture")
        time.sleep(0.05)
