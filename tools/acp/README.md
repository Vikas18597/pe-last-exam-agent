# ACP Single-Session Driver & Telemetry Tools (`tools/acp/`)

Pure-Python standard-library tooling for local `copilot --acp` experiments,
separate from the Stage-2 entry point and submission manifest. The solver
uses one session; CC-EVG adds a separate verifier session.

## Modules

- `tools/acp/workspace_manifest.py` — Read-only workspace manifest builder
  (no host PDF/DOCX parsing), legacy Turn-2 trigger predicate, and
  byte-identical workspace snapshot/rollback guards.
- `tools/acp/telemetry.py` — Incremental token usage and Stage-2 reference cost
  reconciliation.
- `tools/acp/acp_single_session_driver.py` — Single-session JSON-RPC 2.0 ACP
  driver wired to `telemetry.py` and `workspace_manifest.py`.

In legacy modes, the complete, unlinked workspace inventory counts against
the 50 ms monotonic enrichment cutoff.
Filesystem calls are not interrupted; if an extractor finishes late its result
is discarded, the receipt flags the overrun, and unenriched paths remain `unknown`.
An incomplete inventory at boot, admission, or post-verification blocks Turn-2
admission or acceptance regardless of the enrichment budget.

## Live prerequisites

The driver needs Copilot CLI, `gh`, Docker with the configured toolbox and
Linux task container, and the trusted `task_container_mcp_v5.py` from the
repo owner. Legacy modes also need `readiness_check_v15a.py`. These scripts
are not shipped in this checkout; point `PLE_ACP_HELPER_DIR` at the Step-0 parity
helper bundle. The driver checks for the required scripts before requesting
credentials and verifies the hash of the frozen `harness/pre_exit_gate.py`
from this repository. Before live use, follow the
[data, runtime, model-access and budget gates](../../docs/readiness.md).
The offline tests require no credentials, helpers, task data or spend.

## Default-OFF Turn-2 Posture

`--mode` defaults to **`control`** (single-turn baseline). A pre-repair
rollback snapshot and Turn 2 require one of the opt-ins below. They allow at
most one follow-up, require verified routing for Turn 1, and bound the follow-up
by the cancellation margin and `--turn2-sub-deadline-cap-s` (Python:
`turn2_sub_deadline_cap_s=`). When omitted, Turn 2 uses `--sub-deadline-cap-s`
(300 s by default). The resolved cap must be finite and positive.

