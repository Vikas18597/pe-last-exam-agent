// Offline tests. The numbers match the behaviours listed in README.md.
// `npm test` uses the fake SDK. `npm run test:real-sdk` runs the same tests
// against the real SDK with the same scripted model answers.

import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import fs from "node:fs";
import { cpSync, existsSync, mkdtempSync, readFileSync, readdirSync, rmSync, writeFileSync } from "node:fs";
import { syncBuiltinESMExports } from "node:module";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { main as findFlaws } from "../find_flaws.mjs";
import { DEFAULTS, readOptions } from "../server.mjs";
import {
  Caller, REAL, SYSTEM, TOOLS, answer, askThenHangUp, callTools, messageStart, pause, say, seen, startAdapter, stream,
} from "./support.mjs";

const fakeOnly = { skip: REAL && "needs the fake SDK" };
const TASK = "user: Do the invented task.";
const code = (result) => [result.status, result.body.error?.code];

function interceptEvents(client, handle) {
  const create = client.createSession.bind(client);
  client.createSession = (config) => create({
    ...config, onEvent: (event) => handle(event, config.onEvent),
  });
}

test("1: several tool calls pause, and their results resume the same turn in order", async (t) => {
  const adapter = await startAdapter(t);
  const caller = new Caller(adapter);
  adapter.model.script = [
    answer([{ text: "Looking." }, { id: "t1", name: "bash", input: { x: "a" } }, { id: "t2", name: "read_file", input: { x: "b" } }], "tool_use"),
    callTools([{ id: "t3", name: "bash", input: { x: "c" } }]),
    say("Done."),
  ];
  const first = await caller.ask();
  assert.equal(first.body.choices[0].finish_reason, "tool_calls");
  assert.deepEqual(caller.reply.tool_calls.map((c) => [c.id, c.function.name, JSON.parse(c.function.arguments)]),
    [["t1", "bash", { x: "a" }], ["t2", "read_file", { x: "b" }]]);
  caller.result("t2", "");
  caller.result("t1", "one");
  await caller.ask();
  caller.result("t3", "  three \n");
  const last = await caller.ask();
  assert.equal(last.body.choices[0].finish_reason, "stop");
  assert.equal(caller.reply.content, "Done.");
  assert.deepEqual(seen(adapter.model.last), [
    TASK, "assistant: Looking. | call t1 | call t2", "user: result t2= | result t1=one",
    "assistant: call t3", "user: result t3=  three \n",
  ]);
  assert.equal(adapter.model.requests.length, 3);
});

test("1: a note sent together with tool results arrives after them", async (t) => {
  const adapter = await startAdapter(t);
  const caller = new Caller(adapter);
  adapter.model.script = [callTools([{ id: "t1", name: "bash" }]), say("ok")];
  await caller.ask();
  caller.result("t1", "one");
  caller.user("Time is short.");
  caller.user("Finish now.");
  assert.equal((await caller.ask()).status, 200);
  assert.equal(seen(adapter.model.last).at(-1), "user: result t1=one | Time is short. | Finish now.");
});

test("1: unusable tool-call replies fail but charge reported credits once", fakeOnly, async (t) => {
  const adapter = await startAdapter(t);
  const cases = [
    [],
    [{ name: "bash" }],
    [{ id: "valid", name: "bash" }, { id: "no-name" }],
    [{ id: "not-an-object", name: "bash", input: [] }],
  ];
  adapter.model.script = cases.map((calls) => callTools(calls, { credits: 2.5 }));
  for (const [index] of cases.entries()) {
    assert.deepEqual(code(await new Caller(adapter, { label: `invalid-${index}` }).ask()), [502, "invalid_tool_calls"]);
  }
  assert.deepEqual(adapter.log().filter((row) => row.type === "end").map((row) => row.credits), [2.5, 2.5, 2.5, 2.5]);
});

test("1: duplicated SDK result IDs cannot replace a caller result", fakeOnly, async (t) => {
  const state = {};
  const adapter = await startAdapter(t, { state });
  const caller = new Caller(adapter);
  adapter.model.script = [callTools([{ id: "a", name: "bash" }, { id: "b", name: "read_file" }])];
  assert.equal((await caller.ask()).status, 200);
  caller.result("a", "first");
  caller.result("b", "second");
  const handler = state.client.handler;
  const send = handler.sendRequest.bind(handler);
  handler.sendRequest = (request, ctx) => {
    const read = request.text.bind(request);
    request.text = async () => {
      const body = JSON.parse(await read());
      const results = body.messages.at(-1).content;
      results[1].tool_use_id = results[0].tool_use_id;
      return JSON.stringify(body);
    };
    return send(request, ctx);
  };
  assert.deepEqual(code(await caller.ask()), [400, "history_mismatch"]);
  assert.equal(adapter.model.requests.length, 1);
});

test("1: a call to a tool that does not exist gets the caller's own answer", async (t) => {
  const adapter = await startAdapter(t);
  for (const calls of [[{ id: "u1", name: "nope" }], [{ id: "u1", name: "nope" }, { id: "t1", name: "bash" }]]) {
    const caller = new Caller(adapter);
    adapter.model.script = [callTools(calls), say("ok")];
    await caller.ask();
    for (const call of calls) caller.result(call.id, `from the harness ${call.id}`);
    assert.equal((await caller.ask()).status, 200);
    assert.equal(seen(adapter.model.last).at(-1),
      `user: ${calls.map((call) => `result ${call.id}=from the harness ${call.id}`).join(" | ")}`);
  }
});

test("2: only the caller's prompt, tools and text reach the model", async (t) => {
  const adapter = await startAdapter(t);
  adapter.model.script = [say("ok"), say("ok")];
  const caller = new Caller(adapter);
  caller.messages[1] = { role: "user", content: [{ type: "text", text: "  Do it. \n", cache_control: { type: "ephemeral" } }] };
  await caller.ask();
  const sent = adapter.model.last;
  assert.deepEqual(sent.system.map((block) => block.text), [SYSTEM.content]);
  assert.deepEqual(sent.tools.map(({ name, description, input_schema }) => ({ name, description, parameters: input_schema })),
    TOOLS.map((entry) => entry.function));
  assert.deepEqual(seen(sent), ["user:   Do it. \n"]);

  await adapter.post({ model: "claude-opus-5.5", messages: [{ role: "user", content: "Hi" }], max_tokens: 512 });
  assert.equal(adapter.model.last.system, undefined);
  assert.equal(adapter.model.last.tools?.length ?? 0, 0);
});

test("2: the SDK runs with every private setting", fakeOnly, async (t) => {
  const state = {};
  const adapter = await startAdapter(t, { state });
  adapter.model.script = [say("ok")];
  await new Caller(adapter).ask();
  const privateValues = {
    enableSessionTelemetry: false, enableSessionStore: false, enableConfigDiscovery: false,
    enableOnDemandInstructionDiscovery: false, enableFileHooks: false, enableHostGitOperations: false,
    enableSkills: false, enableExperimentalMode: false, enableFileChangeTracking: false,
    skipCustomInstructions: true, skipEmbeddingRetrieval: true, embeddingCacheStorage: "in-memory",
    customAgentsLocalOnly: true, includedBuiltinAgents: [], includedBuiltinSkills: [],
    mcpServers: {}, disabledMcpServers: ["github-mcp-server", "githubiq"],
    memory: { enabled: false }, infiniteSessions: { enabled: false }, interactiveUser: false,
  };
  for (const [name, value] of Object.entries(privateValues)) assert.deepEqual(state.sessionConfig[name], value, name);
  assert.deepEqual(state.sessionConfig.availableTools, ["bash", "read_file"]);
  assert.deepEqual(state.clientOptions.connection.args, ["--no-remote-export"]);
  const home = state.clientOptions.baseDirectory;
  const settings = JSON.parse(readFileSync(join(home, "settings.json"), "utf8"));
  assert.equal(settings.remoteExport, false);
  assert.equal(settings.memory, false);
  assert.equal(await adapter.stopOnce(), true);
  assert.equal(existsSync(home), false);
});

