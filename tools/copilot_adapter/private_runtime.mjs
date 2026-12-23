// The one place that sets the SDK's privacy settings. The adapter and the
// storage probe both use it, so the probe tests what the adapter really does.

import { existsSync, mkdirSync, mkdtempSync, readdirSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

export const PRIVATE_SETTINGS = Object.freeze({
  remoteExport: false,
  memory: false,
});

export const PRIVATE_RUNTIME_ARGS = Object.freeze(["--no-remote-export"]);

export const PRIVATE_SESSION_OPTIONS = Object.freeze({
  enableSessionTelemetry: false,
  enableSessionStore: false,
  enableConfigDiscovery: false,
  enableOnDemandInstructionDiscovery: false,
  enableFileHooks: false,
  enableHostGitOperations: false,
  enableSkills: false,
  enableExperimentalMode: false,
  enableFileChangeTracking: false,
  skipCustomInstructions: true,
  skipEmbeddingRetrieval: true,
  embeddingCacheStorage: "in-memory",
  customAgentsLocalOnly: true,
  includedBuiltinAgents: [],
  includedBuiltinSkills: [],
  mcpServers: {},
  disabledMcpServers: ["github-mcp-server", "githubiq"],
  memory: { enabled: false },
  infiniteSessions: { enabled: false },
  interactiveUser: false,
});

/** Parent COPILOT_* values could turn features back on, so none is inherited. */
export function inheritedEnv(parent = process.env) {
  const env = {};
  for (const [name, value] of Object.entries(parent)) {
    if (/^(COPILOT_|OTEL_)/i.test(name)) continue;
    env[name] = value;
  }
  return env;
}

export function privateEnv(parent = process.env) {
  const env = inheritedEnv(parent);
  env.COPILOT_TELEMETRY_DISABLED = "1";
  env.COPILOT_GITHUB_TELEMETRY_DISABLED = "1";
  return env;
}

const HOME_PREFIX = "copilot-adapter-";

export function processAlive(pid) {
  try {
    process.kill(pid, 0);
    return true;
  } catch (error) {
    return error.code === "EPERM";
  }
}

/** Removes homes left behind by an adapter that was killed. */
export function removeLeftoverHomes() {
  for (const name of readdirSync(tmpdir())) {
    const pid = Number(new RegExp(`^${HOME_PREFIX}(\\d+)-`).exec(name)?.[1]);
    if (pid && !processAlive(pid)) {
      rmSync(join(tmpdir(), name), { recursive: true, force: true, maxRetries: 3, retryDelay: 200 });
    }
  }
}

/** A throwaway home for the runtime, outside any git repository. */
export function makePrivateHome() {
  const root = mkdtempSync(join(tmpdir(), `${HOME_PREFIX}${process.pid}-`));
  const home = join(root, "home");
  const work = join(root, "work");
  mkdirSync(home);
  mkdirSync(work);
  writeFileSync(join(home, "settings.json"), JSON.stringify(PRIVATE_SETTINGS));
  return {
    root,
    home,
    work,
    remove() {
      rmSync(root, { recursive: true, force: true, maxRetries: 10, retryDelay: 200 });
      return !existsSync(root);
    },
  };
}

export function privateClientOptions(sdk, dirs, extra = {}) {
  return {
    mode: "empty",
    baseDirectory: dirs.home,
    workingDirectory: dirs.work,
    useLoggedInUser: true,
    logLevel: "none",
    env: privateEnv(),
    connection: sdk.RuntimeConnection.forStdio({ args: [...PRIVATE_RUNTIME_ARGS] }),
    ...extra,
  };
}
