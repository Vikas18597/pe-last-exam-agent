"""End-to-end tests of `python -m tools.prompt_pipeline`, fully offline."""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import textwrap
import time
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock

from tests.prompt_pipeline_support import (
    ADAPTER_URL, FROZEN_PROMPT, HOLDOUT, MODEL, OPUS, OPUS_SERVED, PROXY_URL, REPO_ROOT, Lab, wait_for,
)
from tools.garage._common import append_jsonl_chained
from tools.prompt_pipeline import controller, worker
from tools.prompt_pipeline.config import tree_sha256
from tools.prompt_pipeline.grade import grade
from tools.prompt_pipeline.store import Ledger, read_json

PLACEHOLDER = "https://local-adapter-placeholder.invalid/v1"
# Everything a private copy may differ in from the pinned entry on another model.
CHANGED = {
    "baseline": ["submission.yaml"],
    "good": ["harness/agent.py", "harness/prompts/system_baseline.txt", "submission.yaml"],
}


def kill(pid: int) -> None:
    os.kill(pid, signal.SIGTERM if os.name == "nt" else signal.SIGKILL)


class PipelineTest(unittest.TestCase):
    def lab(self, evidence: str = "practice", **behavior: dict) -> Lab:
        lab = Lab(evidence, **behavior)
        self.addCleanup(lab.close)
        return lab

    def assert_nothing_started(self, lab: Lab) -> None:
        self.assertEqual(lab.calls(), [])
        self.assertFalse((lab.state / "ledger.jsonl").exists())

    # The same command for one prompt and for many

    def test_one_prompt(self) -> None:
        lab = self.lab(good={"score": 0.75})
        before = FROZEN_PROMPT.read_bytes()
        done = lab.run(lab.prompt("good"))
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        summary = lab.summary()
        self.assertEqual([p["name"] for p in summary["prompts"]], ["01-good"])
        self.assertEqual(summary["prompts"][0]["mean_score"], 0.75)
        self.assertEqual(
            summary["prompts"][0]["comparison"], {"status": "compared", "matched_pairs": 1, "mean_delta": 0.25}
        )
        self.assertEqual(lab.keys(), ["baseline", "good"])
        for call in lab.calls():
            self.assertTrue(call["pinned"], "the packaged pin must match the packaged prompt")
            self.assertEqual((call["stdin"], call["offline"]), ("", "1"))
            self.assertEqual(call["argv"][:6], ["--tasks", "invented-bracket-task", "--trials", "1", "--attempts", "1"])
            self.assertEqual(call["argv"][6:8], ["--tasks-dir", str(lab.root / "input")])
            self.assertEqual(call["address"], PROXY_URL)
        self.assertEqual(FROZEN_PROMPT.read_bytes(), before)

    def test_many_prompts_above_the_cap_with_repeats(self) -> None:
        lab = self.lab(baseline={"hold": True}, a={"score": 0.75, "hold": True}, b={"score": 0.5}, c={"score": 0.25})
        lab.config["repeats"] = 2
        lab.save()
        for key in "abc":
            lab.prompt(key)
        lab.hold()
        front = lab.start(str(lab.root / "prompts"))
        wait_for(lambda: len(lab.calls()) == 2)
        time.sleep(3)  # many polls with both slots taken and six attempts waiting
        self.assertEqual(lab.keys(), ["a", "baseline"])
        lab.let_go()
        self.assertEqual(front.wait(300), 0)
        self.assertEqual(lab.keys(), ["a", "a", "b", "b", "baseline", "baseline", "c", "c"])
        self.assertEqual(lab.peak(), 2)
        summary = lab.summary()
        self.assertEqual(
            {p["name"]: p["comparison"]["mean_delta"] for p in summary["prompts"]},
            {"01-a": 0.25, "02-b": 0.0, "03-c": -0.25},
        )
        totals = summary["totals"]
        self.assertEqual((totals["prompts"], totals["attempts"], totals["prompts_compared"]), (3, 8, 3))
        self.assertEqual((totals["better"], totals["same"], totals["worse"]), (1, 1, 1))
        jobs = [a["job_id"] for p in summary["prompts"] for a in p["attempts"]]
        self.assertEqual(len(set(jobs)), 6)

    def test_json_list_and_the_same_prompt_twice(self) -> None:
        lab = self.lab()
        text = "Work carefully. FIXTURE:twin"
        (lab.root / "list.json").write_text(json.dumps([text, text]), encoding="utf-8")
        self.assertEqual(lab.run(str(lab.root / "list.json")).returncode, 0)
        self.assertEqual(lab.keys(), ["baseline", "twin", "twin"])

    # Nothing starts unless everything is ready

    def test_empty_collection(self) -> None:
        lab = self.lab()
        (lab.root / "empty").mkdir()
        for sources in ([], [str(lab.root / "empty")]):
            done = lab.run(*sources)
            self.assertEqual(done.returncode, 2)
            self.assertEqual(json.loads(done.stdout)["problems"], ["prompts: the collection is empty"])
        self.assert_nothing_started(lab)

    def test_every_problem_is_reported_in_one_go(self) -> None:
        lab = self.lab()
        lab.config["model"]["id"] = "google-cloud/other"
        lab.config["input"]["sha256"] = lab.expected["source"]["input_sha256"] = "0" * 64
        lab.config["scorer"]["env"]["HF_TOKEN"] = "x"
        lab.config["route"]["env_file"] = "missing.env"
        lab.authorization["expires_utc"] = "2020-01-01T00:00:00Z"
        lab.save()
        blank = lab.root / "blank.txt"
        blank.write_text(" \n", encoding="utf-8")
        done = lab.run(lab.prompt("good"), str(blank))
        self.assertEqual(done.returncode, 2)
        problems = json.loads(done.stdout)["problems"]
        self.assertEqual(
            sorted(p.split(":")[0] for p in problems),
            sorted([
                "authorization.models", "model.id", "input.sha256", "scorer.env", "route.env_file",
                "prompts", "authorization.expires_utc",
            ]),
        )
        self.assert_nothing_started(lab)

    def test_refused_setups_start_nothing(self) -> None:
        def change(lab: Lab, where: str, key: str, value: object) -> None:
            target = getattr(lab, where)
            *path, last = key.split(".")
            for part in path:
                target = target[part]
            target[last] = value
            lab.save()

        lab = self.lab()
        prompt = lab.prompt("good")
        cases = [
            ("authorization", "decision", "denied", "authorization.decision"),
            ("authorization", "gates.data-permission", "held", "data-permission"),
            ("authorization", "input_revision", "r2", "authorization.input_revision"),
            ("authorization", "max_attempts", 1, "authorization.max_attempts"),
            ("authorization", "max_credits", 1.5, "authorization.max_credits"),
            ("config", "task.id", HOLDOUT, "holdout"),
            ("config", "task.grading", "judge", "config.task.grading"),
            ("config", "limits.max_active", 3, "config.limits.max_active"),
            ("config", "scorer.revision", "0" * 40, "scorer:"),
            ("config", "scorer.score_map.file", "../elsewhere.json", "config.scorer.score_map.file"),
            ("config", "scorer.score_map.file", "agent/grade.json", "config.scorer.score_map.file"),
            ("config", "scorer.score_map.file", "verifier/./grade.json", "config.scorer.score_map.file"),
            *(("config", "scorer.result_glob", bad, "config.scorer.result_glob") for bad in (
                "/runs/*/result.json", "official/../runs/*/result.json", "official\\runs\\*\\result.json",
                "C:/runs/*/result.json", "official/**/result.json", "official/a**/result.json",
                "official//result.json", "result.json", "official/runs/*/*.json",
            )),
            ("config", "scorer.score_map.expected.source.input_sha256", "0" * 64, "made for another input"),
            ("config", "scorer.score_map.expected.source.scorer_revision", "0" * 40, "made for another scorer"),
            ("config", "scorer.score_map.expected.source.files", {"tests/grader.py": "0" * 64}, "source.files"),
            ("config", "scorer.score_map.expected.source.files", {"tests/other.py": "0" * 64}, "source.files"),
            ("config", "scorer.score_map.expected.forfeits_fail_gate", None, "config.scorer.score_map.expected"),
            ("config", "scorer.score_map.expected.items", {"\ud800": {"c": True}}, "config.scorer.score_map.expected"),
            ("config", "scorer.score_map.objective", "/\ud800", "config.scorer.score_map.objective"),
            ("config", "input.source", "\ud800", "config.input.source"),
            ("config", "task.score_weights", [1.0, 0.0, 0.0], "its score cannot be proven"),
            ("config", "resources.min_free_disk_mib", 10**9, "results could not be kept"),
        ]
        for where, key, value, expected in cases:
            with self.subTest(key=key, value=value):
                config, authorization = json.dumps(lab.config), json.dumps(lab.authorization)
                change(lab, where, key, value)
                done = lab.run(prompt)
                self.assertEqual(done.returncode, 2, done.stdout)
                self.assertIn(expected, done.stdout)
                self.assert_nothing_started(lab)
                lab.config, lab.authorization = json.loads(config), json.loads(authorization)
                lab.save()
        lab.drop_scoring_rule()
        done = lab.run(prompt)
        self.assertEqual(done.returncode, 2, done.stdout)
        self.assertIn("does not document the scoring rule", done.stdout)
        self.assert_nothing_started(lab)

    def test_a_folder_that_is_not_a_task_is_refused(self) -> None:
        lab = self.lab()
        prompt = lab.prompt("good")
        other = shutil.copytree(lab.task, lab.root / "input" / "another-task")
        (lab.task / "task.toml").unlink()
        for name, folder in (("another task's name", other), ("no task.toml", lab.task)):
            with self.subTest(name):
                lab.config["input"].update(path=str(folder), sha256=tree_sha256(folder))
                lab.expected["source"]["input_sha256"] = tree_sha256(folder)
                lab.save()
                done = lab.run(prompt)
                self.assertEqual(done.returncode, 2)
                problems = json.loads(done.stdout)["problems"]
                self.assertEqual([p.split(":")[0] for p in problems], ["input.path"])
                self.assert_nothing_started(lab)

    def test_a_task_that_does_not_say_checks_itself_is_refused(self) -> None:
        lab = self.lab()
        prompt = lab.prompt("good")
        cases = {
            "judge only": b'[metadata]\ngrading = "rubric"\n',
            "checks and a judge": b'[metadata]\ngrading = "checks-judge"\n',
            "not a string": b'[metadata]\ngrading = ["checks"]\n',
            "missing": b"[metadata]\n",
            "outside metadata": b'grading = "checks"\n',
            "metadata is not a table": b'metadata = "checks"\n',
            "said twice": b'[metadata]\ngrading = "checks"\ngrading = "rubric"\n',
            "not TOML": b"[metadata\n",
            "not UTF-8": b'[metadata]\ngrading = "checks"\nnote = "\xff"\n',
        }
        for name, content in cases.items():
            with self.subTest(name):
                (lab.task / "task.toml").write_bytes(content)
                lab.pin_input()
                lab.save()
                done = lab.run(prompt)
                self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
                problems = json.loads(done.stdout)["problems"]
                self.assertEqual([p.split(":")[0] for p in problems], ["task.grading"])
                self.assert_nothing_started(lab)

    def test_a_model_may_only_use_its_approved_address(self) -> None:
        lab = self.lab()
        lab.allow_opus()
        prompt = lab.prompt("good")
        elsewhere = "http://elsewhere.invalid/v1"
        opus = lab.config["models"][OPUS]
        route = lab.config["route"]
        moved = {"models": {OPUS: {**opus, "model_base_url": elsewhere}}}
        as_default = {"model": {"id": OPUS, "served_as": OPUS_SERVED, "reasoning_effort": "high"}, "models": {}}
        cases = [
            ("default, other address", None, {"route": {**route, "model_base_url": elsewhere}}, {}, ""),
            ("default, no address", None, {"route": {**route, "model_base_url": None}}, {}, ""),
            ("chosen, other address", OPUS, moved, {}, ""),
            ("configured adapter, no address", OPUS,
             {**as_default, "route": {"env_file": "adapter.env", "model_base_url": None}}, {}, ""),
            ("configured adapter, other address", OPUS,
             {**as_default, "route": {"env_file": "adapter.env", "model_base_url": elsewhere}}, {}, ""),
            ("approved without an address", None, {}, {"models": [MODEL]}, ""),
            ("approved with an empty address", None, {}, {"models": {MODEL: None}}, ""),
            ("another model's address", None, {}, {"models": {MODEL: ADAPTER_URL, OPUS: PROXY_URL}}, ""),
            ("key file sends it elsewhere", None, {}, {}, f"MODEL_PROXY_URL={elsewhere}\n"),
            ("key file, exported and quoted", None, {}, {}, f"export MODEL_PROXY_URL='{elsewhere}'\n"),
            ("key file says it twice", None, {}, {}, f"MODEL_PROXY_URL={PROXY_URL}\nMODEL_PROXY_URL={elsewhere}\n"),
        ]
        config, authorization = lab.config, lab.authorization
        for name, model, settings, approval, keys in cases:
            with self.subTest(name):
                lab.config, lab.authorization = {**config, **settings}, {**authorization, **approval}
                lab.save()
                (lab.root / "route.env").write_text("INVENTED_KEY=none\n" + keys, encoding="utf-8")
                done = lab.run(prompt, *([] if model is None else ["--model", model]))
                self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
                self.assertRegex(done.stdout, r"authorization\.models|route\.(model_base_url|env_file)")
                self.assertNotIn(elsewhere, done.stdout + done.stderr)
                self.assert_nothing_started(lab)

    def test_the_approved_address_wins_over_the_surroundings(self) -> None:
        lab = self.lab()
        lab.config["scorer"]["env"]["MODEL_PROXY_URL"] = "http://elsewhere.invalid/v1"
        lab.save()
        (lab.root / "route.env").write_text(f"INVENTED_KEY=none\nMODEL_PROXY_URL={PROXY_URL}\n", encoding="utf-8")
        with mock.patch.dict(os.environ, MODEL_PROXY_URL="http://elsewhere.invalid/v1"):
            self.assertEqual(lab.run(lab.prompt("good")).returncode, 0)
        self.assertEqual({call["address"] for call in lab.calls()}, {PROXY_URL})

    def test_a_change_after_the_checks_starts_nothing(self) -> None:
        def change_input(lab: Lab) -> None:
            (lab.task / "instruction.md").write_text("Another invented text.", encoding="utf-8")

        def change_keys(lab: Lab) -> None:
            (lab.root / "route.env").write_text("MODEL_PROXY_URL=http://elsewhere.invalid/v1\n", encoding="utf-8")

        for reason, change in {"input_changed": change_input, "route_changed": change_keys}.items():
            with self.subTest(reason):
                lab = self.lab()
                lab.config["limits"]["admission_wait_sec"] = 300
                lab.save()
                lab.set_memory(docker_avail_mib=0)
                front = lab.start(lab.prompt("a"))
                wait_for(lab.events)
                change(lab)
                lab.set_memory()
                self.assertEqual(front.wait(300), 1)
                self.assertEqual((lab.calls(), lab.summary()["stop_reason"]), ([], reason))
                self.assertNotIn("reserved", [e["event"] for e in lab.events()])

    def test_a_prompt_carrying_task_text_is_refused_without_echoing_it(self) -> None:
        lab = self.lab()
        leak = lab.root / "leak.txt"
        leak.write_text((lab.task / "instruction.md").read_text(), encoding="utf-8")
        done = lab.run(str(leak))
        self.assertEqual(done.returncode, 2)
        self.assertIn("failed the leakage check", done.stdout)
        self.assertNotIn("pretend", done.stdout)
        self.assert_nothing_started(lab)

    # One model for the whole batch, chosen on the command line

    def test_the_chosen_model_runs_the_control_and_the_challenger(self) -> None:
        lab = self.lab(**{"baseline": {"served": OPUS_SERVED}, "good": {"score": 0.75, "served": OPUS_SERVED}})
        lab.allow_opus()
        manifest = (lab.root / "entry-src" / "submission.yaml").read_bytes()
        prompt = lab.prompt("good")
        done = lab.run(prompt, "--model", OPUS)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(
            {(c["key"], c["model_api"], c["pinned"], c["effort"]) for c in lab.calls()},
            {("baseline", OPUS, True, "high"), ("good", OPUS, True, "high")},
        )
        for call in lab.calls():
            self.assertEqual(call["changed"], CHANGED[call["key"]])
            self.assertEqual((call["own_address"], call["address"]), (ADAPTER_URL, ADAPTER_URL))
            self.assertTrue(call["argv"][call["argv"].index("--env-file") + 1].endswith("adapter.env"))
        summary = lab.summary()
        self.assertEqual(summary["model"], OPUS)
        self.assertEqual(summary["prompts"][0]["comparison"]["mean_delta"], 0.25)
        self.assertEqual({row["model"] for row in lab.audit()[1]["attempts"]}, {OPUS_SERVED})
        self.assertEqual((lab.root / "entry-src" / "submission.yaml").read_bytes(), manifest)

        self.assertEqual(lab.run(prompt, "--model", OPUS).returncode, 0)
        self.assertEqual((len(lab.calls()), lab.summary()), (2, summary))

    def test_a_model_that_cannot_run_as_asked_is_refused_before_anything_starts(self) -> None:
        lab = self.lab()
        lab.allow_opus()
        prompt = lab.prompt("good")
        opus = lab.config["models"][OPUS]
        direct = "google-cloud/claude-opus-5-5"
        newer = "openai-compatible/claude-opus-5.6"
        cases = [
            ("unknown", "google-cloud/invented-9", {}, {}, "--model: not supported"),
            ("empty", "", {}, {}, "--model: not supported"),
            ("set up and approved but unsupported", newer,
             {"models": {newer: {**opus, "served_as": "claude-opus-5.6"}}}, {"models": {newer: ADAPTER_URL}}, "--model: not supported"),
            ("not approved", OPUS, {}, {"models": {MODEL: PROXY_URL}}, "authorization.models"),
            ("not set up", direct, {}, {"models": {direct: PROXY_URL}}, "config.models: has no settings"),
            ("no adapter address", OPUS, {"models": {OPUS: {**opus, "model_base_url": None}}}, {}, "route.model_base_url"),
            ("would accept another model", OPUS,
             {"models": {OPUS: {**opus, "served_as": "gemini-4-neon"}}}, {}, "model.served_as"),
            ("other effort", OPUS, {"model": {**lab.config["model"], "reasoning_effort": "low"}}, {},
             "model.reasoning_effort"),
            ("set up twice", OPUS, {"models": {MODEL: opus}}, {}, "config.models: repeats"),
            ("bad table", OPUS, {"models": []}, {}, "config.models: must be"),
            ("mismatch without a choice", None,
             {"model": {"id": OPUS, "served_as": OPUS_SERVED, "reasoning_effort": "high"}, "models": {}}, {}, "model.id"),
        ]
        config, authorization = lab.config, lab.authorization
        for name, model, settings, approval, expected in cases:
            with self.subTest(name):
                lab.config, lab.authorization = {**config, **settings}, {**authorization, **approval}
                lab.save()
                done = lab.run(prompt, *([] if model is None else ["--model", model]))
                self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
                self.assertIn(expected, done.stdout)
                self.assert_nothing_started(lab)

    def test_an_approved_address_the_official_runner_refuses_starts_nothing(self) -> None:
        lab = self.lab()
        lab.allow_opus()
        prompt = lab.prompt("good")
        for address in (
            "http://localhost:8765/v1/chat/completions",
            "http://localhost.adapter.invalid/v1", "http://192.168.1.5:8765/v1", "http://0.0.0.0:8765/v1",
            "http://adapter.invalid/v1", "https://localhost/v1", "https://10.0.0.1/v1",
            "https://[::1]/v1", "https://adapter.internal/v1", "https://-adapter.invalid/v1",
            "https://adapter.invalid:/v1",
            "https://adapter.invalid/v1/chat/completions", 'https://adapter.invalid/"v1',
        ):
            with self.subTest(address):
                lab.config["models"][OPUS]["model_base_url"] = lab.authorization["models"][OPUS] = address
                lab.save()
                done = lab.run(prompt, "--model", OPUS)
                self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
                problems = json.loads(done.stdout)["problems"]
                self.assertEqual([p.split(":")[0] for p in problems], ["entry"])
                self.assertIn("model_base_url", problems[0])
                self.assert_nothing_started(lab)

    def test_a_malformed_address_is_a_listed_problem_even_when_approved(self) -> None:
        for model, expected in ((MODEL, ["route.model_base_url"]), (OPUS, ["entry", "route.model_base_url"])):
            lab = self.lab()
            prompt = lab.prompt("good")
            for address in (
                "http://[::1:8765/v1", "https://adapter.invalid]/v1", "http:///v1", "http://localhost:0/v1",
                "http://localhost:99999/v1", "https://adapter.invalid:x/v1",
            ):
                with self.subTest(model=model, address=address):
                    lab.allow_opus(address)
                    lab.config["route"]["model_base_url"] = lab.authorization["models"][MODEL] = address
                    lab.save()
                    done = lab.run(prompt, "--model", model)
                    self.assertEqual((done.returncode, done.stderr), (2, ""), done.stdout)
                    problems = json.loads(done.stdout)["problems"]
                    self.assertEqual([p.split(":")[0] for p in problems], expected)
                    self.assert_nothing_started(lab)

    def test_an_adapter_on_this_computer_is_used_only_at_its_approved_address(self) -> None:
        for address in ("http://localhost:8765/v1", "http://127.0.0.1:8765/v1"):
            with self.subTest(address):
                lab = self.lab(baseline={"served": OPUS_SERVED}, good={"score": 0.75, "served": OPUS_SERVED})
                lab.allow_opus(address)
                manifest = (lab.root / "entry-src" / "submission.yaml").read_bytes()
                done = lab.run(lab.prompt("good"), "--model", OPUS)
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
                self.assertEqual(lab.keys(), ["baseline", "good"])
                for call in lab.calls():
                    self.assertEqual(call["changed"], CHANGED[call["key"]])
                    self.assertEqual(call["address"], address)
                    self.assertEqual(call["argv"][call["argv"].index("--model-base-url") + 1], address)
                    self.assertEqual(call["own_address"], PLACEHOLDER)
                self.assertEqual(lab.summary()["prompts"][0]["comparison"]["mean_delta"], 0.25)
                self.assertEqual((lab.root / "entry-src" / "submission.yaml").read_bytes(), manifest)

    def test_a_local_adapter_without_its_exact_approved_address_starts_nothing(self) -> None:
        approved = "http://localhost:8765/v1"
        lab = self.lab()
        lab.allow_opus(approved)
        prompt = lab.prompt("good")
        for configured in (None, "http://localhost:8766/v1", "http://127.0.0.1:8765/v1", ADAPTER_URL, PLACEHOLDER):
            with self.subTest(configured=configured):
                lab.config["models"][OPUS]["model_base_url"] = configured
                lab.save()
                done = lab.run(prompt, "--model", OPUS)
                self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
                self.assertIn("authorization.models: approves this model at another address", done.stdout)
                self.assert_nothing_started(lab)

    def test_the_placeholder_is_never_a_destination_even_when_approved(self) -> None:
        for model in (OPUS, MODEL):
            with self.subTest(model):
                lab = self.lab()
                lab.allow_opus(PLACEHOLDER)
                lab.config["route"]["model_base_url"] = lab.authorization["models"][MODEL] = PLACEHOLDER
                lab.save()
                done = lab.run(lab.prompt("good"), "--model", model)
                self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
                problems = json.loads(done.stdout)["problems"]
                self.assertEqual([p.split(":")[0] for p in problems], ["route.model_base_url"])
                self.assert_nothing_started(lab)

    def test_an_entry_that_already_names_an_adapter_model(self) -> None:
        declared = "https://declared.invalid/v1"
        lab = self.lab()
        lab.allow_opus()
        lab.declare_in_entry(f"model_api: {OPUS}\nmodel_base_url: {declared}\n")
        prompt = lab.prompt("good")
        self.assertEqual(lab.run(prompt, "--model", MODEL).returncode, 0)
        lab.set_behavior(baseline={"served": OPUS_SERVED}, good={"served": OPUS_SERVED})
        self.assertEqual(lab.run(prompt, "--model", OPUS).returncode, 0)
        self.assertEqual(
            [(c["model_api"], c["own_address"], c["address"]) for c in lab.calls()],
            [(MODEL, None, PROXY_URL)] * 2 + [(OPUS, declared, ADAPTER_URL)] * 2,
        )

        lab = self.lab()
        lab.allow_opus()
        lab.declare_in_entry(f"model_api: {OPUS}\n")
        done = lab.run(lab.prompt("good"), "--model", OPUS)
        self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
        self.assertEqual([p.split(":")[0] for p in json.loads(done.stdout)["problems"]], ["entry"])
        self.assert_nothing_started(lab)

    def test_another_model_answering_stops_the_batch_and_is_not_compared(self) -> None:
        lab = self.lab(first={"served": "gemini-4-neon", "score": 1.0}, baseline={"served": OPUS_SERVED})
        lab.allow_opus()
        lab.config["limits"]["max_active"] = 1
        lab.save()
        self.assertEqual(lab.run(lab.prompt("first"), lab.prompt("later"), "--model", OPUS).returncode, 1)
        summary = lab.summary()
        self.assertEqual(summary["prompts"][0]["attempts"][0]["outcome"], "model_mismatch")
        self.assertEqual(summary["prompts"][1]["attempts"][0]["outcome"], "not_submitted")
        self.assertEqual({p["comparison"]["status"] for p in summary["prompts"]}, {"withheld"})
        self.assertNotIn("later", lab.keys())

    def test_models_never_share_runs(self) -> None:
        lab = self.lab(good={"score": 0.75})
        prompt = lab.prompt("good")
        self.assertEqual(lab.run(prompt).returncode, 0)
        default = lab.summary()
        lab.allow_opus()
        lab.set_behavior(baseline={"served": OPUS_SERVED}, good={"served": OPUS_SERVED})
        self.assertEqual(lab.run(prompt, "--model", OPUS).returncode, 0)
        self.assertEqual([c["model_api"] for c in lab.calls()], [MODEL] * 2 + [OPUS] * 2)
        self.assertEqual({c["changed"] == [] for c in lab.calls()[:2]}, {True, False})
        other = lab.summary()
        attempts = [{a["attempt"] for row in (s["baseline"], *s["prompts"]) for a in row["attempts"]}
                    for s in (default, other)]
        self.assertFalse(attempts[0] & attempts[1])

        # Naming the default is the same batch as not naming it.
        self.assertEqual(lab.run(prompt, "--model", MODEL).returncode, 0)
        self.assertEqual((len(lab.calls()), lab.summary()), (4, default))

    def test_recovery_on_the_chosen_model_does_not_grade_again(self) -> None:
        lab = self.lab(a={"served": OPUS_SERVED}, baseline={"served": OPUS_SERVED})
        lab.config["model"] = {"id": OPUS, "served_as": OPUS_SERVED, "reasoning_effort": "high"}
        lab.config["route"] = {"env_file": "adapter.env", "model_base_url": ADAPTER_URL}
        lab.authorization["models"] = {OPUS: ADAPTER_URL}
        lab.save()
        prompt = lab.prompt("a")
        self.crash(lab, "saved", prompt, model=OPUS)
        kept = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in lab.state.glob("proof/*/1/**/*") if p.is_file()}
        self.assertTrue(kept)
        self.assertEqual(lab.run(prompt, "--model", OPUS).returncode, 0)
        self.assertEqual(lab.keys(), ["a", "baseline"])
        self.assertEqual({p: (p.read_bytes(), p.stat().st_mtime_ns) for p in kept}, kept)
        self.assertEqual(lab.summary()["totals"]["scores_verified"], 2)

    # Restart and concurrency

    def test_rerun_starts_nothing_and_a_label_repeats_on_purpose(self) -> None:
        lab = self.lab(good={"score": 0.75})
        prompt = lab.prompt("good")
        self.assertEqual(lab.run(prompt).returncode, 0)
        first = lab.summary()
        self.assertEqual(lab.run(prompt).returncode, 0)
        self.assertEqual(len(lab.calls()), 2)
        self.assertEqual(lab.summary(), first)
        self.assertEqual(lab.run(prompt, "--repeat-label", "again").returncode, 0)
        self.assertEqual(len(lab.calls()), 4)
        self.assertNotEqual(lab.summary()["batch"], first["batch"])

    def test_the_batch_finishes_when_the_command_that_started_it_dies(self) -> None:
        lab = self.lab(a={"hold": True}, b={}, c={})
        lab.hold()
        front = lab.start(lab.prompt("a"), lab.prompt("b"), lab.prompt("c"))
        wait_for(lab.calls)
        front.kill()
        front.wait()
        lab.let_go()
        wait_for(lambda: list(lab.state.glob("batches/*/summary.json")))
        self.assertEqual(lab.summary()["status"], "complete")
        self.assertEqual(lab.keys(), ["a", "b", "baseline", "c"])

    def test_killed_runner_is_replaced_without_a_second_run(self) -> None:
        lab = self.lab(a={"hold": True}, b={})
        lab.hold()
        prompts = lab.prompt("a"), lab.prompt("b")
        front = lab.start(*prompts)
        wait_for(lambda: "a" in lab.keys() and any(e["event"] == "started" for e in lab.events()))
        kill(lab.runner_pids()[0])
        front.wait(300)
        self.assertEqual(list(lab.state.glob("batches/*/summary.json")), [])
        lab.let_go()
        done = lab.run(*prompts)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(lab.keys(), ["a", "b", "baseline"])

    def test_two_commands_at_once_share_one_batch(self) -> None:
        lab = self.lab()
        prompts = lab.prompt("a"), lab.prompt("b"), lab.prompt("c")
        both = [lab.start(*prompts), lab.start(*prompts)]
        self.assertEqual([p.wait(300) for p in both], [0, 0])
        self.assertEqual(lab.keys(), ["a", "b", "baseline", "c"])
        self.assertLessEqual(lab.peak(), 2)

    def crash(self, lab: Lab, when: str, *prompts: str, model: str | None = None) -> None:
        """Ends the runner hard at one exact point of the first submission or result."""
        code = textwrap.dedent("""
            import os, subprocess, sys
            from pathlib import Path
            from tools.prompt_pipeline import config, controller, proof, store
            dying_worker = (
                "import os, pathlib, sys; from tools.prompt_pipeline import worker; "
                "worker.subprocess.Popen = lambda *a, **k: os._exit(9); worker.main(pathlib.Path(sys.argv[1]))"
            )
            when, path, model, *sources = sys.argv[1:]
            real = controller.start_detached
            def start(*args):
                if when == "before":
                    os._exit(9)
                if when == "during":
                    subprocess.run([sys.executable, "-c", dying_worker, str(args[1])])
                    os._exit(9)
                real(*args)
                os._exit(9)
            grade = controller.grade
            if when == "saving":
                proof.write_json = lambda *a: os._exit(9)
            elif when == "saved":
                controller.grade = lambda *a: (grade(*a), os._exit(9))
            elif when == "finished":
                append = store.append_jsonl_chained
                def append_and_die(path, row):
                    done = append(path, row)
                    if row["event"] == "finished":
                        os._exit(9)
                    return done
                store.append_jsonl_chained = append_and_die
            else:
                controller.start_detached = start
            problems = []
            settings = config.load_settings(Path(path), problems, model or None)
            prompts = config.load_prompts(sources, settings.linter, problems)
            assert not problems, problems
            controller.Controller(settings, prompts).run()
        """)
        done = subprocess.run(
            [sys.executable, "-c", code, when, str(lab.root / "config.json"), model or "", *prompts],
            cwd=REPO_ROOT, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=300, check=False,
        )
        self.assertEqual(done.returncode, 9, done.stderr)

    def test_crash_before_submission_starts_the_run_once(self) -> None:
        lab = self.lab()
        prompt = lab.prompt("a")
        self.crash(lab, "before", prompt)
        self.assertEqual([e["event"] for e in lab.events()], ["batch_planned", "reserved"])
        self.assertEqual(lab.calls(), [])
        self.assertEqual(lab.run(prompt).returncode, 0)
        self.assertEqual(lab.keys(), ["a", "baseline"])
        self.assertIn("launch_voided", [e["event"] for e in lab.events()])

    def test_crash_during_submission_is_unknown_and_never_resubmitted(self) -> None:
        lab = self.lab()
        prompt = lab.prompt("a")
        self.crash(lab, "during", prompt)
        for _ in range(2):
            self.assertEqual(lab.run(prompt).returncode, 1)
            summary = lab.summary()
            self.assertEqual(summary["baseline"]["attempts"][0]["outcome"], "uncertain")
            self.assertEqual(summary["prompts"][0]["comparison"]["status"], "withheld")
            self.assertEqual(lab.keys(), ["a"])

    def test_crash_after_submission_picks_up_the_same_job(self) -> None:
        lab = self.lab()
        prompt = lab.prompt("a")
        self.crash(lab, "after", prompt)
        self.assertEqual([e["event"] for e in lab.events()], ["batch_planned", "reserved"])
        self.assertEqual(lab.run(prompt).returncode, 0)
        self.assertEqual(lab.keys(), ["a", "baseline"])
        self.assertNotIn("launch_voided", [e["event"] for e in lab.events()])

    def test_crash_while_or_after_saving_a_result_repeats_nothing(self) -> None:
        for when, left in (("saving", ["1.partial"]), ("saved", ["1"])):
            with self.subTest(when):
                lab = self.lab()
                prompt = lab.prompt("a")
                self.crash(lab, when, prompt)
                self.assertEqual([p.name for p in lab.state.glob("proof/*/*")], left)
                self.assertNotIn("finished", [e["event"] for e in lab.events()])
                self.assertEqual(lab.run(prompt).returncode, 0)
                self.assertEqual(lab.keys(), ["a", "baseline"])
                self.assertEqual(lab.summary()["totals"]["scores_verified"], 2)

    def test_unknown_job_keeps_its_slot_and_containers_and_is_never_resubmitted(self) -> None:
        lab = self.lab(a={"hold": True, "leak": True}, b={})
        lab.config["limits"]["max_active"] = 1
        lab.save()
        lab.hold()
        prompts = lab.prompt("a"), lab.prompt("b")
        front = lab.start(*prompts)
        wait_for(lambda: "a" in lab.keys() and sum(e["event"] == "started" for e in lab.events()) == 2)
        accepted = [e for e in lab.events() if e["event"] == "accepted"][-1]
        kill(accepted["worker_pid"])
        kill(lab.calls()[-1]["pid"])
        self.assertEqual(front.wait(300), 1)
        for _ in range(2):
            summary = lab.summary()
            outcomes = [p["attempts"][0]["outcome"] for p in summary["prompts"]]
            self.assertEqual(outcomes, ["uncertain", "not_submitted"])
            self.assertEqual(summary["stop_reason"], "uncertain_runs_hold_capacity")
            self.assertEqual(lab.keys(), ["a", "baseline"])
            self.assertEqual(lab.stopped(), [])
            self.assertEqual(lab.run(*prompts).returncode, 1)

        # Only the operator can say that it has really stopped.
        launch = lab.state / "attempts" / accepted["attempt"] / "1"
        (launch / "resolved.json").write_text('{"stopped": true}')
        self.assertEqual(lab.run(*prompts).returncode, 1)
        self.assertEqual(lab.keys(), ["a", "b", "baseline"], lab.summary())
        self.assertEqual(lab.summary()["prompts"][0]["attempts"][0]["outcome"], "lost")
        self.assertEqual(len(lab.stopped()), 1)

    def test_status_files_survive_being_read_while_they_are_replaced(self) -> None:
        lab = self.lab()
        path = lab.root / "status.json"
        writer = subprocess.Popen(
            [sys.executable, "-c", "import sys, pathlib; from tools.prompt_pipeline.store import write_json\n"
             "for n in range(400): write_json(pathlib.Path(sys.argv[1]), {'n': n})", str(path)],
            cwd=REPO_ROOT, stdin=subprocess.DEVNULL,
        )
        while writer.poll() is None:
            read_json(path)
        self.assertEqual(writer.returncode, 0)
        self.assertEqual(read_json(path), {"n": 399})

    # Failures and clean-up

    def test_failures_stay_visible_and_do_not_cancel_other_prompts(self) -> None:
        cases = {
            "crash": ({"rc": 3}, "run_failed"),
            "partial": ({"partial": True}, "run_failed"),
            "agent": ({"exception": "NonZeroAgentExitCodeError", "served": None}, "agent_failed"),
            "other": ({"task": "some-other-task"}, "task_mismatch"),
        }
        lab = self.lab(good={"score": 1.0}, **{key: behavior for key, (behavior, _) in cases.items()})
        done = lab.run(*[lab.prompt(key) for key in cases], lab.prompt("good"))
        self.assertEqual(done.returncode, 1)
        summary = lab.summary()
        self.assertEqual(
            [p["attempts"][0]["outcome"] for p in summary["prompts"]],
            [*(outcome for _, outcome in cases.values()), "complete"],
        )
        self.assertEqual([p["mean_score"] for p in summary["prompts"]], [None] * 4 + [1.0])
        self.assertIsNone(summary["stop_reason"])
        # One gap in the batch and nobody wins, however good the score.
        self.assertEqual({p["comparison"]["status"] for p in summary["prompts"]}, {"withheld"})
        self.assertEqual(summary["totals"]["better"], 0)

    def test_timeout_stops_the_run_and_only_its_own_containers(self) -> None:
        lab = self.lab(slow={"seconds": 600, "leak": True})
        lab.config["limits"]["run_timeout_sec"] = 6
        lab.save()
        bystander = "someone-elses-service"
        (lab.world / "containers" / bystander).write_text("x")
        self.assertEqual(lab.run(lab.prompt("slow")).returncode, 1)
        attempt = lab.summary()["prompts"][0]["attempts"][0]
        self.assertEqual(attempt["outcome"], "timed_out")
        trial = next(c["trial"] for c in lab.calls() if c["key"] == "slow")
        self.assertEqual(lab.stopped(), [f"{trial.lower()}__env-main-1"])
        self.assertEqual(attempt["released_containers"], lab.stopped())
        self.assertTrue((lab.world / "containers" / bystander).exists())

    def test_lost_access_stops_new_runs_once_and_is_not_retried(self) -> None:
        lab = self.lab(denied={"rc": 1, "stderr": "huggingface_hub.errors.GatedRepoError: 403 Client Error"})
        lab.config["limits"]["max_active"] = 1
        lab.save()
        prompts = lab.prompt("denied"), lab.prompt("later")
        done = lab.run(*prompts)
        self.assertEqual(done.returncode, 1)
        self.assertEqual(done.stdout.count("stopped   new submissions: access_denied"), 1)
        self.assertEqual(
            [p["attempts"][0]["outcome"] for p in lab.summary()["prompts"]], ["access_denied", "not_submitted"]
        )
        again = lab.run(*prompts)
        self.assertEqual(again.returncode, 2)
        self.assertIn("access was denied earlier", again.stdout)
        self.assertEqual(lab.keys(), ["baseline", "denied"])

    def test_a_crash_right_after_lost_access_does_not_forget_it(self) -> None:
        lab = self.lab(baseline={"rc": 1, "stderr": "huggingface_hub.errors.GatedRepoError: 403 Client Error"})
        lab.config["limits"]["max_active"] = 1
        lab.save()
        prompt = lab.prompt("later")
        self.crash(lab, "finished", prompt)
        self.assertEqual(lab.events()[-1]["outcome"], "access_denied")
        again = lab.run(prompt)
        self.assertEqual(again.returncode, 2, again.stdout)
        self.assertIn("access was denied earlier", again.stdout)
        self.assertEqual(lab.keys(), ["baseline"])

    def test_lost_access_recorded_by_an_earlier_version_still_counts(self) -> None:
        lab = self.lab()
        path = lab.root / "old.jsonl"
        Ledger(path).append("access_denied", attempt="a", authorization_sha256="f" * 64)
        self.assertEqual(Ledger(path).denied_authorizations, {"f" * 64})

    def test_the_example_run_limit_covers_a_full_official_run(self) -> None:
        lab = self.lab()
        example = json.loads((REPO_ROOT / "tools/prompt_pipeline/config.example.json").read_text(encoding="utf-8"))
        limit = example["limits"]["run_timeout_sec"]

        def reason(needed_sec: int) -> str | None:
            launch = lab.root / f"run-{needed_sec}"
            (launch / "raw").mkdir(parents=True)
            request = {"attempt": "invented", "command": [], "cwd": ".", "env": {}, "timeout_sec": limit}
            (launch / "request.json").write_text(json.dumps(request), encoding="utf-8")

            class Child:
                pid, returncode = 4321, 0

                def wait(self, timeout: float) -> int:
                    if needed_sec > timeout:
                        raise subprocess.TimeoutExpired("official run", timeout)
                    return 0

            with mock.patch.object(worker.subprocess, "Popen", return_value=Child()), \
                    mock.patch.object(worker, "_stop_tree"), mock.patch.object(worker, "OsLock"):
                self.assertEqual(worker.main(launch), 0)
            return read_json(launch / "exit.json")["reason"]

        # The official limits: 6 h for the agent and 1 h for building. Then 2 h to grade and clean up.
        agent, build, rest = 21600, 3600, 7200
        self.assertIsNone(reason(agent))
        self.assertIsNone(reason(agent + build))
        self.assertIsNone(reason(agent + build + rest))
        self.assertEqual(reason(agent + build + rest + 1), "timeout")

    def test_a_timeout_leaves_the_official_clean_up_its_two_minutes(self) -> None:
        def stop(cleanup_sec: int) -> list[str]:
            sent = []

            class Child:
                pid = 4321

                def wait(self, timeout: float | None = None) -> int:
                    if timeout is not None and cleanup_sec >= timeout:
                        raise subprocess.TimeoutExpired("official run", timeout)
                    return 0

            posix = SimpleNamespace(name="posix", killpg=lambda pid, sig: sent.append(sig))
            signals = SimpleNamespace(SIGINT="interrupt", SIGKILL="kill")
            with mock.patch.object(worker, "os", posix), mock.patch.object(worker, "signal", signals):
                worker._stop_tree(Child())
            return sent

        # The official runner allows itself 120 s and then sweeps up.
        self.assertEqual(stop(120), ["interrupt"])
        self.assertEqual(stop(150), ["interrupt"])
        self.assertEqual(stop(3600), ["interrupt", "kill"])
        self.assertGreater(controller.STOP_ALLOWANCE_SEC, worker.TERM_GRACE_SEC)

    def test_approval_expiring_mid_batch_settles_started_work_only(self) -> None:
        lab = self.lab(baseline={"hold": True})
        lab.hold()
        lab.config["limits"]["max_active"] = 1
        expires = datetime.now(timezone.utc) + timedelta(seconds=20)
        lab.authorization["expires_utc"] = expires.isoformat()
        lab.save()
        front = lab.start(lab.prompt("a"), lab.prompt("b"))
        wait_for(lab.calls)
        wait_for(lambda: datetime.now(timezone.utc) > expires)
        lab.let_go()
        self.assertEqual(front.wait(300), 1)
        summary = lab.summary()
        self.assertEqual(summary["baseline"]["status"], "complete")
        self.assertEqual([p["attempts"][0]["outcome"] for p in summary["prompts"]], ["not_submitted"] * 2)
        self.assertIn("expired", summary["stop_reason"])
        self.assertEqual(lab.keys(), ["baseline"])
        log = next(lab.state.glob("runners/*/runner.log")).read_text(encoding="utf-8")
        self.assertEqual(log.count("stopped   new submissions"), 1)

    def test_stop_file_settles_started_work_only(self) -> None:
        lab = self.lab(a={"hold": True})
        lab.hold()
        lab.config["limits"]["max_active"] = 1
        lab.save()
        front = lab.start(lab.prompt("a"), lab.prompt("b"))
        wait_for(lambda: "a" in lab.keys())
        (lab.state / "STOP").touch()
        lab.let_go()
        self.assertEqual(front.wait(300), 1)
        summary = lab.summary()
        self.assertEqual([p["attempts"][0]["outcome"] for p in summary["prompts"]], ["complete", "not_submitted"])
        self.assertIn("STOP", summary["stop_reason"])
        self.assertEqual(lab.keys(), ["a", "baseline"])

    def test_admission_waits_for_memory_and_for_other_peoples_tasks(self) -> None:
        for reason, setup in {
            "admission_docker_memory": lambda lab: lab.set_memory(docker_avail_mib=1900),
            "admission_host_memory": lambda lab: lab.set_memory(host_avail_mib=3000),
            "admission_commit_memory": lambda lab: lab.set_memory(commit_used_mib=51000),
            "admission_external_task_container": lambda lab: (
                lab.world / "containers" / "foreign__abc__env-main-1").write_text("x"),
        }.items():
            with self.subTest(reason=reason):
                lab = self.lab()
                setup(lab)
                self.assertEqual(lab.run(lab.prompt("a")).returncode, 1)
                self.assertEqual(lab.summary()["stop_reason"], reason)
                self.assertEqual((lab.calls(), lab.stopped()), ([], []))

    def test_waiting_for_our_own_run_never_uses_up_the_admission_wait(self) -> None:
        lab = self.lab(baseline={"seconds": 3})
        lab.set_memory(docker_avail_mib=2500)  # room for one run at a time
        self.assertEqual(lab.run(lab.prompt("a"), lab.prompt("b")).returncode, 0)
        self.assertEqual((lab.keys(), lab.peak()), (["a", "b", "baseline"], 1))

    def test_our_own_container_starting_during_the_check_is_not_a_stranger(self) -> None:
        lab = self.lab(baseline={"hold": True})
        lab.hold()
        (lab.world / "late-list").touch()  # docker answers only once the first run is up
        front = lab.start(lab.prompt("a"))
        wait_for(lambda: len(lab.calls()) == 2)
        (lab.world / "late-list").unlink()
        lab.let_go()
        self.assertEqual(front.wait(300), 0)

    # A finished run is not yet a proven score

    def test_a_total_with_an_unexplained_number_is_a_finished_run_without_a_proven_score(self) -> None:
        lab = self.lab(good={"score": 0.75, "totals_only": True, "extra": {"mystery": 0.125}})
        self.assertEqual(lab.run(lab.prompt("good")).returncode, 1)
        summary = lab.summary()
        row = summary["prompts"][0]
        attempt = row["attempts"][0]
        self.assertEqual((attempt["outcome"], attempt["score"]), ("complete", None))
        check = attempt["score_check"]
        self.assertEqual((check["status"], check["reason"]), ("unverified", "components_missing"))
        self.assertEqual(check["unexplained_values"], 1)
        self.assertIn("score_map", check["next_step"])
        self.assertNotIn("0.75", json.dumps(summary))
        self.assertEqual(row["comparison"]["reasons"], ["batch_incomplete", "candidate_score_unverified"])
        self.assertEqual((row["mean_score"], summary["totals"]["better"]), (None, 0))
        self.assertEqual((summary["totals"]["runs_completed"], summary["totals"]["scores_verified"]), (2, 1))

    def test_a_result_that_could_not_be_saved_is_saved_by_the_next_command(self) -> None:
        lab = self.lab(good={"score": 0.75, "block_proof": True, "leak": True})
        prompt = lab.prompt("good")
        self.assertEqual(lab.run(prompt).returncode, 1)
        summary = lab.summary()
        attempt = summary["prompts"][0]["attempts"][0]
        self.assertEqual((attempt["outcome"], attempt["score"]), ("complete", None))
        self.assertEqual(attempt["score_check"]["reason"], "evidence_not_saved")
        self.assertEqual(len(lab.stopped()), 1, "a failed save must not leave containers running")

        (lab.state / "proof" / attempt["attempt"]).unlink()
        self.assertEqual(lab.run(prompt).returncode, 0)
        self.assertEqual(lab.summary()["prompts"][0]["mean_score"], 0.75)
        self.assertEqual(lab.keys(), ["baseline", "good"])

    # The list of expected checks is fixed before launch

    def test_a_list_corrected_after_a_run_neither_certifies_nor_repeats_it(self) -> None:
        lab = self.lab(a={"score": 0.75}, b={"score": 0.25})
        lab.config["limits"]["max_active"] = 1
        items = lab.expected["items"]
        items["design-2"] = items["design-1"]
        lab.save()
        prompts = lab.prompt("a"), lab.prompt("b")
        self.assertEqual(lab.run(*prompts).returncode, 1)
        self.assertEqual(lab.summary()["stop_reason"], "components_missing")
        self.assertEqual(len(lab.calls()), 1, "no further run is spent while no score can be read")
        before = self.records(lab)

        del items["design-2"]
        lab.save()
        done = lab.run(*prompts)
        self.assertEqual(done.returncode, 2)
        self.assertIn("put the original back", done.stdout)
        self.assertEqual((self.records(lab), len(lab.calls())), (before, 1))
        code, report = lab.audit()
        self.assertEqual((code, report["scores_verified"]), (1, 0))
        self.assertEqual(self.records(lab), before)

    def records(self, lab: Lab) -> dict[str, bytes]:
        kept = [lab.state / "ledger.jsonl", *(lab.state / "contracts").glob("*"), *(lab.state / "evidence").glob("*")]
        return {str(path): path.read_bytes() for path in kept}

    def test_a_missing_item_is_noticed_although_the_average_stays_the_same(self) -> None:
        # Both designs score exactly 0.25, so leaving one out changes no total.
        lab = self.lab(baseline={"score": 0.25}, short={"score": 0.25, "omits": "design-1"})
        self.assertEqual(lab.run(lab.prompt("short")).returncode, 1)
        summary = lab.summary()
        self.assertEqual(summary["baseline"]["mean_score"], 0.25)
        row = summary["prompts"][0]
        self.assertEqual((row["mean_score"], row["attempts"][0]["score_check"]["reason"]), (None, "components_missing"))

    def test_the_list_is_bound_before_the_run_and_must_stay_untouched(self) -> None:
        lab = self.lab(baseline={"hold": True})
        lab.config["limits"]["max_active"] = 1
        lab.save()
        prompt = lab.prompt("good")
        lab.hold()
        front = lab.start(prompt)
        wait_for(lambda: len(lab.calls()) == 1)
        [listed] = (lab.state / "contracts").glob("*.json")
        reserved = [event for event in lab.events() if event["event"] == "reserved"]
        self.assertEqual([event["contract_sha256"] for event in reserved], [listed.stem])
        listed.write_text(listed.read_text().replace('"check-7"', '"check-9"'))
        lab.let_go()
        self.assertEqual(front.wait(300), 1)
        summary = lab.summary()
        self.assertEqual((summary["stop_reason"], lab.keys()), ("list_changed", ["baseline"]))
        self.assertIsNone(summary["baseline"]["mean_score"])

    def test_no_run_starts_when_the_list_cannot_be_kept(self) -> None:
        lab = self.lab()
        lab.state.mkdir()
        (lab.state / "contracts").write_text("in the way")
        self.assertEqual(lab.run(lab.prompt("good")).returncode, 1)
        self.assertEqual((lab.summary()["stop_reason"], lab.calls()), ("list_not_saved", []))
        self.assertNotIn("reserved", [event["event"] for event in lab.events()])

    def test_a_run_from_before_lists_were_bound_is_never_repeated_or_certified(self) -> None:
        lab = self.lab(good={"score": 0.75})
        prompt = lab.prompt("good")
        self.assertEqual(lab.run(prompt).returncode, 0)
        # The ledger as an earlier version would have written it.
        ledger = lab.state / "ledger.jsonl"
        events = lab.events()
        ledger.unlink()
        for event in events:
            for key in ("prev_hash", "hash", "row_hash", "entry_hash", "contract_sha256"):
                event.pop(key, None)
            append_jsonl_chained(ledger, event)
        before = self.records(lab)
        done = lab.run(prompt)
        self.assertEqual(done.returncode, 2)
        self.assertIn("before lists were fixed at launch", done.stdout)
        code, report = lab.audit()
        self.assertEqual((code, report["scores_verified"], report["finished"]), (1, 0, 2))
        for row in report["attempts"]:
            check = row["score_check"]
            self.assertEqual((check["status"], check["reason"]), ("unverified", "no_list_before_launch"))
            self.assertNotIn("score", check)
            self.assertIsNone(row["same_as_recorded"])
        self.assertEqual((self.records(lab), len(lab.calls())), (before, 2))

    def test_a_started_run_is_settled_under_its_own_list_when_the_config_changed(self) -> None:
        lab = self.lab(baseline={"hold": True}, good={"hold": True})
        lab.config["limits"]["max_active"] = 1
        lab.save()
        prompt = lab.prompt("good")
        lab.hold()
        front = lab.start(prompt)
        wait_for(lambda: len(lab.calls()) == 1)
        for pid in lab.runner_pids():
            kill(pid)
        front.wait(60)
        lab.expected["items"]["design-0"]["check-1"] = True
        lab.save()
        lab.let_go()
        self.assertEqual(lab.run(prompt).returncode, 1)
        summary = lab.summary()
        self.assertIn("put the original back", summary["stop_reason"])
        self.assertEqual((summary["baseline"]["mean_score"], lab.keys()), (0.5, ["baseline"]))

    # What leaves the private state folder

    def test_the_screen_shows_proven_totals_only(self) -> None:
        lab = self.lab(good={"score": 0.75}, odd={"score": 0.8125, "omits": "design-1", "stderr": "secret-stream"})
        done = lab.run(lab.prompt("good", "secret-name"), lab.prompt("odd"))
        shown = done.stdout + done.stderr + json.dumps(lab.audit()[1])
        self.assertIn('"mean_score": 0.75', done.stdout)
        self.assertIn("components_missing", done.stdout)
        for private in ("secret", "design-", "check-", "0.8125", "invented pretend note"):
            self.assertNotIn(private, shown)

    def test_a_crash_shows_a_fixed_code_only(self) -> None:
        lab = self.lab()
        prompt = lab.prompt("good")
        lab.state.mkdir()
        (lab.state / "ledger.jsonl").write_text('{"event": "secret-event"}\n')
        done = lab.run(prompt)
        self.assertEqual((done.returncode, lab.calls()), (1, []))
        self.assertIn("Stopped: ledger_corrupt.", done.stdout)
        audited = lab.run("--audit")
        self.assertEqual(audited.returncode, 2)
        (lab.state / "ledger.jsonl").unlink()
        (lab.state / "ledger.jsonl").mkdir()
        odd = lab.run(prompt)
        self.assertEqual((odd.returncode, lab.calls()), (1, []))
        for shown in (done, audited, odd):
            self.assertNotIn("secret", shown.stdout + shown.stderr)
            self.assertNotIn("Traceback", shown.stdout + shown.stderr)

    def test_saved_scores_are_proven_again_after_the_working_copies_are_gone(self) -> None:
        lab = self.lab(good={"score": 0.75, "extra": {"mystery": 0.125}})
        prompt = lab.prompt("good")
        self.assertEqual(lab.run(prompt).returncode, 0)
        for name in ("attempts", "runners"):
            shutil.rmtree(lab.state / name, onerror=lambda f, p, _: (os.chmod(p, 0o700), f(p)))
        for name in ("ple-src", "entry-src", "input"):
            os.rename(lab.root / name, lab.root / f"{name}-gone")
        code, report = lab.audit()
        self.assertEqual((code, report["scores_verified"], report["finished"]), (0, 2, 2))
        good = next(row for row in report["attempts"] if row["arm"] != "baseline")
        self.assertEqual((good["score_check"]["score"], good["score_check"]["unexplained_values"]), (0.75, 1))
        self.assertEqual((good["model"], good["same_as_recorded"]), ("gemini-4-neon", True))
        self.assertEqual(good["scorer_revision"], lab.config["scorer"]["revision"])
        self.assertEqual(good["job_id"], lab.summary()["prompts"][0]["attempts"][0]["job_id"])

        saved = next((lab.state / "proof" / good["attempt"]).glob("1/files/*/verifier/grade.json"))
        saved.write_text(saved.read_text().replace('"check-7": true', '"check-7": false'))
        code, report = lab.audit()
        self.assertEqual((code, report["scores_verified"]), (1, 1))
        for name in ("ple-src", "entry-src", "input"):
            os.rename(lab.root / f"{name}-gone", lab.root / name)
        self.assertEqual(lab.run(prompt).returncode, 1)
        row = lab.summary()["prompts"][0]
        self.assertEqual(row["attempts"][0]["score_check"]["reason"], "proof_changed")
        self.assertEqual(row["comparison"]["reasons"], ["batch_incomplete", "candidate_score_unverified"])
        self.assertEqual(lab.keys(), ["baseline", "good"])

    # Honest comparisons

    def test_a_real_zero_is_a_score(self) -> None:
        lab = self.lab(zero={"score": 0.0})
        self.assertEqual(lab.run(lab.prompt("zero")).returncode, 0)
        row = lab.summary()["prompts"][0]
        self.assertEqual((row["mean_score"], row["comparison"]["mean_delta"]), (0.0, -0.5))

    def test_a_measured_solver_failure_keeps_its_proven_score(self) -> None:
        cases = {
            "nothing-left": ({"score": 0.0, "no_deliverable": True}, 0.0, False, False),
            "out-of-time": ({"score": 0.25, "exception": "AgentTimeoutError"}, 0.25, True, True),
            "token-limit": (
                {"score": 0.0, "exception": "OutputTokenExceededError", "no_deliverable": True}, 0.0, True, False),
            "bad-exit": ({"score": 0.75, "exception": "NonZeroAgentExitCodeError"}, 0.75, True, True),
        }
        lab = self.lab(**{key: case[0] for key, case in cases.items()})
        prompts = [lab.prompt(key) for key in cases]
        done = lab.run(*prompts)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        summary = lab.summary()
        for row, (_, score, solver_failed, accepted) in zip(summary["prompts"], cases.values(), strict=True):
            with self.subTest(row["name"]):
                attempt = row["attempts"][0]
                self.assertEqual((attempt["outcome"], attempt["score"]), ("complete", score))
                self.assertEqual(attempt["score_check"]["status"], "verified")
                self.assertEqual((attempt["solver_failed"], attempt["artifacts_accepted"]), (solver_failed, accepted))
                self.assertEqual(
                    row["comparison"], {"status": "compared", "matched_pairs": 1, "mean_delta": score - 0.5})
        self.assertEqual((summary["totals"]["better"], summary["totals"]["worse"]), (1, 3))
        self.assertEqual(lab.run(*prompts).returncode, 0)
        self.assertEqual(len(lab.calls()), 5)

    def test_a_failure_without_a_measured_and_proven_score_is_never_a_score(self) -> None:
        empty = {"score": 0.0, "no_deliverable": True}
        cases = {
            "evaluator-broke": ({"exception": "InfraError"}, "run_failed"),
            "cut-off": ({"exception": "CancelledError", "score": 0.0}, "run_failed"),
            "checks-broke": ({"grader_failed": True}, "run_failed"),
            "no-reward": ({"exception": "AgentTimeoutError", "partial": True}, "run_failed"),
            "no-record": ({**empty, "no_record": True}, "run_failed"),
            "other-trial": ({**empty, "row": {"trial": "attempt1/jobs/dev/another"}}, "run_failed"),
            "other-task": ({**empty, "row": {"id": "another-task"}}, "run_failed"),
            "other-exit": ({**empty, "exit": 130}, "run_failed"),
            "other-reward": ({**empty, "row": {"reward": 0.5}}, "not_measured"),
            "said-unmeasured": ({"exit": 0, "row": {"measured": False}}, "not_measured"),
            "refused-files": ({**empty, "exit": 0}, "artifacts_rejected"),
            "no-model": ({**empty, "exception": "NonZeroAgentExitCodeError", "served": None}, "agent_failed"),
            "no-items": ({**empty, "totals_only": True}, "complete"),
        }
        lab = self.lab(**{key: behavior for key, (behavior, _) in cases.items()})
        self.assertEqual(lab.run(*[lab.prompt(key) for key in cases]).returncode, 1)
        summary = lab.summary()
        self.assertIsNone(summary["stop_reason"])
        for row, (_, outcome) in zip(summary["prompts"], cases.values(), strict=True):
            with self.subTest(row["name"]):
                self.assertEqual((row["attempts"][0]["outcome"], row["attempts"][0]["score"]), (outcome, None))
                self.assertEqual((row["mean_score"], row["comparison"]["status"]), (None, "withheld"))
        self.assertEqual(summary["totals"]["scores_verified"], 1)

    def test_an_unreadable_failed_solver_never_stops_the_other_prompts(self) -> None:
        cases = {
            "nothing-left": ({"score": 0.0, "no_deliverable": True, "totals_only": True}, "components_missing"),
            "out-of-time": ({"score": 0.25, "exception": "AgentTimeoutError", "value": "none"}, "components_malformed"),
        }
        for name, (behavior, reason) in cases.items():
            with self.subTest(name, first="baseline"):
                lab = self.lab(baseline=behavior)
                lab.config["limits"]["max_active"] = 1
                lab.save()
                prompts = lab.prompt("a"), lab.prompt("b")
                self.assertEqual(lab.run(*prompts).returncode, 1)
                summary = lab.summary()
                self.assertEqual((lab.calls()[0]["key"], lab.keys()), ("baseline", ["a", "b", "baseline"]))
                self.assertIsNone(summary["stop_reason"])
                attempt = summary["baseline"]["attempts"][0]
                self.assertEqual((attempt["score"], attempt["score_check"]["reason"]), (None, reason))
                self.assertEqual([p["mean_score"] for p in summary["prompts"]], [0.5, 0.5])
                for row in summary["prompts"]:
                    self.assertEqual(row["comparison"]["status"], "withheld")
                    self.assertIn("baseline_score_unverified", row["comparison"]["reasons"])
                self.assertEqual(lab.run(*prompts).returncode, 1)
                self.assertEqual(len(lab.calls()), 3)

            with self.subTest(name, first="a prompt"):
                lab = self.lab(baseline={"hold": True}, empty=behavior)
                lab.hold()
                front = lab.start(lab.prompt("empty"), lab.prompt("later"))
                wait_for(lambda: "later" in lab.keys())
                lab.let_go()
                self.assertEqual(front.wait(300), 1)
                summary = lab.summary()
                self.assertIsNone(summary["stop_reason"])
                self.assertEqual([p["mean_score"] for p in summary["prompts"]], [None, 0.5])
                self.assertEqual({p["comparison"]["status"] for p in summary["prompts"]}, {"withheld"})

    def test_an_unreadable_healthy_run_still_stops_after_an_empty_one(self) -> None:
        lab = self.lab(baseline={"score": 0.0, "no_deliverable": True, "totals_only": True}, a={"totals_only": True})
        lab.config["limits"]["max_active"] = 1
        lab.save()
        self.assertEqual(lab.run(lab.prompt("a"), lab.prompt("later")).returncode, 1)
        summary = lab.summary()
        self.assertEqual((summary["stop_reason"], lab.keys()), ("components_missing", ["a", "baseline"]))
        self.assertEqual(summary["prompts"][1]["attempts"][0]["outcome"], "not_submitted")

    def test_an_artifact_check_that_could_not_run_is_not_a_rejection(self) -> None:
        lab = self.lab(baseline={"score": 0.0, "no_deliverable": True})
        self.assertEqual(lab.run(lab.prompt("good")).returncode, 0)
        attempt = lab.summary()["baseline"]["attempts"][0]
        self.assertIs(attempt["artifacts_accepted"], False)
        launch = lab.state / "attempts" / attempt["attempt"] / "1"
        request = read_json(launch / "request.json")
        request["artifact_check"] = [str(lab.root / "no-such-program")]
        finish = read_json(launch / "exit.json")
        binding = read_json(lab.state / "proof" / attempt["attempt"] / "1" / "manifest.json")
        again = grade(lab.state, launch, binding, request, finish)
        self.assertEqual((again["outcome"], again["artifacts_accepted"]), ("complete", None))

    def test_a_measured_failure_that_lost_access_or_does_not_add_up_stops_the_batch(self) -> None:
        cases = {
            "denied": (
                {"score": 0.0, "exception": "NonZeroAgentExitCodeError", "message": "AuthenticationError"},
                "access_denied", "access_denied"),
            "denied-and-empty": (
                {"score": 0.0, "no_deliverable": True, "stderr": "401 Unauthorized"}, "access_denied", "access_denied"),
            "wrong-items": (
                {"score": 0.25, "exception": "AgentTimeoutError", "value": 0.9}, "complete", "score_mismatch"),
            "other-model": (
                {"score": 0.0, "exception": "AgentTimeoutError", "served": "gemini-lite"},
                "model_mismatch", "model_mismatch"),
        }
        for key, (behavior, outcome, stop) in cases.items():
            with self.subTest(key):
                lab = self.lab(**{key: behavior})
                lab.config["limits"]["max_active"] = 1
                lab.save()
                self.assertEqual(lab.run(lab.prompt(key), lab.prompt("later")).returncode, 1)
                summary = lab.summary()
                attempts = [p["attempts"][0] for p in summary["prompts"]]
                self.assertEqual([a["outcome"] for a in attempts], [outcome, "not_submitted"])
                self.assertEqual((attempts[0]["score"], summary["stop_reason"]), (None, stop))
                self.assertEqual({p["comparison"]["status"] for p in summary["prompts"]}, {"withheld"})
                self.assertNotIn("later", lab.keys())

    def test_untrustworthy_results_are_not_compared(self) -> None:
        cases = {
            "failed baseline": ({"baseline": {"rc": 1}}, "complete", "baseline_not_complete"),
            "other model": ({"good": {"served": "gemini-lite"}}, "model_mismatch", "candidate_not_complete"),
            "score does not add up": ({"good": {"value": 0.9}}, "complete", "candidate_score_unverified"),
            "another input folder": (
                {"good": {"recorded_dir": "elsewhere"}}, "input_unconfirmed", "candidate_not_complete"),
            "no word on the input": ({"good": {"records": False}}, "input_unconfirmed", "candidate_not_complete"),
            "input edited during the run": ({"good": {"edits_input": True}}, "input_changed", "candidate_not_complete"),
            "one result used twice": (
                {"good": {"result_id": "same"}, "baseline": {"result_id": "same"}}, "complete", "repeated_official_result",
            ),
        }
        for name, (behavior, outcome, reason) in cases.items():
            with self.subTest(name):
                lab = self.lab(**behavior)
                self.assertEqual(lab.run(lab.prompt("good")).returncode, 1)
                row = lab.summary()["prompts"][0]
                self.assertEqual(row["attempts"][0]["outcome"], outcome)
                self.assertEqual(row["comparison"]["status"], "withheld")
                self.assertIn(reason, row["comparison"]["reasons"])

    def test_simulated_evidence_is_never_compared(self) -> None:
        lab = self.lab("offline-fixture", good={"score": 1.0})
        self.assertEqual(lab.run(lab.prompt("good")).returncode, 0)
        summary = lab.summary()
        self.assertEqual(summary["evidence_class"], "offline-fixture")
        self.assertEqual(
            summary["prompts"][0]["comparison"], {"status": "withheld", "reasons": ["simulated_evidence"]}
        )

    def test_edited_evidence_is_not_compared(self) -> None:
        lab = self.lab(good={"score": 0.5})
        prompt = lab.prompt("good")
        self.assertEqual(lab.run(prompt).returncode, 0)
        attempt = lab.summary()["prompts"][0]["attempts"][0]["attempt"]
        path = lab.state / "evidence" / f"{attempt}.json"
        path.write_text(path.read_text().replace('"reported_reward": 0.5', '"reported_reward": 0.9'))
        self.assertEqual(lab.run(prompt).returncode, 1)
        row = lab.summary()["prompts"][0]
        self.assertEqual(row["attempts"][0]["outcome"], "evidence_changed")
        self.assertEqual(row["comparison"]["status"], "withheld")

    def test_a_changed_setting_never_reuses_or_pairs_with_older_runs(self) -> None:
        lab = self.lab(good={"score": 0.75})
        prompt = lab.prompt("good")
        self.assertEqual(lab.run(prompt).returncode, 0)
        lab.config["limits"]["run_timeout_sec"] = 50
        lab.save()
        self.assertEqual(lab.run(prompt).returncode, 0)
        self.assertEqual(lab.keys(), ["baseline", "baseline", "good", "good"])

    def test_evidence_and_summary_hold_no_task_or_prompt_text(self) -> None:
        lab = self.lab()
        self.assertEqual(lab.run(lab.prompt("good")).returncode, 0)
        saved = [lab.state / "ledger.jsonl", *lab.state.glob("evidence/*"), *lab.state.glob("batches/*/*")]
        self.assertEqual(len(saved), 5)
        for path in saved:
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("pretend", text)
            self.assertNotIn("careful engineer", text)


if __name__ == "__main__":
    unittest.main()