test("3: another model is refused before the call, and a wrong answer model stops the adapter", async (t) => {
  const adapter = await startAdapter(t);
  assert.deepEqual(code(await new Caller(adapter).ask({ model: "claude-opus-5.6" })), [400, "wrong_model"]);
  assert.equal(adapter.model.requests.length, 0);

  adapter.model.script = [say("ok"), say("ok", { model: "claude-sonnet-5" })];
  assert.deepEqual(code(await new Caller(adapter).ask({ model: "x/claude-opus-5-5-judge" })), [400, "wrong_model"]);
  assert.equal((await new Caller(adapter).ask({ model: "openai-compatible/claude-opus-5-5-judge" })).body.model, "claude-opus-5.5");
  assert.deepEqual(code(await new Caller(adapter).ask()), [400, "wrong_model"]);
  assert.deepEqual(code(await new Caller(adapter).ask()), [402, "wrong_model"]);
  assert.equal(adapter.model.requests.length, 2);
});

test("3: the model is a start-up setting; a provider that keeps prompts needs an explicit yes", () => {
  assert.equal(readOptions(["--campaign", "a"]).model, "claude-opus-5.5");
  assert.throws(() => readOptions(["--campaign", "a", "--model", "claude-opus-5.6"]), /retention/);
  assert.equal(readOptions(["--campaign", "a", "--model", "claude-opus-5.6", "--accept-provider-retention"]).model, "claude-opus-5.6");
  assert.throws(() => readOptions(["--campaign", "a", "--model", "claude-sonnet-5", "--accept-provider-retention"]), /--model/);
  assert.equal(readOptions(["--campaign", "a", "--model", "claude-sonnet-5.6"]).model, "claude-sonnet-5.6");
  assert.throws(() => readOptions(["--campaign", "a", "--model", "claude-sonnet-5.5"]), /--model/);
});

test("3: a Sonnet 5.6 adapter serves its own harness and judge names and refuses Opus", async (t) => {
  const adapter = await startAdapter(t, { options: { model: "claude-sonnet-5.6" } });
  adapter.model.script = [say("ok", { model: "claude-sonnet-5-6" }), say("ok", { model: "claude-sonnet-5-6" })];
  assert.equal((await new Caller(adapter).ask({ model: "claude-sonnet-5.6" })).body.model, "claude-sonnet-5.6");
  assert.equal((await new Caller(adapter).ask({ model: "openai-compatible/claude-sonnet-5-6-judge" })).body.model, "claude-sonnet-5.6");
  assert.deepEqual(code(await new Caller(adapter).ask({ model: "claude-opus-5.5" })), [400, "wrong_model"]);
  assert.equal(adapter.model.requests.length, 2);
});

test("4: unsupported request metadata and storage settings are refused by name", async (t) => {
  const adapter = await startAdapter(t);
  for (const [field, value] of Object.entries({
    user: "user", metadata: { tag: "test" }, store: true, safety_identifier: "id", prompt_cache_key: "cache",
  })) {
    const result = await new Caller(adapter).ask({ [field]: value });
    assert.deepEqual(code(result), [400, "unsupported_setting"]);
    assert.ok(result.body.error.message.includes(field));
  }
  assert.equal(adapter.model.requests.length, 0);
  adapter.model.script = [say("ok")];
  assert.equal((await new Caller(adapter).ask({ store: false })).status, 200);
});

test("4: effort and output limit are passed on and confirmed", async (t) => {
  const adapter = await startAdapter(t);
  adapter.model.script = [say("ok")];
  await new Caller(adapter).ask({ reasoning_effort: "xhigh", max_completion_tokens: 1234 });
  assert.equal(adapter.model.last.output_config.effort, "xhigh");
  assert.equal(adapter.model.last.max_tokens, 1234);
  const end = adapter.log().find((row) => row.type === "end");
  assert.deepEqual([end.effort, end.maxTokens, end.model], ["xhigh", 1234, "claude-opus-5-5"]);
  assert.deepEqual(code(await new Caller(adapter).ask({ reasoning_effort: "huge" })), [400, "unsupported_setting"]);
  assert.deepEqual(code(await new Caller(adapter).ask({ temperature: 0 })), [400, "unsupported_setting"]);
});

test("5: a cut answer comes back at the first cut, and the caller decides what is next", async (t) => {
  const adapter = await startAdapter(t);
  const caller = new Caller(adapter);
  adapter.model.script = [answer([{ text: "part one" }], "max_tokens"), say("part two")];
  assert.equal((await caller.ask()).body.choices[0].finish_reason, "length");
  await pause(200);
  assert.equal(adapter.model.requests.length, 1);
  caller.user("Your answer was cut.");
  assert.equal((await caller.ask()).status, 200);
  assert.deepEqual(seen(adapter.model.last), [TASK, "assistant: part one", "user: Your answer was cut."]);
});

test("5: cut thinking and cut tool calls can be dropped by the caller", async (t) => {
  const adapter = await startAdapter(t);
  const cuts = [
    [{ think: "hm" }],
    [{ text: "I will" }, { id: "t1", name: "bash", input: { x: "1" } }, { id: "t2", name: "bash", raw: "{\"x\": \"unfin" }],
  ];
  for (const blocks of cuts) {
    const caller = new Caller(adapter);
    adapter.model.script = [answer(blocks, "max_tokens"), callTools([{ id: "t9", name: "bash" }]), say("fine")];
    assert.equal((await caller.ask()).body.choices[0].finish_reason, "length");
    caller.messages.pop();
    caller.user("Be shorter.");
    await caller.ask();
    assert.deepEqual(seen(adapter.model.last), [`${TASK} | Be shorter.`]);
    caller.result("t9", "nine");
    assert.equal((await caller.ask()).body.choices[0].message.content, "fine");
  }
});

test("5: missing SDK finish evidence uses the stream or refuses the reply", fakeOnly, async (t) => {
  const state = {};
  const adapter = await startAdapter(t, { state });
  interceptEvents(state.client, (event, emit) => {
    if (event.type === "assistant.usage") delete event.data.finishReason;
    emit(event);
  });
  const partial = [{ id: "partial", name: "bash", raw: '{"unfinished":' }];
  adapter.model.script = [answer(partial, "max_tokens"), answer(partial, null)];
  const cut = await new Caller(adapter).ask();
  assert.equal(cut.body.choices[0].finish_reason, "length");
  assert.deepEqual(code(await new Caller(adapter).ask()), [502, "unknown_finish"]);
  assert.equal(adapter.model.requests.length, 2);
});

test("6: wrap-up works with tools switched off or left out", async (t) => {
  const adapter = await startAdapter(t);
  for (const extra of [{ tool_choice: "none" }, { tools: undefined, tool_choice: undefined }]) {
    const caller = new Caller(adapter);
    adapter.model.script = [callTools([{ id: "t1", name: "bash" }]), say("final")];
    await caller.ask();
    caller.result("t1", "one");
    caller.user("Wrap up.");
    assert.equal((await caller.ask(extra)).body.choices[0].message.content, "final");
    assert.deepEqual(adapter.model.last.tool_choice, { type: "none" });
    assert.deepEqual(adapter.log().filter((row) => row.type === "start").slice(-2).map((row) => row.toolsOff), [false, true]);
  }
});