In `cc_evg` mode, the driver also budgets for cancellation, ACP shutdown,
log attribution, `cc_evg_after`, D-EVG reinspection, requested candidate
export, and rollback/cleanup. It computes the cutoff after any
[Turn-1 export extension](#immutable-turn-1-workspace-export---export-t1-archive).
If the applicable limits leave less than 1 s for an otherwise eligible
Turn 2, the driver skips it with
`interlude.trigger_reason: "insufficient_verification_budget"`.
The receipt's `turn2` block records the resolved `turn2_sub_deadline_cap_s`
and the whole-second prompt timeout `sub_deadline_s` (`null` if skipped).

`verify`, `ic_w16_v`, `d_evg`, and `cc_evg` require at least 180 s of episode
time left at initial repair admission, after snapshot capture, and just
before Turn 2 dispatch. This floor gates repair, not the cold verifier.

- `--mode verify` (or the legacy alias `--mode ic_w16_v`) — frozen
  `pre_exit_gate.py` + `workspace_manifest.py` Turn-2 verification and rollback.
- `--mode d_evg` — runs the [shared D-EVG verification and rollback
  rules](../../docs/competition-notes.md#deterministic-extended-verification-d-evg)
  instead of the legacy readiness and manifest checks. If the Turn 1 reply
  changes before dispatch, the driver skips Turn 2 (`turn1_reply_changed`).
  After dispatch, a late Turn 1 message that changes its citations or
  unverifiable turn attribution rejects the repair. Before reinspection, the
  driver requires a nonblank assistant reply in the last closed Turn 2
  frame, in addition to confirmed ACP shutdown and verified routing. An
  `end_turn` without that reply is rejected as `turn2_reply_missing`.
- `--mode cc_evg` and `--mode cc_evg_shadow` — use the
  [shared CC-EVG verdict and repair rules](../../docs/competition-notes.md#cold-context-executable-verifier-cc-evg).
  After a successful, route-verified Turn 1, the driver starts a separate
  ACP process with a fresh Copilot home, no tools, and permissions denied.
  It accepts a completed verifier reply only if there were no tool calls or
  permission requests and the [verifier route](#served-model-verification-chk-2)
  is verified. Both modes write a `cc_evg` receipt, including the verifier
  session ID when available and whether it was distinct. `cc_evg_shadow`
  never sends Turn 2. `cc_evg` can send a repair in the warm solver session
  if the shared checks admit it, Turn 1's reply and route still match, and there is time for
  validation and cleanup. The repair trigger checks shadow mode first, then
  reports `insufficient_time_left:<time>s` if the remaining time is below
  the floor or is NaN. Unconfirmed solver shutdown prevents post-repair
  validation and rollback; it does not change legacy shutdown behavior.

In legacy modes, the driver keeps host-side copies of the injected helpers,
the boot manifest, and the initial inventory. Legacy checks leave intact
public `/tmp` copies alone and atomically replace missing or changed copies.
All checks use `python3 -I` and freshly staged backup files. The D-EVG and
CC-EVG modes stage only the helpers required for each action and never install
them or the initial D-EVG inventory at public `/tmp` paths. If that inventory
cannot be captured, Turn 1 still runs. `d_evg` reports `snapshot_unavailable`;
an executable `FAIL` in `cc_evg` cannot trigger repair without that baseline.

The D-EVG receipt block contains counts, booleans and reason codes, not paths
or cell contents. Check `post_turn2.reason` for rejections before reinspection,
when no D-EVG verdict is available. `post_turn2.rollback_attempted` records
whether the driver started rollback after confirmed shutdown;
`post_turn2.rollback_applied` is true only for verified completion.

### Cold verifier options

Pass `--task-instruction-file <path>` (Python: `task_instruction=` to
`run_acp_episode`) with the raw task instruction, separate from the solver's
`--prompt-file`. If omitted, the driver uses the Turn 1 prompt as supplied.
It neither prepends nor strips the solver system prompt.

`--verifier-reasoning-effort` (Python: `verifier_effort=`) defaults to `low`
without changing the solver's `--effort`. The receipt records the setting as
`cc_evg.verifier_reasoning_effort`. The cold session's timeout budgets use
a 300 s deadline or the earlier episode verifier deadline. The
`--sub-deadline-cap-s` option can shorten the cold prompt wait but cannot
extend the cold session deadline; `--turn2-sub-deadline-cap-s` adjusts only
Turn 2 without affecting the cold verifier prompt cap.

The `cc_evg` receipt keeps allowlisted `before_reason` and `after_reason`
codes alongside `reason`. An absent script result code is `null`; an
unrecognized code becomes `"unknown"`. For example, `reason` can be
`post_repair_inconclusive` while `after_reason` records `script_runtime_error`.

### Snapshot and rollback

An admitted Turn 2 uses a create-only Turn-1 snapshot at
`/var/tmp/.fm_w16_snapshot` in the task container. The snapshot is outside the
workspace and has its write bits removed. Legacy rollback covers only the
manifest's visible workspace, restoring file bytes without copying the
snapshot's read-only modes. It retains per-file hash checks without a final
rehash. `d_evg` and `cc_evg` use the full-workspace snapshot and require the
captured episode snapshot identity for rollback. In these modes, ACP runs
snapshot, rollback, and cleanup helpers from `/`, so they do not have to
start inside the mutable workspace root.

The driver attempts ownership-checked cleanup on episode exit, even if the
snapshot command did not return a receipt. In returned receipts,
`interlude.snapshot_cleanup` reports cleanup separately from the Turn-2 verdict.

The standalone `workspace_manifest.py` CLI also uses the create-only path by
default. On POSIX, that path requires Linux. For portable standalone use, pass
the same custom `--snapshot-dir` outside the workspace to `--action snapshot`
and `--action rollback`. A refresh of a valid custom snapshot replaces only
recorded outputs and metadata; it preserves caller files, including those
under `files/`.

### Immutable Turn-1 Workspace Export (`--export-t1-archive`)

Pass `--export-t1-archive <toolbox-path>` (or `export_t1_archive=` to
`run_acp_episode`) to atomically publish a gzip-compressed tar of the Turn-1
workspace inside the `ple-practice` toolbox. Use an absolute POSIX path
strictly under `/work/`, for example `/work/w20/t1_exports/run-01.tar.gz`.
Path components may contain only ASCII letters, digits, `.`, `_`, and `-`,
and must not be `.` or `..`. `/work` and its destination directories must be on
the toolbox root filesystem, not symlinks or mounts. The publisher creates
owner-only directories and archives and never overwrites an existing
destination.

The task container needs `python3` and GNU `tar`. The workspace must be a
canonical, non-root path with no nested mounts or overlap with the
[rollback snapshot](#snapshot-and-rollback). The task container streams tar
from the workspace identified before Turn 1; inventory changes, tar warnings,
and incomplete streams prevent publication. The export deadline covers tar
and both inventory walks. The archive can include task inputs as well as
deliverables: keep it in the toolbox and follow the
[data-permission gate](../../docs/readiness.md#data-permission).

In every mode, the requested export runs before any interlude if Turn 1
finishes cleanly and only the requested model is verified at prompt return.
After a successful export, the driver refreshes routing evidence before
admitting the interlude.
Late routing evidence can change [final CHK-2](#served-model-verification-chk-2)
but cannot backfill a skipped export or remove a published archive.

The episode receipt and CLI stdout JSON both include `t1_export` (`requested`,
`ok`, `toolbox_path`, `sha256`, `bytes`, `error`). The hash and byte count
describe the compressed archive; snapshot cleanup leaves it intact. If an
export attempt fails, the driver skips the interlude and Turn 2
(`interlude.trigger_reason: "t1_export_failed"`). If Turn 1 never qualifies,
the driver records the Turn-1 status or route failure in `t1_export.error`
without attempting publication. The CLI exits nonzero if a requested export
is not confirmed.

If the host-side `docker exec` for the export times out, the error is
`t1_export_publication_unconfirmed`: the archive may or may not have been
published, so inspect the toolbox destination before reusing the path.

The export is a local diagnostic outside `wall_clock_cap_s`. Its workspace
preflight runs before the episode budget starts, and publication time extends
the episode deadline. Neither reduces the Turn-1, interlude, Turn-2, or CC-EVG
shutdown budgets. `total_elapsed_s` includes both.

### Turn-2 Candidate Export (`--export-t2-candidate-archive`)

Pass `--export-t2-candidate-archive <toolbox-path>` (or
`export_t2_candidate_archive=` to `run_acp_episode`) to publish the post-Turn-2
workspace the same way. The path rules and publisher match
[`--export-t1-archive`](#immutable-turn-1-workspace-export---export-t1-archive),
and the two paths must differ.

The driver exports once, after Turn 2 has run and ACP shutdown is confirmed,
and before reinspection and any rollback. Unlike the Turn-1 export, it runs
inside `wall_clock_cap_s`: it is skipped with `t2_export_insufficient_budget`
unless time remains for rollback and cleanup and, on a completed turn, the
pending post-repair checks. For a completed `cc_evg` turn, this also reserves
time for final log attribution. Export failure never blocks rollback.

When requested, the episode receipt includes `t2_candidate_export` (`ok`,
`path`, `sha256`, `bytes`, `error`); otherwise it is `null`. The error is
`turn2_not_executed` if Turn 2 never ran and `acp_shutdown_unconfirmed` if
shutdown was not confirmed. The CLI stdout JSON and exit code ignore it.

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
ran and Turn 1 cost is zero, or when a required cost is unknown), and
`reconciliation_verified`.
Missing raw counters are `null`, never zero. Only reported values can trigger
non-monotonic fallback. Each source uses one cache convention for the whole
episode, inferred from distinguishing token totals or when cached reads exceed
reported input. Ambiguous or conflicting evidence leaves cache-dependent
counts and costs unknown. Solver and verifier costs are Stage-2 reference
estimates at the requested model's
[fixed rates](../../docs/competition-notes.md#5-sponsored-models-and-fixed-stage-2-prices)
for either usage source. If that model is not in the
[`telemetry.py` price catalog](telemetry.py#L41), the driver preserves available
counters, leaves costs `null`, and records `unsupported_stage2_pricing_model`
in the solver's `accounting_notes`. Usage reconciliation is verified only
when the counters and cost are known and reconcile. Unconfirmed counts and
costs are `null`, not zero.

With a CC-EVG verifier session, its per-turn usage is recorded separately in
`telemetry.verifier_telemetry` and `cc_evg.verifier_telemetry`. The solver totals
remain unchanged; `telemetry.episode_totals_including_verifier` adds each solver
and verifier counter and their `stage2_usd` costs, leaving each sum `null`
when either side is unknown. `complete` is true only when every combined
counter and the cost are known. If the verifier's `raw_usage` is `null`,
`verifier_usage_missing` is true, all combined counters and `stage2_usd`
are `null`, and `complete` is false.

For standalone reconciliation, pass `model=` to
`telemetry.reconcile_session_usage(...)` to select the reference rates.

## Served-model verification (`CHK-2`)

Each executed solver turn must resolve to the requested model only. A
completed Turn 1 can use unframed `data.usage` model IDs or session-wide
`data.modelMetrics` as route evidence. A completed Turn 2 needs model evidence
from its own closed assistant frames; session-wide metrics do not establish
its route or supply per-call counters.

A cancelled solver turn can verify its route only after confirmed ACP
shutdown. Its event slice must have no nested or ambiguous frames or
conflicting turn IDs, and every closed frame needs attributable usage.
All model evidence, including `modelMetrics` keys, must be well-formed and
match the requested model. Three terminal shapes can verify:

1. An open frame with attributable usage, if there is no ACP response or the
   stop reason is `end_turn` or `cancelled`.
2. One or more verified closed frames and no open frame, with stop reason
   `end_turn` or `cancelled`.
3. One or more verified closed frames followed by an open tail with no usage
   events (not even metrics-only records), with stop reason `cancelled`.

Usage that proves a cancelled Turn 2's route must carry a matching turn ID.
An empty tail in an attributed slice need not carry one. An untagged token
record in a tagged frame prevents the frame from counting as verified closed,
even when the record counts toward accounting. Missing counters alone make
event accounting incomplete without invalidating route evidence. For
`session.usage_record` with a token payload, the call model comes from
`data.usage`; metrics-only records also contribute their envelope model
declarations. An unverifiable turn route leaves `summary.served_models` empty.

Copilot CLI 1.0.128+ may restart turn IDs (`"0"`, `"1"`, ...) for Turn 2. The
driver uses the Turn-2 `user.message` as the prompt boundary. Before it, usage
and replies identifiable by a Turn-1 ID belong to Turn 1. A frame start or
end before the boundary makes the split ambiguous. From the boundary on,
reset IDs belong to Turn 2. Without a boundary, a Turn-1 ID not reused by
Turn 2 still identifies late Turn-1 usage and replies, even inside a Turn-2
frame. Reused-ID frames block cancelled Turn-2 proof without discarding
separately attributed telemetry. Excluded events still fail episode CHK-2 if
they contain foreign or malformed model evidence. D-EVG and CC-EVG still
require closed frames to attribute the completed repair reply.

The receipt keeps `status: "cancelled"` and sets `turn_incomplete: true` and
`cancel_reason: "solver_timeout"` on the timed-out turn, even if its route
verifies. Completed turns record `turn_incomplete: false` and
`cancel_reason: null`. The CLI's stdout JSON also reports whether either turn
was incomplete and its cancellation reason. Verifying a cancelled turn's
route does not make it successful or change rollback or the CLI exit decision.

For a distinct cold verifier session, CHK-2 also scans the full finalized
event log for foreign model IDs and malformed route evidence, even if the
prompt was cancelled or the events could not be attributed to a turn.
Foreign model IDs, detected malformed evidence, unreadable or empty logs, and
unconfirmed cancellation or shutdown all fail CHK-2. A foreign model seen
only in a startup selection fails the check without being listed in
`served_models`.

If the verifier confirms cancellation and shuts down cleanly, a readable,
nonempty log with no detected malformed or foreign evidence but no verified
route yields `cc_evg.verifier_route_status: "route_unobserved"`. In that
case, `served_model_verified_chk2` can still be true if Turn 1 verified,
`cc_evg.status` is `INCONCLUSIVE`, and Turn 2 did not run. Otherwise a
distinct verifier needs a verified route for CHK-2 to pass. The local
exception does not change the
[frozen experiment rules](../../docs/experiment-architecture.md#1-threat-model-and-isolation-guarantees).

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
