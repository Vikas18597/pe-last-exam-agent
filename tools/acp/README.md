# ACP Single-Session Driver & Telemetry Tools (`tools/acp/`)

Isolated, pure-Python standard-library infrastructure for running single-session
`copilot --acp` experiments without touching `harness/`, `serve.py`, or
`submission.yaml`.

## Modules

- `tools/acp/workspace_manifest.py` — Read-only workspace manifest builder
  (50 ms monotonic enrichment cutoff, no host PDF/DOCX parsing), deterministic
  Turn-2 trigger predicate (`>= 180 s` remaining, max 1 gate turn), and
  byte-identical deliverable snapshot/rollback guards.
- `tools/acp/telemetry.py` — Incremental token usage and Stage-2 reference cost
  reconciliation.
- `tools/acp/acp_single_session_driver.py` — Single-session JSON-RPC 2.0 ACP
  driver wired to `telemetry.py` and `workspace_manifest.py`.

The complete, unlinked workspace inventory counts against the 50 ms cutoff.
Filesystem calls are not interrupted; if an extractor finishes late its result
is discarded, the receipt flags the overrun, and unenriched paths remain `unknown`.
An incomplete inventory at boot, admission, or post-verification blocks Turn-2
admission or acceptance regardless of the enrichment budget.

## Live prerequisites

The driver needs Copilot CLI, `gh`, Docker with the configured toolbox and
Linux task container, and the trusted `task_container_mcp_v5.py` from the
repo owner. Legacy modes also need `readiness_check_v15a.py`. These scripts
are not shipped in this checkout; point `PLE_ACP_HELPER_DIR` at the Step-0 parity
helper bundle. The driver checks for the required scripts before requesting credentials and uses the frozen
`harness/pre_exit_gate.py` from this repository. Before live use, follow the
[data, runtime, model-access and budget gates](../../docs/readiness.md).
The offline tests require no credentials, helpers, task data or spend.

## Default-OFF Turn-2 Posture

`--mode` defaults to **`control`** (single-turn baseline). The driver does not
snapshot the workspace or run Turn 2 unless the caller opts in with:

- `--mode verify` (or the legacy alias `--mode ic_w16_v`) — frozen
  `pre_exit_gate.py` + `workspace_manifest.py` Turn-2 verification and rollback.
- `--mode d_evg` — privately stages shared `harness/d_evg.py`, `harness/snapshot.py`,
  and the helpers they need (preserving `FROZEN_PRE_EXIT_GATE_SHA256` verification), runs
  `D-EVG` during the read-only interlude, triggers at most one bounded Turn-2
  repair when concrete defects exist and remaining time is at least 180 s,
  binds the inspected files to a full-workspace snapshot without capturing
  the legacy manifest or running legacy readiness checks. It
  validates post-Turn-2 outcomes with `d_evg.compare_repair_outcome`,
  and input preservation; rolls back byte-for-byte on rejection;
  and records a
  `d_evg` block with counts, booleans, and reason codes (no paths or cell content).
  It checks Turn 1 citations before repair and both turns' citations afterward,
  without including assistant prose in receipts.
  Partial improvements use the same verifier and input-preservation checks as
  complete repairs.

In legacy modes, the driver keeps host-side copies of the injected helpers,
the boot manifest, and the initial inventory. Legacy checks leave intact
public `/tmp` copies alone and atomically replace missing or changed copies.
All checks use `python3 -I` and freshly staged backup files. Backup bytes
are not included in receipts.
D-EVG does not require the legacy readiness script or create a boot manifest.
Its helpers and initial inventory are staged privately and are never installed
at public `/tmp` paths. If the
initial D-EVG snapshot fails (including a timeout or a symlinked workspace root),
Turn 1 still runs and D-EVG reports
`snapshot_unavailable`. It leaves workbook parsing to the bounded shared verifier.

### Snapshot and rollback

An admitted Turn 2 uses a create-only Turn-1 snapshot at
`/var/tmp/.fm_w16_snapshot` in the task container. The snapshot is outside the
workspace and has its write bits removed. After a rejected Turn 2, once ACP has
stopped, rollback restores file contents without copying the snapshot's
read-only modes. Legacy rollback covers only the manifest's visible workspace
scope. D-EVG captures all regular workspace files, including hidden entries,
except `.git`, and rechecks the full inventory before publishing the snapshot.
The harness helpers and manifests are staged outside the workspace.
D-EVG rollback leaves matching files in place and restores changed
file modes, symlink targets, directory modes, and directory shapes.
ACP runs snapshot, rollback, and cleanup helpers from `/`, so recovery does not
depend on the mutable workspace root. Stage-2 `Session.exec` has no cwd override
and starts commands in the evaluator-provided workdir; if repair removes or
replaces that root so the evaluator cannot start another command, Stage-2
rollback transport cannot run and the agent reports rollback incomplete.
Repair is skipped if the bounded snapshot fails, and any change
to a pre-repair input rejects the repair. Blocked files do not prevent
unrelated restores. D-EVG rollback reports completion only after every restored
file's digest and mode match the snapshot within one unchanged final
inventory. Legacy rollback retains its per-file hash checks without a final
rehash. In D-EVG mode, Turn 2 is skipped (`turn1_reply_changed`) if the
Turn-1 reply changes before dispatch. After dispatch, a late Turn-1 citation
change or ambiguous message attribution rejects the repair and triggers rollback.