test("7: a rewritten history is refused and costs nothing", async (t) => {
  const adapter = await startAdapter(t);
  const rewrites = [
    (m) => (m[0] = { role: "system", content: "Another prompt." }),
    (m) => (m[1] = { role: "user", content: "Another task." }),
    (m) => (m[2] = { ...m[2], content: "I never said this." }),
    (m) => (m[2].tool_calls[0].function.arguments = "{\"x\":\"changed\"}"),
    (m) => (m[3].tool_call_id = "other"),
    (m) => m.splice(3, 0, { ...m[3] }),
  ];
  for (const rewrite of rewrites) {
    const caller = new Caller(adapter);
    adapter.model.script = [callTools([{ id: "t1", name: "bash", input: { x: "1" } }])];
    await caller.ask();
    caller.result("t1", "one");
    caller.messages = structuredClone(caller.messages);
    rewrite(caller.messages);
    const before = adapter.model.requests.length;
    assert.deepEqual(code(await caller.ask()), [400, "history_mismatch"]);
    assert.equal(adapter.model.requests.length, before);
  }
  const caller = new Caller(adapter);
  adapter.model.script = [callTools([{ id: "t1", name: "bash" }])];
  await caller.ask();
  caller.result("t1", "one");
  assert.deepEqual(code(await caller.ask({ tools: [TOOLS[0]] })), [400, "settings_changed"]);
});

test("7: a user note may replace a failed reply, not a delivered one", async (t) => {
  const adapter = await startAdapter(t);
  for (const [label, mode] of [["normal", "auto"], ["wrap", "none"]]) {
    const caller = new Caller(adapter, { label });
    adapter.model.script = [Response.json({}, { status: 503 }), callTools([{ id: "t1", name: "bash" }])];
    assert.equal((await caller.ask()).status, 503);
    caller.user("Try again with this note.");
    assert.equal((await caller.ask()).status, 200);
    const afterReply = caller.messages.pop();
    caller.user("Replace the reply.");
    assert.deepEqual(code(await caller.ask({ tool_choice: mode })), [400, "history_mismatch"]);
    caller.messages.splice(-1, 1, afterReply);
    caller.result("t1", "one");
    adapter.model.script = [say("Done.")];
    assert.equal((await caller.ask({ tool_choice: mode })).status, 200);
  }
  assert.equal(adapter.model.requests.length, 6);
});

test("7: if the SDK's own history is wrong, nothing is sent", fakeOnly, async (t) => {
  const state = {};
  const adapter = await startAdapter(t, { state });
  const original = state.client.createSession;
  state.client.createSession = async function (config) {
    const session = await original.call(this, config);
    session.history.push({ role: "user", content: [{ type: "text", text: "text nobody sent" }] });
    return session;
  };
  assert.deepEqual(code(await new Caller(adapter).ask()), [400, "history_mismatch"]);
  assert.equal(adapter.model.requests.length, 0);
});

test("7: a very long history is passed on whole, not summarised", async (t) => {
  const adapter = await startAdapter(t);
  const caller = new Caller(adapter);
  adapter.model.script = [callTools([{ id: "t0", name: "bash" }])];
  await caller.ask();
  for (let i = 0; i < 3; i += 1) {
    caller.result(`t${i}`, "z ".repeat(600_000));
    adapter.model.script = [callTools([{ id: `t${i + 1}`, name: "bash" }], { input: 300_000 * (i + 1) })];
    assert.equal((await caller.ask()).status, 200);
  }
  assert.equal(adapter.model.requests.length, 4);
  assert.ok(JSON.stringify(adapter.model.last).length > 3_600_000);
});

test("8: a model error comes back once, and a retry is a new counted call", async (t) => {
  const adapter = await startAdapter(t);
  const caller = new Caller(adapter);
  const overloaded = () => Response.json({ error: { type: "overloaded_error", message: "busy" } }, { status: 529 });
  adapter.model.script = [callTools([{ id: "t1", name: "bash" }]), overloaded];
  await caller.ask();
  caller.result("t1", "one");
  const failed = await caller.ask();
  assert.equal(failed.status, 529);
  assert.equal(failed.body.error.message, "GitHub Copilot answered HTTP 529");
  await pause(300);
  assert.equal(adapter.model.requests.length, 2);
  adapter.model.script = [say("ok")];
  assert.equal((await caller.ask()).status, 200);
  assert.deepEqual(seen(adapter.model.last), [TASK, "assistant: call t1", "user: result t1=one"]);
  assert.deepEqual(adapter.log().filter((row) => row.type === "end").map((row) => [row.status, row.credits]),
    [["ok", 1], ["http_529", 0], ["ok", 1]]);

  adapter.model.script = [overloaded, say("ok")];
  const other = new Caller(adapter);
  assert.equal((await other.ask()).status, 529);
  assert.equal((await other.ask()).status, 200);
});

test("8: upstream errors never echo diagnostics but retain the context overflow signal", async (t) => {
  const adapter = await startAdapter(t);
  adapter.model.script = [Response.json({
    error: { message: `maximum context length exceeded while handling ${adapter.key} SECRET-PROMPT` },
  }, { status: 413 }), Response.json({
    error: { type: "invalid_request_error", message: 'Unknown field in message: "token limit"' },
    diagnostic: "prompt is too long",
  }, { status: 400 })];
  const result = await new Caller(adapter).ask();
  assert.deepEqual(code(result), [400, "context_overflow"]);
  assert.equal(result.body.error.message, "GitHub Copilot reported that the prompt is too long");
  const unrelated = await new Caller(adapter).ask();
  assert.deepEqual(code(unrelated), [400, "model_error"]);
  assert.equal(unrelated.body.error.message, "GitHub Copilot answered HTTP 400");
  assert.doesNotMatch(readFileSync(adapter.ledger.path, "utf8"), new RegExp(`${adapter.key}|SECRET-PROMPT`));
});

test("8: an expired sign-in is renewed once, with every attempt in the log", fakeOnly, async (t) => {
  const adapter = await startAdapter(t);
  const expired = () => Response.json({ error: { message: "expired" } }, { status: 401 });
  adapter.model.script = [expired, say("ok")];
  const result = await new Caller(adapter).ask();
  assert.equal(result.status, 200);
  adapter.model.script = [expired, expired, say("must not be sent")];
  assert.equal((await new Caller(adapter).ask()).status, 401);
  assert.equal(adapter.model.requests.length, 4);
  const log = adapter.log();
  const starts = log.filter((row) => row.type === "start");
  const ends = log.filter((row) => row.type === "end");
  assert.equal(new Set(starts.map((row) => row.call)).size, 4);
  assert.deepEqual(ends.map((row) => row.call), starts.map((row) => row.call));
  assert.deepEqual(ends.map((row) => [row.status, row.credits]), [
    ["http_401", 0], ["ok", 1], ["http_401", 0], ["http_401", 0],
  ]);
  adapter.model.script = [() => {
    adapter.ledger.setAllowance({ premium_interactions: { entitlementRequests: 1000, usedRequests: 1, overage: 0 } });
    return expired();
  }, say("must not be sent")];
  assert.deepEqual(code(await new Caller(adapter).ask()), [402, "allowance_floor"]);
  assert.equal(adapter.model.requests.length, 5);
});

test("8: a stream that breaks is an error, counted at the most it could cost", async (t) => {
  const adapter = await startAdapter(t);
  adapter.model.script = [() => stream(messageStart({ input: 1000 }), (c) => c.error(new Error("reset")))];
  assert.deepEqual(code(await new Caller(adapter).ask()), [502, "connection_lost"]);
  assert.equal(adapter.model.requests.length, 1);
  const end = adapter.log().find((row) => row.type === "end");
  assert.equal(end.estimated, true);
  assert.ok(end.credits >= 4 && end.credits < 10, `charged ${end.credits}`);
});

