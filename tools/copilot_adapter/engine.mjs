// Runs each caller conversation on its own private Copilot SDK session.
//
// The SDK wants to run the whole agent loop itself. Here it may not: every
// model call must be authorised by exactly one caller request. The guard in
// `#sendRequest` sees each outgoing call before it is sent, blocks any call
// nobody asked for (continuations or hidden summaries), and compares
// the SDK's history with the caller's.

import { createHash, randomBytes, randomUUID } from "node:crypto";
import {
  AdapterError, GuardMismatch, NO_SYSTEM, attachmentsOf, buildReply, canonical, guardBody,
  callerModelKey, hasReplies, isCount, modelKey, promptOf, replyKey,
} from "./translate.mjs";
import {
  PRIVATE_SESSION_OPTIONS, makePrivateHome, privateClientOptions, removeLeftoverHomes,
} from "./private_runtime.mjs";

// Far above any real context window, so the SDK never summarises the history
// by itself. If the real window is full, the model's own error comes back.
const NO_COMPACTION_LIMITS = { max_prompt_tokens: 5_000_000, max_context_window_tokens: 6_000_000 };

// Credits per million tokens. Only used to charge a call that never reported
// its usage; finished calls are charged what the SDK reports.
const WORST_INPUT = 500;
const OUTPUT = 2000;
const IMAGE_TOKENS = 16_000;
const TOOL_IDLE_MS = 60 * 60_000;
const STREAM_FINISH = new Map([
  ["end_turn", "stop"], ["stop_sequence", "stop"], ["max_tokens", "length"],
  ["tool_use", "tool_calls"], ["refusal", "content_filter"],
]);
const FINISH_REASONS = new Set(STREAM_FINISH.values());

const finishReason = (turn) => (turn.streamEnded ? turn.streamFinish : null) ??
  (FINISH_REASONS.has(turn.usage?.finishReason) ? turn.usage.finishReason : null);

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms).unref?.());

function within(promise, ms, message) {
  let timer;
  const late = new Promise((_, reject) => {
    timer = setTimeout(() => reject(new Error(message)), ms);
  });
  return Promise.race([promise, late]).finally(() => clearTimeout(timer));
}

/** A lost first turn can safely start again (503); a longer conversation cannot (400). */
const lostError = (conv, detail) =>
  conv.reply || hasReplies(conv.messages)
    ? new AdapterError(400, "session_lost", `the Copilot session for this conversation is gone (${detail}); start again`)
    : new AdapterError(503, "session_lost", `the Copilot session was lost (${detail}); try again`);

const mismatchError = (detail) =>
  new AdapterError(400, "history_mismatch", `refused: ${detail}. This adapter only answers from an unchanged history`);

/** Watches the reply stream for the token counts needed if the call is cut off. */
function tapStream(response, turn) {
  if (!response.body) return response;
  const decoder = new TextDecoder();
  let buffer = "";
  const watch = new TransformStream({
    transform(chunk, controller) {
      controller.enqueue(chunk);
      buffer += decoder.decode(chunk, { stream: true });
      const lines = buffer.split("\n");
      buffer = lines.pop();
      for (const line of lines) {
        if (!line.startsWith("data:")) continue;
        try {
          const event = JSON.parse(line.slice(5));
          if (event?.type === "message_start" && !turn.apiCallId &&
              typeof event.message?.id === "string" && event.message.id) {
            turn.apiCallId = event.message.id;
            const usage = event.message.usage;
            const tokens = [usage?.input_tokens, usage?.cache_read_input_tokens, usage?.cache_creation_input_tokens];
            const total = tokens[0] + tokens[1] + tokens[2];
            if (tokens.every(isCount) && isCount(total)) turn.inputSeen = total;
          }
          if (event?.type === "message_delta") turn.streamFinish = STREAM_FINISH.get(event.delta?.stop_reason);
          if (event?.type === "message_stop") turn.streamEnded = true;
        } catch {
          continue;
        }
      }
    },
  });
  return new Response(response.body.pipeThrough(watch), {
    status: response.status,
    statusText: response.statusText,
    headers: response.headers,
  });
}

