"""Tests for submission.yaml manifest, vendored PLE files, and Wave 11 frozen contracts."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import unittest
from unittest.mock import patch

import yaml

from harness.agent import Agent, SYSTEM_PROMPT_PATH, SYSTEM_PROMPT_SHA256, verify_frozen_artifacts
from harness.config import Settings
from harness.gate_bridge import PRE_EXIT_GATE_PATH, PRE_EXIT_GATE_SHA256, PreExitGateBridge
from harness.model_client import OpenAIModelClient
from harness.model_rules import build_request

ROOT = Path(__file__).resolve().parent.parent

VENDORED_SHA256 = {
    "third_party/ple/protocol.py": "cbf8200aa1f3f807ad0dee02cb3ed67ea08363417c5832bade69bbc22313fa23",
    "third_party/ple/taskbridge.py": "2f15766091ff1be44d58128d690177c7756c75e06650a46f706533e6b31b12a6",
    "third_party/ple/LICENSE": "c71d239df91726fc519c6eb72d318ec65820627232b2f796219e87dcf35d0ab4",
}


class ManifestAndFrozenContractTests(unittest.TestCase):
    def test_submission_yaml_pins_opus_5_6_high_and_valid_schema(self) -> None:
        raw = (ROOT / "submission.yaml").read_bytes()
        self.assertNotIn(b"\r\n", raw, "submission.yaml must use LF endings")
        manifest = yaml.safe_load(raw.decode("utf-8"))
        self.assertIsInstance(manifest, dict)

        self.assertEqual(manifest["name"], "pe-last-exam-agent")
        self.assertEqual(manifest["model_api"], "google-cloud/claude-opus-5-6")
        self.assertTrue((ROOT / "serve.py").is_file())
        self.assertTrue((ROOT / "requirements.txt").is_file())

        env = manifest["env"]
        self.assertIsInstance(env, dict)
        self.assertEqual(env["REASONING_EFFORT"], "high")
        for key, value in env.items():
            self.assertIsInstance(value, str, f"env[{key}] must be a string")
            self.assertNotIn("\n", value)
            self.assertNotIn("${", value)

        # The kit sets MODEL_NAME to the id after `google-cloud/`.
        settings = Settings.from_env({**env, "MODEL_NAME": manifest["model_api"].split("/", 1)[1]})
        self.assertEqual(settings.model, "claude-opus-5-6")
        self.assertEqual(settings.effort, "high")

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

    def test_settings_from_env_ignores_unconsumed_legacy_env_vars(self) -> None:
        settings = Settings.from_env(
            {
                "MAX_OUTPUT_TOKENS": "not-an-int",
                "WRAP_UP_SEC": "not-a-float",
                "EXEC_TIMEOUT_SEC": "99999",
            }
        )
        defaults = Settings()
        self.assertEqual(settings.max_output_tokens, defaults.max_output_tokens)
        self.assertEqual(settings.wrap_up_sec, defaults.wrap_up_sec)
        self.assertEqual(settings.exec_timeout_sec, defaults.exec_timeout_sec)

    def test_frozen_contracts_reject_override_kwargs(self) -> None:
        with self.assertRaises(TypeError):
            Agent(None, None, Settings(), system_prompt="override")
        with self.assertRaises(TypeError):
            PreExitGateBridge(script_bytes=b"override")


class SubmissionRequestTests(unittest.IsolatedAsyncioTestCase):
    async def test_manifest_settings_send_opus_5_6_high_as_json(self) -> None:
        import httpx2
        from openai import AsyncOpenAI

        manifest = yaml.safe_load((ROOT / "submission.yaml").read_text(encoding="utf-8"))
        model = manifest["model_api"].split("/", 1)[1]
        settings = Settings.from_env({**manifest["env"], "MODEL_NAME": model})
        request = build_request(
            settings.model,
            [{"role": "system", "content": "sys"}, {"role": "user", "content": "task"}],
            [],
            effort=settings.effort,
            max_output_tokens=settings.max_output_tokens,
        )
        sent: list[httpx2.Request] = []

        def capture(outbound: httpx2.Request) -> httpx2.Response:
            sent.append(outbound)
            return httpx2.Response(200, json={
                "id": "offline-completion",
                "object": "chat.completion",
                "created": 0,
                "model": "gemini-4-neon",
                "choices": [{
                    "index": 0,
                    "message": {"role": "assistant", "content": "ok"},
                    "finish_reason": "stop",
                }],
            })

        async with AsyncOpenAI(
            api_key="offline-test",
            base_url="https://model.invalid/v1",
            http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(capture)),
            max_retries=0,
        ) as sdk:
            client = OpenAIModelClient()
            with patch.object(client, "_get_client", return_value=sdk):
                await client.complete(request)

        self.assertEqual(len(sent), 1)
        body = json.loads(sent[0].content)
        self.assertEqual(body["model"], "claude-opus-5-6")
        self.assertEqual(body["reasoning_effort"], "high")

    async def test_openai_client_captures_and_replays_nested_thought_signature_and_reasoning_usage(
        self,
    ) -> None:
        import httpx2
        from openai import AsyncOpenAI

        nested_sig = "sig-nested-turn-1-base64"
        msg_sig = "sig-message-turn-1-base64"
        tools = [
            {
                "type": "function",
                "function": {
                    "name": "bash",
                    "description": "Run bash",
                    "parameters": {
                        "type": "object",
                        "properties": {"command": {"type": "string"}},
                        "required": ["command"],
                    },
                },
            }
        ]
        base_messages = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "Use bash to run echo 2+2"},
        ]

        responses = iter(
            [
                {
                    "id": "turn-1",
                    "object": "chat.completion",
                    "created": 0,
                    "model": "gemini-4-neon",
                    "choices": [
                        {
                            "index": 0,
                            "finish_reason": "tool_calls",
                            "message": {
                                "role": "assistant",
                                "extra_content": {
                                    "google": {"thought_signature": msg_sig}
                                },
                                "tool_calls": [
                                    {
                                        "id": "call_live_1",
                                        "type": "function",
                                        "function": {
                                            "name": "bash",
                                            "arguments": '{"command":"echo 2+2"}',
                                        },
                                        "extra_content": {
                                            "google": {
                                                "thought_signature": nested_sig,
                                            }
                                        },
                                    }
                                ],
                            },
                        }
                    ],
                    "usage": {
                        "prompt_tokens": 740,
                        "completion_tokens": 21,
                        "total_tokens": 785,
                    },
                },
                {
                    "id": "turn-2",
                    "object": "chat.completion",
                    "created": 1,
                    "model": "gemini-4-neon",
                    "choices": [
                        {
                            "index": 0,
                            "finish_reason": "stop",
                            "message": {
                                "role": "assistant",
                                "content": "Output: `4`",
                            },
                        }
                    ],
                    "usage": {
                        "prompt_tokens": 804,
                        "completion_tokens": 6,
                        "total_tokens": 842,
                    },
                },
            ]
        )
        sent: list[httpx2.Request] = []

        def capture(outbound: httpx2.Request) -> httpx2.Response:
            sent.append(outbound)
            return httpx2.Response(200, json=next(responses))

        async with AsyncOpenAI(
            api_key="offline-test",
            base_url="https://model.invalid/v1",
            http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(capture)),
            max_retries=0,
        ) as sdk:
            client = OpenAIModelClient()
            with patch.object(client, "_get_client", return_value=sdk):
                req1 = build_request(
                    "gemini-4-neon", base_messages, tools, effort="high"
                )
                reply1 = await client.complete(req1)

                self.assertEqual(
                    reply1.raw_message["tool_calls"][0]["extra_content"]["google"][
                        "thought_signature"
                    ],
                    nested_sig,
                )
                self.assertEqual(
                    reply1.raw_message["extra_content"]["google"]["thought_signature"],
                    msg_sig,
                )
                self.assertEqual(reply1.usage.input_tokens, 740)
                self.assertEqual(reply1.usage.output_tokens, 45)
                self.assertEqual(reply1.replayed_output_tokens, 21)

                turn2_messages = [
                    *base_messages,
                    reply1.raw_message,
                    {
                        "role": "tool",
                        "tool_call_id": "call_live_1",
                        "content": "4",
                    },
                ]
                req2 = build_request(
                    "gemini-4-neon", turn2_messages, tools, effort="high"
                )
                reply2 = await client.complete(req2)

        self.assertEqual(len(sent), 2)
        replayed = json.loads(sent[1].content)["messages"][2]
        self.assertEqual(
            replayed["tool_calls"][0]["extra_content"]["google"]["thought_signature"],
            nested_sig,
        )
        self.assertEqual(
            replayed["extra_content"]["google"]["thought_signature"],
            msg_sig,
        )
        self.assertEqual(reply2.usage.input_tokens, 804)
        self.assertEqual(reply2.usage.output_tokens, 38)


if __name__ == "__main__":
    unittest.main()