test("8: content that names usage events cannot change a lost call's charge", fakeOnly, async (t) => {
  const adapter = await startAdapter(t);
  adapter.model.script = [stream(
    messageStart({ input: 1000, cached: 200, written: 100 }) +
    'data: {"type":"message_start","message":{"usage":{"input_tokens":-1}}}\n\n' +
    'data: {"type":"content_block_delta","delta":{"text":"message_start"}}\n\n' +
    'data: {"type":"content_block_delta","delta":{"text":"message_stop"}}\n\n',
  )];
  assert.deepEqual(code(await new Caller(adapter).ask()), [502, "connection_lost"]);
  const end = adapter.log().find((row) => row.type === "end");
  assert.equal(end.estimated, true);
  assert.equal(end.credits, 4.65);
});

test("8: after a cancelled call the caller can go on with a note", async (t) => {
  const adapter = await startAdapter(t);
  const caller = new Caller(adapter);
  adapter.model.script = [callTools([{ id: "t1", name: "bash" }]), () => stream(messageStart(), null)];
  await caller.ask();
  caller.result("t1", "one");
  await (await askThenHangUp(caller))();
  caller.user("Wrap up.");
  adapter.model.script = [say("final")];
  assert.equal((await caller.ask({ tool_choice: "none" })).body.choices[0].message.content, "final");
  assert.equal(seen(adapter.model.last).at(-1), "user: result t1=one | Wrap up.");
  assert.equal(adapter.log().filter((row) => row.status === "superseded" && row.estimated).length, 1);
});

test("8: an answer nobody received is given again, not paid for again", async (t) => {
  const adapter = await startAdapter(t);
  const caller = new Caller(adapter);
  let release;
  const slow = () => new Promise((resolve) => {
    release = () => resolve(say("slow answer"));
  });
  adapter.model.script = [slow];
  await (await askThenHangUp(caller))();
  for (const extra of [{ tool_choice: "none" }, { tools: undefined }]) {
    assert.deepEqual(code(await caller.ask(extra)), [400, "settings_changed"]);
  }
  const again = caller.ask();
  await pause(100);
  release();
  assert.equal((await again).body.choices[0].message.content, "slow answer");
  assert.equal(adapter.model.requests.length, 1);

  caller.user("Go on.");
  adapter.model.script = [callTools([{ id: "t1", name: "bash" }])];
  const first = await caller.ask();
  caller.messages.pop();
  assert.deepEqual((await caller.ask()).body, first.body);
  assert.equal(adapter.model.requests.length, 2);
});

test("8: a dead SDK ends its conversations, and new ones get a new SDK", fakeOnly, async (t) => {
  const state = {};
  const adapter = await startAdapter(t, { state, engine: { pingMs: 50 } });
  const caller = new Caller(adapter);
  adapter.model.script = [callTools([{ id: "t1", name: "bash" }])];
  await caller.ask();
  caller.result("t1", "one");
  const first = new Caller(adapter);
  adapter.model.script = [() => stream(messageStart(), null)];
  const waiting = first.ask();
  while (adapter.model.requests.length < 2) await pause(10);
  const dead = state.client;
  dead.dead = true;
  assert.deepEqual(code(await waiting), [503, "session_lost"]);
  assert.deepEqual(code(await caller.ask()), [400, "session_lost"]);
  adapter.model.script = [say("ok")];
  first.user("Finish with this note.");
  assert.equal((await first.ask({ tool_choice: "none" })).status, 200);
  assert.deepEqual(seen(adapter.model.last), [`${TASK} | Finish with this note.`]);
  assert.notEqual(state.client, dead);
});

test("8: a call that never ends is stopped", async (t) => {
  const adapter = await startAdapter(t, { engine: { callCapMs: 1500 } });
  adapter.model.script = [() => stream(messageStart(), null)];
  assert.deepEqual(code(await new Caller(adapter).ask()), [504, "call_timeout"]);
});

test("8: a body read that outlives its turn cannot dispatch", fakeOnly, async (t) => {
  const state = {};
  const adapter = await startAdapter(t, { state, engine: { callCapMs: 200 } });
  const handler = state.client.handler;
  const send = handler.sendRequest.bind(handler);
  let release;
  let guarded;
  handler.sendRequest = (request, ctx) => {
    const read = request.text.bind(request);
    request.text = () => new Promise((resolve) => {
      release = () => resolve(read());
    });
    guarded = send(request, ctx);
    return guarded;
  };
  adapter.model.script = [say("must not be sent")];
  assert.deepEqual(code(await new Caller(adapter).ask()), [504, "call_timeout"]);
  assert.ok(release, "the SDK started reading the request before timeout");
  release();
  await guarded;
  assert.equal(adapter.model.requests.length, 0);
  assert.equal(adapter.log().filter((row) => row.type === "start").length, 0);
});

test("9: every request needs the local key", async (t) => {
  const adapter = await startAdapter(t);
  const body = new Caller(adapter).body();
  for (const key of ["", "wrong", `${adapter.key}x`]) {
    assert.deepEqual(code(await adapter.post(body, { key })), [401, "bad_key"]);
  }
  assert.equal((await fetch(`${adapter.url}/models`)).status, 401);
  assert.equal((await fetch(`${adapter.url}/models`, { headers: { authorization: `Bearer ${adapter.key}` } })).status, 200);
  assert.equal(adapter.model.requests.length, 0);
  assert.equal(adapter.address().address, "127.0.0.1");
  assert.equal(readOptions(["--campaign", "a", "--port", "8000"]).port, 8000);
  assert.throws(() => readOptions(["--campaign", "a", "--host", "0.0.0.0"]), /--host/);
  assert.throws(() => readOptions(["--campaign", "a", "--state-dir", "somewhere"]), /--state-dir/);
  assert.match(adapter.key, /^[0-9a-f]{64}$/);
  assert.ok(!readFileSync(adapter.ledger.path, "utf8").includes(adapter.key));
  await adapter.stopOnce();
  assert.equal(existsSync(adapter.keyFile), false);
});

test("10: task and campaign limits stop the next call", async (t) => {
  const adapter = await startAdapter(t, { options: { taskLimit: 10, campaignLimit: 25 } });
  adapter.model.script = [say("a", { credits: 6 }), say("b", { credits: 6 }), say("c", { credits: 9 }), say("d", { credits: 9 })];
  const one = new Caller(adapter, { label: "task-1" });
  await one.ask();
  await new Caller(adapter, { label: "task-1", tools: null }).ask();
  one.user("More.");
  assert.deepEqual(code(await one.ask()), [402, "task_limit"]);
  await new Caller(adapter, { label: "task-2" }).ask();
  await new Caller(adapter).ask();
  assert.deepEqual(code(await new Caller(adapter, { label: "task-3" }).ask()), [402, "campaign_limit"]);
  assert.equal(adapter.model.requests.length, 4);
  assert.deepEqual([DEFAULTS.taskLimit, DEFAULTS.campaignLimit, DEFAULTS.floor], [2500, 25_000, 250_000]);
});