const blocked = () =>
  new Response(JSON.stringify({ error: { message: "blocked by the local adapter" } }), {
    status: 400,
    headers: { "content-type": "application/json" },
  });

async function modelError(response) {
  const { status } = response;
  if (status === 400 || status === 413) {
    const error = (await response.json().catch(() => null))?.error;
    const codes = ["context_length_exceeded", "context_window_exceeded", "exceed_context_size_error", "prompt_too_long"];
    if (codes.includes(error?.code) || codes.includes(error?.type) ||
        (typeof error?.message === "string" &&
          /^(?:maximum context length\b.*(?:exceeded|tokens)|(?:the )?prompt (?:is )?too long\b|input is too long\b|(?:the )?input exceeds the available context size\b)/i.test(error.message))) {
      return new AdapterError(400, "context_overflow", "GitHub Copilot reported that the prompt is too long");
    }
  }
  return new AdapterError(status, "model_error", `GitHub Copilot answered HTTP ${status}`);
}

export class Engine {
  constructor({
    sdk, ledger, model, defaultEffort = "medium", defaultMaxTokens = 32_000, maxConversations = 16,
    callCapMs = 45 * 60_000, settleMs = 30_000, graceMs = 5_000, pingMs = 15_000,
  }) {
    Object.assign(this, {
      sdk, ledger, model, defaultEffort, defaultMaxTokens, maxConversations, callCapMs, settleMs, graceMs, pingMs,
    });
    this.conversations = [];
    this.firstRetries = new Map();
    this.runtime = null;
    this.closed = false;
  }

  // ---- runtime -----------------------------------------------------------

