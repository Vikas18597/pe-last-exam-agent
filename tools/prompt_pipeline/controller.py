"""Plans, submits, tracks, settles and compares one batch."""

from __future__ import annotations

import json
import time
from collections import Counter
from pathlib import Path
from typing import Any, Sequence

from tools.garage._common import (
    GarageError,
    _pid_is_alive,
    canonical_sha256,
    sha256_file,
    utc_now_iso,
)

from . import PipelineError, contract, proof, resources
from .config import PRACTICE, Prompt, Settings
from .grade import HALTING, grade, trial_dirs
from .models import PROXIED, PROXY_VARIABLE
from .package import build_entry, clone_at
from .proof import COMPLETE, VERIFIED
from .store import Ledger, OsLock, create_exclusive, is_held, read_json, write_json
from .worker import TERM_GRACE_SEC, start_detached

ACTIVE = frozenset({"reserved", "accepted", "started", "uncertain"})
MAX_LAUNCHES = 2
# Marks one run without a baseline. Attempts without a mode, so all older ones, are paired.
CANDIDATE_ONLY = "candidate-only"
# Time past the run limit in which the worker stops the run and saves its exit.
STOP_ALLOWANCE_SEC = TERM_GRACE_SEC + 120


def _say(message: str) -> None:
    print(message, flush=True)


def _short(value: Any) -> str:
    return canonical_sha256(value)[:20]