test("10: ambiguous HTTP failures consume the unlabeled task limit even after eviction", fakeOnly, async (t) => {
  const adapter = await startAdapter(t, { options: { taskLimit: 4 }, engine: { maxConversations: 1 } });
  for (const status of [408, 500, 502, 504, 503, 529, 429]) {
    const caller = new Caller(adapter);
    caller.messages[1].content = `Test HTTP ${status}.`;
    adapter.model.script = [Response.json({}, { status }), say("Another task.")];
    assert.equal((await caller.ask()).status, status);
    assert.equal((await new Caller(adapter).ask()).status, 200);
    const end = adapter.log().findLast((row) => row.status === `http_${status}`);
    const ambiguous = [408, 500, 502, 504].includes(status);
    if (ambiguous) {
      assert.equal(end.estimated, true);
      assert.ok(end.credits >= 4, "2,000 output tokens alone cost four credits");
      assert.deepEqual(code(await caller.ask()), [402, "task_limit"]);
      caller.user("Continue with this pacing note.");
      assert.deepEqual(code(await caller.ask()), [402, "task_limit"]);
    } else {
      assert.equal(end.credits, 0);
      adapter.model.script = [say("Retried.")];
      assert.equal((await caller.ask()).status, 200);
    }
  }
});

test("10: a replacement SDK first turn cannot reset an unlabeled task limit", fakeOnly, async (t) => {
  const state = {};
  const adapter = await startAdapter(t, { state, options: { taskLimit: 4 }, engine: { pingMs: 20 } });
  const caller = new Caller(adapter);
  adapter.model.script = [stream(messageStart(), null)];
  const waiting = caller.ask();
  while (!adapter.model.requests.length) await pause(5);
  state.client.dead = true;
  assert.deepEqual(code(await waiting), [503, "session_lost"]);
  assert.deepEqual(code(await caller.ask()), [402, "task_limit"]);
  caller.user("Wrap up.");
  assert.deepEqual(code(await caller.ask({ tool_choice: "none" })), [402, "task_limit"]);
  assert.deepEqual(code(await caller.ask({ tools: undefined, tool_choice: undefined })), [402, "task_limit"]);
  assert.equal(adapter.model.requests.length, 1);
});

test("10: a lost call without stream counts uses UTF-8 bytes up to the context limit", fakeOnly, async (t) => {
  const adapter = await startAdapter(t);
  for (const repetitions of [25_000, 75_000]) {
    const caller = new Caller(adapter);
    caller.messages[1].content = "\u20ac!".repeat(repetitions);
    adapter.model.script = [Response.json({}, { status: 500 })];
    assert.equal((await caller.ask()).status, 500);
    const rows = adapter.log();
    const { credits } = rows.findLast((row) => row.type === "end");
    assert.equal(rows.findLast((row) => row.type === "start").worstCase, credits);
    if (repetitions === 25_000) {
      assert.ok(credits >= 54 && credits < 55, `100,000 prompt bytes plus output cost, charged ${credits}`);
    } else {
      assert.equal(credits, 104, "the scripted model has a 200,000-token context");
    }
  }
});

test("10: a lost continuation estimates only growth above its last measured input", fakeOnly, async (t) => {
  const adapter = await startAdapter(t);
  const caller = new Caller(adapter);
  caller.messages[1].content = "x".repeat(90_000);
  adapter.model.script = [
    callTools([{ id: "t1", name: "bash" }], { input: 5000, cached: 27_000 }),
    Response.json({}, { status: 500 }),
  ];
  assert.equal((await caller.ask()).status, 200);
  caller.result("t1", "+".repeat(40_000));
  assert.equal((await caller.ask()).status, 500);
  const { credits } = adapter.log().findLast((row) => row.type === "end");
  assert.ok(credits >= 40 && credits < 41, `32,000 measured tokens plus new bytes and output, charged ${credits}`);
});

test("10: the listed context limit cannot lower measured input for a lost call", fakeOnly, async (t) => {
  const adapter = await startAdapter(t);
  const caller = new Caller(adapter);
  adapter.model.script = [
    callTools([{ id: "t1", name: "bash" }], { input: 600_000 }),
    Response.json({}, { status: 500 }),
  ];
  assert.equal((await caller.ask()).status, 200);
  caller.result("t1", "done");
  assert.equal((await caller.ask()).status, 500);
  const rows = adapter.log();
  assert.equal(rows.findLast((row) => row.type === "start").worstCase, 304, "300 input credits plus 4 output credits");
  assert.equal(rows.findLast((row) => row.status === "http_500").credits, 304);
});

test("10: an unwritable journal stops dispatch and returns an explicit error", fakeOnly, async (t) => {
  for (const type of ["start", "end", "event"]) {
    await t.test(type, async (t) => {
      const adapter = await startAdapter(t);
      const caller = new Caller(adapter);
      if (type === "event") caller.messages.push({ role: "tool", tool_call_id: "missing", content: "no" });
      adapter.model.script = [say("ok")];
      const write = fs.writeSync;
      const mock = t.mock.method(fs, "writeSync", (...args) => {
        if (Buffer.isBuffer(args[1]) && JSON.parse(args[1].toString()).type === type) {
          if (type === "end") throw new Error("disk full");
          return args[1].length - 1;
        }
        return write(...args);
      });
      syncBuiltinESMExports();
      try {
        assert.deepEqual(code(await caller.ask()), [500, "journal_failed"]);
      } finally {
        mock.mock.restore();
        syncBuiltinESMExports();
      }
      assert.deepEqual(code(await new Caller(adapter).ask()), [500, "journal_failed"]);
      assert.equal(adapter.model.requests.length, type === "end" ? 1 : 0);
    });
  }
});

test("10: a dropped call counts before the call that replaces it", async (t) => {
  const adapter = await startAdapter(t, { options: { taskLimit: 4 } });
  const caller = new Caller(adapter, { label: "task-1" });
  adapter.model.script = [callTools([{ id: "t1", name: "bash" }]), () => stream(messageStart(), null)];
  await caller.ask();
  caller.result("t1", "one");
  await (await askThenHangUp(caller))();
  caller.user("Wrap up.");
  adapter.model.script = [say("must not be sent")];
  assert.deepEqual(code(await caller.ask({ tool_choice: "none" })), [402, "task_limit"]);
  assert.equal(adapter.model.requests.length, 2);
  assert.equal(adapter.log().filter((row) => row.type === "start").length, 2);
});

test("10: missing usage stops the adapter", async (t) => {
  const adapter = await startAdapter(t);
  adapter.model.script = [say("ok", { credits: null })];
  assert.deepEqual(code(await new Caller(adapter).ask()), [402, "usage_missing"]);
  assert.deepEqual(code(await new Caller(adapter).ask()), [402, "usage_missing"]);
  assert.equal(adapter.model.requests.length, 1);
});

test("10: served model and accounting need independent valid evidence", fakeOnly, async (t) => {
  for (const [patch, refused] of [
    [{ responseModel: undefined }, [400, "wrong_model"]],
    [{ inputTokens: -1 }, [402, "usage_missing"]],
    [{ cacheReadTokens: "0" }, [402, "usage_missing"]],
    [{ copilotUsage: { totalNanoAiu: -1 } }, [402, "usage_missing"]],
    [{ model: undefined, reasoningEffort: undefined, maxOutputTokens: undefined }, [200, undefined]],
    [{ maxOutputTokens: 123 }, [400, "wrong_settings"]],
  ]) {
    await t.test(JSON.stringify(patch) || "missing fields", async (t) => {
      const state = {};
      const adapter = await startAdapter(t, { state });
      adapter.model.script = [say("ok")];
      const client = state.client;
      const create = client.createSession.bind(client);
      client.createSession = (config) => create({
        ...config, onEvent: (event) => {
          if (event.type === "assistant.usage") Object.assign(event.data, patch);
          config.onEvent(event);
        },
      });
      assert.deepEqual(code(await new Caller(adapter).ask()), refused);
      if (refused[0] !== 200) {
        assert.deepEqual(code(await new Caller(adapter).ask()), [402, refused[1]]);
      }
      assert.equal(adapter.model.requests.length, 1);
    });
  }
});

