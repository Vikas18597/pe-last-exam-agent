// The local model server. See README.md.

import { createHash, randomBytes, timingSafeEqual } from "node:crypto";
import { mkdirSync, realpathSync, rmSync, writeFileSync } from "node:fs";
import { createServer } from "node:http";
import { homedir } from "node:os";
import { join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { parseArgs } from "node:util";
import { Engine } from "./engine.mjs";
import { Ledger, isLabel } from "./ledger.mjs";
import { AdapterError, modelKey, parseRequest } from "./translate.mjs";

const MAX_BODY = 64 * 1024 * 1024;

export const DEFAULTS = Object.freeze({
  model: "claude-opus-5.5",
  port: 8765,
  host: "127.0.0.1",
  taskLimit: 2_500,
  campaignLimit: 25_000,
  floor: 250_000,
});

const digest = (text) => createHash("sha256").update(text).digest();

/** Accepts "Bearer <key>" or "Bearer <key>.<task label>" and returns the label. */
export function readLabel(header, key) {
  const token = /^Bearer (\S+)$/.exec(header ?? "")?.[1] ?? "";
  const dot = token.indexOf(".");
  const given = dot < 0 ? token : token.slice(0, dot);
  const label = dot < 0 ? null : token.slice(dot + 1);
  if (!timingSafeEqual(digest(given), digest(key)) || (label !== null && !isLabel(label))) {
    throw new AdapterError(401, "bad_key", "missing or wrong local key");
  }
  return label;
}

async function readBody(req) {
  const chunks = [];
  let size = 0;
  for await (const chunk of req) {
    size += chunk.length;
    if (size > MAX_BODY) throw new AdapterError(413, "too_large", "the request is too large");
    chunks.push(chunk);
  }
  try {
    return JSON.parse(Buffer.concat(chunks).toString("utf8"));
  } catch {
    throw new AdapterError(400, "bad_json", "the request is not valid JSON");
  }
}

function send(res, status, body) {
  if (res.destroyed || res.headersSent) return;
  const text = JSON.stringify(body);
  res.writeHead(status, { "content-type": "application/json", "content-length": Buffer.byteLength(text) });
  res.end(text);
}

export function makeServer({ engine, key }) {
  const server = createServer(async (req, res) => {
    const caller = {};
    res.on("close", () => {
      caller.gone = true;
      caller.left?.(res.writableFinished);
    });
    try {
      const label = readLabel(req.headers.authorization, key);
      const path = new URL(req.url, "http://localhost").pathname;
      if (req.method === "GET" && path === "/v1/models") {
        send(res, 200, { object: "list", data: [{ id: engine.model, object: "model", owned_by: "github-copilot" }] });
      } else if (req.method === "POST" && path === "/v1/chat/completions") {
        const request = parseRequest(await readBody(req));
        caller.reply = await engine.complete(request, label, caller);
        send(res, 200, caller.reply);
      } else {
        throw new AdapterError(404, "not_found", "this adapter only has /v1/chat/completions and /v1/models");
      }
    } catch (error) {
      let known = error;
      if (!(error instanceof AdapterError)) {
        known = new AdapterError(500, "adapter_error", "the adapter failed");
        if (!caller.gone && !engine.closed) {
          try {
            engine.ledger.event("adapter_error");
          } catch (journalError) {
            known = journalError;
          }
        }
      }
      send(res, known.status, { error: { message: known.message, type: "adapter_error", code: known.code } });
    }
  });
  // A model call can be silent for many minutes, so silence alone never ends a connection.
  server.timeout = 0;
  server.keepAliveTimeout = 120_000;
  server.on("connection", (socket) => socket.setKeepAlive(true, 30_000));
  return server;
}

const defaultStateDir = () =>
  join(process.env.LOCALAPPDATA ?? process.env.XDG_STATE_HOME ?? join(homedir(), ".local", "state"), "copilot-adapter");

const HELP = `Usage: node server.mjs --campaign <name> [options]

  --campaign <name>        required; credits are counted per campaign, across restarts
  --model <name>           claude-opus-5.5 (default), claude-opus-5.6 or claude-sonnet-5.6
  --port <n>               default ${DEFAULTS.port}
  --task-limit <credits>   default ${DEFAULTS.taskLimit}
  --campaign-limit <n>     default ${DEFAULTS.campaignLimit}
  --floor <credits>        refuse to run below this allowance; default ${DEFAULTS.floor}
  --accept-provider-retention
                           required for claude-opus-5.6; see README.md`;

function checkModel(model, acceptProviderRetention) {
  const key = modelKey(model);
  if (!key) throw new Error("--model must be claude-opus-5.5, claude-opus-5.6 or claude-sonnet-5.6");
  if (key === "claude-opus-5.6" && !acceptProviderRetention) {
    throw new Error("the provider may keep prompts sent to claude-opus-5.6; read README.md, then add --accept-provider-retention");
  }
}

export function readOptions(argv) {
  const text = { type: "string" };
  const flag = { type: "boolean" };
  const { values } = parseArgs({
    args: argv,
    options: {
      campaign: text, model: text, port: text, "task-limit": text, "campaign-limit": text,
      floor: text, "accept-provider-retention": flag, help: flag,
    },
  });
  if (values.help) return { help: true };
  if (!values.campaign || !isLabel(values.campaign)) throw new Error("--campaign <name> is required (see --help)");
  const number = (name, fallback) => {
    if (values[name] === undefined) return fallback;
    const value = Number(values[name]);
    if (!values[name].trim() || !Number.isFinite(value) || value < 0) throw new Error(`--${name} must be a number`);
    return value;
  };
  const options = {
    campaign: values.campaign,
    model: values.model ?? DEFAULTS.model,
    port: number("port", DEFAULTS.port),
    taskLimit: number("task-limit", DEFAULTS.taskLimit),
    campaignLimit: number("campaign-limit", DEFAULTS.campaignLimit),
    floor: number("floor", DEFAULTS.floor),
    stateDir: resolve(defaultStateDir()),
    acceptProviderRetention: values["accept-provider-retention"],
  };
  checkModel(options.model, options.acceptProviderRetention);
  return options;
}

export async function run(options, sdk) {
  checkModel(options.model, options.acceptProviderRetention);
  mkdirSync(options.stateDir, { recursive: true, mode: 0o700 });
  const ledger = new Ledger({ dir: options.stateDir, ...options });
  const engine = new Engine({ ...options.engine, sdk, ledger, model: options.model });
  const keyFile = join(options.stateDir, `${options.campaign}.env`);
  let server;
  const stop = async () => {
    rmSync(keyFile, { force: true });
    server?.close();
    try {
      return await engine.close();
    } finally {
      server?.closeAllConnections();
      ledger.close();
    }
  };
  try {
    await engine.start();
    const key = randomBytes(32).toString("hex");
    server = makeServer({ engine, key });
    await new Promise((ready, failed) => {
      server.once("error", failed);
      server.listen(options.port, DEFAULTS.host, ready);
    });
    const url = `http://${DEFAULTS.host}:${server.address().port}/v1`;
    rmSync(keyFile, { force: true });
    writeFileSync(keyFile, `MODEL_API_KEY=${key}\nJUDGE_API_KEY=${key}\nJUDGE_BASE_URL=${url}\n`, { mode: 0o600, flag: "wx" });
    return { engine, ledger, url, key, keyFile, stop, address: () => server.address() };
  } catch (error) {
    await stop();
    throw error;
  }
}

async function main() {
  const options = readOptions(process.argv.slice(2));
  if (options.help) {
    console.log(HELP);
    return;
  }
  const adapter = await run(options, await import("@github/copilot-sdk"));
  const { engine, ledger } = adapter;
  console.log(`Serving ${engine.model} through GitHub Copilot at ${adapter.url}`);
  console.log(`Local key file: ${adapter.keyFile}`);
  console.log(`Call log: ${ledger.path}`);
  console.log(`Credits used by this campaign: ${ledger.total.toFixed(2)} of ${ledger.campaignLimit}`);
  let stopping = false;
  for (const signal of ["SIGINT", "SIGTERM", "SIGBREAK", "SIGHUP"]) {
    process.on(signal, async () => {
      if (stopping) return;
      stopping = true;
      const clean = await adapter.stop().catch(() => false);
      if (!clean) console.error("Could not remove the SDK's temporary folder.");
      process.exit(clean ? 0 : 1);
    });
  }
}

if (process.argv[1] && realpathSync(process.argv[1]) === realpathSync(fileURLToPath(import.meta.url))) {
  main().catch((error) => {
    console.error(`Could not start: ${error.message}`);
    process.exit(1);
  });
}
