// Storage check: does session text end up in GitHub's cloud history?
// Usage: node storage_probe.mjs private|default <result.json>
//
// The marker is written to the result file and never printed, because the
// terminal of whoever runs this may itself be a synced Copilot session.

import { randomBytes, randomUUID } from "node:crypto";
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

const [kind, outFile, extra] = process.argv.slice(2);
if (!["private", "default"].includes(kind) || !outFile || extra !== undefined) {
  console.error("usage: node storage_probe.mjs private|default <result.json>");
  process.exit(2);
}
const model = "claude-opus-5.5";

const marker = `PELEPROBE${kind === "private" ? "A" : "B"}${randomBytes(9).toString("hex").toUpperCase()}`;
const sessionId = randomUUID();
let telemetryEvents = 0;
let eventsContainingMarker = 0;
let sessionEvents = 0;
let usageEvents = 0;
let diagnosticEvents = 0;
const onGitHubTelemetry = (note) => {
  telemetryEvents += 1;
  if (JSON.stringify(note)?.includes(marker)) eventsContainingMarker += 1;
};
const dirs = kind === "private" ? makePrivateHome() : null;

let controlWork;
let client;
const result = { kind, model, marker, sessionId, startedAt: new Date().toISOString(), replyContainsMarker: false };
try {
  if (!dirs) controlWork = mkdtempSync(join(tmpdir(), "copilot-storage-control-"));
  client = new sdk.CopilotClient(
    dirs
      ? privateClientOptions(sdk, dirs, { onGitHubTelemetry })
      : { onGitHubTelemetry, env: inheritedEnv(), workingDirectory: controlWork },
  );
  await client.start();
  const session = await client.createSession({
    sessionId,
    model,
    workingDirectory: dirs?.work ?? controlWork,
    onEvent: (event) => {
      sessionEvents += 1;
      if (event.type === "assistant.usage") usageEvents += 1;
      if (/warning|info|error/.test(event.type)) diagnosticEvents += 1;
    },
    ...(kind === "private"
      ? {
          ...PRIVATE_SESSION_OPTIONS,
          availableTools: [],
          systemMessage: { mode: "replace", content: "Follow the user's instruction exactly." },
        }
      : {}),
  });
  const reply = await session.sendAndWait(
    `This is an invented storage test. Reply with this marker and nothing else: ${marker}`,
    180_000,
  );
  result.replyContainsMarker = Boolean(reply?.data?.content?.includes(marker));
  if (!result.replyContainsMarker) {
    result.error = "storage check inconclusive: no reply confirmed the marker";
    process.exitCode = 1;
  }
  // Give any background upload time to happen before the runtime is stopped.
  await new Promise((resolve) => setTimeout(resolve, 20_000));
  await session.disconnect();
} catch {
  result.error = "storage check inconclusive: the session did not complete";
  process.exitCode = 1;
} finally {
  try {
    try {
      if (client) await client.stop().catch(() => client.forceStop());
    } finally {
      if (dirs) result.localHomeRemoved = dirs.remove();
      if (controlWork) rmSync(controlWork, { recursive: true, force: true });
    }
  } catch {
    result.error = "storage check inconclusive: cleanup failed";
    process.exitCode = 1;
  }
}

result.finishedAt = new Date().toISOString();
result.events = { session: sessionEvents, usage: usageEvents, diagnostic: diagnosticEvents };
result.telemetry = { events: telemetryEvents, eventsContainingMarker };
writeFileSync(outFile, JSON.stringify(result, null, 1));

console.log(
  JSON.stringify({
    kind,
    sessionId,
    error: result.error,
    replyContainsMarker: result.replyContainsMarker,
    telemetry: result.telemetry,
    localHomeRemoved: result.localHomeRemoved,
    events: result.events,
  }),
);
