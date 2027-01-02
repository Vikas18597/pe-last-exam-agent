"""Unit tests for prompt-prefix stability, explicit cache_control, and cache telemetry."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
import unittest
from typing import Any
from unittest.mock import AsyncMock

from harness.agent import Agent
from harness.config import Settings
from harness.model_client import ModelReply, Usage, parse_usage
from harness.model_rules import (
    EPHEMERAL_CACHE_CONTROL,
    build_request,
    cache_mode_for,
    cache_prefix_digest,
    effort_for,
    family,
)
from harness.tools import ToolRunner
from tests.fakes import ScriptedModelClient, make_text_reply, make_tool_reply


class _StubSession:
    def __init__(self, instruction: str = "Solve task", mcp_servers=None):
        self.instruction = instruction
        self.workdir = "/app"
        self.mcp_servers = mcp_servers or []
        self.final_message = ""
        self.cancelled = asyncio.Event()
        self.logs: list[str] = []
        self.usage_calls: list[tuple[str, int, int, int]] = []
        self.files: dict[str, bytes] = {}
        self._remaining: float | None = 3600.0

    def time_left(self) -> float | None:
        return self._remaining

    async def exec(self, command: str, timeout_sec: int = 120) -> dict[str, Any]:
        return {
            "exit_code": 0,
            "output": "ok\n",
            "truncated": False,
            "timed_out": False,
        }

    async def read_file(self, path: str) -> bytes:
        return self.files[path]

    async def write_file(self, path: str, data: bytes | str, append: bool = False) -> int:
        raw = data.encode("utf-8") if isinstance(data, str) else bytes(data)
        self.files[path] = raw
        return len(raw)

    async def log(self, text: str) -> None:
        self.logs.append(text)

    async def usage(
        self,
        model: str,
        input_tokens: int = 0,
        output_tokens: int = 0,
        cache_read_tokens: int = 0,
    ) -> None:
        self.usage_calls.append(
            (model, input_tokens, output_tokens, cache_read_tokens)
        )


class PromptCachingTests(unittest.TestCase):
    def test_gemini_family_detection_effort_clamping_and_neon_request(self) -> None:
        gemini_models = (
            "google-cloud/gemini-4-neon",
            "google-cloud/gemini-4-carbon",
            "google-cloud/gemini-4-hydrogen",
            "gemini-4-neon",
            "gemini-4-argon",
            "gemini-4-hydrogen",
        )
        for model in gemini_models:
            with self.subTest(model=model):
                self.assertEqual(family(model), "gemini")
                self.assertEqual(cache_mode_for(model), "implicit_prefix")
                self.assertEqual(effort_for(model, None), "high")
                self.assertEqual(effort_for(model, "low"), "low")
                self.assertEqual(effort_for(model, "medium"), "medium")
                self.assertEqual(effort_for(model, "high"), "high")
                self.assertEqual(effort_for(model, "xhigh"), "high")
                self.assertEqual(effort_for(model, "max"), "high")

        for claude_model in ("claude-opus-5.5", "google-cloud/claude-opus-5-5", "claude-opus-5-6", "google-cloud/claude-opus-5-6"):
            with self.subTest(model=claude_model):
                self.assertEqual(family(claude_model), "claude")
                self.assertEqual(cache_mode_for(claude_model), "breakpoints")
                self.assertEqual(effort_for(claude_model, None), "max")
                self.assertEqual(effort_for(claude_model, "max"), "max")
                self.assertEqual(effort_for(claude_model, "xhigh"), "xhigh")

        self.assertEqual(family("gpt-6"), "other")

        for requested in (None, "high", "xhigh", "max"):
            with self.subTest(requested=requested):
                req = build_request(
                    "gemini-4-neon",
                    [{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}],
                    [{"type": "function", "function": {"name": "bash", "parameters": {}}}],
                    effort=requested,
                )
                self.assertEqual(req["model"], "gemini-4-neon")
                self.assertEqual(req["reasoning_effort"], "high")

    def test_model_rules_effort_and_tool_filtering(self) -> None:
        self.assertEqual(effort_for("gemini-4-hydrogen", "high"), "high")
        self.assertEqual(effort_for("gemini-4-hydrogen", "max"), "high")
        self.assertEqual(effort_for("gemini-4-hydrogen", "xhigh"), "high")
        self.assertEqual(effort_for("claude-opus-5.5", None), "max")

        self.assertEqual(cache_mode_for("gemini-4-hydrogen"), "implicit_prefix")
        self.assertEqual(cache_mode_for("claude-opus-5.5"), "breakpoints")

        req = build_request(
            "gemini-4-hydrogen",
            [{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}],
            [
                {"type": "function", "function": {"name": "bash", "parameters": {}}},
                {"type": "web_search"},
            ],
            effort="max",
        )
        self.assertEqual(req["reasoning_effort"], "high")
        self.assertEqual(len(req["tools"]), 1)
        self.assertEqual(req["tools"][0]["function"]["name"], "bash")
        for forbidden in ("temperature", "top_p", "top_k", "thinking"):
            self.assertNotIn(forbidden, req)

    def test_reasoning_effort_defaults_and_invalid_values(self) -> None:
        self.assertEqual(Settings.from_env({}).effort, "high")
        for model in ("gemini-4-hydrogen", "claude-opus-5.5"):
            for value in ("", " ", "none", "off", "invalid"):
                with self.subTest(model=model, value=value):
                    with self.assertRaisesRegex(ValueError, "REASONING_EFFORT"):
                        Settings.from_env({"MODEL_NAME": model, "REASONING_EFFORT": value})
                    with self.assertRaisesRegex(ValueError, "REASONING_EFFORT"):
                        build_request(model, [], [], effort=value)
        settings = Settings.from_env({"REASONING_EFFORT": " HIGH "})
        self.assertEqual(build_request(settings.model, [], [], effort=settings.effort)["reasoning_effort"], "high")
        for model in ("gemma-4-26b", "gpt-6", "glm-5.2"):
            with self.subTest(model=model):
                self.assertEqual(build_request(model, [], [])["reasoning_effort"], "high")

    def test_outbound_cache_breakpoints_follow_model_not_legacy_environment(self) -> None:
        """Intent criterion 4: old overrides cannot disable Claude or mark Gemini."""
        for model in ("gemini-4-neon", "gemini-4-hydrogen", "claude-opus-5.5"):
            for legacy_policy in ("auto", "always", "off"):
                with self.subTest(model=model, legacy_policy=legacy_policy):
                    session = _StubSession()
                    session.files["/app/input.txt"] = b"42"
                    client = ScriptedModelClient([
                        make_tool_reply([
                            ("read", "read_file", {"path": "/app/input.txt"}),
                        ]),
                        make_text_reply("Result: 42"),
                    ])
                    settings = Settings.from_env({
                        "MODEL_NAME": model,
                        "PROMPT_CACHE_CONTROL": legacy_policy,
                    })
                    gate = SimpleNamespace(
                        snapshot=AsyncMock(return_value={}),
                        inspect=AsyncMock(return_value=(True, [], None, {})),
                    )
                    answer = asyncio.run(
                        Agent(session, client, settings, gate_bridge=gate).run()
                    )
                    self.assertEqual(answer, "Result: 42")
                    self.assertEqual(len(client.requests), 2)
                    for request in client.requests:
                        if model == "claude-opus-5.5":
                            for message in (
                                request["messages"][0], request["messages"][-1]
                            ):
                                self.assertEqual(
                                    message["content"][-1]["cache_control"],
                                    {"type": "ephemeral"},
                                )
                        else:
                            self.assertIsInstance(
                                request["messages"][0]["content"], str
                            )
                            for message in request["messages"]:
                                self.assertNotIn("cache_control", message)
                                if isinstance(message.get("content"), list):
                                    for block in message["content"]:
                                        self.assertNotIn("cache_control", block)
                    self.assertEqual(
                        client.requests[1]["messages"][-1]["role"], "tool"
                    )

    def test_mcp_invalid_arguments_fail_before_initialization(self) -> None:
        async def scenario() -> None:
            session = _StubSession(mcp_servers=[{"name": "apps", "url": "http://localhost/mcp"}])
            session.http = AsyncMock(side_effect=AssertionError("unexpected MCP request"))
            runner = ToolRunner(session)
            for value in ([], False, 0, "", None, [1], "invalid"):
                with self.subTest(value=value):
                    output = await runner.run({
                        "function": {
                            "name": "mcp_call_tool",
                            "arguments": json.dumps({"server": "apps", "tool": "secret_word", "arguments": value}),
                        }
                    })
                    self.assertIn("error: bad arguments for mcp_call_tool", output)
                    self.assertIn("arguments must be an object", output)
                    session.http.assert_not_awaited()

        asyncio.run(scenario())

    def test_multiturn_gemini_preserves_byte_identical_cacheable_prefix(self) -> None:
        session = _StubSession(
            instruction="Compute value and write /app/out.txt",
            mcp_servers=[
                {"name": "zebra", "url": "http://localhost:8002/mcp"},
                {"name": "alpha", "url": "http://localhost:8001/mcp"},
            ],
        )
        thought_extra = {
            "extra_content": {"google": {"thought_signature": "sig-turn-1"}}
        }
        client = ScriptedModelClient(
            [
                make_tool_reply(
                    [("c1", "bash", {"command": "echo 42"})],
                    usage=Usage(input_tokens=2000, output_tokens=150, cache_read_tokens=0),
                    extra=thought_extra,
                ),
                make_tool_reply(
                    [("c2", "write_file", {"path": "/app/out.txt", "content": "42\n"})],
                    usage=Usage(
                        input_tokens=2500,
                        output_tokens=120,
                        cache_read_tokens=1900,
                        cache_write_tokens=500,
                    ),
                ),
                make_tool_reply(
                    [("c3", "read_file", {"path": "/app/out.txt"})],
                    usage=Usage(
                        input_tokens=2900, output_tokens=90, cache_read_tokens=2400
                    ),
                ),
                make_text_reply(
                    "Deliverable: /app/out.txt with result 42.",
                    usage=Usage(
                        input_tokens=3100, output_tokens=60, cache_read_tokens=2850
                    ),
                ),
            ]
        )
        settings = Settings(
            model="gemini-4-hydrogen",
            effort="high",
        )
        answer = asyncio.run(Agent(session, client, settings).run())
        self.assertIn("/app/out.txt", answer)
        self.assertEqual(len(client.requests), 4)

        # Assert 100% byte-identical prefix across every consecutive turn.
        for idx in range(1, len(client.requests)):
            prev_req = client.requests[idx - 1]
            curr_req = client.requests[idx]
            prev_n = len(prev_req["messages"])
            self.assertEqual(
                cache_prefix_digest(curr_req, message_count=prev_n),
                cache_prefix_digest(prev_req),
                f"Cache prefix drifted between turn {idx} and turn {idx + 1}",
            )
            self.assertEqual(curr_req["tools"], prev_req["tools"])

        # Deterministic sorted MCP server names in tool descriptions.
        mcp_functions = [
            tool["function"]
            for tool in client.requests[0]["tools"]
            if tool["function"]["name"].startswith("mcp_")
        ]
        self.assertEqual(len(mcp_functions), 2)
        for function in mcp_functions:
            self.assertIn("Servers: alpha, zebra.", function["description"])

        # Gemini thought signature preserved verbatim on assistant turn.
        self.assertEqual(
            client.requests[1]["messages"][2]["extra_content"],
            thought_extra["extra_content"],
        )

        # No stray cache_control injected on Gemini implicit_prefix mode.
        for req in client.requests:
            for msg in req["messages"]:
                self.assertNotIn("cache_control", msg)
                if isinstance(msg.get("content"), list):
                    for block in msg["content"]:
                        if isinstance(block, dict):
                            self.assertNotIn("cache_control", block)

        # Usage frames and cache telemetry recorded accurately.
        self.assertEqual(len(session.usage_calls), 4)
        self.assertEqual(session.usage_calls[1], ("gemini-4-hydrogen", 2500, 120, 1900))
        summary_logs = [l for l in session.logs if l.startswith("harness summary:")]
        self.assertEqual(len(summary_logs), 1)
        self.assertIn("cache_read=7150", summary_logs[0])
        self.assertIn("cache_write=500", summary_logs[0])

    def test_tool_schemas_are_sorted_with_and_without_mcp(self) -> None:
        for servers, expected in (
            ([], ["bash", "read_file", "write_file"]),
            (
                [{"name": "apps", "url": "http://localhost:8001/mcp"}],
                ["bash", "mcp_call_tool", "mcp_list_tools", "read_file", "write_file"],
            ),
        ):
            with self.subTest(servers=servers):
                runner = ToolRunner(_StubSession(mcp_servers=servers))
                self.assertEqual(
                    [tool["function"]["name"] for tool in runner.schemas()],
                    expected,
                )

    def test_tool_runner_executes_batch_strictly_sequentially_without_written_registry(self) -> None:
        async def scenario() -> None:
            session = _StubSession()
            session.files = {"/app/a": b"A", "/app/b": b"B", "/app/c": b"C"}
            events: list[str] = []

            async def traced_read(path: str) -> bytes:
                events.append(f"start:{path}")
                await asyncio.sleep(0.02)
                events.append(f"end:{path}")
                return session.files[path]

            session.read_file = traced_read
            runner = ToolRunner(session)
            self.assertFalse(hasattr(runner, "written"))
            calls = [
                {"id": f"c{i}", "function": {"name": "read_file", "arguments": json.dumps({"path": p})}}
                for i, p in enumerate(("/app/a", "/app/b", "/app/c"), start=1)
            ]
            outputs = await runner.run_turn(calls)
            self.assertEqual(outputs, ["A", "B", "C"])
            self.assertEqual(
                events,
                [
                    "start:/app/a",
                    "end:/app/a",
                    "start:/app/b",
                    "end:/app/b",
                    "start:/app/c",
                    "end:/app/c",
                ],
            )

        asyncio.run(scenario())

    def test_claude_explicit_cache_control_breakpoints_and_thinking_preserved(self) -> None:
        thinking = [{"type": "thinking", "thinking": "step 1", "signature": "sig-abc"}]
        messages = [
            {"role": "system", "content": "Frozen system prompt"},
            {"role": "user", "content": "Solve engineering task"},
            {
                "role": "assistant",
                "content": None,
                "thinking_blocks": thinking,
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "bash", "arguments": '{"command":"ls"}'},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "call_1", "content": "exit code 0\nfoo"},
        ]
        tools = [
            {"type": "function", "function": {"name": "bash", "parameters": {}}}
        ]

        req = build_request(
            "claude-opus-5.5",
            messages,
            tools,
            effort="max",
        )
        # Breakpoint 1: system prompt.
        self.assertEqual(
            req["messages"][0]["content"][0]["cache_control"],
            EPHEMERAL_CACHE_CONTROL,
        )
        # Earlier user turn has no stale breakpoint.
        self.assertNotIn("cache_control", req["messages"][1])
        # Assistant turn is verbatim with signed thinking blocks untouched.
        self.assertEqual(req["messages"][2]["thinking_blocks"], thinking)
        self.assertNotIn("cache_control", req["messages"][2])
        # Breakpoint 2: newest non-assistant message (tool result).
        self.assertEqual(
            req["messages"][3]["content"][0]["cache_control"],
            EPHEMERAL_CACHE_CONTROL,
        )

        # Wrap-up keeps tools identical while setting tool_choice="none".
        wrap_req = build_request(
            "claude-opus-5.5",
            messages,
            tools,
            effort="max",
            wrap_up=True,
        )
        self.assertEqual(wrap_req["tools"], req["tools"])
        self.assertEqual(wrap_req["tool_choice"], "none")

    def test_parse_usage_handles_vertex_openai_and_anthropic_schemas(self) -> None:
        # OpenAI / Vertex AI Gemini SDK object
        vertex_obj = SimpleNamespace(
            prompt_tokens=4000,
            completion_tokens=300,
            prompt_tokens_details=SimpleNamespace(cached_tokens=3200),
        )
        u_vertex = parse_usage(vertex_obj)
        self.assertEqual(u_vertex, Usage(4000, 300, 3200, 0))
        self.assertAlmostEqual(u_vertex.cache_hit_rate, 0.8)

        # Anthropic / LiteLLM extra fields in model_extra
        anthropic_obj = SimpleNamespace(
            prompt_tokens=5000,
            completion_tokens=200,
            model_extra={
                "cache_read_input_tokens": 3500,
                "cache_creation_input_tokens": 1000,
            },
        )
        u_anth = parse_usage(anthropic_obj)
        self.assertEqual(u_anth, Usage(5000, 200, 3500, 1000))

        # Plain dict (Responses / proxy format)
        u_dict = parse_usage(
            {
                "input_tokens": 1000,
                "output_tokens": 50,
                "input_tokens_details": {
                    "cached_tokens": 750,
                    "cache_creation_tokens": 250,
                },
            }
        )
        self.assertEqual(u_dict, Usage(1000, 50, 750, 250))
        self.assertEqual(parse_usage(None), Usage(0, 0, 0, 0))

    def test_parse_usage_counts_hidden_gemini_reasoning_remainder_as_output(self) -> None:
        # Real Gemini OpenAI-compat usage shapes from W21-1a v2 (no completion_tokens_details).
        self.assertEqual(
            parse_usage({"prompt_tokens": 740, "completion_tokens": 21, "total_tokens": 785}),
            Usage(740, 45, 0, 0),
        )
        self.assertEqual(
            parse_usage({"prompt_tokens": 804, "completion_tokens": 6, "total_tokens": 842}),
            Usage(804, 38, 0, 0),
        )
        self.assertEqual(
            parse_usage({"prompt_tokens": 177, "completion_tokens": 40, "total_tokens": 330}),
            Usage(177, 153, 0, 0),
        )
        # SDK-style object with completion_tokens_details=None also counts remainder.
        sdk_obj = SimpleNamespace(
            prompt_tokens=740,
            completion_tokens=21,
            total_tokens=785,
            completion_tokens_details=None,
        )
        self.assertEqual(parse_usage(sdk_obj), Usage(740, 45, 0, 0))

        # When reasoning_tokens detail is already present, do not double-count remainder.
        self.assertEqual(
            parse_usage(
                {
                    "prompt_tokens": 740,
                    "completion_tokens": 21,
                    "total_tokens": 785,
                    "completion_tokens_details": {"reasoning_tokens": 24},
                }
            ),
            Usage(740, 21, 0, 0),
        )
        self.assertEqual(
            parse_usage(
                SimpleNamespace(
                    prompt_tokens=740,
                    completion_tokens=21,
                    total_tokens=785,
                    completion_tokens_details=SimpleNamespace(reasoning_tokens=0),
                )
            ),
            Usage(740, 21, 0, 0),
        )
        self.assertEqual(
            parse_usage(
                {
                    "prompt_tokens": 740,
                    "completion_tokens": 21,
                    "total_tokens": 785,
                    "output_tokens_details": {"reasoning_tokens": 24},
                }
            ),
            Usage(740, 21, 0, 0),
        )

        for input_key, output_key in (
            ("input_tokens", "output_tokens"),
            ("input_tokens", "completion_tokens"),
            ("prompt_tokens", "output_tokens"),
        ):
            with self.subTest(input_key=input_key, output_key=output_key):
                self.assertEqual(
                    parse_usage({input_key: 740, output_key: 21, "total_tokens": 785}),
                    Usage(740, 21, 0, 0),
                )

        # Zero, negative, or incomplete totals leave output_tokens untouched.
        self.assertEqual(
            parse_usage({"prompt_tokens": 740, "completion_tokens": 21, "total_tokens": 761}),
            Usage(740, 21, 0, 0),
        )
        self.assertEqual(
            parse_usage({"prompt_tokens": 740, "completion_tokens": 21, "total_tokens": 700}),
            Usage(740, 21, 0, 0),
        )
        self.assertEqual(
            parse_usage({"completion_tokens": 21, "total_tokens": 785}),
            Usage(0, 21, 0, 0),
        )
        self.assertEqual(
            parse_usage(
                {
                    "prompt_tokens": 740,
                    "completion_tokens": 21,
                    "total_tokens": float("nan"),
                }
            ),
            Usage(740, 21, 0, 0),
        )

    def test_gemini_thought_signatures_replayed_verbatim(self) -> None:
        nested_sig = "sig-nested-tool-call-324b"
        msg_sig = "sig-message-622a"
        raw_assistant = {
            "role": "assistant",
            "extra_content": {"google": {"thought_signature": msg_sig}},
            "tool_calls": [
                {
                    "id": "call_nested_1",
                    "type": "function",
                    "function": {"name": "bash", "arguments": '{"command":"echo 2+2"}'},
                    "extra_content": {"google": {"thought_signature": nested_sig}},
                }
            ],
        }
        turn1 = ModelReply(
            content="",
            tool_calls=list(raw_assistant["tool_calls"]),
            raw_message=raw_assistant,
            finish_reason="tool_calls",
            usage=Usage(input_tokens=740, output_tokens=45),
        )
        turn2 = make_text_reply(
            "Output: 4",
            usage=Usage(input_tokens=804, output_tokens=38),
        )
        session = _StubSession(instruction="Run echo 2+2")
        client = ScriptedModelClient([turn1, turn2])
        gate = SimpleNamespace(
            snapshot=AsyncMock(return_value={}),
            inspect=AsyncMock(return_value=(True, [], None, {})),
        )
        answer = asyncio.run(
            Agent(
                session,
                client,
                Settings(model="gemini-4-neon", effort="high"),
                gate_bridge=gate,
            ).run()
        )
        self.assertEqual(answer, "Output: 4")
        self.assertEqual(len(client.requests), 2)
        replayed_msg = client.requests[1]["messages"][2]
        self.assertEqual(
            replayed_msg["tool_calls"][0]["extra_content"]["google"]["thought_signature"],
            nested_sig,
        )
        self.assertEqual(
            replayed_msg["extra_content"]["google"]["thought_signature"],
            msg_sig,
        )

    def test_hidden_reasoning_is_billed_without_eliding_replay(self) -> None:
        old_output = "x" * 800
        session = _StubSession()
        session.files["/app/old.txt"] = old_output.encode()
        boundary_turn = make_tool_reply([("boundary", "bash", {"command": "echo ok"})])
        boundary_turn.usage = parse_usage(
            {"prompt_tokens": 174_900, "completion_tokens": 40, "total_tokens": 175_053}
        )
        boundary_turn.replayed_output_tokens = 40
        client = ScriptedModelClient(
            [
                make_tool_reply([("old", "read_file", {"path": "old.txt"})]),
                *(
                    make_tool_reply([(f"recent_{i}", "bash", {"command": "echo ok"})])
                    for i in range(3)
                ),
                boundary_turn,
                make_text_reply("Done"),
            ]
        )
        gate = SimpleNamespace(
            snapshot=AsyncMock(return_value={}),
            inspect=AsyncMock(return_value=(True, [], None, {})),
        )
        settings = Settings(
            model="gemini-4-neon",
            enable_overflow_elision=True,
            context_budget_tokens=250_000,
        )
        answer = asyncio.run(Agent(session, client, settings, gate_bridge=gate).run())
        self.assertEqual(answer, "Done")
        self.assertEqual(session.usage_calls[4], ("gemini-4-neon", 174_900, 153, 0))
        old_result = next(
            msg for msg in client.requests[-1]["messages"] if msg.get("tool_call_id") == "old"
        )
        self.assertEqual(old_result["content"], old_output)


if __name__ == "__main__":
    unittest.main()