  async start() {
    const key = modelKey(this.model);
    if (!key) throw new Error("the adapter supports only Claude Opus 5.5 or 5.6");
    removeLeftoverHomes();
    const { client } = await this.#runtime().catch((error) => {
      if (error instanceof AdapterError) throw error;
      throw new Error("the GitHub Copilot SDK did not start");
    });
    const models = await client.listModels().catch(() => {
      throw new Error("the GitHub Copilot SDK did not list its models");
    });
    const found = models.find((entry) => modelKey(entry.id) === key);
    if (!found) throw new Error(`GitHub Copilot does not offer the model ${key}`);
    this.model = found.id;
    const limits = found.capabilities?.limits;
    this.outputCap = limits?.max_output_tokens ?? this.defaultMaxTokens;
    this.contextWindow = limits?.max_context_window_tokens ?? limits?.max_prompt_tokens;
    if (!Number.isSafeInteger(this.contextWindow) || this.contextWindow <= 0) {
      throw new Error("the GitHub Copilot SDK did not report the model's context limit");
    }
    this.efforts = found.supportedReasoningEfforts;
  }

  #runtime() {
    this.runtime ??= this.#startRuntime().catch((error) => {
      this.runtime = null;
      throw error;
    });
    return this.runtime;
  }

  async #startRuntime() {
    const engine = this;
    class Guard extends this.sdk.CopilotRequestHandler {
      sendRequest(request, ctx) {
        return engine.#sendRequest(request, ctx, (req) => super.sendRequest(req, ctx));
      }
      openWebSocket() {
        throw new Error("blocked by the local adapter");
      }
    }
    const dirs = makePrivateHome();
    const client = new this.sdk.CopilotClient(privateClientOptions(this.sdk, dirs, { requestHandler: new Guard() }));
    try {
      await client.start();
      const quota = await client.rpc.account.getQuota({}).catch(() => {
        throw new AdapterError(503, "allowance_unknown", "the GitHub Copilot SDK did not report the allowance");
      });
      this.ledger.setAllowance(quota?.quotaSnapshots);
      this.ledger.check();
    } catch (error) {
      await within(Promise.resolve(client.forceStop()), 5000, "slow").catch(() => {});
      dirs.remove();
      throw error;
    }
    const runtime = { client, dirs, dead: false };
    runtime.timer = setInterval(() => this.#checkAlive(runtime), this.pingMs);
    runtime.timer.unref?.();
    return runtime;
  }

  async #checkAlive(runtime) {
    if (runtime.checking || runtime.dead) return;
    runtime.checking = true;
    try {
      await within(runtime.client.ping("alive"), 2 * this.pingMs, "no answer");
    } catch {
      await this.#runtimeDied(runtime);
    } finally {
      runtime.checking = false;
    }
  }

  async #runtimeDied(runtime) {
    if (runtime.dead) return;
    runtime.dead = true;
    clearInterval(runtime.timer);
    this.runtime = null;
    let journalError;
    try {
      this.ledger.event("runtime_died");
    } catch (error) {
      journalError = error;
    }
    for (const conv of this.conversations) {
      if (conv.runtime === runtime) this.#kill(conv, journalError ?? lostError(conv, "the SDK stopped"));
    }
    await within(Promise.resolve(runtime.client.forceStop()), 5000, "slow").catch(() => {});
    runtime.dirs.remove();
  }

  async close() {
    this.closed = true;
    for (const conv of this.conversations) this.#kill(conv, lostError(conv, "the adapter is stopping"));
    const runtime = await this.runtime?.catch(() => null);
    if (!runtime || runtime.dead) return true;
    runtime.dead = true;
    clearInterval(runtime.timer);
    try {
      await within(runtime.client.stop(), 15_000, "slow").catch(() => runtime.client.forceStop());
    } catch {
      throw new Error("the GitHub Copilot SDK could not be stopped");
    }
    return runtime.dirs.remove();
  }

  // ---- guard -------------------------------------------------------------

  async #sendRequest(request, ctx, forward) {
    if (request.method === "GET") return forward(request);
    const conv = this.conversations.find((entry) => entry.sessionId === ctx.sessionId);
    const turn = conv?.turn;
    const current = () => turn && conv.turn === turn && !turn.settled && !conv.dead &&
      !this.closed && !ctx.signal?.aborted;
    if (!turn?.armed || !current()) {
      if (this.closed || this.ledger.journalError) return blocked();
      try {
        this.ledger.event("blocked_extra_call", { conversation: conv?.id });
      } catch (error) {
        if (conv) this.#kill(conv, error);
      }
      return blocked();
    }
    turn.armed = false;
    conv.idle = false;
    let text;
    try {
      const body = await request.text();
      if (!current()) return blocked();
      const guarded = guardBody(JSON.parse(body), turn.want);
      text = JSON.stringify(guarded);
      let textBytes = Buffer.byteLength(text);
      let images = 0;
      for (const { content } of guarded.messages) {
        if (!Array.isArray(content)) continue;
        for (const block of content) {
          if (block.type === "image" && block.source?.type === "base64") {
            textBytes -= Buffer.byteLength(block.source.data);
            images += 1;
          }
        }
      }
      turn.size = { textBytes, images };
      const last = conv.lastInput;
      const measured = last?.tokens ?? 0;
      const estimate = measured +
        Math.max(0, textBytes - (last?.textBytes ?? 0)) +
        Math.max(0, images - (last?.images ?? 0)) * IMAGE_TOKENS;
      turn.inputGuess = Math.max(measured, Math.min(this.contextWindow, estimate));
    } catch (error) {
      if (!current()) return blocked();
      const detail = error instanceof GuardMismatch ? ` (${error.message})` : "";
      let refusal = mismatchError(`the SDK's own request could not be verified${detail}`);
      try {
        this.ledger.event("guard_refused", { conversation: conv.id });
      } catch (error) {
        refusal = error;
      }
      this.#kill(conv, refusal);
      return blocked();
    }
    const headers = new Headers(request.headers);
    headers.delete("content-length");
    const outbound = new Request(request.url, { method: "POST", headers, body: text });
    try {
      // Again, because a dropped or parallel call may have been charged since the request came in.
      this.ledger.check(conv.task);
      this.ledger.begin({
        call: turn.id, task: conv.task, conversation: conv.id, model: this.model,
        effort: turn.want.effort, maxTokens: turn.want.maxTokens, toolsOff: turn.want.toolsOff,
        worstCase: this.#worstCase(turn),
      });
    } catch (error) {
      this.#kill(conv, error);
      return blocked();
    }
    turn.sent = true;
    turn.started = Date.now();
    let response;
    try {
      response = await forward(outbound);
    } catch {
      this.#fail(turn, new AdapterError(502, "connection_lost", "the connection to GitHub Copilot failed"));
      return blocked();
    }
    if (!current()) {
      void response.body?.cancel().catch(() => {});
      return blocked();
    }
    if (response.ok) return tapStream(response, turn);

    if (response.status === 401 && !turn.renewed) {
      // An expired sign-in: nothing ran, so the SDK may renew it and send this same call once more.
      try {
        this.#charge(turn, { status: "http_401", credits: 0 });
      } catch (error) {
        this.#fail(turn, error);
        return blocked();
      }
      Object.assign(turn, { renewed: true, armed: true, sent: false, charged: false, id: randomUUID() });
      return response;
    }
    const { status } = response;
    const rejected = (status >= 400 && status < 500 && status !== 408) || status === 503 || status === 529;
    if (rejected) {
      try {
        this.#charge(turn, { status: `http_${status}`, credits: 0 });
      } catch (error) {
        this.#fail(turn, error);
        return blocked();
      }
    }
    this.#fail(turn, await modelError(response), `http_${status}`);
    if (!response.bodyUsed) void response.body?.cancel().catch(() => {});
    return blocked();
  }

  // ---- charging and settling a turn --------------------------------------

  #worstCase(turn) {
    const input = turn.inputSeen ?? turn.inputGuess;
    return (input * WORST_INPUT + turn.want.maxTokens * OUTPUT) / 1e6;
  }

  #charge(turn, fields) {
    if (!turn.sent || turn.charged) return;
    turn.charged = true;
    this.ledger.end({
      call: turn.id, task: turn.conv.task, conversation: turn.conv.id, ms: Date.now() - turn.started, ...fields,
    });
  }

  #settle(turn) {
    turn.settled = true;
    clearTimeout(turn.cap);
    clearTimeout(turn.grace);
  }

  #fail(turn, error, status = error.code) {
    if (turn.settled) return;
    this.#settle(turn);
    // The call may have cost something without telling us, so count the most it could.
    try {
      this.#charge(turn, { status, credits: this.#worstCase(turn), estimated: true });
    } catch (journalError) {
      error = journalError;
    }
    turn.conv.failed = true;
    this.#rememberRetry(turn.conv);
    turn.reject(error);
  }

  #rememberRetry(conv) {
    if (conv.firstKey && !conv.delivered && !hasReplies(conv.messages)) {
      this.firstRetries.set(conv.firstKey, conv.task);
    }
  }

  #kill(conv, error) {
    if (!conv.failed && conv.turn?.settled) this.#rememberRetry(conv);
    conv.dead ??= error;
    if (conv.turn) this.#fail(conv.turn, error);
    conv.pending.clear();
    this.#wake(conv);
  }

  #missingUsage(turn) {
    this.ledger.stop("usage_missing", "GitHub Copilot did not report the usage of a call");
    this.#fail(turn, new AdapterError(402, "usage_missing", "GitHub Copilot did not report this call's usage"));
  }

  #recordUsage(turn, usage) {
    const { want } = turn;
    const nano = usage?.copilotUsage?.totalNanoAiu;
    const complete = [nano, usage?.inputTokens, usage?.outputTokens, usage?.cacheReadTokens, usage?.cacheWriteTokens,
      usage?.inputTokens + usage?.outputTokens].every(isCount) &&
      (usage.aiCreditsStatus ?? "complete") === "complete";
    if (!complete) {
      this.#missingUsage(turn);
      return;
    }
    turn.usage = usage;
    const credits = nano / 1e9;
    const served = modelKey(usage.responseModel);
    const effort = usage.reasoningEffort;
    const maxTokens = usage.maxOutputTokens;
    this.#charge(turn, {
      status: "ok", credits, model: served ? usage.responseModel : null,
      effort: effort === want.effort ? effort : null, maxTokens: isCount(maxTokens) ? maxTokens : null,
      finish: finishReason(turn), inputTokens: usage.inputTokens, cachedTokens: usage.cacheReadTokens,
      cacheWriteTokens: usage.cacheWriteTokens, outputTokens: usage.outputTokens,
      reasoningTokens: isCount(usage.reasoningTokens) ? usage.reasoningTokens : null,
    });

    let wrong = null;
    if (served !== modelKey(this.model) || (usage.model != null && modelKey(usage.model) !== served)) {
      wrong = ["wrong_model", "GitHub Copilot did not confirm the requested model"];
    } else if ((effort != null && effort !== want.effort) || (maxTokens != null && maxTokens !== want.maxTokens)) {
      wrong = ["wrong_settings", "GitHub Copilot reported different reasoning effort or output limits"];
    }
    if (wrong) {
      this.ledger.stop(...wrong);
      this.#fail(turn, new AdapterError(400, ...wrong));
    }
  }

  #finish(turn) {
    if (turn.settled) return;
    const { conv, usage } = turn;
    if (!usage) {
      this.#missingUsage(turn);
      return;
    }
    const finish = finishReason(turn);
    if (!finish) {
      this.#fail(turn, new AdapterError(502, "unknown_finish", "GitHub Copilot did not confirm how the reply ended"));
      return;
    }
    if (finish === "tool_calls") {
      const calls = turn.message?.data?.toolRequests;
      if (!Array.isArray(calls) || !calls.length || calls.some((call) =>
        typeof call?.toolCallId !== "string" || !call.toolCallId.trim() ||
        typeof call.name !== "string" || !call.name.trim() ||
        (call.arguments != null && (typeof call.arguments !== "object" || Array.isArray(call.arguments)))
      )) {
        this.#fail(turn, new AdapterError(502, "invalid_tool_calls", "GitHub Copilot reported a tool-call finish without usable tool calls"));
        return;
      }
    }
    this.#settle(turn);
    conv.replyEvent = turn.message?.id ?? null;
    conv.reply = buildReply({
      id: `chatcmpl-${randomBytes(12).toString("hex")}`, model: this.model, message: turn.message?.data,
      usage, finish, created: Math.floor(Date.now() / 1000),
    });
    conv.replyKey = replyKey(conv.reply);
    conv.lastInput = { ...turn.size, tokens: usage.inputTokens };
    conv.lastUsed = Date.now();
    turn.resolve(conv.reply);
  }

  #onEvent(conv, event) {
    const turn = conv.turn;
    try {
      this.#handleEvent(conv, turn, event);
    } catch (error) {
      if (error !== this.ledger.journalError) throw error;
      this.#kill(conv, error);
    }
  }

  #handleEvent(conv, turn, event) {
    if (event.type === "session.idle") {
      conv.idle = true;
      if (turn && !turn.settled) this.#idleBeforeReply(turn);
      this.#wake(conv);
      return;
    }
    const matched = turn?.sent && !turn.settled && turn.apiCallId && event.data?.apiCallId === turn.apiCallId;
    if (event.type === "assistant.usage") {
      if (matched && !turn.usage) this.#recordUsage(turn, event.data);
      if (event.data?.quotaSnapshots?.premium_interactions !== undefined) {
        this.ledger.setAllowance(event.data.quotaSnapshots);
      }
    } else if (event.type === "assistant.message" && matched) {
      turn.message ??= event;
    } else return;
    if (!matched || turn.settled) return;
    if (turn.usage && turn.message) this.#finish(turn);
    else if (turn.message) turn.grace = setTimeout(() => {
      try {
        this.#finish(turn);
      } catch (error) {
        if (error !== this.ledger.journalError) throw error;
        this.#kill(conv, error);
      }
    }, this.graceMs);
  }

  #idleBeforeReply(turn) {
    if (turn.usage || turn.message || turn.streamEnded) {
      this.#finish(turn);
    } else if (turn.sent) {
      this.#fail(turn, new AdapterError(502, "connection_lost", "the model's answer was cut off by a lost connection"));
    } else {
      // Possibly a late event from the step before, so give this turn a moment to start.
      clearTimeout(turn.grace);
      turn.grace = setTimeout(() => {
        if (turn.sent || turn.settled) return;
        this.#kill(turn.conv, turn.renewed
          ? new AdapterError(401, "sign_in", "GitHub Copilot refused the sign-in on this PC")
          : lostError(turn.conv, "the SDK did not send the request"));
      }, this.graceMs);
    }
  }

  #wake(conv) {
    for (const resolve of conv.waiters.splice(0)) resolve();
  }

  async #until(conv, ready, problem) {
    const deadline = Date.now() + this.settleMs;
    while (!ready()) {
      if (conv.dead) throw conv.dead;
      if (Date.now() >= deadline) throw new Error(problem);
      await Promise.race([new Promise((resolve) => conv.waiters.push(resolve)), sleep(deadline - Date.now())]);
    }
  }

  /** Waits until the SDK has nothing in progress; `abort` makes it give up first. */
  async #quiet(conv, abort) {
    if (!conv.idle && abort) {
      conv.pending.clear();
      await conv.session.abort();
    }
    await this.#until(conv, () => conv.idle, "the SDK did not become idle");
  }

  // ---- conversations -----------------------------------------------------

  /** Finds the conversation this history belongs to, and how it moves on. */
  #match(request, label) {
    const firstTurn = !hasReplies(request.messages);
    const options = [];
    for (const conv of this.conversations.toReversed()) {
      if (conv.label !== label || conv.system !== request.system || (firstTurn && conv.dead)) continue;
      if (!conv.keys.every((key, index) => request.keys[index] === key)) continue;
      const rest = request.messages.slice(conv.keys.length);
      // Two identical first requests are two separate runs, unless the first
      // one's caller went away before it got the answer.
      const abandoned = conv.callers === 0 && !conv.delivered;
      if (rest.length === 0) {
        if (!firstTurn || (abandoned && !conv.failed)) options.push({ rank: 1, conv, step: "repeat" });
        else options.push({ rank: 1, conv, step: "new" });
      } else if (conv.replyKey && request.keys[conv.keys.length] === conv.replyKey && rest.length > 1) {
        options.push({ rank: 0, conv, step: "continue", rest: rest.slice(1) });
      } else if (rest.every((message) => message.role === "user")) {
        const canDrop = conv.failed || abandoned || conv.reply?.choices[0].finish_reason === "length";
        if (canDrop) options.push({ rank: 2, conv, step: "drop", rest });
        else options.push({ rank: 2, conv, step: "refuse" });
      }
    }
    options.sort((a, b) => a.rank - b.rank || b.conv.keys.length - a.conv.keys.length ||
      b.conv.lastUsed - a.conv.lastUsed);
    return options[0]?.step === "new" ? null : options[0] ?? null;
  }

  /** Records who is waiting for this conversation, so an answer nobody received can be given again. */
  #join(conv, caller) {
    conv.lastUsed = Date.now();
    if (caller.gone) return;
    conv.callers += 1;
    caller.left = (delivered) => {
      caller.left = null;
      conv.callers -= 1;
      if (delivered && caller.reply === conv.reply) {
        conv.delivered = true;
        if (this.firstRetries.get(conv.firstKey) === conv.task) this.firstRetries.delete(conv.firstKey);
      }
    };
  }

  /** Answers one chat request. `caller` is shared with the server, see `#join`. */
  async complete(request, label, caller = {}) {
    if (this.closed) throw new AdapterError(503, "stopping", "the adapter is stopping");
    if (callerModelKey(request.model) !== modelKey(this.model)) {
      throw new AdapterError(400, "wrong_model", `this adapter was started for ${this.model}`);
    }
    const effort = request.effort ?? this.defaultEffort;
    const maxTokens = request.maxTokens ?? Math.min(this.defaultMaxTokens, this.outputCap);
    if (maxTokens > this.outputCap) {
      throw new AdapterError(400, "output_too_long", `${this.model} can write at most ${this.outputCap} tokens`);
    }
    if (this.efforts && !this.efforts.includes(effort)) {
      throw new AdapterError(400, "unsupported_setting", `${this.model} does not support the requested reasoning effort`);
    }
    if (request.format && request.tools) {
      throw new AdapterError(400, "unsupported_setting", "response_format cannot be combined with tools");
    }
    const settings = canonical([effort, maxTokens, request.format]);

    if (this.ledger.journalError) throw this.ledger.journalError;
    const found = this.#match(request, label);
    let conv = found?.conv;
    if (!conv && request.messages.some((message) => message.role !== "user")) {
      this.ledger.event("history_refused");
      throw mismatchError("no live conversation has these earlier messages; they were changed, or its session is gone");
    }
    if (conv?.dead) throw conv.dead;
    if (conv && (conv.settings !== settings || (request.tools && canonical(request.tools) !== canonical(conv.tools)))) {
      throw new AdapterError(400, "settings_changed", "tools, effort and output size cannot change inside a conversation");
    }
    if (conv?.changing) throw new AdapterError(409, "conversation_busy", "this conversation is already changing; try again");
    if (found?.step === "refuse") throw mismatchError("a delivered reply was left out or the call is still running");
    const toolsOff = Boolean((conv ? conv.tools : request.tools) && (request.toolsOff || !request.tools));
    if (found?.step === "repeat" && !conv.failed) {
      if (conv.want.toolsOff !== toolsOff) {
        throw new AdapterError(400, "settings_changed", "tool mode cannot change when replaying a turn");
      }
      this.#join(conv, caller);
      return conv.turn.promise;
    }

    let firstKey;
    let task = conv?.task ?? label ?? undefined;
    if (!conv && label === null) {
      const prefix = createHash("sha256").update(canonical(request.system));
      for (const key of request.keys) {
        prefix.update(key);
        const digest = prefix.copy().digest("hex");
        const previousTask = this.firstRetries.get(digest);
        if (previousTask !== undefined || task === undefined) {
          firstKey = digest;
          task = previousTask;
        }
      }
    }
    this.ledger.check(task);
    if (!conv) {
      this.#makeRoom();
      conv = this.#newConversation(request, label, task, firstKey, effort, maxTokens, settings);
    }
    this.#join(conv, caller);
    conv.changing = true;
    try {
      if (!conv.session) await this.#openSession(conv);
      const act = await this.#prepare(conv, found, request);
      if (conv.dead) throw conv.dead;
      conv.messages = request.messages;
      conv.keys = request.keys;
      conv.want = {
        ...conv.want,
        messages: request.messages,
        toolsOff,
      };
      this.#beginTurn(conv);
      await act();
    } catch (error) {
      const known = error instanceof AdapterError ? error : lostError(conv, "the SDK could not prepare the turn");
      this.#kill(conv, known);
      throw conv.dead;
    } finally {
      conv.changing = false;
    }
    return conv.turn.promise;
  }

  #newConversation(request, label, task, firstKey, effort, maxTokens, settings) {
    const id = randomBytes(6).toString("hex");
    const conv = {
      id, label, settings, firstKey,
      task: task ?? `conversation:${id}`,
      system: request.system,
      tools: request.tools,
      messages: request.messages,
      keys: request.keys,
      want: { model: this.model, system: request.system, tools: request.tools, format: request.format, effort, maxTokens },
      session: null, sessionId: null, runtime: null,
      turn: null, reply: null, replyKey: null, replyEvent: null,
      dead: null, failed: false, idle: true, changing: false,
      callers: 0, delivered: false, lastUsed: Date.now(),
      pending: new Map(), waiters: [],
    };
    this.conversations.push(conv);
    return conv;
  }

  async #openSession(conv) {
    const runtime = await this.#runtime().catch((error) => {
      if (error instanceof AdapterError) throw error;
      throw new AdapterError(503, "sdk_unavailable", "the Copilot SDK did not start; try again");
    });
    const tools = conv.tools ?? [];
    conv.runtime = runtime;
    conv.sessionId = randomUUID();
    conv.session = await runtime.client.createSession({
      ...PRIVATE_SESSION_OPTIONS,
      sessionId: conv.sessionId,
      model: this.model,
      contextTier: "long_context",
      reasoningEffort: conv.want.effort,
      workingDirectory: runtime.dirs.work,
      tools: tools.map((tool) => ({
        name: tool.name,
        description: tool.description,
        parameters: tool.schema,
        overridesBuiltInTool: true,
        skipPermission: true,
        defer: "never",
        // Never runs anything: it waits until the caller sends the tool's result.
        handler: (_args, call) => new Promise((resolve) => {
          conv.pending.set(call.toolCallId, resolve);
          this.#wake(conv);
        }),
      })),
      availableTools: tools.map((tool) => tool.name),
      toolSearch: { enabled: false },
      largeOutput: { enabled: false },
      onPermissionRequest: this.sdk.approveAll,
      systemMessage: { mode: "replace", content: conv.system.trim() ? conv.system : NO_SYSTEM },
      modelCapabilities: { limits: { max_output_tokens: conv.want.maxTokens, ...NO_COMPACTION_LIMITS } },
      onEvent: (event) => this.#onEvent(conv, event),
    });
  }

  #beginTurn(conv) {
    const turn = { conv, want: conv.want, id: randomUUID(), armed: true, sent: false, settled: false, charged: false };
    turn.promise = new Promise((resolve, reject) => Object.assign(turn, { resolve, reject }));
    turn.promise.catch(() => {});
    turn.cap = setTimeout(() => {
      this.#fail(turn, new AdapterError(504, "call_timeout", "the model call took too long and was stopped"));
      conv.session.abort().catch(() => {});
    }, this.callCapMs);
    turn.cap.unref?.();
    Object.assign(conv, { turn, reply: null, replyKey: null, replyEvent: null, failed: false, idle: false, delivered: false });
  }

  /** Brings the SDK session to the right point. Returns the step that starts the call. */
  async #prepare(conv, found, request) {
    const item = (message) => {
      const attachments = attachmentsOf(message);
      return { prompt: promptOf(message), ...(attachments.length ? { attachments } : {}) };
    };
    const start = (users) => () => conv.session.rpc.sendMessages({
      messages: users.map(item),
      ...(conv.want.format ? { responseFormat: conv.want.format } : {}),
    });
    if (!found) return start(request.messages);

    if (found.step === "repeat") {
      await this.#quiet(conv, true);
      return start([]);
    }

    if (found.step === "drop") {
      this.#fail(conv.turn, new AdapterError(409, "superseded", "a newer request replaced this one"));
      if (this.ledger.journalError) throw this.ledger.journalError;
      const { replyEvent } = conv;
      await this.#quiet(conv, true);
      if (replyEvent) await conv.session.rpc.history.truncate({ eventId: replyEvent });
      return start(found.rest);
    }

    const calls = conv.reply.choices[0].message.tool_calls ?? [];
    const results = new Map();
    const notes = [];
    for (const message of found.rest) {
      if (message.role === "assistant") throw mismatchError("the history contains an answer this adapter did not give");
      if (message.role === "user") notes.push(message);
      else if (notes.length || results.has(message.id)) throw mismatchError("tool results are repeated or out of order");
      else results.set(message.id, message.text);
    }
    const expected = new Set(calls.map((call) => call.id));
    if (calls.length !== expected.size || expected.size !== results.size || [...results.keys()].some((id) => !expected.has(id))) {
      throw mismatchError("the tool results do not match the tool calls");
    }
    // The SDK answers a call to a tool that does not exist by itself; the guard
    // then puts the caller's own result in its place.
    const known = calls.filter((call) => conv.tools?.some((tool) => tool.name === call.function.name));
    if (!known.length) {
      await this.#quiet(conv, false);
      return start(notes);
    }
    await this.#until(conv, () => known.every((call) => conv.pending.has(call.id)),
      "the SDK is not waiting for these tool results");
    return async () => {
      for (const note of notes) await conv.session.send({ ...item(note), mode: "immediate" });
      for (const { id } of known) {
        const resolve = conv.pending.get(id);
        conv.pending.delete(id);
        resolve(results.get(id));
      }
    };
  }

  #makeRoom() {
    while (this.conversations.length >= this.maxConversations) {
      const [oldest] = this.conversations
        .filter((conv) => conv.dead || (!conv.changing && conv.turn?.settled &&
          (!conv.reply?.choices[0].message.tool_calls?.length || Date.now() - conv.lastUsed >= TOOL_IDLE_MS)))
        .sort((a, b) => a.lastUsed - b.lastUsed);
      if (!oldest) throw new AdapterError(429, "too_many_conversations", "too many conversations at once; try again later");
      this.conversations.splice(this.conversations.indexOf(oldest), 1);
      oldest.session?.disconnect().catch(() => {});
      this.ledger.event("conversation_closed", { conversation: oldest.id });
    }
  }
}