test("10: a low or unknown allowance refuses to start, or stops later calls", fakeOnly, async (t) => {
  const low = { premium_interactions: { entitlementRequests: 1000, usedRequests: 900, overage: 0 } };
  await assert.rejects(startAdapter(t, { state: { quota: low } }), /below the floor/);
  await assert.rejects(startAdapter(t, { state: { quota: {} } }), /not reported/);
  await assert.rejects(startAdapter(t, {
    options: { floor: 0 },
    state: { quota: { premium_interactions: { entitlementRequests: 1000, usedRequests: 1000, overage: 0 } } },
  }), /used up/);
  const state = { quota: { premium_interactions: { entitlementRequests: 1002, usedRequests: 0, overage: 0 } } };
  const adapter = await startAdapter(t, { state });
  adapter.model.script = [say("ok", { credits: 5 })];
  await new Caller(adapter).ask();
  assert.deepEqual(code(await new Caller(adapter).ask()), [402, "allowance_floor"]);
});

test("10: a replacement and a stale quota snapshot cannot evade the allowance floor", fakeOnly, async (t) => {
  const quota = (usedRequests) => ({ premium_interactions: { entitlementRequests: 1020, usedRequests, overage: 0 } });
  const state = { quota: quota(0) };
  const adapter = await startAdapter(t, { state });
  let emit;
  interceptEvents(state.client, (event, onEvent) => {
    emit = onEvent;
    onEvent(event);
  });
  const caller = new Caller(adapter);
  adapter.model.script = [callTools([{ id: "t1", name: "bash" }]), () => stream(messageStart(), null)];
  assert.equal((await caller.ask()).status, 200);
  caller.result("t1", "one");
  await (await askThenHangUp(caller))();
  caller.user("Wrap up.");
  adapter.model.script = [say("Wrapped.")];
  assert.equal((await caller.ask({ tool_choice: "none" })).status, 200);
  emit({ type: "assistant.usage", data: { quotaSnapshots: quota(25) } });
  assert.deepEqual(code(await new Caller(adapter).ask()), [402, "allowance_floor"]);
  emit({ type: "assistant.usage", data: { quotaSnapshots: quota(0) } });
  assert.deepEqual(code(await new Caller(adapter).ask()), [402, "allowance_floor"]);
  assert.equal(adapter.model.requests.length, 3);
});

test("10: a matched quota snapshot does not debit its call twice", fakeOnly, async (t) => {
  const quota = (usedRequests) => ({ premium_interactions: { entitlementRequests: 1600, usedRequests, overage: 0 } });
  const state = { quota: quota(0) };
  const adapter = await startAdapter(t, { state });
  interceptEvents(state.client, (event, emit) => {
    if (event.type === "assistant.usage" && event.data.apiCallId === "msg_snapshot") {
      event.data.quotaSnapshots = quota(500);
    }
    emit(event);
  });
  adapter.model.script = [say("first", { id: "msg_snapshot", credits: 400 }), say("second", { credits: 101 })];
  assert.equal((await new Caller(adapter).ask()).status, 200);
  assert.equal((await new Caller(adapter).ask()).status, 200);
  assert.deepEqual(code(await new Caller(adapter).ask()), [402, "allowance_floor"]);
  assert.equal(adapter.model.requests.length, 2);
});

test("10: stale or untagged usage and replies cannot settle a replacement", fakeOnly, async (t) => {
  const state = {};
  const adapter = await startAdapter(t, { state });
  const cancelled = "msg_cancelled";
  const replacement = "msg_replacement";
  interceptEvents(state.client, (event, emit) => {
    if (event.type !== "assistant.usage" || event.data.apiCallId !== replacement) return emit(event);
    for (const apiCallId of [undefined, cancelled]) {
      emit({ ...event, data: { ...event.data, apiCallId, copilotUsage: { totalNanoAiu: 99e9 } } });
    }
    emit(event);
    for (const apiCallId of [undefined, cancelled]) {
      emit({ type: "assistant.message", data: { apiCallId, content: "Stale reply." } });
    }
  });
  const caller = new Caller(adapter);
  adapter.model.script = [
    callTools([{ id: "t1", name: "bash" }]),
    stream(messageStart({ id: cancelled }), null),
    say("Wrapped.", { id: replacement, credits: 3 }),
  ];
  assert.equal((await caller.ask()).status, 200);
  caller.result("t1", "one");
  await (await askThenHangUp(caller))();
  caller.user("Wrap up.");
  assert.equal((await caller.ask({ tool_choice: "none" })).body.choices[0].message.content, "Wrapped.");
  assert.equal(adapter.log().findLast((row) => row.type === "end").credits, 3);
  assert.equal(adapter.model.requests.length, 3);
});

test("10: a fresh SDK checks quota before its first dispatch", fakeOnly, async (t) => {
  const state = {};
  const adapter = await startAdapter(t, { state, engine: { pingMs: 20 } });
  const old = state.client;
  const caller = new Caller(adapter);
  adapter.model.script = [stream(messageStart(), null)];
  const waiting = caller.ask();
  while (!adapter.model.requests.length) await pause(5);
  old.dead = true;
  assert.deepEqual(code(await waiting), [503, "session_lost"]);
  state.quota = { premium_interactions: { entitlementRequests: 1000, usedRequests: 1000, overage: 0 } };
  assert.deepEqual(code(await caller.ask()), [402, "allowance_floor"]);
  assert.notEqual(state.client, old);
  assert.equal(adapter.model.requests.length, 1);
});

test("10: totals survive a restart, and a call lost in a crash is counted", async (t) => {
  const stateDir = mkdtempSync(join(tmpdir(), "adapter-test-"));
  t.after(() => rmSync(stateDir, { recursive: true, force: true }));
  const first = await startAdapter(t, { options: { stateDir } });
  first.model.script = [say("ok", { credits: 7 })];
  await new Caller(first, { label: "task-1" }).ask();
  await assert.rejects(startAdapter(t, { options: { stateDir } }), /using this campaign/);
  first.ledger.begin({ call: "lost", task: "task-1", worstCase: 5 });
  await first.stopOnce();
  const second = await startAdapter(t, { options: { stateDir, taskLimit: 12 } });
  assert.equal(second.ledger.total, 12);
  assert.deepEqual(code(await new Caller(second, { label: "task-1" }).ask()), [402, "task_limit"]);
});

test("10: ambiguous locks block startup and reserved-looking labels remain ordinary", async (t) => {
  const adapter = await startAdapter(t, { options: { taskLimit: 1 } });
  const stateDir = dirname(adapter.ledger.path);
  adapter.model.script = [say("ok"), say("ok"), say("ok")];
  assert.equal((await new Caller(adapter, { label: "new" }).ask()).status, 200);
  assert.equal((await new Caller(adapter, { label: "start-up" }).ask()).status, 200);
  assert.equal((await new Caller(adapter).ask()).status, 200);
  await adapter.stopOnce();
  writeFileSync(adapter.ledger.lockPath, "");
  await assert.rejects(startAdapter(t, { options: { stateDir } }), /using this campaign/);
  assert.equal(readFileSync(adapter.ledger.lockPath, "utf8"), "");
  rmSync(adapter.ledger.lockPath);
  const restarted = await startAdapter(t, { options: { stateDir, taskLimit: 1 } });
  assert.deepEqual(code(await new Caller(restarted, { label: "start-up" }).ask()), [402, "task_limit"]);
});

