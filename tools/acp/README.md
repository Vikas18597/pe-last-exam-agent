# ACP Single-Session Driver & Telemetry Tools (`tools/acp/`)

Isolated, pure-Python standard-library infrastructure for running single-session
`copilot --acp` experiments without touching `harness/`, `serve.py`, or
`submission.yaml`.

## Modules

- `tools/acp/workspace_manifest.py` — Read-only workspace manifest builder
  (50 ms monotonic enrichment cutoff, no host PDF/DOCX parsing), deterministic
  Turn-2 trigger predicate (`>= 180 s` remaining, max 1 gate turn), and
  byte-identical deliverable snapshot/rollback guards.
- `tools/acp/telemetry.py` — Exact per-turn incremental token usage and Stage-2
  reference USD reconciliation. Handles both session-cumulative ACP
  `session/prompt` payloads (e.g. `copilot --acp` `1.0.127`) and per-turn
  payloads, guaranteeing `sum(turn_deltas) == session_total` with zero
  double-counting.
- `tools/acp/acp_single_session_driver.py` — Single-session JSON-RPC 2.0 ACP
  driver wired to `telemetry.py` and `workspace_manifest.py`.

The complete, unlinked workspace inventory counts against the 50 ms cutoff.
Filesystem calls are not interrupted; if an extractor finishes late its result
is discarded, the receipt flags the overrun, and unenriched paths remain `unknown`.
An incomplete inventory at boot, admission, or post-verification blocks Turn-2
admission or acceptance regardless of the enrichment budget.

## Live prerequisites

The driver needs Copilot CLI, `gh`, Docker with the configured toolbox and task
container, and the trusted Step-0 parity helper bundle from the repo owner:
`task_container_mcp_v5.py` and `readiness_check_v15a.py`. These two scripts are
not shipped in this checkout; point `PLE_ACP_HELPER_DIR` at that bundle. The
driver checks for both before requesting credentials and uses the frozen
`harness/pre_exit_gate.py` from this repository. Before live use, follow the
[data, runtime, model-access and budget gates](../../docs/readiness.md).
The offline tests require no credentials, helpers, task data or spend.

## Default-OFF Turn-2 Posture

`--mode` defaults strictly to **`control`** (single-turn baseline). Turn 2 never
executes and workspace files are never snapshotted or mutated unless a caller
explicitly opts in with `--mode verify` (or legacy alias `--mode ic_w16_v`).

## Usage Accounting (`cumulative` vs `per_turn` vs `auto`)

`copilot --acp` `1.0.127` reports running **session-cumulative** token counters
in `session/prompt` response `usage`. `telemetry.reconcile_session_usage(...)`
and `--usage-accounting-mode` support three modes:

- `auto` (default): detects monotonic cumulative turns and subtracts prior turn
  totals (`delta_k = raw_k - raw_{k-1}`), automatically falling back to
  `per_turn_fallback` if a non-monotonic drop occurs. The driver uses per-turn
  `events.jsonl` usage only if every executed prompt has a complete, attributed
  slice confirmed by a matching ACP total or matching prompt and output counters,
  with no comparable counter in conflict. Otherwise it uses ACP checkpoints for
  the entire episode.
- `cumulative`: subtracts prior turn totals (falling back to `per_turn_fallback`
  if a non-monotonic drop is observed so deltas are never negative).
- `per_turn`: treats each turn's payload as already incremental and sums across
  turns.

Every receipt records `usage_accounting_mode`, raw turn payloads, per-turn
`delta_*` fields, `session_total_*` fields, `added_token_cost_pct`
(`0.0` when Turn 2 did not run and Turn 1 cost is known; `null` when Turn 2
ran and Turn 1 cost is zero), and `reconciliation_verified`.
Missing raw counters are `null`, never zero. Only reported values can trigger
non-monotonic fallback. Each source uses one cache convention for the whole
episode, inferred from distinguishing token totals or when cached reads exceed
reported input. Ambiguous or conflicting evidence leaves cache-dependent
counts and costs unknown. Copilot CLI token details can establish a call total
without populating its raw total. If a slice mixes established totals with
inferred totals, an explicit ACP checkpoint total must confirm the inference.
Reference costs use the fixed Hydrogen rates in
[competition notes §5](../../docs/competition-notes.md#5-sponsored-models-and-fixed-stage-2-prices).
A receipt is verified only when every reconciled counter is known. Unconfirmed
counts and costs are `null`, not zero. A session-wide model usage record can
establish the Turn-1 route without assistant frames; it cannot establish the
Turn-2 route.
A turn counts as successful only on stop reason `end_turn`. Receipts omit
assistant prose and subprocess stderr.

Rollback covers only the visible workspace scope used by the manifest. Hidden
entries and pruned directories such as `.git` and `.venv` are never touched.
Blocked deliverables are reported without preventing unrelated restores.
A snapshot refresh replaces only recorded outputs and snapshot metadata. Caller
files, including those nested under `files/`, are preserved.

## Running Unit Tests

```sh
python -m unittest discover -s tests -p "test_acp_telemetry.py" -v
```

Full offline test suite:

```sh
python -m unittest discover -s tests -p "test_*.py" -v
```
