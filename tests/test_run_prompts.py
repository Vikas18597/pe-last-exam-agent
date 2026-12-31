"""tools/run_prompts.py against a fake eval/run.py. No model, Docker or network."""

import contextlib
import hashlib
import io
import json
import subprocess
import sys
import tempfile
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
        tasks = [
            {"id": "q1", "score": 0.0, "measured": True, "seconds": 90, "trial": "trial"},
            {"id": "q2", "score": 0.0, "measured": False, "seconds": None, "trial": ""},
        ]
        (run / "results.json").write_text(json.dumps({"tasks": tasks}))
        counts = run_prompts.read_counts(run)
        self.assertEqual(counts["q1"], {
            "minutes": 1.5, "turns": 2, "replies_cut": 1, "wrap_up": True, "wrap_up_exhausted": False,
            "files_saved": 1,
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
