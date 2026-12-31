"""tools/run_prompts.py against a fake eval/run.py. No model, Docker or network."""

import contextlib
import hashlib
import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import yaml

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
from tools import run_prompts  # noqa: E402

BASELINE = REPO / "harness" / "prompts" / "system_baseline.txt"
KEY = "not-a-real-key"
# Answers with the scores in scores.json, chosen by the prompt it finds in the entry.
FAKE_KIT = """
import json, pathlib, sys
args = sys.argv[1:]
entry, out = pathlib.Path(args[0]), pathlib.Path(args[args.index("--out") + 1])
prompt = (entry / "harness/prompts/system_baseline.txt").read_text(encoding="utf-8")
known = json.loads(pathlib.Path("scores.json").read_text())
scores = known.get(prompt.strip(), known["*"])
out.mkdir(parents=True)
(out / "argv.json").write_text(json.dumps(args))
if scores.get("silent"):
    (out / "agent").mkdir()
    (out / "agent" / "pe-last-exam-agent.txt").write_text("harness: started")
tasks = [{"id": q, "trial": "." if scores.get("silent") else "", "score": scores[q] or 0.0, "measured": scores[q] is not None}
         for q in args[args.index("--tasks") + 1].split(",")]
(out / "results.json").write_text(json.dumps({"tasks": tasks}))
sys.exit(1)
"""

# Logs every image build, and finishes a run only once every prompt named in PEERS has started its own.
TOGETHER_KIT = """
import json, pathlib, sys, time
class ImageNotBuilt(Exception): pass
def task_image(folder):
    if folder == "broken": raise ImageNotBuilt()
    return "image-" + folder
def task_resources(folder): return 2, 4096
def default_trials(folders): return len(folders)
def run_attempts(*a): pass
def main(argv):
    name, ids = pathlib.Path(argv[0]).parent.name, argv[argv.index("--tasks") + 1].split(",")
    with open("order.log", "a") as log: log.write("build " + name + "\\n")
    time.sleep(0.2)
    with open("order.log", "a") as log: log.write("built " + name + "\\n")
    run_attempts({}, ids, {q: q for q in ids}, None)
    pathlib.Path("started-" + name).touch()
    until = time.monotonic() + 20
    while not all(pathlib.Path("started-" + peer).exists() for peer in json.loads(pathlib.Path("peers.json").read_text())):
        if time.monotonic() > until: sys.exit("the other prompts never started")
        time.sleep(0.05)
    out = pathlib.Path(argv[argv.index("--out") + 1])
    (out / "agent").mkdir(parents=True)
    (out / "agent" / "pe-last-exam-agent.txt").write_text("" if name == "silent" else "harness: turn 1: in=5 out=6")
    (out / "results.json").write_text(json.dumps({"tasks": [{"id": q, "trial": ".", "score": 0.25, "measured": True} for q in ids]}))
    return 0
if __name__ == "__main__": sys.exit(main(sys.argv[1:]))
"""


class RunPromptsTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        (self.root / "kit" / "eval").mkdir(parents=True)
        (self.root / "kit" / "eval" / "run.py").write_text(FAKE_KIT)
        (self.root / "key.env").write_text(f"MODEL_API_KEY={KEY}\n")
        self.new = self.root / "new.txt"
        self.new.write_bytes("A new prompt.\r\nWith two lines: é\r\n".encode())
        self.out = self.root / "out"

    def run_tool(self, *extra, prompts=None, questions="q1,q2", scores=None, model=None):
        (self.root / "kit" / "scores.json").write_text(json.dumps(scores or {"*": {"q1": 0.5, "q2": 1.0}}))
        model = model or ["--model", "claude-opus-5.5", "--model-base-url", "http://localhost:8765/v1"]
        shown = io.StringIO()
        with (
            mock.patch.object(run_prompts, "KIT_PYTHON", [sys.executable]),
            contextlib.redirect_stdout(shown), contextlib.redirect_stderr(shown),
        ):
            try:
                code = run_prompts.main([
                    *map(str, prompts or [self.new]), "--kit", str(self.root / "kit"), "--questions", questions,
                    "--tasks-dir", str(self.root), "--env-file", str(self.root / "key.env"),
                    "--out", str(self.out), *model, *extra,
                ])
            except SystemExit as stop:
                code = stop.code
        self.assertNotIn(KEY, shown.getvalue())
        return code, shown.getvalue()

    def packaged_prompt(self, name):
        """What the packaged harness itself loads: it refuses a prompt whose pin is wrong."""
        done = subprocess.run(
            [sys.executable, "-c", "import sys; sys.path[:0] = ['.', 'third_party/ple']\n"
             "from harness.agent import load_system_prompt; sys.stdout.buffer.write(load_system_prompt().encode())"],
            cwd=self.out / name / "entry", capture_output=True, check=True,
        )
        return done.stdout

    def manifest(self, name):
        return yaml.safe_load((self.out / name / "entry" / "submission.yaml").read_text(encoding="utf-8"))

    def test_packages_the_prompt_and_calls_the_kit_once_with_every_question(self):
        code, shown = self.run_tool("--trials", "2", prompts=[BASELINE, self.new])
        self.assertEqual(code, 0, shown)
        self.assertEqual(self.packaged_prompt("new"), "A new prompt.\nWith two lines: é\n".encode())
        self.assertEqual(self.packaged_prompt("system_baseline"), BASELINE.read_bytes())
        self.assertEqual(self.manifest("new")["model_api"], "openai-compatible/claude-opus-5.5")
        self.assertEqual(self.manifest("new")["model_base_url"], "https://local-adapter-placeholder.invalid/v1")
        entry = self.out / "new" / "entry"
        self.assertEqual(run_prompts.git(entry, "status", "--porcelain"), "")
        changed = run_prompts.git(entry, "diff", "--name-only", "HEAD~1", "HEAD").split()
        self.assertEqual(changed, ["harness/agent.py", "harness/prompts/system_baseline.txt", "submission.yaml"])
        self.assertEqual(json.loads((self.out / "new" / "run" / "argv.json").read_text()), [
            str(entry), "--tasks", "q1,q2", "--tasks-dir", str(self.root), "--trials", "2", "--attempts", "1",
            "--env-file", str(self.root / "key.env"), "--out", str(self.out / "new" / "run"),
            "--model-base-url", "http://localhost:8765/v1",
        ])

    def test_google_cloud_entry_has_no_address_and_the_plain_baseline_keeps_its_commit(self):
        own = yaml.safe_load((REPO / "submission.yaml").read_text(encoding="utf-8"))["model_api"]
        code, shown = self.run_tool("--dry-run", prompts=[BASELINE], model=["--model", own])
        self.assertEqual(code, 0, shown)
        self.assertNotIn("model_base_url", self.manifest("system_baseline"))
        head = run_prompts.git(self.out / "system_baseline" / "entry", "rev-parse", "HEAD")
        self.assertEqual(head, run_prompts.git(REPO, "rev-parse", "HEAD"))
        self.assertIn("eval/run.py", shown)
        self.assertFalse((self.out / "system_baseline" / "run").exists())

        placeholder = run_prompts.with_model("model_api: google-cloud/a\nserve: x\n", "openai-compatible/b")
        back = run_prompts.with_model(placeholder, "google-cloud/c")
        self.assertEqual(yaml.safe_load(back), {"model_api": "google-cloud/c", "serve": "x"})

    def test_counts_come_from_the_harness_log_and_carry_no_text(self):
        run = self.root / "run"
        trial = run / "trial"
        (trial / "agent").mkdir(parents=True)
        (trial / "deliverables" / "files" / "app").mkdir(parents=True)
        (trial / "deliverables" / "files" / "app" / "answer.md").write_text("secret")
        (trial / "agent" / "pe-last-exam-agent.txt").write_text(
            "harness: turn 1: in=5 out=6\n"
            "harness: text of turn 1: secret, quoting output_limit_cut: case=text\n"
            "harness: output_limit_cut: case=text consecutive=1\n"
            "harness: turn 2: in=5 out=6\nharness: wrap_up_started: reason=forced\n"
        )
        (trial / "result.json").write_text(json.dumps({
            "verifier": {"started_at": "2026-12-31T10:00:00Z", "finished_at": "2026-12-31T10:00:20.500000Z"},
            "exception_info": {"exception_type": "VerifierTimeoutError", "exception_message": "secret"},
        }))
        tasks = [
            {"id": "q1", "score": 0.0, "measured": True, "seconds": 90, "trial": "trial"},
            {"id": "q2", "score": 0.0, "measured": False, "seconds": None, "trial": ""},
        ]
        (run / "results.json").write_text(json.dumps({"tasks": tasks}))
        counts = run_prompts.read_counts(run)
        self.assertEqual(counts["q1"], {
            "minutes": 1.5, "turns": 2, "replies_cut": 1, "wrap_up": True, "wrap_up_exhausted": False,
            "files_saved": 1, "grading_seconds": 20.5, "error": "VerifierTimeoutError",
        })
        self.assertEqual(set(counts["q2"].values()), {None})

    def test_not_measured_is_kept_apart_from_zero_and_out_of_every_mean(self):
        code, shown = self.run_tool(
            prompts=[BASELINE, self.new], questions="q1,q2,q3",
            scores={
                "A new prompt.\nWith two lines: é": {"q1": 0.0, "q2": None, "q3": 0.5},
                "*": {"q1": 1.0, "q2": 1.0, "q3": 0.0},
            },
        )
        self.assertEqual(code, 1)
        summary = json.loads((self.out / "summary.json").read_text())
        self.assertEqual(summary["scores"]["new"], {"q1": 0.0, "q2": None, "q3": 0.5})
        self.assertEqual(summary["questions_in_mean"], ["q1", "q3"])
        self.assertEqual(summary["means"], {"system_baseline": 0.5, "new": 0.25})
        rows = {line.split()[0]: line for line in shown.splitlines() if line.startswith("q")}
        self.assertIn("not measured", rows["q2"])
        self.assertTrue(rows["q1"].endswith("0.0000"))

    def test_a_run_the_model_never_answered_is_not_measured_and_stops_the_session(self):
        code, shown = self.run_tool(
            prompts=[BASELINE, self.new], questions="q1", scores={"*": {"q1": 0.0, "silent": True}},
        )
        self.assertEqual(code, 1)
        summary = json.loads((self.out / "summary.json").read_text())
        self.assertEqual(summary["scores"], {"system_baseline": {"q1": None}, "new": {"q1": None}})
        self.assertIn("never answered on q1", shown)
        self.assertFalse((self.out / "new" / "run").exists())

    def test_check_runs_the_kit_up_to_the_agent_and_never_starts_it(self):
        kit = """
import pathlib, sys
class ImageNotBuilt(Exception): pass
def task_image(folder):
    if folder == "q2": raise ImageNotBuilt("text from the question")
    return "image-" + folder
def task_resources(folder): return 2, 4096
def default_trials(folders): return len(folders)
def run_attempts(*a): pathlib.Path("STARTED").touch()
def main(argv):
    ids = argv[argv.index("--tasks") + 1].split(",")
    if "unknown" in ids: sys.exit("dev tasks: unknown")
    run_attempts({}, ids, {q: q for q in ids}, None)
    return 0
if __name__ == "__main__": sys.exit(main(sys.argv[1:]))
"""
        (self.root / "kit" / "eval" / "run.py").write_text(kit)
        for number, (questions, expected) in enumerate({"q1": 0, "q2": 1, "unknown": 1}.items()):
            self.out = self.root / f"check{number}"
            with self.subTest(questions):
                self.assertEqual(self.run_tool("--check", questions=questions)[0], expected)
                self.assertFalse((self.root / "kit" / "STARTED").exists())
                summary = json.loads((self.out / "summary.json").read_text())
                self.assertEqual(summary["scores"]["new"], {questions: None})

    def together(self, names, *, questions="q1,q2", trials="2", free=20000, shown_by_docker=""):
        kit, real, self.killed = self.root / "kit", subprocess.run, []
        (kit / "eval" / "run.py").write_text(TOGETHER_KIT)
        (kit / "peers.json").write_text(json.dumps(names))
        prompts = [self.root / f"{name}.txt" for name in names]
        for prompt in prompts:
            prompt.write_text("the same prompt")

        def run(command, **options):
            if command[0] != "docker":
                return real(command, **options)
            if command[1] == "kill":
                self.killed.append(command[2])
            return subprocess.CompletedProcess(command, 0, stdout=shown_by_docker)

        with (
            mock.patch.object(run_prompts.subprocess, "run", run),
            mock.patch.object(run_prompts, "free_memory_mb", lambda: free),
            mock.patch.object(run_prompts.os, "getloadavg", lambda: (1.5, 0, 0), create=True),
            mock.patch.object(run_prompts, "POLL_SECONDS", 0.05),
        ):
            return self.run_tool("--together", "--trials", trials, prompts=prompts, questions=questions)

    def test_together_builds_one_by_one_then_runs_every_prompt_at_once(self):
        code, shown = self.together(["one", "one_again", "silent"])
        self.assertEqual(code, 1, shown)
        order = (self.root / "kit" / "order.log").read_text().splitlines()
        self.assertEqual(order[:6], ["build one", "built one", "build one_again", "built one_again", "build silent", "built silent"])
        summary = json.loads((self.out / "summary.json").read_text())
        measured = {"q1": 0.25, "q2": 0.25}
        self.assertEqual(summary["scores"], {"one": measured, "one_again": measured, "silent": {"q1": None, "q2": None}})
        self.assertEqual(summary["stopped_low_memory"], [])
        row = json.loads((self.out / "machine.jsonl").read_text().splitlines()[0])
        self.assertEqual({key: row[key] for key in ("free_mb", "load", "solving", "grading")},
                         {"free_mb": 20000, "load": 1.5, "solving": 0, "grading": 0})

    def test_together_starts_nothing_when_an_image_fails_or_the_limit_is_passed(self):
        code, _ = self.together(["one", "two"], questions="q1,broken")
        self.assertIn("no run was started", code)
        self.assertEqual(list((self.root / "kit").glob("started-*")), [])
        for names, questions, trials in ((["a", "b", "c", "d", "e"], "q1,q2,q3", "3"), (["a"], "q1,q2", "1")):
            self.out = self.root / f"refused{trials}"
            self.assertEqual(self.together(names, questions=questions, trials=trials)[0], 2)
            self.assertFalse(self.out.exists())

    def test_low_memory_stops_only_the_newest_run_of_this_session(self):
        folder = "{}/{}/run/tasks/{}/environment".format
        code, shown = self.together(["one", "two"], free=2000, shown_by_docker="\n".join([
            "id0|other__env-main-1|" + folder(self.root / "elsewhere", "x", "q1"),
            "id1|q1__a__verifier__b-main-1|" + folder(self.out, "one", "q1"),
            "id2|q2__c__env-main-1|" + folder(self.out, "two", "q2"),
            "id3|q1__d__env-main-1|" + folder(self.out, "one", "q1"),
        ]))
        self.assertEqual((code, self.killed), (1, ["id2"]), shown)
        summary = json.loads((self.out / "summary.json").read_text())
        self.assertEqual(summary["stopped_low_memory"], ["two/q2"])
        self.assertEqual(summary["scores"], {"one": {"q1": 0.25, "q2": 0.25}, "two": {"q1": 0.25, "q2": None}})

    @unittest.skipIf(os.name == "nt", "needs process groups")
    def test_a_stop_signal_reaches_every_kit_exactly_once(self):
        kit = (
            "import pathlib, signal, sys, time\n"
            "log = pathlib.Path(sys.argv[1])\n"
            "signal.signal(signal.SIGTERM, lambda *_: log.write_text(log.read_text() + 'stop '))\n"
            "log.write_text('up ')\n"
            "while 'stop' not in log.read_text(): time.sleep(0.05)\n"
            "time.sleep(1)\nlog.write_text(log.read_text() + 'clean')\n"
        )
        logs = [self.root / "a.log", self.root / "b.log"]
        program = (
            f"import sys; sys.path.insert(0, {str(REPO)!r})\nfrom pathlib import Path\nfrom tools import run_prompts\n"
            f"commands = {{log: [sys.executable, '-c', {kit!r}, log] for log in {[str(log) for log in logs]!r}}}\n"
            f"run_prompts.POLL_SECONDS = 0.05\nroot = Path({str(self.root)!r})\n"
            "run_prompts.run_together(commands, root, root, print, [])\n"
        )
        tool = subprocess.Popen(
            [sys.executable, "-c", program], start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        self.addCleanup(tool.wait)
        self.addCleanup(tool.kill)
        until = time.monotonic() + 20
        while not all(log.exists() and log.read_text() == "up " for log in logs):
            self.assertLess(time.monotonic(), until, "the kits never started")
            time.sleep(0.05)
        os.killpg(tool.pid, signal.SIGTERM)
        self.assertNotEqual(tool.wait(timeout=20), 0)
        self.assertEqual([log.read_text() for log in logs], ["up stop clean"] * 2)

    def test_refuses_holdouts_unless_allowed(self):
        for question in ("roof-deck-design", "frame-extension-method"):
            code, shown = self.run_tool("--dry-run", questions=f"q1,{question}")
            self.assertEqual(code, 2)
            self.assertIn(question, shown)
            self.assertFalse(self.out.exists())
        code, shown = self.run_tool("--dry-run", "--allow-holdouts", questions="roof-deck-design")
        self.assertEqual(code, 0, shown)

    def test_refuses_an_existing_output_folder(self):
        self.out.mkdir()
        self.assertEqual(self.run_tool()[0], 2)
        self.assertEqual(list(self.out.iterdir()), [])

    def test_refuses_a_pin_that_does_not_appear_exactly_once(self):
        pin = hashlib.sha256(BASELINE.read_bytes()).hexdigest()
        repo = self.root / "repo"
        (repo / "harness" / "prompts").mkdir(parents=True)
        (repo / "harness" / "prompts" / BASELINE.name).write_bytes(BASELINE.read_bytes())
        (repo / "harness" / "agent.py").write_text(f"A = '{pin}'\nB = '{pin}'\n")
        (repo / "submission.yaml").write_text("model_api: google-cloud/a\n")
        subprocess.run(["git", "init", "--quiet", str(repo)], check=True)
        run_prompts.git(repo, "config", "core.autocrlf", "false")
        run_prompts.git(repo, "add", ".")
        run_prompts.git(repo, "-c", "user.name=t", "-c", "user.email=t@localhost", "commit", "--quiet", "-m", "x")
        with mock.patch.object(run_prompts, "REPO", repo):
            code, _ = self.run_tool()
        self.assertIn("exactly once", code)
        self.assertFalse((self.out / "new" / "run").exists())


if __name__ == "__main__":
    unittest.main()