test("11: usage is standard, and the log has numbers but no text", async (t) => {
  const adapter = await startAdapter(t);
  const caller = new Caller(adapter);
  adapter.model.script = [answer([{ text: "SECRET-REPLY" }, { id: "t1", name: "bash", input: { x: "SECRET-ARG" } }], "tool_use",
    { input: 50, output: 20, cached: 1000, written: 300, credits: 2.5 }), say("ok")];
  const { usage } = (await caller.ask()).body;
  assert.equal(usage.prompt_tokens, 1350);
  assert.equal(usage.completion_tokens, 20);
  assert.equal(usage.total_tokens, 1370);
  assert.equal(usage.prompt_tokens_details.cached_tokens, 1000);
  caller.result("t1", "SECRET-RESULT");
  await caller.ask();
  const end = adapter.log().find((row) => row.type === "end");
  assert.equal(end.credits, 2.5);
  assert.equal(end.cachedTokens, 1000);
  assert.ok(Date.parse(end.time) && end.ms >= 0);
  assert.doesNotMatch(readFileSync(adapter.ledger.path, "utf8"), /SECRET|invented|packaged/);
});

test("12: conversations running at the same time never mix", async (t) => {
  const adapter = await startAdapter(t);
  adapter.model.handle = async function (request) {
    const body = JSON.parse(await request.text());
    this.requests.push(body);
    const lines = seen(body);
    const name = /task (\w+)/.exec(lines[0])[1];
    await pause(Math.random() * 40);
    return lines.length < 5
      ? callTools([{ id: `${name}-${lines.length}`, name: "bash", input: { x: name } }])
      : say(lines.join("\n"));
  };
  const names = ["red", "blue", "green", "black"];
  const answers = await Promise.all(names.map(async (name) => {
    const caller = new Caller(adapter);
    caller.messages[1] = { role: "user", content: `task ${name}` };
    for (let i = 0; i < 2; i += 1) {
      await caller.ask();
      const { id } = caller.reply.tool_calls[0];
      caller.result(id, `out ${name}`);
    }
    await caller.ask();
    return caller.reply.content;
  }));
  answers.forEach((text, index) => {
    for (const name of names) assert.equal(text.includes(name), name === names[index]);
  });
});

test("12: two identical first requests are two runs", async (t) => {
  const adapter = await startAdapter(t);
  adapter.model.script = [say("one"), say("two"), say("three")];
  const ask = () => new Caller(adapter, { label: "same" }).ask();
  const replies = [...await Promise.all([ask(), ask()]), await ask()].map((r) => r.body.choices[0].message.content);
  assert.deepEqual(replies.sort(), ["one", "three", "two"]);
});

test("12: old finished conversations make room; too many running ones are refused", async (t) => {
  const adapter = await startAdapter(t, { engine: { maxConversations: 2 } });
  adapter.model.script = [callTools([{ id: "t1", name: "bash" }]), say("b"), say("c"), say("after")];
  const working = new Caller(adapter);
  await working.ask();
  await new Caller(adapter).ask();
  await new Caller(adapter).ask();
  working.result("t1", "one");
  assert.equal((await working.ask()).status, 200);
  adapter.model.script = [() => stream(messageStart(), null), () => stream(messageStart(), null)];
  const hang = [await askThenHangUp(new Caller(adapter, { label: "x" })), await askThenHangUp(new Caller(adapter, { label: "y" }))];
  assert.deepEqual(code(await new Caller(adapter).ask()), [429, "too_many_conversations"]);
  for (const stop of hang) await stop();
});

const PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==";

test("10: image payload bytes do not inflate lost-call estimates", fakeOnly, async (t) => {
  const adapter = await startAdapter(t);
  const ask = async (data) => {
    const caller = new Caller(adapter, { tools: null });
    if (data) caller.messages[1].content = [
      { type: "text", text: caller.messages[1].content },
      { type: "image_url", image_url: { url: `data:image/png;base64,${data}` } },
    ];
    adapter.model.script = [Response.json({}, { status: 500 })];
    assert.equal((await caller.ask()).status, 500);
    return adapter.log().findLast((row) => row.type === "end").credits;
  };
  const text = await ask();
  const image = await ask(PNG);
  const padded = Buffer.concat([Buffer.from(PNG, "base64"), Buffer.alloc(100_000)]).toString("base64");
  assert.ok(image > text);
  assert.equal(await ask(padded), image);
});

test("12: a reply awaiting tool results keeps its slot until idle for an hour", fakeOnly, async (t) => {
  const adapter = await startAdapter(t, { engine: { maxConversations: 1 } });
  const caller = new Caller(adapter);
  const newcomer = new Caller(adapter, { label: "other" });
  let now = Date.now();
  t.mock.method(Date, "now", () => now);
  adapter.model.script = [callTools([{ id: "first", name: "bash" }]), () => {
    now += 40 * 60_000;
    return callTools([{ id: "second", name: "bash" }]);
  }, say("New task.")];
  assert.equal((await caller.ask()).status, 200);
  assert.deepEqual(code(await newcomer.ask()), [429, "too_many_conversations"]);
  caller.result("first", "one");
  assert.equal((await caller.ask()).status, 200);
  now += 60 * 60_000 - 1000;
  assert.deepEqual(code(await newcomer.ask()), [429, "too_many_conversations"]);
  now += 2000;
  assert.equal((await newcomer.ask()).status, 200);
  assert.equal(adapter.model.requests.length, 3);
});

test("judge: text and page images arrive in the caller's order, with no solver history", async (t) => {
  const adapter = await startAdapter(t);
  const solver = new Caller(adapter, { label: "task-1" });
  adapter.model.script = [callTools([{ id: "t1", name: "bash" }]), say("{\"score\": 1}"), say("ok")];
  await solver.ask();
  const url = `data:image/png;base64,${PNG}`;
  const image = { type: "image_url", image_url: { url } };
  const content = [{ type: "text", text: "Page 1:" }, image, { type: "text", text: "Page 2:" }, image, { type: "text", text: "Score it." }];
  const judged = await adapter.post({ model: "claude-opus-5-5", messages: [{ role: "user", content }], max_tokens: 1000 },
    { label: "task-1" });
  assert.equal(judged.body.choices[0].message.content, "{\"score\": 1}");
  assert.deepEqual(seen(adapter.model.last), ["user: Page 1: | image | Page 2: | image | Score it."]);
  assert.equal(adapter.model.last.messages[0].content[1].source.data, PNG);
  assert.equal(adapter.ledger.tasks.get("task-1"), 2);
  solver.result("t1", "one");
  assert.equal((await solver.ask()).status, 200);
  const remote = [{ type: "image_url", image_url: { url: "https://example.com/a.png" } }];
  assert.deepEqual(code(await adapter.post({ model: "claude-opus-5-5", messages: [{ role: "user", content: remote }] })), [400, "bad_image"]);
});

test("judge: a JSON schema for the answer is passed on, and a refusal is reported", async (t) => {
  const adapter = await startAdapter(t);
  const schema = { type: "object", properties: { score: { type: "number" } }, required: ["score"], additionalProperties: false };
  adapter.model.script = [say("{\"score\": 1}"), answer([{ text: "no" }], "refusal")];
  const body = { model: "claude-opus-5-5", messages: [{ role: "user", content: "Judge." }], max_tokens: 1000 };
  const format = { type: "json_schema", json_schema: { name: "verdict", schema, strict: true } };
  assert.equal((await adapter.post({ ...body, response_format: format })).status, 200);
  assert.deepEqual(adapter.model.last.output_config.format, {
    type: "json_schema", schema,
  });
  assert.equal((await adapter.post(body)).body.choices[0].finish_reason, "content_filter");
});