class Controller:
    def __init__(
        self, settings: Settings, prompts: Sequence[Prompt], label: str = "", candidate_only: bool = False
    ) -> None:
        self.settings = settings
        self.mode = CANDIDATE_ONLY if candidate_only else None
        self.raw = settings.raw
        self.prompts = list(prompts)
        # A new label makes every attempt new: a deliberate repeat of a batch.
        self.label = label
        self.limits = self.raw["limits"]
        self.state = settings.state_dir
        self.identity = self._run_identity()
        self.contract = contract.build(self.raw)
        self.contract_sha256 = contract.digest(self.contract)
        self.batch = _short(
            {
                "prompts": [[p.name, p.sha256] for p in self.prompts],
                "repeats": self.raw["repeats"],
                "label": self.label,
                "run": self.identity,
                **({"mode": self.mode} if self.mode else {}),
            }
        )
        self.data = {p.sha256: p for p in [*self.prompts, settings.baseline]}
        self.stop_reason: str | None = None
        self.stop_reported = False
        self.waiting_since: float | None = None
        self.started = time.monotonic()
        self.ledger: Ledger

    # Planning

    def _run_identity(self) -> dict[str, Any]:
        """Everything that must be equal for two runs to be comparable."""
        raw = self.raw
        return {
            "evidence": raw["evidence"],
            "entry_revision": raw["entry"]["revision"],
            "model": raw["model"],
            "task": raw["task"],
            "input": {key: raw["input"][key] for key in ("source", "revision", "sha256")},
            "scorer": {key: raw["scorer"][key] for key in ("revision", "launcher", "env")},
            "model_base_url": raw["route"]["model_base_url"],
            "run_timeout_sec": self.limits["run_timeout_sec"],
        }

    def _attempt(self, arm: str, prompt: Prompt, **which: Any) -> dict[str, Any]:
        identity = {"arm": arm, "prompt_sha256": prompt.sha256, "run": self.identity, **which}
        return {"id": _short(identity), "arm": arm, "prompt_sha256": prompt.sha256, **which}

    def _plan(self) -> dict[str, Any]:
        """Lists every attempt. An attempt planned earlier keeps its first pairing."""
        if self.mode == CANDIDATE_ONLY:
            return self._plan_candidate_only()
        repeats = self.raw["repeats"]
        seen: dict[str, int] = {}
        rows = []
        for prompt in self.prompts:
            attempts = []
            for repeat in range(1, repeats + 1):
                # The same prompt listed twice is an intentional extra repeat.
                seen[prompt.sha256] = seen.get(prompt.sha256, 0) + 1
                attempt = self._attempt("candidate", prompt, label=self.label, ordinal=seen[prompt.sha256])
                known = self.ledger.attempts.get(attempt["id"])
                if known:
                    attempt["pair"] = known["pair"]
                else:
                    attempt["pair"] = self._attempt(
                        "baseline", self.settings.baseline, batch=self.batch, repeat=repeat
                    )["id"]
                attempts.append(attempt)
            rows.append({"name": prompt.name, "prompt_sha256": prompt.sha256, "attempts": attempts})

        baselines = {
            row["id"]: row
            for repeat in range(1, repeats + 1)
            for row in [self._attempt("baseline", self.settings.baseline, batch=self.batch, repeat=repeat)]
        }
        order: list[dict[str, Any]] = []
        for repeat in range(repeats):
            cell = [row["attempts"][repeat] for row in rows]
            pairs = list(dict.fromkeys(attempt["pair"] for attempt in cell))
            cell = [baselines.get(pair) or self._known(pair) for pair in pairs] + cell
            # Rotate so that no version always goes first.
            shift = repeat % len(cell)
            order += cell[shift:] + cell[:shift]
        return {"batch": self.batch, "prompts": rows, "order": list({a["id"]: a for a in order}.values())}

    def _plan_candidate_only(self) -> dict[str, Any]:
        """One attempt and no baseline. Its ID is the one a paired batch would give
        it, so neither mode can quietly run again what the other already ran."""
        [prompt] = self.prompts
        attempt = {**self._attempt("candidate", prompt, label=self.label, ordinal=1), "mode": self.mode}
        row = {"name": prompt.name, "prompt_sha256": prompt.sha256, "attempts": [attempt]}
        return {"batch": self.batch, "mode": self.mode, "prompts": [row], "order": [attempt]}

    def _candidate_only_problems(self) -> list[str]:
        """What asks for more than one run of one new prompt."""
        problems = []
        if len(self.prompts) != 1:
            problems.append(f"--candidate-only: takes exactly one prompt, {len(self.prompts)} given")
        if any(prompt.sha256 == self.settings.baseline.sha256 for prompt in self.prompts):
            problems.append("--candidate-only: the frozen prompt is the baseline, not a candidate")
        if self.raw["repeats"] != 1:
            problems.append(f"--candidate-only: makes one attempt, but config.repeats is {self.raw['repeats']}")
        if self.label:
            problems.append("--candidate-only: cannot be combined with --repeat-label")
        return problems

    def _mode_conflicts(self) -> list[str]:
        """Prompts whose attempt already exists in another mode, which it keeps for good."""
        listed = Counter(prompt.sha256 for prompt in self.prompts)
        advice = (
            "was already planned in a paired batch with these settings; use the command of that batch"
            if self.mode == CANDIDATE_ONLY else
            "already has its one --candidate-only attempt with these settings; add that flag to see it, "
            "or --repeat-label NAME to start a new paired batch"
        )
        problems = []
        for number, prompt in enumerate(self.prompts, start=1):
            for ordinal in range(1, listed[prompt.sha256] * self.raw["repeats"] + 1):
                attempt = self._attempt("candidate", prompt, label=self.label, ordinal=ordinal)
                known = self.ledger.attempts.get(attempt["id"])
                if known and known.get("mode") != self.mode:
                    problems.append(f"prompts: number {number} {advice}")
                    break
        return problems

    def _contract_conflicts(self) -> list[str]:
        """Why an attempt that was launched before cannot go on under this list."""
        bound = {a.get("contract_sha256") for a in self._mine() if a["launches"]}
        problems = []
        if None in bound:
            problems.append(
                "scorer.score_map.expected: a run of this batch was launched before lists were fixed at launch; "
                "it is never run again or certified afterwards, and its records stay as they are"
            )
        if bound - {None, self.contract_sha256}:
            problems.append(
                "scorer.score_map: not the one a run of this batch was launched with; put the original back"
            )
        return problems

    def _known(self, attempt_id: str) -> dict[str, Any]:
        row = self.ledger.attempts[attempt_id]
        return {key: row[key] for key in ("id", "arm", "prompt_sha256", "batch", "repeat") if key in row}

    def _mine(self) -> list[dict[str, Any]]:
        return [self.ledger.attempts[row["id"]] for row in self.plan["order"]]

    def _active(self) -> list[dict[str, Any]]:
        return [a for a in self.ledger.attempts.values() if a["state"] in ACTIVE]

    def _submission_blockers(self) -> list[str]:
        """Checks the whole remaining batch against the approval, across all batches."""
        auth = self.settings.authorization
        blockers = self.settings.submission_blockers()
        if self.settings.authorization_sha256 in self.ledger.denied_authorizations:
            blockers.append("authorization: access was denied earlier under this approval; it is not retried")
        pending = sum(a["state"] == "planned" for a in self._mine())
        used = [
            a["reserved_credits"]
            for a in self.ledger.attempts.values()
            if a.get("authorization") == auth["reference"] and a["state"] != "planned"
        ]
        if len(used) + pending > auth["max_attempts"]:
            blockers.append(
                f"authorization.max_attempts: {len(used)} used and {pending} needed, {auth['max_attempts']} approved"
            )
        needed = sum(used) + pending * self.raw["budget"]["credits_per_attempt"]
        if needed > auth["max_credits"] + 1e-9:
            blockers.append(
                f"authorization.max_credits: worst case is {needed:g}, {auth['max_credits']:g} approved"
            )
        return blockers

    # One attempt

    def _launch_dir(self, attempt: dict[str, Any]) -> Path:
        return self.state / "attempts" / attempt["id"] / str(attempt["launches"])

    def _request(self, attempt: dict[str, Any], launch: Path, commit: str) -> dict[str, Any]:
        raw, scorer = self.raw, self.raw["scorer"]
        entry = str(launch / "work" / "entry")
        task_folder = self.settings.path(raw["input"]["path"])
        command = [
            *scorer["launcher"], "eval/run.py", entry,
            "--tasks", raw["task"]["id"], "--trials", "1", "--attempts", "1",
            # Without this the runner would pick whichever download it finds newest.
            "--tasks-dir", str(task_folder.parent),
        ]
        env = {**scorer["env"], "HF_HUB_OFFLINE": "1", "GIT_TERMINAL_PROMPT": "0"}
        if raw["route"]["env_file"]:
            command += ["--env-file", str(self.settings.path(raw["route"]["env_file"]))]
        if raw["model"]["id"].startswith(PROXIED):
            env[PROXY_VARIABLE] = raw["route"]["model_base_url"]
        else:
            command += ["--model-base-url", raw["route"]["model_base_url"]]
        return {
            "attempt": attempt["id"],
            "command": command,
            "artifact_check": [*scorer["launcher"], "-m", "kit", "artifacts", entry],
            "cwd": str(launch / "work" / "official"),
            "env": env,
            "timeout_sec": self.limits["run_timeout_sec"],
            "package_commit": commit,
            "scorer_revision": scorer["revision"],
            "run_identity": self.identity,
            "contract_sha256": self.contract_sha256,
            "grading": {
                "task": raw["task"]["id"],
                "served_as": raw["model"]["served_as"],
                "served_models_pointer": scorer["served_models_pointer"],
                "result_glob": scorer["result_glob"],
                "input_path": str(task_folder),
                "input_sha256": raw["input"]["sha256"],
            },
        }

    def _launch(self, attempt: dict[str, Any]) -> None:
        self.ledger.append(
            "reserved",
            attempt=attempt["id"],
            launch=attempt["launches"] + 1,
            authorization=self.settings.authorization["reference"],
            authorization_sha256=self.settings.authorization_sha256,
            credits=self.raw["budget"]["credits_per_attempt"],
            contract_sha256=self.contract_sha256,
        )
        launch = self._launch_dir(attempt)
        (launch / "raw").mkdir(parents=True)
        try:
            clone_at(
                self.settings.path(self.raw["scorer"]["checkout"]),
                self.raw["scorer"]["revision"],
                launch / "work" / "official",
            )
            commit = build_entry(
                self.settings.path(self.raw["entry"]["repo"]),
                self.raw["entry"]["revision"],
                launch / "work" / "entry",
                self.settings.baseline,
                self.data[attempt["prompt_sha256"]],
                self.raw["model"]["id"],
                self.raw["route"]["model_base_url"],
            )
        except (OSError, PipelineError):
            self._finish(attempt, "package_failed")
            return
        write_json(launch / "request.json", self._request(attempt, launch, commit))
        worker = start_detached("tools.prompt_pipeline.worker", launch)
        self.ledger.append("accepted", attempt=attempt["id"], worker_pid=worker.pid)

    def _advance(self, attempt: dict[str, Any]) -> None:
        """Moves one unsettled attempt as far as its own files prove."""
        launch = self._launch_dir(attempt)
        if not (launch / "claim.json").exists():
            self._advance_unclaimed(attempt, launch)
            return
        # Check liveness between the claim and the later files. A worker holds
        # its lock before it claims, and saves its exit before it lets go.
        alive = is_held(launch / "alive.lock")
        try:
            claim = read_json(launch / "claim.json") or {}
        except GarageError:  # half-written, which still proves the launch was taken
            claim = {}
        if claim.get("by") == "controller":
            self._void(attempt)
            return
        if attempt["state"] == "reserved" and "pid" in claim:
            self.ledger.append("accepted", attempt=attempt["id"], worker_pid=claim["pid"])
        job = read_json(launch / "job.json")
        if job and "job_id" not in attempt:
            self.ledger.append("started", attempt=attempt["id"], job_id=job["job_id"], started_at=job["started_at"])
            _say(f"started   {self._label(attempt)} job {job['job_id']}")
        finish = read_json(launch / "exit.json")
        if finish:
            self._settle(attempt, finish)
        elif alive:
            return
        elif (read_json(launch / "resolved.json") or {}).get("stopped") is True:
            self._finish(attempt, "lost")
        elif not job:
            self._uncertain(attempt, "the worker died while starting the run")
        elif not _pid_is_alive(job["pid"]):
            # Its own children or containers may still be working.
            self._uncertain(attempt, "the run ended without a saved exit")
        elif time.time() > (launch / "job.json").stat().st_mtime + self._request_timeout(launch) + STOP_ALLOWANCE_SEC:
            self._uncertain(attempt, "the run lost its worker and outlived its time limit")

    def _settle(self, attempt: dict[str, Any], finish: dict[str, Any]) -> None:
        launch = self._launch_dir(attempt)
        request = read_json(launch / "request.json") or {}
        binding = {
            **{key: attempt.get(key) for key in ("id", "launches", "arm", "prompt_sha256", "job_id")},
            "package_commit": request["package_commit"],
            "run_identity": request["run_identity"],
            "contract_sha256": request.get("contract_sha256"),
        }
        verdict = grade(self.state, launch, binding, request, finish)
        self._finish(attempt, verdict.pop("outcome"), **verdict, ended_at=finish["ended_at"], exit_code=finish["rc"])

    def _recheck(self) -> None:
        """Proves finished runs again from their kept files. Never starts one."""
        for attempt in self._mine():
            if attempt["state"] != "finished" or attempt["outcome"] != COMPLETE or not attempt["contract_sha256"]:
                continue
            evidence = self._evidence(attempt)
            if evidence is None:
                continue
            new = proof.check(self.state, evidence, attempt["contract_sha256"])
            launch = self._launch_dir(attempt)
            if new.get("reason") == "evidence_not_saved" and (launch / "work").is_dir():
                self._settle(attempt, read_json(launch / "exit.json"))
            elif new != attempt["score_check"]:
                self.ledger.append("rechecked", attempt=attempt["id"], score_check=new)
                _say(f"rechecked {self._label(attempt)} {self._verdict(new)}")

    @staticmethod
    def _verdict(check: dict[str, Any]) -> str:
        if check["status"] == VERIFIED:
            return "score verified"
        return f"score not verified: {check['reason']}; {check['next_step']}"

    def _request_timeout(self, launch: Path) -> int:
        return (read_json(launch / "request.json") or {})["timeout_sec"]

    def _advance_unclaimed(self, attempt: dict[str, Any], launch: Path) -> None:
        launch.mkdir(parents=True, exist_ok=True)
        request = launch / "request.json"
        waited = time.time() - request.stat().st_mtime if request.exists() else float("inf")
        if waited < self.limits["claim_grace_sec"]:
            return
        # Taking the claim ourselves is what makes a second launch safe: the
        # first worker, if it ever wakes up, cannot start any more.
        if create_exclusive(launch / "claim.json", json.dumps({"by": "controller", "at": utc_now_iso()}).encode()):
            self._void(attempt)

    def _void(self, attempt: dict[str, Any]) -> None:
        # Asked of the attempt, because any batch may be the one that settles it.
        if attempt.get("mode") == CANDIDATE_ONLY:
            self._finish(attempt, "never_started")
            return
        self.ledger.append("launch_voided", attempt=attempt["id"], launch=attempt["launches"])
        if attempt["launches"] >= MAX_LAUNCHES:
            self._finish(attempt, "never_started")

    def _uncertain(self, attempt: dict[str, Any], reason: str) -> None:
        if attempt["state"] != "uncertain":
            self.ledger.append("uncertain", attempt=attempt["id"], reason=reason)
            _say(f"uncertain {self._label(attempt)}: {reason}; it will not be resubmitted")

    def _finish(self, attempt: dict[str, Any], outcome: str, **details: Any) -> None:
        request = read_json(self._launch_dir(attempt) / "request.json") or {}
        identity = request.get("run_identity")
        # An attempt ID covers the run identity, so ours holds for our own plan
        # only. A run of another batch that saved no request stays unattributed.
        if identity is None and any(row["id"] == attempt["id"] for row in self.plan["order"]):
            identity = self.identity
        evidence = {
            **{k: attempt.get(k) for k in (
                "id", "arm", "prompt_sha256", "batch", "ordinal", "repeat", "pair",
                "launches", "job_id", "accepted_at", "started_at", "contract_sha256",
            )},
            **({"mode": attempt["mode"]} if "mode" in attempt else {}),
            "evidence_class": identity["evidence"] if identity else None,
            "run_identity_sha256": canonical_sha256(identity) if identity else None,
            "package_commit": request.get("package_commit"),
            "outcome": outcome,
            **details,
        }
        try:
            digest = write_json(self.state / "evidence" / f"{attempt['id']}.json", evidence)
            check = proof.check(self.state, evidence, attempt.get("contract_sha256"))
            self.ledger.append(
                "finished", attempt=attempt["id"], outcome=outcome, evidence_sha256=digest, score_check=check
            )
        finally:
            # The run is over either way, so a full disk must not leave it holding containers.
            self._release([attempt])
        _say(f"finished  {self._label(attempt)} run {outcome}; {self._verdict(check)}")

    def _trials(self, attempt: dict[str, Any]) -> list[str]:
        root = self.state / "attempts" / attempt["id"]
        return [
            trial.name
            for launch in range(1, attempt["launches"] + 1)
            for trial in trial_dirs(root / str(launch) / "work", self.raw["scorer"]["result_glob"])
        ]

    def _release(self, attempts: Sequence[dict[str, Any]]) -> None:
        """Stops leftover containers that belong to finished runs, and nothing else."""
        trials = {a["id"]: self._trials(a) for a in attempts}
        if not any(trials.values()):
            return
        docker = self.raw["resources"]["docker"]
        try:
            names = resources.containers(docker)
        except PipelineError:
            return
        for attempt_id, mine in trials.items():
            stopped = [name for name in resources.owned(names, mine) if resources.stop(docker, name)]
            if stopped:
                self.ledger.append("released", attempt=attempt_id, containers=stopped)

    def _label(self, attempt: dict[str, Any]) -> str:
        if attempt["arm"] == "baseline":
            return f"baseline#{attempt['repeat']}"
        listed = [row["prompt_sha256"] for row in self.plan["prompts"]]
        prompt = attempt["prompt_sha256"]
        return f"prompt {f'{listed.index(prompt) + 1:02d}' if prompt in listed else prompt[:12]}#{attempt['ordinal']}"

    # The batch

    def _solver_fell_short(self, attempt: dict[str, Any]) -> bool:
        evidence = self._evidence(attempt) or {}
        return evidence.get("solver_failed") is True or evidence.get("artifacts_accepted") is False

    def _why_stop(self) -> str | None:
        finished = [a for a in self._mine() if a["state"] == "finished"]
        halting = sorted(HALTING.intersection(a["outcome"] for a in finished))
        checks = [a["score_check"] or {} for a in finished]
        reasons = {check.get("reason") for check in checks}
        halting += sorted(proof.HALTING & reasons)
        if not any(check.get("status") == VERIFIED for check in checks):
            halting += sorted(proof.UNREADABLE.intersection(
                a["score_check"]["reason"] for a in finished if a["score_check"] and not self._solver_fell_short(a)
            ))
        if halting:
            return halting[0]
        if self.settings.authorization_sha256 in self.ledger.denied_authorizations:
            return "access_denied"
        blockers = self.settings.submission_blockers()
        if blockers:
            return "; ".join(blockers)
        if time.monotonic() - self.started > self.limits["batch_wall_sec"]:
            return "batch_wall_time"
        return None

    def _submit_next(self) -> None:
        pending = [a for a in self._mine() if a["state"] == "planned"]
        if not pending or self.stop_reason:
            return
        self.stop_reason = self._why_stop()
        if self.stop_reason:
            return
        active = self._active()
        if len(active) >= self.limits["max_active"]:
            if all(a["state"] == "uncertain" for a in active):
                self.stop_reason = "uncertain_runs_hold_capacity"
            return
        blocked = resources.admission(
            self.raw["resources"],
            self.raw["task"]["verifier_peak_mib"],
            [(self._peak(a), lambda a=a: self._trials(a)) for a in active],
        )
        if blocked is None:
            self.waiting_since = None
            self.stop_reason = self.settings.launch_blocker() or contract.keep(self.state, self.contract)
            if not self.stop_reason:
                self._launch(pending[0])
            return
        if any(a["state"] != "uncertain" for a in active):
            # Our own runs hold the room and will give it back. Each has its own
            # time limit, so this is not the outside wait that is limited below.
            self.waiting_since = None
            return
        now = time.monotonic()
        self.waiting_since = self.waiting_since or now
        if now - self.waiting_since >= self.limits["admission_wait_sec"]:
            self.stop_reason = f"admission_{blocked}"

    def _peak(self, attempt: dict[str, Any]) -> int:
        request = read_json(self._launch_dir(attempt) / "request.json")
        task = request["run_identity"]["task"] if request else self.raw["task"]
        return task["verifier_peak_mib"]

    def _loop(self) -> None:
        while True:
            for attempt in self._active():
                self._advance(attempt)
            self._submit_next()
            if self.stop_reason and not self.stop_reported:
                self.stop_reported = True
                _say(f"stopped   new submissions: {self.stop_reason}; started runs are still settled")
            mine = self._mine()
            running = any(a["state"] in ACTIVE - {"uncertain"} for a in mine)
            pending = any(a["state"] == "planned" for a in mine)
            if not running and (self.stop_reason or not pending):
                return
            time.sleep(self.limits["poll_sec"])

    def run(self) -> tuple[int, dict[str, Any] | list[str]]:
        """Returns the exit code with the summary, or with the reasons nothing ran."""
        if self.mode == CANDIDATE_ONLY:
            problems = self._candidate_only_problems()
            if problems:
                return 2, problems
        lock = OsLock(self.state / "controller.lock")
        if not lock.acquire(self.limits["lock_wait_sec"]):
            return 2, ["state_dir: another batch runner is still using this state directory"]
        try:
            self.ledger = Ledger(self.state / "ledger.jsonl")
            conflicts = self._mode_conflicts()
            if conflicts:
                return 2, conflicts
            self.plan = self._plan()
            new = [a for a in self.plan["order"] if a["id"] not in self.ledger.attempts]
            if self.batch not in self.ledger.batches:
                # Check before recording, so a refused batch leaves no trace.
                self._fold_plan(new)
            pending = any(a["state"] == "planned" for a in self._mine())
            unsettled = any(a["state"] in ACTIVE for a in self._mine())
            conflicts = self._contract_conflicts()
            if conflicts:
                if not unsettled or self.batch not in self.ledger.batches:
                    return 2, conflicts
                # A started run is still settled, under the list it was launched with.
                self.stop_reason = "; ".join(conflicts)
            self._recheck()
            if pending and not self.stop_reason:
                blockers = self._submission_blockers()
                if blockers and not unsettled:
                    return 2, blockers
                if blockers:
                    self.stop_reason = "; ".join(blockers)
            if self.batch not in self.ledger.batches:
                self.ledger.append("batch_planned", batch=self.batch, attempts=new)
                write_json(self.state / "batches" / self.batch / "plan.json", self.plan)
            what = "1 attempt without baseline" if self.mode else f"{len(self.plan['order'])} attempts with baseline"
            _say(
                f"batch {self.batch}: {len(self.prompts)} prompt(s), {what}, "
                f"all on {self.raw['model']['id']}, at most {self.limits['max_active']} at a time"
            )
            self._loop()
            self._release([a for a in self._mine() if a["state"] == "finished"])
            summary = self._summary()
            write_json(self.summary_path, summary)
            return (0 if summary["status"] == "complete" else 1), summary
        finally:
            lock.release()

    def _fold_plan(self, new: list[dict[str, Any]]) -> None:
        for row in new:
            self.ledger.attempts[row["id"]] = {**row, "batch": self.batch, "launches": 0, "state": "planned"}

    @property
    def summary_path(self) -> Path:
        return self.state / "batches" / self.batch / "summary.json"

    # Outcomes

    def _evidence(self, attempt: dict[str, Any]) -> dict[str, Any] | None:
        path = self.state / "evidence" / f"{attempt['id']}.json"
        if attempt["state"] != "finished" or not path.exists() or sha256_file(path) != attempt["evidence_sha256"]:
            return None
        return read_json(path)

    def _score_check(self, attempt: dict[str, Any]) -> dict[str, Any]:
        """The latest check, which counts only while its evidence is unchanged."""
        if attempt["state"] != "finished":
            return proof.unverified("run_not_complete")
        if self._evidence(attempt) is None:
            return proof.unverified("evidence_changed")
        if attempt["outcome"] == COMPLETE and not attempt.get("contract_sha256"):
            return proof.never_bound(attempt["score_check"])
        return attempt["score_check"] or proof.unverified("evidence_not_saved")

    def _repeated(self) -> set[str]:
        """Attempts that point at an official result some other attempt also uses."""
        users: dict[str, set[str]] = {}
        for attempt in self.ledger.attempts.values():
            evidence = self._evidence(attempt)
            if evidence and evidence["outcome"] == COMPLETE:
                for key in (evidence["official_trial_id"], evidence.get("official_result_sha256")):
                    if key:
                        users.setdefault(key, set()).add(attempt["id"])
        return {attempt for group in users.values() if len(group) > 1 for attempt in group}

    def _compare(self, attempts: list[dict[str, Any]], repeated: set[str], whole: bool) -> dict[str, Any]:
        if self.mode == CANDIDATE_ONLY:
            return {"status": "withheld", "reasons": ["no_baseline"]}
        reasons = set() if whole else {"batch_incomplete"}
        if self.raw["evidence"] != PRACTICE:
            reasons.add("simulated_evidence")
        deltas = []
        for attempt in attempts:
            pair = self.ledger.attempts[attempt["pair"]]
            for side, run in (("candidate", attempt), ("baseline", pair)):
                report = self._report(run)
                if report["outcome"] != COMPLETE:
                    reasons.add(f"{side}_not_complete")
                elif report["score_check"]["status"] != VERIFIED:
                    reasons.add(f"{side}_score_unverified")
            if {attempt["id"], pair["id"]} & repeated:
                reasons.add("repeated_official_result")
            ours, base = self._evidence(attempt), self._evidence(pair)
            if ours and base and ours["run_identity_sha256"] != base["run_identity_sha256"]:
                reasons.add("unmatched_settings")
            if not reasons:
                deltas.append(self._score_check(attempt)["score"] - self._score_check(pair)["score"])
        if reasons:
            return {"status": "withheld", "reasons": sorted(reasons)}
        return {"status": "compared", "matched_pairs": len(deltas), "mean_delta": sum(deltas) / len(deltas)}

    def _report(self, attempt: dict[str, Any]) -> dict[str, Any]:
        evidence = self._evidence(attempt)
        state = attempt["state"]
        outcome = attempt["outcome"] if state == "finished" else {"planned": "not_submitted"}.get(state, state)
        if state == "finished" and evidence is None:
            outcome = "evidence_changed"
        check = self._score_check(attempt)
        report = {
            "attempt": attempt["id"],
            "job_id": attempt.get("job_id"),
            "outcome": outcome,
            "score": check.get("score"),
            "score_check": {
                key: check[key]
                for key in ("status", "reason", "next_step", "unexplained_values", "reconstructed_earlier")
                if key in check
            },
            "released_containers": attempt.get("released", []),
        }
        if evidence and outcome == COMPLETE:
            report.update({key: evidence[key] for key in ("solver_failed", "artifacts_accepted") if key in evidence})
        if evidence and outcome == COMPLETE and check["status"] != VERIFIED:
            # What the grader said is not what was proven. The number stays in state/evidence.
            report["official_reward_recorded"] = evidence.get("reported_reward") is not None
        return report

    def _proven(self, attempt: dict[str, Any]) -> bool:
        return self._report(attempt)["outcome"] == COMPLETE and self._score_check(attempt)["status"] == VERIFIED

    def _group(self, attempts: list[dict[str, Any]]) -> dict[str, Any]:
        reports = [self._report(attempt) for attempt in attempts]
        proven = all(self._proven(attempt) for attempt in attempts)
        return {
            "status": "complete" if proven else "incomplete",
            "attempts": reports,
            "mean_score": sum(r["score"] for r in reports) / len(reports) if proven else None,
        }

    def _summary(self) -> dict[str, Any]:
        repeated = self._repeated()
        whole = all(self._proven(a) and a["id"] not in repeated for a in self._mine())
        rows = []
        for row in self.plan["prompts"]:
            attempts = [self.ledger.attempts[a["id"]] for a in row["attempts"]]
            rows.append(
                {
                    "name": row["name"],
                    "prompt_sha256": row["prompt_sha256"],
                    **self._group(attempts),
                    "comparison": self._compare(attempts, repeated, whole),
                }
            )
        mine = self._mine()
        baseline = None if self.mode else self._group([a for a in mine if a["arm"] == "baseline"])
        reports = [self._report(attempt) for attempt in mine]
        outcomes = Counter(report["outcome"] for report in reports)
        checks = Counter(r["score_check"].get("reason", VERIFIED) for r in reports)
        deltas = [r["comparison"]["mean_delta"] for r in rows if r["comparison"]["status"] == "compared"]
        return {
            "batch": self.batch,
            "status": "complete" if whole else "incomplete",
            "evidence_class": self.raw["evidence"],
            "label": self.label,
            **({"mode": self.mode} if self.mode else {}),
            "use": "practice only: not an official dev or leaderboard score, and one run without a baseline "
            "shows no gain or loss and promotes nothing"
            if self.mode else
            "practice only: not an official dev or leaderboard score, and no prompt here is a winner "
            "to promote; picking the best of several needs fresh confirmation runs",
            "stop_reason": self.stop_reason,
            "task": self.raw["task"]["id"],
            "model": self.raw["model"]["id"],
            "prompts": rows,
            "baseline": baseline,
            "totals": {
                "prompts": len(rows),
                "prompts_complete": sum(r["status"] == "complete" for r in rows),
                "attempts": len(mine),
                "attempt_outcomes": dict(sorted(outcomes.items())),
                "runs_completed": outcomes[COMPLETE],
                "scores_verified": checks[VERIFIED],
                "score_checks": dict(sorted(checks.items())),
                "prompts_compared": len(deltas),
                "better": sum(d > 1e-9 for d in deltas),
                "same": sum(abs(d) <= 1e-9 for d in deltas),
                "worse": sum(d < -1e-9 for d in deltas),
            },
        }


def aggregate(summary: dict[str, Any]) -> dict[str, Any]:
    """The part of a summary that may leave the private state folder.

    Prompts are named by position, and a score appears only as a verified mean.
    """
    def group(row: dict[str, Any]) -> dict[str, Any]:
        return {"status": row["status"], "mean_score": row["mean_score"]}

    reasons = [reason for reason in summary["totals"]["score_checks"] if reason != VERIFIED]
    return {
        **{key: summary[key] for key in (
            "batch", "status", "evidence_class", "mode", "use", "stop_reason", "model",
        ) if key in summary},
        "prompts": [
            {
                "position": position, "prompt_sha256": row["prompt_sha256"], **group(row),
                "comparison": row["comparison"],
            }
            for position, row in enumerate(summary["prompts"], start=1)
        ],
        "baseline": summary["baseline"] and group(summary["baseline"]),
        "totals": summary["totals"],
        "next_steps": {reason: proof.NEXT_STEP[reason] for reason in reasons},
    }
