"""Tests for submission.yaml manifest, vendored PLE files, and Wave 11 frozen contracts."""

from __future__ import annotations

import hashlib
from pathlib import Path
import unittest

import yaml

from harness.agent import SYSTEM_PROMPT_PATH, SYSTEM_PROMPT_SHA256, verify_frozen_artifacts
from harness.config import Settings
from harness.gate_bridge import PRE_EXIT_GATE_PATH, PRE_EXIT_GATE_SHA256

ROOT = Path(__file__).resolve().parent.parent

VENDORED_SHA256 = {
    "third_party/ple/protocol.py": "cbf8200aa1f3f807ad0dee02cb3ed67ea08363417c5832bade69bbc22313fa23",
    "third_party/ple/taskbridge.py": "2f15766091ff1be44d58128d690177c7756c75e06650a46f706533e6b31b12a6",
    "third_party/ple/LICENSE": "c71d239df91726fc519c6eb72d318ec65820627232b2f796219e87dcf35d0ab4",
}


class ManifestAndFrozenContractTests(unittest.TestCase):
    def test_submission_yaml_pins_wave11_hydrogen_high_and_valid_schema(self) -> None:
        raw = (ROOT / "submission.yaml").read_bytes()
        self.assertNotIn(b"\r\n", raw, "submission.yaml must use LF endings")
        manifest = yaml.safe_load(raw.decode("utf-8"))
        self.assertIsInstance(manifest, dict)

        self.assertEqual(manifest["name"], "pe-last-exam-agent")
        self.assertEqual(manifest["model_api"], "google-cloud/gemini-4-hydrogen")
        self.assertIn("{src}/requirements.txt", manifest["install"])
        self.assertIn("{src}/serve.py", manifest["serve"])
        self.assertTrue((ROOT / "serve.py").is_file())
        self.assertTrue((ROOT / "requirements.txt").is_file())

        env = manifest["env"]
        self.assertIsInstance(env, dict)
        for key, value in env.items():
            self.assertIsInstance(value, str, f"env[{key}] must be a string")
            self.assertNotIn("\n", value)
            self.assertNotIn("${", value)

        settings = Settings.from_env(env)
        self.assertEqual(settings.model, "gemini-4-hydrogen")
        self.assertEqual(settings.effort, "high")
        self.assertTrue(settings.pre_exit_gate)
        self.assertEqual(settings.pre_exit_gate_mode, "enforce")
        self.assertEqual(settings.prompt_cache_control, "auto")

    def test_vendored_ple_files_match_upstream_sha256_and_lf(self) -> None:
        for rel, expected in VENDORED_SHA256.items():
            data = (ROOT / rel).read_bytes()
            self.assertNotIn(b"\r\n", data, f"{rel} must stay LF")
            self.assertEqual(hashlib.sha256(data).hexdigest(), expected, rel)

    def test_frozen_wave11_prompt_and_gate_match_exact_sha256(self) -> None:
        prompt_bytes = SYSTEM_PROMPT_PATH.read_bytes()
        self.assertNotIn(b"\r\n", prompt_bytes)
        self.assertEqual(
            hashlib.sha256(prompt_bytes).hexdigest(), SYSTEM_PROMPT_SHA256
        )

        gate_bytes = PRE_EXIT_GATE_PATH.read_bytes()
        self.assertNotIn(b"\r\n", gate_bytes)
        self.assertEqual(
            hashlib.sha256(gate_bytes).hexdigest(), PRE_EXIT_GATE_SHA256
        )

        prompt_text, verified_gate = verify_frozen_artifacts()
        self.assertEqual(prompt_text.encode("utf-8"), prompt_bytes)
        self.assertEqual(verified_gate, gate_bytes)

    def test_root_apache2_license_and_no_legacy_verify_gate(self) -> None:
        root_license = ROOT / "LICENSE"
        vendored_license = ROOT / "third_party" / "ple" / "LICENSE"
        self.assertTrue(root_license.is_file(), "Root Apache-2.0 LICENSE must exist")
        self.assertTrue(vendored_license.is_file())
        self.assertEqual(
            root_license.read_bytes(),
            vendored_license.read_bytes(),
            "Root LICENSE must match standard Apache License 2.0 text (LF)",
        )
        self.assertFalse(
            (ROOT / "harness" / "verify_gate.py").exists(),
            "Legacy pre-Wave-3 verify_gate.py must not be ported",
        )


if __name__ == "__main__":
    unittest.main()