test("judge: absent or altered native schemas never reach the provider", fakeOnly, async (t) => {
  const state = {};
  const adapter = await startAdapter(t, { state });
  const handler = state.client.handler;
  const send = handler.sendRequest.bind(handler);
  const schema = { type: "object", properties: { score: { type: "number" } }, required: ["score"] };
  for (const [format, ok] of [
    [undefined, false],
    [{ type: "json_schema", schema: { type: "object" } }, false],
    [{ type: "json_schema", schema: { required: ["score"], properties: schema.properties, type: "object" } }, true],
  ]) {
    handler.sendRequest = async (request, ctx) => {
      const body = await request.json();
      body.output_config.format = format;
      return send(new Request(request.url, { method: "POST", body: JSON.stringify(body) }), ctx);
    };
    const before = adapter.model.requests.length;
    const caller = new Caller(adapter, { tools: null });
    adapter.model.script = [say('{"score": 1}')];
    const result = await caller.ask({ response_format: { type: "json_schema", json_schema: { name: "verdict", schema } } });
    assert.deepEqual(code(result), ok ? [200, undefined] : [400, "history_mismatch"]);
    assert.equal(adapter.model.requests.length - before, ok ? 1 : 0);
  }
});

/** Runs find_flaws.mjs on an invented run; `reply` plays the model. */
async function askForFlaws(t, reply, { log = "LOGTEXT", window = 1_000_000, args = [], result = true, served = "gpt-6.3-astra-seen", piped } = {}) {
  const root = mkdtempSync(join(tmpdir(), "flaws-test-"));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  const run = join(root, "toy__1");
  for (const name of ["agent", "verifier"]) fs.mkdirSync(join(run, name), { recursive: true });
  if (result) writeFileSync(join(run, "result.json"), "RESULTTEXT");
  writeFileSync(join(run, "agent", "toy.txt"), log);
  writeFileSync(join(run, "agent", "trajectory.json"), "TRAJECTORYTEXT");
  writeFileSync(join(run, "verifier", "grade.json"), "not JSON: GRADETEXT");
  writeFileSync(join(root, "prompt.txt"), "PROMPTTEXT");
  const seen = { sent: [], printed: "" };
  const sdk = {
    RuntimeConnection: { forStdio: (options) => options },
    CopilotClient: class {
      constructor(options) { seen.home = options.baseDirectory; }
      async start() {}
      async forceStop() {}
      async listModels() {
        return [{ id: "gpt-6.3-astra", capabilities: { limits: { max_context_window_tokens: window, max_output_tokens: 1000 } } }];
      }
      async createSession(config) {
        seen.config = config;
        return { sendAndWait: async ({ prompt }) => {
          seen.sent.push(prompt);
          const content = reply();
          config.onEvent({ type: "assistant.usage", data: { responseModel: served, inputTokens: 7, outputTokens: 5, copilotUsage: { totalNanoAiu: 2.5e9 } } });
          return { data: { content } };
        } };
      }
    },
  };
  for (const name of ["log", "error"]) t.mock.method(console, name, (text) => { seen.printed += `${text}\n`; });
  seen.out = join(root, "flaws.md");
  seen.code = await findFlaws(["--prompt", join(root, "prompt.txt"), "--out", seen.out, ...args, ...(piped === undefined ? [run] : ["--stdin"])], async () => sdk, [piped]);
  t.mock.restoreAll();
  seen.written = existsSync(seen.out) ? readFileSync(seen.out, "utf8") : null;
  return seen;
}

test("flaws: one call without tools; the answer goes only to the output file", async (t) => {
  const seen = await askForFlaws(t, () => "FLAWTEXT");
  assert.equal(seen.code, 0, seen.printed);
  assert.equal(seen.printed, `${seen.out}\nmodel: gpt-6.3-astra-seen\ntokens: 7 in, 5 out\ncredits: 2.5\n`);
  assert.match(seen.written, /answered: gpt-6\.3-astra-seen\.\nShortened files: none\.\n\nFLAWTEXT/);
  assert.equal(seen.sent.length, 1);
  for (const text of ["PROMPTTEXT", "RESULTTEXT", "LOGTEXT", "TRAJECTORYTEXT", "GRADETEXT"]) assert.ok(seen.sent[0].includes(text), text);
  assert.deepEqual([seen.config.tools, seen.config.availableTools, seen.config.onPermissionRequest().kind], [[], [], "reject"]);
  assert.equal(seen.config.enableSessionStore, false);
  assert.equal(existsSync(seen.home), false);
});

test("flaws: a log that is too long keeps its start and end, and the output names it", async (t) => {
  const seen = await askForFlaws(t, () => "FLAWTEXT", { window: 11_000, log: `START${"x".repeat(50_000)}END` });
  assert.equal(seen.code, 0, seen.printed);
  assert.match(seen.sent[0], /START(x+)\n\[\.\.\. middle left out \.\.\.\]\n(x+)END/);
  assert.ok(seen.sent[0].length < 20_000);
  assert.match(seen.written, /Shortened files: run 1 \(toy__1\) agent\/toy\.txt\./);
});

test("flaws: a failed call prints no log text, writes nothing and deletes the temporary home", async (t) => {
  const seen = await askForFlaws(t, () => { throw new Error("bad request: LOGTEXT"); });
  assert.equal(seen.code, 1);
  assert.match(seen.printed, /^error: /);
  assert.doesNotMatch(seen.printed, /LOGTEXT/);
  assert.equal(seen.written, null);
  assert.equal(existsSync(seen.home), false);
});

test("flaws: --stdin sends only the piped files, and a bad list is refused without printing it", async (t) => {
  const seen = await askForFlaws(t, () => "FLAWTEXT", { piped: JSON.stringify([{ name: "run A", text: "PIPEDTEXT" }]) });
  assert.equal(seen.code, 0, seen.printed);
  assert.match(seen.sent[0], /PROMPTTEXT\n\n===== run A =====\nPIPEDTEXT$/);
  for (const piped of ["SECRETLOG, not JSON", "[]", '[{"name":"SECRETLOG"}]']) {
    const bad = await askForFlaws(t, () => "FLAWTEXT", { piped });
    assert.deepEqual([bad.code, bad.sent.length, bad.written], [1, 0, null]);
    assert.doesNotMatch(bad.printed, /SECRETLOG/);
  }
});

test("flaws: an answer from another model is refused", async (t) => {
  const seen = await askForFlaws(t, () => "FLAWTEXT", { served: "gpt-5" });
  assert.deepEqual([seen.code, seen.written], [1, null]);
  assert.match(seen.printed, /answered was: gpt-5\n$/);
});

test("flaws: a missing result or model is refused before any model call", async (t) => {
  for (const [options, message] of [
    [{ result: false }, /no result\.json/],
    [{ args: ["--model", "other"] }, /does not offer other/],
  ]) {
    const seen = await askForFlaws(t, () => "FLAWTEXT", options);
    assert.deepEqual([seen.code, seen.sent.length, seen.written], [1, 0, null]);
    assert.match(seen.printed, message);
  }
});

test("the adapter runs from a copy in another folder", fakeOnly, (t) => {
  const copy = mkdtempSync(join(tmpdir(), "adapter-copy-"));
  t.after(() => rmSync(copy, { recursive: true, force: true }));
  const here = dirname(dirname(fileURLToPath(import.meta.url)));
  for (const name of readdirSync(here)) {
    if (name.endsWith(".mjs") || name === "tests") cpSync(join(here, name), join(copy, name), { recursive: true });
  }
  const args = ["--test", "--test-name-pattern", "^1: several", join(copy, "tests", "adapter.test.mjs")];
  const env = { ...process.env };
  delete env.NODE_TEST_CONTEXT;
  const child = spawnSync(process.execPath, args, { cwd: tmpdir(), encoding: "utf8", env });
  assert.equal(child.status, 0, child.stdout + child.stderr);
  assert.match(child.stdout, /pass 1\b/);
});
