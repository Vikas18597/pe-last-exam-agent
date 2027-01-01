// A small stand-in for the Copilot SDK, used by the offline tests.
//
// It copies the behaviour that matters here, as observed in the real SDK
// (`npm run test:real-sdk` runs the same tests against the real one): it runs
// its own loop, keeps its own history, wraps user text, tries to continue a cut
// answer, retries failed calls and summarises a full history.

import { randomUUID } from "node:crypto";

const json = (value) => JSON.stringify(value);

async function readStream(response) {
  const events = (await response.text())
    .split("\n")
    .filter((line) => line.startsWith("data:"))
    .map((line) => JSON.parse(line.slice(5)));
  const out = { text: "", calls: [], usage: {}, stop: null };
  const blocks = [];
  for (const event of events) {
    if (event.type === "message_start") {
      out.apiCallId = event.message.id;
      out.model = event.message.model;
      out.usage = { ...event.message.usage };
    }
    if (event.type === "content_block_start") blocks[event.index] = { ...event.content_block, raw: "" };
    if (event.type === "content_block_delta") {
      const block = blocks[event.index];
      if (event.delta.type === "text_delta") block.text += event.delta.text;
      if (event.delta.type === "input_json_delta") block.raw += event.delta.partial_json;
    }
    if (event.type === "message_delta") {
      out.stop = event.delta.stop_reason;
      Object.assign(out.usage, event.usage);
      out.credits = event.copilot_usage;
    }
  }
  if (!events.some((event) => event.type === "message_stop")) throw new Error("stream ended early");
  for (const block of blocks) {
    if (block.type === "text") out.text += block.text;
    if (block.type === "tool_use") {
      let input = {};
      try {
        input = JSON.parse(block.raw || "{}");
      } catch { /* the real SDK also shows broken arguments as {} */ }
      out.calls.push({ id: block.id, name: block.name, input });
    }
  }
  return out;
}

class FakeSession {
  constructor(client, config) {
    Object.assign(this, { client, config, history: [], immediate: [], running: false });
    this.sessionId = config.sessionId;
    this.rpc = {
      sendMessages: async ({ messages, responseFormat }) => {
        this.format = responseFormat;
        this.#push(messages, true);
        this.#run();
        return { messageIds: [] };
      },
      history: {
        truncate: async ({ eventId }) => {
          const index = this.history.findIndex((entry) => entry.eventId === eventId);
          if (index < 0) throw new Error("event not found");
          this.history.splice(index);
          return { eventsRemoved: 1 };
        },
      },
    };
  }

