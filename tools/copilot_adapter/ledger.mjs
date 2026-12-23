// Credit limits and the call log. The log file is also the ledger: a restart
// reads it back, so a campaign's total survives. It never holds message text.

import { closeSync, existsSync, fsyncSync, mkdirSync, openSync, readFileSync, rmSync, writeSync } from "node:fs";
import { join } from "node:path";
import { AdapterError, isCount } from "./translate.mjs";

const NAME = /^[A-Za-z0-9_-][A-Za-z0-9._-]{0,63}$/;
export const isLabel = (text) => NAME.test(text);

function takeLock(path) {
  try {
    closeSync(openSync(path, "wx"));
  } catch (error) {
    if (error.code !== "EEXIST") throw error;
    throw new Error(`another adapter may be using this campaign; check ${path}`);
  }
}

export class Ledger {
  constructor({ dir, campaign, taskLimit, campaignLimit, floor, now = () => new Date() }) {
    if (!isLabel(campaign)) throw new Error("campaign must be letters, digits, dot, dash or underscore");
    mkdirSync(dir, { recursive: true });
    this.path = join(dir, `${campaign}.jsonl`);
    this.lockPath = `${this.path}.lock`;
    Object.assign(this, { taskLimit, campaignLimit, floor, now });
    this.tasks = new Map();
    this.total = 0;
    this.allowance = null;
    this.estimatedCredits = 0;
    this.overage = false;
    this.stopped = null;
    takeLock(this.lockPath);
    try {
      const unfinished = this.#load();
      this.fd = openSync(this.path, "a");
      for (const start of unfinished) {
        this.end({ call: start.call, task: start.task, status: "lost_at_restart", credits: start.worstCase, estimated: true });
      }
    } catch (error) {
      if (this.fd !== undefined) closeSync(this.fd);
      rmSync(this.lockPath, { force: true });
      throw error;
    }
  }

  #load() {
    const open = new Map();
    if (existsSync(this.path)) {
      for (const line of readFileSync(this.path, "utf8").split("\n").filter(Boolean)) {
        let row;
        try {
          row = JSON.parse(line);
        } catch {
          throw new Error(`the campaign log has an unreadable line; check ${this.path} before continuing`);
        }
        if (row.type === "start") open.set(row.call, row);
        if (row.type === "end") {
          open.delete(row.call);
          this.#add(row);
        }
      }
    }
    return open.values();
  }

  #add({ task, credits, estimated }) {
    this.total += credits;
    this.tasks.set(task, (this.tasks.get(task) ?? 0) + credits);
    if (estimated) this.estimatedCredits += credits;
    if (this.allowance !== null) this.allowance -= credits;
  }

  #write(row) {
    if (this.journalError) throw this.journalError;
    const data = Buffer.from(`${JSON.stringify({ time: this.now().toISOString(), ...row })}\n`);
    try {
      if (writeSync(this.fd, data) !== data.length) throw new Error("short write");
      fsyncSync(this.fd);
    } catch {
      this.journalError = new AdapterError(500, "journal_failed", "the adapter stopped because it could not write the call log");
      throw this.journalError;
    }
  }

  setAllowance(snapshot) {
    const quota = snapshot?.premium_interactions;
    const total = quota?.entitlementRequests;
    const used = quota?.usedRequests;
    const overage = quota?.overage;
    this.overage ||= overage > 0;
    if (![total, used, overage].every(isCount) ||
        (quota.isUnlimitedEntitlement !== undefined && quota.isUnlimitedEntitlement !== false)) {
      this.stop("allowance_unknown", "the included allowance was not reported");
      return;
    }
    const reported = Math.max(0, total - used) - this.estimatedCredits;
    this.allowance = Math.min(this.allowance ?? reported, reported);
  }

  stop(code, message) {
    this.stopped ??= { code, message };
    this.event("stopped", { code });
  }

  /** Throws if one more call is not allowed. Called before every model call. */
  check(task) {
    const refuse = (code, message) => {
      throw new AdapterError(402, code, message);
    };
    if (this.journalError) throw this.journalError;
    if (this.stopped) refuse(this.stopped.code, `the adapter has stopped: ${this.stopped.message}`);
    if (this.allowance === null) refuse("allowance_unknown", "the included allowance was not reported");
    if (this.allowance <= 0 || this.allowance < this.floor || this.overage) {
      refuse("allowance_floor", `the included allowance is used up or below the floor (${this.floor})`);
    }
    if (this.total >= this.campaignLimit) {
      refuse("campaign_limit", `the campaign credit limit (${this.campaignLimit}) is reached`);
    }
    if (task !== undefined && (this.tasks.get(task) ?? 0) >= this.taskLimit) {
      refuse("task_limit", `the task credit limit (${this.taskLimit}) is reached`);
    }
  }

  begin(row) {
    this.#write({ type: "start", ...row });
  }

  end(row) {
    this.#write({ type: "end", ...row });
    this.#add(row);
  }

  event(name, fields = {}) {
    this.#write({ type: "event", name, ...fields });
  }

  close() {
    if (this.fd === undefined) return;
    closeSync(this.fd);
    this.fd = undefined;
    rmSync(this.lockPath, { force: true });
  }
}
