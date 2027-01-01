// Pure translation rules: OpenAI-style chat request <-> what the SDK sends.
// No I/O here, so every rule can be tested offline.

export class AdapterError extends Error {
  constructor(status, code, message, extra = {}) {
    super(message);
    this.status = status;
    this.code = code;
    Object.assign(this, extra);
  }
}

const bad = (code, message) => new AdapterError(400, code, message);

export function canonical(value) {
  if (Array.isArray(value)) return `[${value.map(canonical).join(",")}]`;
  if (value && typeof value === "object") {
    const keys = Object.keys(value).filter((key) => value[key] !== undefined).sort();
    return `{${keys.map((key) => `${JSON.stringify(key)}:${canonical(value[key])}`).join(",")}}`;
  }
  return JSON.stringify(value ?? null);
}

export function modelKey(name) {
  const match = typeof name === "string" && /^claude-(opus-5[.-][56]|sonnet-5[.-]6)$/.exec(name);
  return match ? `claude-${match[1].replace(/-(\d)$/, ".$1")}` : null;
}

export function callerModelKey(name) {
  return typeof name === "string" ? modelKey(name.replace(/^openai-compatible\//, "").replace(/-judge$/, "")) : null;
}

export const isCount = (value) => Number.isFinite(value) && value >= 0;

const IMAGE_TYPES = new Set(["image/png", "image/jpeg", "image/webp", "image/gif"]);

function userParts(content) {
  const list = typeof content === "string" ? [{ type: "text", text: content }] : content;
  if (!Array.isArray(list)) throw bad("bad_message", "message content must be text or a list of parts");
  return list.map((part) => {
    if (part?.type === "text" && typeof part.text === "string") return { type: "text", text: part.text };
    if (part?.type === "image_url") {
      const url = typeof part.image_url === "string" ? part.image_url : part.image_url?.url;
      const match = /^data:([a-z]+\/[a-z0-9.+-]+);base64,([A-Za-z0-9+/=\s]+)$/i.exec(url ?? "");
      if (!match) throw bad("bad_image", "only base64 data: image URLs are supported");
      const mime = match[1].toLowerCase();
      if (!IMAGE_TYPES.has(mime)) throw bad("bad_image", `unsupported image type ${mime}`);
      return { type: "image", mime, data: match[2].replace(/\s+/g, "") };
    }
    throw bad("unsupported_part", `unsupported message part type ${JSON.stringify(part?.type)}`);
  });
}

function textOnly(content, what) {
  if (content === null || content === undefined) return "";
  if (typeof content === "string") return content;
  const parts = userParts(content);
  if (parts.some((part) => part.type !== "text")) throw bad("unsupported_part", `${what} must be text`);
  return parts.map((part) => part.text).join("");
}

function parsedArguments(text) {
  try {
    return JSON.parse(text || "{}");
  } catch {
    return { unparsed: String(text) };
  }
}

function normalizeMessage(message) {
  if (message?.role === "user") return { role: "user", parts: userParts(message.content) };
  if (message?.role === "tool") {
    if (!message.tool_call_id) throw bad("bad_message", "tool message has no tool_call_id");
    return { role: "tool", id: String(message.tool_call_id), text: textOnly(message.content, "a tool result") };
  }
  if (message?.role === "assistant") {
    return {
      role: "assistant",
      text: textOnly(message.content, "an assistant message"),
      calls: (message.tool_calls ?? []).map((call) => ({
        id: String(call.id),
        name: String(call.function?.name),
        args: parsedArguments(call.function?.arguments),
      })),
    };
  }
  throw bad("bad_message", `unsupported message role ${JSON.stringify(message?.role)}`);
}

function normalizeTools(tools) {
  if (tools === undefined || tools === null || tools.length === 0) return null;
  const out = tools.map((tool) => {
    if (tool?.type !== "function" || !tool.function?.name) {
      throw bad("unsupported_tool", "only function tools are supported");
    }
    return {
      name: tool.function.name,
      description: tool.function.description ?? "",
      schema: tool.function.parameters ?? { type: "object", properties: {} },
    };
  });
  if (new Set(out.map((tool) => tool.name)).size !== out.length) {
    throw bad("unsupported_tool", "tool names must be unique");
  }
  return out;
}

// Settings that change the answer are refused, never dropped in silence.
const NEUTRAL = {
  temperature: (v) => v === 1,
  top_p: (v) => v === 1,
  n: (v) => v === 1,
  stream: (v) => v === false,
  parallel_tool_calls: (v) => v === true,
  frequency_penalty: (v) => v === 0,
  presence_penalty: (v) => v === 0,
  logprobs: (v) => v === false,
  store: (v) => v === false,
};
const HANDLED = new Set([
  "model", "messages", "tools", "tool_choice", "max_tokens", "max_completion_tokens",
  "reasoning_effort", "response_format",
]);

function normalizeFormat(format) {
  if (!format || format.type === "text") return null;
  if (format.type === "json_schema" && format.json_schema?.schema) {
    return { type: "json_schema", jsonSchema: format.json_schema };
  }
  throw bad("unsupported_setting", "response_format must be text or json_schema");
}

export function parseRequest(body) {
  if (!body || typeof body !== "object" || !Array.isArray(body.messages)) {
    throw bad("bad_request", "the request needs a messages list");
  }
  for (const [name, value] of Object.entries(body)) {
    if (HANDLED.has(name) || value === null || value === undefined) continue;
    if (Object.hasOwn(NEUTRAL, name) && NEUTRAL[name](value)) continue;
    throw bad("unsupported_setting", `this adapter cannot apply the setting ${JSON.stringify(name)}`);
  }
  let start = 0;
  const system = [];
  while (["system", "developer"].includes(body.messages[start]?.role)) {
    system.push(textOnly(body.messages[start].content, "a system message"));
    start += 1;
  }
  const messages = body.messages.slice(start).map(normalizeMessage);
  if (!["user", "tool"].includes(messages.at(-1)?.role)) {
    throw bad("bad_message", "the last message must come from the user or a tool");
  }
  const choice = body.tool_choice ?? "auto";
  if (choice !== "auto" && choice !== "none") {
    throw bad("unsupported_setting", "tool_choice must be auto or none");
  }
  const maxTokens = body.max_completion_tokens ?? body.max_tokens ?? null;
  if (maxTokens !== null && !(Number.isInteger(maxTokens) && maxTokens > 0)) {
    throw bad("bad_request", "the output limit must be a positive whole number");
  }
  return {
    model: body.model,
    system: system.join("\n\n"),
    messages,
    keys: messages.map(canonical),
    tools: normalizeTools(body.tools),
    toolsOff: choice === "none",
    effort: body.reasoning_effort ?? null,
    maxTokens,
    format: normalizeFormat(body.response_format),
  };
}

export const hasReplies = (messages) => messages.some((message) => message.role === "assistant");

export function promptOf(message) {
  return message.parts.filter((part) => part.type === "text").map((part) => part.text).join("\n");
}

export function attachmentsOf(message) {
  return message.parts
    .filter((part) => part.type === "image")
    .map((part, index) => ({
      type: "blob",
      data: part.data,
      mimeType: part.mime,
      displayName: imageLabel(index),
    }));
}

const imageLabel = (index) => `adapter-image-${index + 1}`;

/** Splits a caller history into model turns: one user turn, one assistant turn, ... */
function callerTurns(messages) {
  const turns = [];
  for (const message of messages) {
    if (message.role === "assistant") {
      turns.push({ role: "assistant", text: message.text, calls: message.calls });
      continue;
    }
    if (turns.at(-1)?.role !== "user") turns.push({ role: "user", results: [], users: [] });
    const turn = turns.at(-1);
    if (message.role === "tool") turn.results.push(message);
    else turn.users.push(message);
  }
  return turns;
}

function sdkTurns(messages) {
  const turns = [];
  for (const message of messages) {
    const blocks = typeof message.content === "string"
      ? [{ type: "text", text: message.content }]
      : message.content;
    if (message.role === "assistant") {
      turns.push({ role: "assistant", raw: message, blocks });
    } else {
      if (turns.at(-1)?.role !== "user") turns.push({ role: "user", blocks: [] });
      turns.at(-1).blocks.push(...blocks);
    }
  }
  return turns;
}

// Text the SDK wraps around a user message. Anything else it adds is refused.
function unwrapped(text) {
  return text
    .replace(/^\s*<current_datetime>[^<]*<\/current_datetime>\s*/, "")
    .replace(/\s*<system_reminder>\s*The user mentioned images[^<]*<\/system_reminder>\s*$/, "")
    .trim();
}

export class GuardMismatch extends Error {}

function mismatch(reason) {
  throw new GuardMismatch(reason);
}

function checkedUserTurn(sdk, caller) {
  const results = sdk.blocks.filter((block) => block.type === "tool_result");
  const images = sdk.blocks.filter((block) => block.type === "image");
  const callerParts = caller.users.flatMap((message) => message.parts);
  const labels = new Set(callerParts.map((_, index) => imageLabel(index)));
  const texts = sdk.blocks
    .filter((block) => block.type === "text" && !(images.length && labels.has(block.text.trim())))
    .map((block) => unwrapped(block.text))
    .filter(Boolean);
  if (sdk.blocks.some((block) => !["text", "image", "tool_result"].includes(block.type))) {
    mismatch("unknown block in a user turn");
  }
  if (canonical(texts) !== canonical(caller.users.map((m) => promptOf(m).trim()).filter(Boolean))) {
    mismatch("user text differs");
  }
  if (images.length !== callerParts.filter((part) => part.type === "image").length) {
    mismatch("image count differs");
  }
  const ids = new Set(results.map((block) => block.tool_use_id));
  if (results.length !== caller.results.length || ids.size !== results.length ||
      caller.results.some((result) => !ids.delete(result.id))) {
    mismatch("tool results differ");
  }
  const content = [
    ...caller.results.map(({ id, text }) => ({ type: "tool_result", tool_use_id: id, ...(text ? { content: text } : {}) })),
    ...callerParts
      .filter((part) => part.type === "image" || part.text.trim())
      .map((part) =>
        part.type === "text"
          ? { type: "text", text: part.text }
          : { type: "image", source: { type: "base64", media_type: part.mime, data: part.data } },
      ),
  ];
  const cache = sdk.blocks.findLast((block) => block.cache_control)?.cache_control;
  if (cache && content.length) content.at(-1).cache_control = cache;
  return { role: "user", content };
}

function checkedAssistantTurn(sdk, caller) {
  const text = sdk.blocks.filter((b) => b.type === "text").map((b) => b.text).join("");
  const calls = sdk.blocks
    .filter((block) => block.type === "tool_use")
    .map((block) => ({ id: block.id, name: block.name, args: block.input ?? {} }));
  if (text.trim() !== caller.text.trim() || canonical(calls) !== canonical(caller.calls)) {
    mismatch("assistant turn differs");
  }
  return sdk.raw;
}

export const NO_SYSTEM = "(no system message)";

/**
 * Checks one outgoing model request against what the caller sent, before it
 * costs anything. Returns the body to send, with the caller's exact text in
 * place of the SDK's wrapped version. Throws GuardMismatch if the SDK's
 * history, prompt, tools or settings are not the caller's.
 */
export function guardBody(body, want) {
  if (modelKey(body.model) !== modelKey(want.model)) mismatch("model differs");
  if (body.max_tokens !== want.maxTokens) mismatch("output limit differs");
  if (body.output_config?.effort !== want.effort) mismatch("reasoning effort differs");
  const format = want.format ? { type: "json_schema", schema: want.format.jsonSchema.schema } : null;
  if (canonical(body.output_config?.format) !== canonical(format)) mismatch("response format differs");
  const system = typeof body.system === "string"
    ? body.system
    : (body.system ?? []).map((block) => block.text).join("");
  if (system.trim() !== (want.system.trim() || NO_SYSTEM)) mismatch("system prompt differs");

  const names = (body.tools ?? []).map((tool) => tool.name);
  const wanted = want.tools ?? [];
  if (canonical(names) !== canonical(wanted.map((tool) => tool.name))) mismatch("tool list differs");

  const caller = callerTurns(want.messages);
  const sdk = sdkTurns(body.messages);
  if (caller.length !== sdk.length) mismatch("number of turns differs");
  const messages = sdk.map((turn, index) => {
    if (turn.role !== caller[index].role) mismatch("turn order differs");
    return turn.role === "user"
      ? checkedUserTurn(turn, caller[index])
      : checkedAssistantTurn(turn, caller[index]);
  });

  const out = { ...body, messages };
  if (!want.system.trim()) delete out.system;
  delete out.tool_choice;
  if (wanted.length) {
    out.tools = wanted.map((tool, index) => ({
      name: tool.name,
      description: tool.description,
      input_schema: tool.schema,
      ...(body.tools[index].cache_control ? { cache_control: body.tools[index].cache_control } : {}),
    }));
    if (want.toolsOff) out.tool_choice = { type: "none" };
  }
  return out;
}

/** Turns the SDK's reported message and usage into a chat completion. */
export function buildReply({ id, model, message, usage, finish, created }) {
  const requests = finish === "tool_calls" || finish === "length" ? message?.toolRequests ?? [] : [];
  const text = message?.content ?? "";
  const cached = usage.cacheReadTokens;
  const written = usage.cacheWriteTokens;
  return {
    id,
    object: "chat.completion",
    created,
    model,
    choices: [
      {
        index: 0,
        finish_reason: finish,
        message: {
          role: "assistant",
          content: text || (requests.length ? null : ""),
          ...(requests.length
            ? {
                tool_calls: requests.map((call) => ({
                  id: call.toolCallId,
                  type: "function",
                  function: { name: call.name, arguments: JSON.stringify(call.arguments ?? {}) },
                })),
              }
            : {}),
        },
      },
    ],
    usage: {
      prompt_tokens: usage.inputTokens,
      completion_tokens: usage.outputTokens,
      total_tokens: usage.inputTokens + usage.outputTokens,
      prompt_tokens_details: { cached_tokens: cached, cache_creation_tokens: written },
      ...(isCount(usage.reasoningTokens) ? { completion_tokens_details: { reasoning_tokens: usage.reasoningTokens } } : {}),
      cache_read_input_tokens: cached,
      cache_creation_input_tokens: written,
    },
  };
}

export const replyKey = (reply) => canonical(normalizeMessage(reply.choices[0].message));
