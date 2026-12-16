# ACP Single-Session Driver & Telemetry Tools (`tools/acp/`)

Isolated, pure-Python standard-library infrastructure for running single-session
`copilot --acp` experiments without touching `harness/`, `serve.py`, or
`submission.yaml`.

## Modules

- `tools/acp/workspace_manifest.py` — Read-only workspace manifest builder
  (strict `<= 50 ms` monotonic budget, no host PDF/DOCX parsing), deterministic
  Turn-2 trigger predicate (`>= 180 s` remaining, max 1 gate turn), and
  byte-identical deliverable snapshot/rollback guards.
- `tools/acp/telemetry.py` — Exact per-turn incremental token usage and Stage-2
  reference USD reconciliation. Handles both session-cumulative ACP
  `session/prompt` payloads (e.g. `copilot --acp` `1.0.127`) and per-turn
  payloads, guaranteeing `sum(turn_deltas) == session_total` with zero
  double-counting.
- `tools/acp/acp_single_session_driver.py` — Single-session JSON-RPC 2.0 ACP
  driver wired to `telemetry.py` and `workspace_manifest.py`.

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
  `per_turn_fallback` if a non-monotonic drop occurs; in the driver, turns backed
  by sliced `events.jsonl` `assistant.usage` events are automatically accounted
  as `per_turn`.
- `cumulative`: subtracts prior turn totals (falling back to `per_turn_fallback`
  if a non-monotonic drop is observed so deltas are never negative).
- `per_turn`: treats each turn's payload as already incremental and sums across
  turns.

Every receipt records `usage_accounting_mode`, raw turn payloads, per-turn
`delta_*` fields, `session_total_*` fields, `added_token_cost_pct`
(`0.0` when Turn 2 did not run), and `reconciliation_verified`.

## Running Unit Tests

```sh
python -m unittest discover -s tests -p "test_acp_telemetry.py" -v
```

Full offline test suite:

```sh
python -m unittest discover -s tests -p "test_*.py" -v
```