  #emit(type, data = {}, id = randomUUID()) {
    this.config.onEvent({ id, type, data });
    return id;
  }

  #push(messages, dated) {
    for (const { prompt, attachments = [] } of messages) {
      const date = dated ? "<current_datetime>2026-01-01T00:00:00Z</current_datetime>\n\n" : "";
      const content = [];
      if (prompt.trim() || date) content.push({ type: "text", text: `${date}${prompt.trim()}` });
      for (const file of attachments) {
        content.push({ type: "text", text: file.displayName });
        content.push({ type: "image", source: { type: "base64", media_type: file.mimeType, data: file.data } });
      }
      this.history.push({ role: "user", content });
    }
  }

  async send({ prompt, attachments, mode }) {
    if (this.client.dead) throw new Error("connection closed");
    if (mode === "immediate" && this.running) this.immediate.push({ prompt, attachments });
    else {
      this.#push([{ prompt, attachments }], true);
      this.#run();
    }
    return randomUUID();
  }

  async abort() {
    if (this.running) this.control.abort();
  }

  async disconnect() {}

  #body(messages) {
    const { config } = this;
    const cache = { cache_control: { type: "ephemeral" } };
    const tools = config.tools.map((tool) => ({
      name: tool.name, description: tool.description, input_schema: tool.parameters,
    }));
    if (tools.length) Object.assign(tools.at(-1), cache);
    const copy = structuredClone(messages.map(({ role, content }) => ({ role, content })));
    if (copy.at(-1)?.content.length) Object.assign(copy.at(-1).content.at(-1), cache);
    return {
      model: config.model,
      max_tokens: config.modelCapabilities.limits.max_output_tokens,
      system: [{ type: "text", text: config.systemMessage.content, ...cache }],
      messages: copy,
      ...(tools.length ? { tools } : {}),
      output_config: {
        effort: config.reasoningEffort,
        ...(this.format ? { format: { type: "json_schema", schema: this.format.jsonSchema.schema } } : {}),
      },
      stream: true,
    };
  }

  async #call(messages) {
    const body = this.#body(messages);
    for (let attempt = 0; attempt < 3; attempt += 1) {
      if (this.client.dead) return new Promise(() => {});
      try {
        const response = await this.client.handler.sendRequest(
          new Request("https://model.invalid/v1/messages", { method: "POST", body: json(body) }),
          { sessionId: this.sessionId, signal: this.control.signal },
        );
        if (response.ok) return { body, reply: await readStream(response) };
        if (response.status === 400) break;
      } catch (error) {
        if (this.control.signal.aborted) throw error;
      }
    }
    return null;
  }

  async #run() {
    this.running = true;
    this.control = new AbortController();
    const aborted = new Promise((_, reject) => {
      this.control.signal.addEventListener("abort", () => reject(new Error("aborted")));
    });
    aborted.catch(() => {});
    try {
      await Promise.race([this.#loop(), aborted]);
    } catch { /* aborted */ }
    this.running = false;
    this.immediate = [];
    this.#emit("session.idle");
  }

  async #loop() {
    const { config } = this;
    for (;;) {
      if (json(this.history).length / 4 > 0.8 * config.modelCapabilities.limits.max_prompt_tokens) {
        await this.#call([...this.history, { role: "user", content: [{ type: "text", text: "Summarise." }] }]);
      }
      const result = await this.#call(this.history);
      if (!result) return void this.#emit("session.error", { message: "model call failed" });
      const { body, reply } = result;
      this.#emit("assistant.usage", {
        apiCallId: reply.apiCallId,
        model: config.model,
        responseModel: reply.model,
        inputTokens: reply.usage.input_tokens + reply.usage.cache_read_input_tokens +
          reply.usage.cache_creation_input_tokens,
        outputTokens: reply.usage.output_tokens,
        cacheReadTokens: reply.usage.cache_read_input_tokens,
        cacheWriteTokens: reply.usage.cache_creation_input_tokens,
        reasoningEffort: body.output_config.effort,
        maxOutputTokens: body.max_tokens,
        finishReason: { max_tokens: "length", tool_use: "tool_calls", refusal: "content_filter" }[reply.stop] ?? "stop",
        ...(reply.credits
          ? { copilotUsage: { totalNanoAiu: reply.credits.total_nano_aiu }, aiCreditsStatus: "complete" }
          : {}),
      });
      if (reply.text || reply.calls.length) {
        const eventId = this.#emit("assistant.message", {
          apiCallId: reply.apiCallId,
          content: reply.text,
          toolRequests: reply.calls.map((call) => ({ toolCallId: call.id, name: call.name, arguments: call.input })),
        });
        this.history.push({
          role: "assistant",
          eventId,
          content: [
            ...(reply.text ? [{ type: "text", text: reply.text.trimEnd() }] : []),
            ...reply.calls.map((call) => ({ type: "tool_use", ...call })),
          ],
        });
      }
      if (!reply.calls.length) {
        if (reply.stop === "max_tokens") {
          await this.#call([...this.history, { role: "user", content: [{ type: "text", text: "Please continue." }] }]);
        }
        return;
      }
      const results = await Promise.all(reply.calls.map(async (call) => {
        const tool = config.tools.find((entry) => entry.name === call.name);
        const text = tool
          ? await tool.handler(call.input, { toolCallId: call.id, sessionId: this.sessionId })
          : `Tool '${call.name}' does not exist.`;
        return { type: "tool_result", tool_use_id: call.id, ...(text ? { content: text } : {}) };
      }));
      this.history.push({ role: "user", content: results });
      this.#push(this.immediate.splice(0), false);
    }
  }
}

/** `state` lets a test choose the allowance and kill the runtime. */
export function makeFakeSdk(state) {
  return {
    approveAll: () => ({ kind: "approve-once" }),
    RuntimeConnection: { forStdio: (options) => options },
    CopilotRequestHandler: class {},
    CopilotClient: class {
      constructor(options) {
        state.client = this;
        state.clientOptions = options;
        this.handler = options.requestHandler;
        this.rpc = { account: { getQuota: async () => ({ quotaSnapshots: state.quota }) } };
      }
      async start() {}
      async stop() {}
      async forceStop() {
        this.dead = true;
      }
      async ping() {
        if (this.dead) throw new Error("connection closed");
      }
      async listModels() {
        return ["claude-opus-5.5", "claude-opus-5.6", "claude-sonnet-5.6"].map((id) => ({
          id,
          capabilities: { limits: { max_output_tokens: 64_000, max_context_window_tokens: 200_000 } },
          supportedReasoningEfforts: ["low", "medium", "high", "xhigh", "max"],
        }));
      }
      async createSession(config) {
        if (this.dead) throw new Error("connection closed");
        state.sessionConfig = config;
        return new FakeSession(this, config);
      }
    },
  };
}
