// Test set-up: a scripted model behind either the fake SDK or the real one.

import { mkdtempSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { run } from "../server.mjs";
import { makeFakeSdk } from "./fake_sdk.mjs";

/** True when the tests drive the real SDK. The model is still scripted, so it costs nothing. */
export const REAL = process.env.ADAPTER_TEST_REAL_SDK === "1";

const event = (type, data) => `event: ${type}\ndata: ${JSON.stringify({ type, ...data })}\n\n`;

export function messageStart({
  id = `msg_${Math.random().toString(36).slice(2)}`, model = "claude-opus-5-5", input = 100, cached = 0, written = 0,
} = {}) {
  return event("message_start", {
    message: {
      id, type: "message", role: "assistant", model, content: [],
      stop_reason: null, stop_sequence: null,
      usage: {
        input_tokens: input, output_tokens: 1, cache_read_input_tokens: cached, cache_creation_input_tokens: written,
      },
    },
  });
}

/** One streamed model answer. Blocks are {text}, {think} or {id, name, input | raw}. */
export function answer(blocks, stop, options = {}) {
  const { input = 100, output = 10, cached = 0, written = 0, credits = 1 } = options;
  let text = messageStart(options);
  blocks.forEach((block, index) => {
    let start;
    let deltas;
    if (block.text !== undefined) {
      start = { type: "text", text: "" };
      deltas = [{ type: "text_delta", text: block.text }];
    } else if (block.think !== undefined) {
      start = { type: "thinking", thinking: "", signature: "" };
      deltas = [{ type: "thinking_delta", thinking: block.think }, { type: "signature_delta", signature: "c2ln" }];
    } else {
      start = { type: "tool_use", id: block.id, name: block.name, input: {} };
      deltas = [{ type: "input_json_delta", partial_json: block.raw ?? JSON.stringify(block.input ?? {}) }];
    }
    text += event("content_block_start", { index, content_block: start });
    for (const delta of deltas) text += event("content_block_delta", { index, delta });
    text += event("content_block_stop", { index });
  });
  text += event("message_delta", {
    delta: { stop_reason: stop, stop_sequence: null },
    usage: {
      input_tokens: input, output_tokens: output, cache_read_input_tokens: cached, cache_creation_input_tokens: written,
    },
    ...(credits === null ? {} : { copilot_usage: { token_details: [], total_nano_aiu: credits * 1e9 } }),
  });
  text += event("message_stop", {});
  return stream(text);
}

/** A streamed response; without `end` it stays open until the call is aborted. */
export function stream(text, end = (controller) => controller.close()) {
  const body = new ReadableStream({
    start(controller) {
      controller.enqueue(new TextEncoder().encode(text));
      end?.(controller);
    },
  });
  return new Response(body, { status: 200, headers: { "content-type": "text/event-stream" } });
}

export const say = (text, options) => answer([{ text }], "end_turn", options);
export const callTools = (calls, options) => answer(calls, "tool_use", options);

/** Hands out scripted answers and records every request that would have reached the model. */
export class ScriptedModel {
  script = [];
  requests = [];

  async handle(request, ctx) {
    this.requests.push(JSON.parse(await request.text()));
    const step = this.script.shift();
    if (!step) throw new Error("the script has no answer left");
    return typeof step === "function" ? step(ctx) : step;
  }

  get last() {
    return this.requests.at(-1);
  }
}

export async function startAdapter(t, { state = {}, options = {}, engine = {} } = {}) {
  const model = new ScriptedModel();
  state.quota ??= { premium_interactions: { entitlementRequests: 500_000, usedRequests: 0, overage: 0 } };
  const base = REAL ? await import("@github/copilot-sdk") : makeFakeSdk(state);
  class Scripted extends base.CopilotRequestHandler {
    sendRequest(request, ctx) {
      return request.method === "POST" ? model.handle(request, ctx) : super.sendRequest(request, ctx);
    }
  }
  const ownDir = options.stateDir ? null : mkdtempSync(join(tmpdir(), "adapter-test-"));
  const settings = {
    campaign: "test", model: "claude-opus-5.5", port: 0, taskLimit: 2500, campaignLimit: 25_000,
    floor: 1000, stateDir: ownDir, engine: { graceMs: REAL ? 5000 : 200, ...engine }, ...options,
  };
  const adapter = await run(settings, { ...base, CopilotRequestHandler: Scripted });
  let stopped = false;
  adapter.stopOnce = async () => {
    if (!stopped) {
      stopped = true;
      return adapter.stop();
    }
    return true;
  };
  t.after(async () => {
    await adapter.stopOnce();
    if (ownDir) rmSync(ownDir, { recursive: true, force: true });
  });
  return Object.assign(adapter, {
    model,
    log: () => readFileSync(adapter.ledger.path, "utf8").trim().split("\n").filter(Boolean).map((line) => JSON.parse(line)),
    post: async (body, { label, signal, key = adapter.key } = {}) => {
      const response = await fetch(`${adapter.url}/chat/completions`, {
        method: "POST", signal,
        headers: { authorization: `Bearer ${key}${label ? `.${label}` : ""}`, "content-type": "application/json" },
        body: JSON.stringify(body),
      });
      return { status: response.status, body: await response.json() };
    },
  });
}

const tool = (name) => ({
  type: "function",
  function: {
    name,
    description: `The ${name} tool.`,
    parameters: { type: "object", properties: { x: { type: "string" } }, additionalProperties: false },
  },
});

export const TOOLS = [tool("bash"), tool("read_file")];
export const SYSTEM = { role: "system", content: "You are the packaged agent." };

/** A caller that keeps its own history, like the harness does. */
export class Caller {
  constructor(adapter, { label, tools = TOOLS, ...settings } = {}) {
    Object.assign(this, { adapter, label, tools, settings });
    this.messages = [SYSTEM, { role: "user", content: "Do the invented task." }];
  }

  body(extra = {}) {
    return {
      model: "claude-opus-5.5", messages: this.messages, max_completion_tokens: 2000, reasoning_effort: "low",
      ...(this.tools ? { tools: this.tools, tool_choice: "auto" } : {}), ...this.settings, ...extra,
    };
  }

  /** Sends the history; keeps the reply in it when there is one. */
  async ask(extra, options) {
    const result = await this.adapter.post(this.body(extra), { label: this.label, ...options });
    if (result.status === 200) {
      this.reply = result.body.choices[0].message;
      this.messages.push(this.reply);
    }
    return result;
  }

  user(content) {
    this.messages.push({ role: "user", content });
  }

  result(id, content) {
    this.messages.push({ role: "tool", tool_call_id: id, content });
  }
}

/** Starts a request and resolves once the model has received it. Returns a way to hang up. */
export async function askThenHangUp(caller, extra) {
  const { model } = caller.adapter;
  const before = model.requests.length;
  const control = new AbortController();
  const pending = caller.adapter.post(caller.body(extra), { label: caller.label, signal: control.signal })
    .then(() => "answered", () => "hung up");
  while (model.requests.length === before) await pause(10);
  return async () => {
    control.abort();
    await pending;
    await pause(50);
  };
}

export const pause = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

/** The conversation as the model saw it, short enough to compare. */
export function seen(body) {
  return body.messages.map(({ role, content }) => {
    const parts = content.map((block) => {
      if (block.type === "text") return block.text;
      if (block.type === "tool_use") return `call ${block.id}`;
      if (block.type === "tool_result") return `result ${block.tool_use_id}=${block.content ?? ""}`;
      return block.type;
    });
    return `${role}: ${parts.join(" | ")}`;
  });
}
