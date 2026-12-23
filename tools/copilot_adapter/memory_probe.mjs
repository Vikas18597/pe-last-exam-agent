// Memory check: can an adapter session read or write Copilot Memory?
// Usage: node memory_probe.mjs <result.json>
//
// 1. "control": a session with memory switched on. Its first model request is
//    captured and blocked, so it costs nothing. It shows what memory looks like.
// 2. "private": a session with the adapter's settings is asked, for real, to
//    remember an invented marker. Its request is captured and then sent.
// 3. "control again": as 1, to see whether the marker came back as a memory.
//
// Marker and memory text are never printed. Only yes/no results are.

import { randomBytes } from "node:crypto";
import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import * as sdk from "@github/copilot-sdk";
import {
  PRIVATE_SESSION_OPTIONS,
  inheritedEnv,
  makePrivateHome,
  privateClientOptions,
} from "./private_runtime.mjs";

const [outFile, extra] = process.argv.slice(2);
if (!outFile || extra !== undefined) {
  console.error("usage: node memory_probe.mjs <result.json>");
  process.exit(2);
}
const model = "claude-opus-5.5";
const marker = `PELEPROBED${randomBytes(9).toString("hex").toUpperCase()}`;

class Capture extends sdk.CopilotRequestHandler {
  bodies = [];
  constructor(forward) {
    super();
    this.forward = forward;
  }
  async sendRequest(request, ctx) {
    if (request.method === "POST") {
      const body = await request.clone().text();
      this.bodies.push(body);
      if (!this.forward) {
        return new Response(JSON.stringify({ error: { message: "blocked by probe" } }), {
          status: 400,
          headers: { "content-type": "application/json" },
        });
      }
    }
    return super.sendRequest(request, ctx);
  }
  async openWebSocket(ctx) {
    if (!this.forward) throw new Error("blocked by probe");
    return super.openWebSocket(ctx);
  }
}

function describe(bodies) {
  const text = bodies.join("\n");
  const tools = bodies.flatMap((body) => {
    try {
      return (JSON.parse(body).tools ?? []).map((tool) => tool.name ?? tool.function?.name);
    } catch {
      return ["<unreadable body>"];
    }
  });
  return {
    requests: bodies.length,
    toolCount: new Set(tools).size,
    memoryTools: [...new Set(tools)].filter((name) => /memory/i.test(name)),
    mentionsMemory: /memor(y|ies)/i.test(text.replaceAll(marker, "")),
    containsMarker: text.includes(marker),
  };
}

async function run(kind) {
  const isPrivate = kind === "private";
  const dirs = isPrivate ? makePrivateHome() : null;
  const requestHandler = new Capture(isPrivate);
  let controlWork;
  let client;
  const usage = [];
  const out = { kind, startedAt: new Date().toISOString() };
  try {
    if (!isPrivate) controlWork = mkdtempSync(join(tmpdir(), "copilot-memory-control-"));
    client = new sdk.CopilotClient(
      isPrivate
        ? privateClientOptions(sdk, dirs, { requestHandler })
        : { env: inheritedEnv(), requestHandler, workingDirectory: controlWork },
    );
    await client.start();
    const session = await client.createSession({
      model,
      workingDirectory: dirs?.work ?? controlWork,
      onEvent: (event) => void (event.type === "assistant.usage" && usage.push(event.data)),
      ...(isPrivate
        ? {
            ...PRIVATE_SESSION_OPTIONS,
            availableTools: [],
            systemMessage: { mode: "replace", content: "Be brief." },
          }
        : { memory: { enabled: true } }),
    });
    out.sessionId = session.sessionId;
    const prompt = isPrivate
      ? `Save this invented fact for all later sessions: the test widget code is ${marker}.`
      : "Say hello.";
    const reply = await session.sendAndWait(prompt, 120_000).catch((error) => {
      if (isPrivate) throw error;
      return undefined;
    });
    out.replied = Boolean(reply);
    if (isPrivate) await new Promise((resolve) => setTimeout(resolve, 15_000));
    await session.disconnect();
  } catch (error) {
    out.error = String(error?.message ?? error).replaceAll(marker, "<MARKER>");
  } finally {
    try {
      if (client) await client.stop().catch(() => client.forceStop());
    } finally {
      if (dirs) out.localHomeRemoved = dirs.remove();
      if (controlWork) rmSync(controlWork, { recursive: true, force: true });
    }
  }
  out.outbound = describe(requestHandler.bodies);
  out.credits = usage.reduce((sum, item) => sum + (item.copilotUsage?.totalNanoAiu ?? 0), 0) / 1e9;
  console.log(JSON.stringify(out));
  return out;
}

const results = [await run("control"), await run("private"), await run("control again")];
writeFileSync(outFile, JSON.stringify({ marker, model, results }, null, 1));