The driver attempts ownership-checked cleanup on episode exit, even if the
snapshot command did not return a receipt. In returned receipts,
`interlude.snapshot_cleanup` reports cleanup separately from the Turn-2 verdict.

The standalone `workspace_manifest.py` CLI also uses the create-only path by
default. On POSIX, that path requires Linux. For portable standalone use, pass
the same custom `--snapshot-dir` outside the workspace to `--action snapshot`
and `--action rollback`. A refresh of a valid custom snapshot replaces only
recorded outputs and metadata; it preserves caller files, including those
under `files/`.

## Usage Accounting (`cumulative` vs `per_turn` vs `auto`)

`copilot --acp` `1.0.127` reports running **session-cumulative** token counters
in `session/prompt` response `usage`. `telemetry.reconcile_session_usage(...)`
and `--usage-accounting-mode` support three modes:

- `auto` (default): treats monotonic ACP checkpoints as cumulative and falls
  back to `per_turn_fallback` on a reported counter drop.
- `cumulative`: uses ACP checkpoints rather than event slices, subtracting
  prior turn totals (or falling back to `per_turn_fallback` on a reported drop).
- `per_turn`: treats each turn's payload as already incremental and sums across
  turns.

In `auto` and `per_turn`, the driver can reconcile per-call token usage from
legacy `assistant.usage` and Copilot CLI 1.0.127+ `session.usage_record`
(`data.usage`) in `events.jsonl`. Every executed prompt needs a complete, framed
event slice confirmed by a matching ACP checkpoint total or matching prompt and
output counters, with no comparable counter in conflict. Otherwise the driver
uses ACP checkpoints for the entire episode.

When `data.usage.copilotUsage.tokenDetails` reconciles with the reported input
and cache reads and sums to inclusive input plus output, it can establish a call
total without filling `raw_usage.total_tokens`. If any call in the episode has
a reported or detail-backed total, any turn with a call that lacks either needs
a reported ACP checkpoint total. Without it, that turn's total cannot be
verified from either source. Subject to that rule, checkpoint accounting may
derive a total from prompt input and output when all checkpoints omit totals.

Every receipt records `usage_accounting_mode`, raw turn payloads, per-turn
`delta_*` fields, `session_total_*` fields, `added_token_cost_pct`
(`0.0` when Turn 2 did not run and Turn 1 cost is known; `null` when Turn 2
ran and Turn 1 cost is zero), and `reconciliation_verified`.
Missing raw counters are `null`, never zero. Only reported values can trigger
non-monotonic fallback. Each source uses one cache convention for the whole
episode, inferred from distinguishing token totals or when cached reads exceed
reported input. Ambiguous or conflicting evidence leaves cache-dependent
counts and costs unknown. The driver prices its receipts at the fixed Hydrogen
rates in
[competition notes §5](../../docs/competition-notes.md#5-sponsored-models-and-fixed-stage-2-prices).
Usage reconciliation is verified only when every reconciled counter is known.
Unconfirmed counts and costs are `null`, not zero.

For model-specific reference costs, pass `model=` to
`telemetry.reconcile_session_usage(...)`. See
[`resolve_stage2_pricing`](telemetry.py#L41) for accepted IDs and aliases.

## Served-model verification (`CHK-2`)

Each executed turn must resolve to the requested model only. For completed
turns, Turn 1 can use unframed `data.usage` model IDs or session-wide
`data.modelMetrics` as route evidence. Turn 2 needs model evidence from its own
closed assistant frames; session-wide metrics do not establish its route or
supply per-call counters.

After ACP shutdown is confirmed, a cancelled turn can still verify its route
without `assistant.turn_end`. Its last frame must contain attributable
`assistant.usage` or `session.usage_record` (`data.usage`) for the requested
model, and all observed model names must be well-formed and match that model.
If the frame closed during cancellation grace, the ACP response must report
`end_turn`. For a cancelled Turn 2, the usage that proves the route must carry a
matching turn ID that was not reused from Turn 1. Untagged usage records may
still count toward accounting but cannot prove that follow-up's route. Missing,
ambiguous, malformed, or conflicting route evidence leaves the cancelled
turn's `summary.served_models` empty.

The receipt keeps `status: "cancelled"` and sets `turn_incomplete: true` and
`cancel_reason: "solver_timeout"` on the timed-out turn, even if its route
verifies. Completed turns record `turn_incomplete: false` and
`cancel_reason: null`. The CLI's stdout JSON also reports whether either turn
was incomplete and its cancellation reason. Verifying a cancelled turn's
route does not make it successful or change rollback or the CLI exit decision.

A turn counts as successful only on stop reason `end_turn`. Receipts omit
assistant prose and subprocess stderr.

## Running Unit Tests

On POSIX, run the full ACP suite on Linux: its episode snapshot cases require
`/proc/self/fd`. The standalone custom snapshot path does not use it.

```sh
python -m unittest discover -s tests -p "test_acp_telemetry.py" -v
```

Full offline test suite:

```sh
python -m unittest discover -s tests -p "test_*.py" -v
```
