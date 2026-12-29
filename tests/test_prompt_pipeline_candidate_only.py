"""`--candidate-only`: one prompt, one run, no baseline. All data is invented."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tests.prompt_pipeline_support import OPUS, OPUS_SERVED, REPO_ROOT, Lab, wait_for
from tools.prompt_pipeline import controller
from tools.prompt_pipeline.config import load_prompts, load_settings

FLAG = "--candidate-only"
# A worker that takes its launch and dies at the moment it starts the run.
DYING_WORKER = (
    "import os, pathlib, sys; from tools.prompt_pipeline import worker; "
    "worker.subprocess.Popen = lambda *a, **k: os._exit(9); worker.main(pathlib.Path(sys.argv[1]))"
)


class Crash(BaseException):
    """Ends the runner like a kill does: no code of ours handles it."""


class CandidateOnlyTest(unittest.TestCase):
    def lab(self, **behavior: dict) -> Lab:
        """A lab whose approval covers one run and not two."""
        lab = Lab(**behavior)
        self.addCleanup(lab.close)
        lab.authorization["max_attempts"] = lab.authorization["max_credits"] = 1
        lab.save()
        return lab

    def approve(self, lab: Lab, runs: int) -> None:
        lab.authorization["max_attempts"] = lab.authorization["max_credits"] = runs
        lab.save()

    def ok(self, done: subprocess.CompletedProcess[str]) -> None:
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    def outcome(self, lab: Lab) -> str:
        return lab.summary()["prompts"][0]["attempts"][0]["outcome"]

    def submissions(self, lab: Lab) -> int:
        return sum(event["event"] == "reserved" for event in lab.events())

    def evidence(self, lab: Lab, prompt: str) -> dict:
        """The saved evidence of the only attempt of this prompt."""
        [wanted] = load_prompts([prompt], None, [])
        saved = [json.loads(path.read_text(encoding="utf-8")) for path in (lab.state / "evidence").glob("*.json")]
        [found] = [evidence for evidence in saved if evidence["prompt_sha256"] == wanted.sha256]
        return found

    def in_process(
        self, lab: Lab, prompt: str, stand_in: object, step: str = "start_detached", candidate_only: bool = True
    ) -> None:
        """Runs the batch here, with `stand_in` in place of one step of the launch."""
        problems: list[str] = []
        settings = load_settings(lab.root / "config.json", problems)
        prompts = load_prompts([prompt], settings.linter, problems)
        self.assertEqual(problems, [])
        with mock.patch.object(controller, step, stand_in):
            controller.Controller(settings, prompts, candidate_only=candidate_only).run()

    # One run, and what it may claim

    def test_one_approved_run_is_one_job_with_a_proven_score_and_no_comparison(self) -> None:
        lab = self.lab(good={"score": 0.75})
        prompt = lab.prompt("good")

        paired = lab.run(prompt)
        self.assertEqual(paired.returncode, 2)
        self.assertIn("2 needed, 1 approved", paired.stdout)
        self.assertEqual(lab.calls(), [])

        self.ok(lab.run(prompt, FLAG))
        self.assertEqual(lab.keys(), ["good"])
        summary = lab.summary()
        self.assertEqual((summary["status"], summary["mode"]), ("complete", "candidate-only"))
        self.assertIsNone(summary["baseline"])
        self.assertEqual(summary["prompts"][0]["mean_score"], 0.75)
        self.assertEqual(summary["prompts"][0]["comparison"], {"status": "withheld", "reasons": ["no_baseline"]})
        totals = summary["totals"]
        self.assertEqual((totals["attempts"], totals["scores_verified"], totals["prompts_compared"]), (1, 1, 0))
        self.assertEqual((totals["better"], totals["same"], totals["worse"]), (0, 0, 0))

        attempt = summary["prompts"][0]["attempts"][0]["attempt"]
        evidence = json.loads((lab.state / "evidence" / f"{attempt}.json").read_text(encoding="utf-8"))
        self.assertEqual((evidence["mode"], evidence["arm"], evidence["pair"]), ("candidate-only", "candidate", None))

    def test_restart_and_audit_start_nothing(self) -> None:
        lab = self.lab(good={"score": 0.75})
        prompt = lab.prompt("good")
        self.ok(lab.run(prompt, FLAG))
        first = lab.summary()
        self.ok(lab.run(prompt, FLAG))
        self.assertEqual(lab.summary(), first)
        self.ok(lab.run(lab.prompt("good", "renamed"), FLAG))
        self.assertEqual(
            lab.summary()["prompts"][0]["attempts"][0]["attempt"], first["prompts"][0]["attempts"][0]["attempt"]
        )
        code, report = lab.audit()
        self.assertEqual((code, report["finished"], report["scores_verified"], report["not_finished"]), (0, 1, 1, 0))
        self.assertEqual((report["attempts"][0]["model"], report["attempts"][0]["arm"]), ("gemini-4-neon", "candidate"))
        self.assertEqual((len(lab.calls()), self.submissions(lab)), (1, 1))

    def test_only_the_chosen_model_can_give_the_score(self) -> None:
        for served, code, outcome, score in (
            (OPUS_SERVED, 0, "complete", 0.75), ("gemini-4-neon", 1, "model_mismatch", None),
        ):
            with self.subTest(served):
                lab = self.lab(good={"score": 0.75, "served": served})
                lab.allow_opus()
                self.assertEqual(lab.run(lab.prompt("good"), FLAG, "--model", OPUS).returncode, code)
                self.assertEqual([call["model_api"] for call in lab.calls()], [OPUS])
                self.assertEqual(self.outcome(lab), outcome)
                self.assertEqual(lab.summary()["prompts"][0]["mean_score"], score)

    # Refusals

    def test_anything_beyond_one_new_prompt_once_is_refused(self) -> None:
        lab = self.lab()
        a, b = lab.prompt("a"), lab.prompt("b")
        frozen = lab.root / "frozen.txt"
        frozen.write_bytes((lab.root / "entry-src/harness/prompts/system_baseline.txt").read_bytes())
        leaking = lab.root / "leaking.txt"
        leaking.write_bytes((lab.task / "instruction.md").read_bytes())
        for arguments, why in (
            ([a, b], "takes exactly one prompt, 2 given"),
            ([a, a], "takes exactly one prompt, 2 given"),
            ([str(frozen)], "the frozen prompt is the baseline"),
            ([str(leaking)], "prompts"),
            ([a, "--repeat-label", "again"], "cannot be combined"),
            (["--audit"], "cannot be combined"),
            (["--digest", a], "cannot be combined"),
        ):
            with self.subTest(arguments=arguments):
                done = lab.run(*arguments, FLAG)
                self.assertEqual(done.returncode, 2)
                self.assertIn(why, done.stdout + done.stderr)
        lab.config["repeats"] = 2
        lab.save()
        done = lab.run(a, FLAG)
        self.assertEqual(done.returncode, 2)
        self.assertIn("config.repeats is 2", done.stdout)
        self.assertEqual(lab.calls(), [])
        self.assertFalse((lab.state / "ledger.jsonl").exists())

    def test_the_approval_and_budget_still_decide(self) -> None:
        for key, value, why in (
            ("decision", "pending", "authorization.decision"),
            ("expires_utc", "2020-01-01T00:00:00Z", "authorization.expires_utc"),
            ("models", {OPUS: "https://adapter.invalid/v1"}, "authorization.models"),
            ("task_ids", ["another-invented-task"], "authorization.task_ids"),
            ("max_credits", 0.5, "authorization.max_credits"),
        ):
            with self.subTest(key):
                lab = self.lab()
                lab.authorization[key] = value
                lab.save()
                done = lab.run(lab.prompt("a"), FLAG)
                self.assertEqual(done.returncode, 2)
                self.assertIn(why, done.stdout)
                self.assertEqual(lab.calls(), [])

        lab = self.lab()
        self.ok(lab.run(lab.prompt("a"), FLAG))
        done = lab.run(lab.prompt("b"), FLAG)
        self.assertEqual(done.returncode, 2)
        self.assertIn("1 used and 1 needed, 1 approved", done.stdout)
        self.assertEqual(lab.keys(), ["a"])

    def test_admission_still_decides(self) -> None:
        lab = self.lab()
        lab.set_memory(host_avail_mib=10)
        self.assertEqual(lab.run(lab.prompt("a"), FLAG).returncode, 1)
        self.assertTrue(lab.summary()["stop_reason"].startswith("admission_"))
        self.assertEqual((lab.calls(), self.submissions(lab)), ([], 0))

    # The two modes in one state folder

    def test_a_paired_batch_never_takes_over_a_candidate_only_run(self) -> None:
        lab = self.lab(a={"score": 0.75})
        a, b = lab.prompt("a"), lab.prompt("b")
        self.ok(lab.run(a, FLAG))
        self.approve(lab, 50)
        before = lab.events()
        done = lab.run(a, b)
        self.assertEqual(done.returncode, 2)
        self.assertIn("already has its one --candidate-only attempt", done.stdout)
        self.assertEqual((lab.keys(), lab.events()), (["a"], before))

        self.ok(lab.run(a, "--repeat-label", "paired"))
        self.assertEqual(lab.keys(), ["a", "a", "baseline"])
        self.assertEqual(
            lab.summary()["prompts"][0]["comparison"], {"status": "compared", "matched_pairs": 1, "mean_delta": 0.25}
        )

    def test_a_paired_attempt_never_becomes_candidate_only(self) -> None:
        lab = self.lab(a={"score": 0.75})
        self.approve(lab, 50)
        a = lab.prompt("a")
        self.ok(lab.run(a))
        first, before = lab.summary(), lab.events()
        self.assertFalse(any("mode" in attempt for attempt in before[0]["attempts"]))
        self.assertNotIn("mode", first)
        done = lab.run(a, FLAG)
        self.assertEqual(done.returncode, 2)
        self.assertIn("was already planned in a paired batch", done.stdout)
        self.assertEqual(lab.events(), before)
        self.ok(lab.run(a))
        self.assertEqual((lab.summary(), lab.keys()), (first, ["a", "baseline"]))

    # Restart after an interruption

    def test_a_killed_background_runner_is_replaced_without_a_second_job(self) -> None:
        lab = self.lab(a={"hold": True})
        lab.hold()
        prompt = lab.prompt("a")
        front = lab.start(prompt, FLAG)
        wait_for(lambda: any(event["event"] == "started" for event in lab.events()))
        os.kill(lab.runner_pids()[0], signal.SIGTERM if os.name == "nt" else signal.SIGKILL)
        front.wait(300)
        self.assertEqual(list(lab.state.glob("batches/*/summary.json")), [])
        lab.let_go()
        self.ok(lab.run(prompt, FLAG))
        self.assertEqual((lab.keys(), self.submissions(lab), self.outcome(lab)), (["a"], 1, "complete"))

    def test_an_interrupted_submission_is_never_submitted_again(self) -> None:
        real = controller.start_detached

        def before(*_: object) -> None:
            raise Crash

        def during(_: str, launch: Path) -> None:
            subprocess.run([sys.executable, "-c", DYING_WORKER, str(launch)], cwd=REPO_ROOT, check=False)
            raise Crash

        def after(module: str, launch: Path) -> None:
            real(module, launch)
            raise Crash

        for start, code, outcome, jobs in (
            (before, 1, "never_started", []), (during, 1, "uncertain", []), (after, 0, "complete", ["a"]),
        ):
            with self.subTest(start.__name__):
                lab = self.lab()
                prompt = lab.prompt("a")
                with self.assertRaises(Crash):
                    self.in_process(lab, prompt, start)
                for _ in range(2):
                    done = lab.run(prompt, FLAG)
                    self.assertEqual(done.returncode, code, done.stdout + done.stderr)
                    self.assertEqual((self.outcome(lab), lab.keys(), self.submissions(lab)), (outcome, jobs, 1))

    def test_a_worker_that_never_wakes_up_is_not_replaced(self) -> None:
        lab = self.lab()
        lab.config["limits"]["claim_grace_sec"] = 1
        lab.save()
        start = mock.Mock(return_value=SimpleNamespace(pid=os.getpid()))
        self.in_process(lab, lab.prompt("a"), start)
        self.assertEqual(start.call_count, 1)
        self.assertEqual((self.outcome(lab), lab.calls()), ("never_started", []))

    def test_a_paired_batch_that_settles_the_interrupted_run_does_not_start_it(self) -> None:
        lab = self.lab()
        with self.assertRaises(Crash):
            self.in_process(lab, lab.prompt("a"), mock.Mock(side_effect=Crash))
        [interrupted] = lab.events()[0]["attempts"]
        [request] = lab.state.glob("attempts/*/*/request.json")
        os.utime(request, (0, 0))  # its worker had its time

        def history() -> list[tuple[str, str | None]]:
            return [(e["event"], e.get("outcome")) for e in lab.events() if e.get("attempt") == interrupted["id"]]

        self.approve(lab, 50)
        self.ok(lab.run(lab.prompt("b")))
        self.assertEqual(lab.keys(), ["b", "baseline"])
        settled = [("reserved", None), ("finished", "never_started")]
        self.assertEqual(history(), settled)
        self.assertEqual(lab.run(lab.prompt("a"), FLAG).returncode, 1)
        self.assertEqual((self.outcome(lab), lab.keys()), ("never_started", ["b", "baseline"]))
        self.assertEqual(history(), settled)

    def test_a_batch_on_another_model_never_lends_its_identity_to_an_interrupted_run(self) -> None:
        for step, proven in (("build_entry", False), ("start_detached", True)):
            with self.subTest(interrupted_in=step, request_saved=proven):
                lab = self.lab(b={"served": OPUS_SERVED})
                lab.allow_opus()
                self.approve(lab, 3)
                a, b, c = (lab.prompt(name) for name in "abc")
                with self.assertRaises(Crash):
                    self.in_process(lab, a, mock.Mock(side_effect=Crash), step)
                for request in lab.state.glob("attempts/*/*/request.json"):
                    os.utime(request, (0, 0))  # its worker had its time
                self.ok(lab.run(b, FLAG, "--model", OPUS))
                self.ok(lab.run(c, FLAG))
                # c ran to the end with the settings a was planned with.
                ours, theirs, same = (self.evidence(lab, prompt) for prompt in (a, b, c))
                self.assertNotEqual(theirs["run_identity_sha256"], same["run_identity_sha256"])
                self.assertEqual(ours["outcome"], "never_started")
                self.assertEqual(
                    (ours["run_identity_sha256"], ours["evidence_class"]),
                    (same["run_identity_sha256"], "practice") if proven else (None, None),
                )
                self.assertEqual(lab.run(a, FLAG).returncode, 1)
                self.assertEqual((self.outcome(lab), self.evidence(lab, a)), ("never_started", ours))
                self.assertEqual((lab.keys(), self.submissions(lab)), (["b", "c"], 3))
                self.assertEqual(lab.audit()[1]["finished"], 3)

    def test_its_own_command_still_knows_the_settings_of_an_interrupted_run(self) -> None:
        lab = self.lab()
        self.approve(lab, 2)
        a, b = lab.prompt("a"), lab.prompt("b")
        with self.assertRaises(Crash):
            self.in_process(lab, a, mock.Mock(side_effect=Crash), "build_entry")
        self.assertEqual(lab.run(a, FLAG).returncode, 1)
        self.ok(lab.run(b, FLAG))
        ours, same = self.evidence(lab, a), self.evidence(lab, b)
        self.assertEqual((ours["outcome"], ours["evidence_class"]), ("never_started", "practice"))
        self.assertEqual(ours["run_identity_sha256"], same["run_identity_sha256"])
        self.assertEqual((lab.keys(), self.submissions(lab)), (["b"], 2))

    def test_a_paired_batch_interrupted_before_its_request_is_saved(self) -> None:
        def crash(lab: Lab, prompt: str) -> None:
            with self.assertRaises(Crash):
                self.in_process(lab, prompt, mock.Mock(side_effect=Crash), "build_entry", candidate_only=False)

        with self.subTest("once: the pair is resumed and compared"):
            lab = self.lab(a={"score": 0.75})
            self.approve(lab, 2)
            a = lab.prompt("a")
            crash(lab, a)
            self.assertEqual(lab.calls(), [])
            for _ in range(2):
                self.ok(lab.run(a))
                self.assertEqual((lab.keys(), self.submissions(lab)), (["a", "baseline"], 3))
            self.assertEqual(
                lab.summary()["prompts"][0]["comparison"], {"status": "compared", "matched_pairs": 1, "mean_delta": 0.25}
            )

        with self.subTest("twice: another model settles the control"):
            lab = self.lab(baseline={"served": OPUS_SERVED}, b={"served": OPUS_SERVED})
            lab.allow_opus()
            self.approve(lab, 50)
            a = lab.prompt("a")
            crash(lab, a)
            crash(lab, a)
            self.ok(lab.run(lab.prompt("b"), "--model", OPUS))
            [control] = [
                evidence
                for path in (lab.state / "evidence").glob("*.json")
                for evidence in [json.loads(path.read_text(encoding="utf-8"))]
                if evidence["outcome"] == "never_started"
            ]
            self.assertEqual((control["arm"], control["launches"]), ("baseline", 2))
            self.assertEqual((control["run_identity_sha256"], control["evidence_class"]), (None, None))
            self.assertEqual(lab.run(a).returncode, 1)
            comparison = lab.summary()["prompts"][0]["comparison"]
            self.assertEqual(comparison["status"], "withheld")
            self.assertIn("baseline_not_complete", comparison["reasons"])
            self.assertEqual(lab.keys(), ["a", "b", "baseline"])


if __name__ == "__main__":
    unittest.main()
