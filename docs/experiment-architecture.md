# PLE Experiment Architecture (v2.1.0, extended by v2.2.1)

**Version:** `2.1.0` (frozen bench protocol; extended by `v2.2.1` binding
amendments, idea intake, and governance in §7)
**Scope:** Isolated, paired A/A and A/B evaluation protocol for prompt and
harness changes on the official `google-research/ple` 29-task dev benchmark
(12 `checks` tasks and 17 judge-dependent `rubric` / `checks-judge` tasks;
see [`competition-notes.md` §7](competition-notes.md#7-tasks-and-scoring)).

This document is the normative operating specification for running and
judging prompt or harness experiments, except §8, which is an operating
note for practice capacity. Project rules and non-negotiables
live in [`AGENTS.md`](../AGENTS.md); overall schedule, budget and run-log
format live in [`plan.md`](plan.md).

**Score-labeling rule:** Practice tests on invented problems and local
proxy checks are diagnostic only. Never report a practice or proxy score
as an official dev score or leaderboard score. Only runs verified by the
official task verifier and passing every gate below (`CHK-1`–`CHK-8`) count
as dev experiment evidence, and a subset never substitutes for the full
29-task dev set or the 56-task hidden set.

---

## 1. Threat Model and Isolation Guarantees

| Risk | Vector | Normative Control (`v2.1.0`) | Gate |
|---|---|---|---|
| **T-1** | **Filesystem / container collision** | Assign a unique `run_id = <campaign>_<pair>_<arm>_<ts>_<pid>` with isolated `job_dir`, `output_dir`, agent home directory, `session_dir`, and compose project `<run_id>__env` (`0` shared mutable paths). | `CHK-3` (`job_meta.json`, `0` collisions) |
| **T-2** | **Mid-flight code, prompt, or registry mutation** | SHA-256 hash all prompts, the experiment runner, container tool bridge, read-only ledger evaluator, served-model verifier, prospective plan (`prospective_plan.json`), task regime registry (`task_regime_registry.json`), holdout registry (`holdout_registry.json`), and historical baseline freeze (`historical_baseline_freeze.json`) in `freeze_manifest.json` before observing any scores (`scores_at_freeze == 0`). The runner pins its own startup SHA-256 at import and re-verifies every manifest file on disk at startup, pair admission, and before each container or bridge spawn (`BLOCKED_FREEZE_HASH_MISMATCH`). Keep the read-only ledger evaluator separate from the runner. | `CHK-1` (`freeze_manifest.json`) |
| **T-3** | **Model auto-routing / fallback** | Pin the requested model explicitly and disable auto-routing. Require a verified route on each turn; see the [ACP served-model evidence rules](../tools/acp/README.md#served-model-verification-chk-2). An unverified route sets `valid_for_comparison = False` and halts (`BLOCKED_MODEL_ROUTE`). | `CHK-2` (served-model verification record) |
| **T-4** | **Judge/solver conflation or drift** | The 12 `checks` tasks use deterministic verification only (`judge = null`). The 17 judge-dependent rubric tasks stay disabled for A/B testing until `CHK-8` passes (`ICC(2,1) >= 0.85`, flip rate `<= 5%`, anchored `MAE <= 0.05` on `N >= 20` stratified frozen artifacts, with `judge_model` disjoint from all candidate solver models). | `CHK-8` (judge calibration record) |
| **T-5** | **Holdout leakage** | Confirmation-only holdout tasks (such as `roof-deck-design` and `frame-extension-method`) are listed by both `task_id` and `instruction.md` SHA-256 in `holdout_registry.json` (`mode = CONFIRMATION_ONLY`). The runner rejects any non-confirmation run matching either identifier (`HOLDOUT_TASK_FORBIDDEN_IN_TUNING`). | `CHK-7` (`holdout_registry.json`) |
| **T-6** | **Temporal / API-window drift and arm order** | Keep the control prompt frozen across comparisons. Use fixed arm mapping: **`A = treat`** (candidate) and **`B = ctrl`** (frozen control). Launch paired arms simultaneously (`inter_arm_launch_skew_sec <= 5.0`) on a pre-frozen 50/50 counterbalanced order in `prospective_plan.json` (`A->B` vs. `B->A`, for example ABBA: `A->B, B->A, B->A, A->B`). | `CHK-3` (`experiment_ledger.jsonl`) |
| **T-7** | **Silent post-hoc filtering / retry bias** | `experiment_ledger.jsonl` is append-only. Superseded rows remain in the ledger with `"superseded_by_run_id": "<id>"` and `"excluded_from_primary_contrast": true`. | `CHK-4` (`experiment_ledger.jsonl`) |

---

## 2. Resource and Capacity Envelope

### 2.1 Per-Container and Host Memory Budgets

Measured steady-state and verifier-spike budgets with safety margin:

- **Active solver container** (task container without active verifier
  processes): `solver_docker_mib = 220 MiB`.
- **Active verifier** (`bash /tests/test.sh` running `pytest` on task `t`):
  `req_verifier_mib(t) = max(700, task_verifier_peak_mib(t) + 50)` MiB.
- **Host per-arm process overhead** (solver CLI/client + runner + tool
  bridge): `host_arm_overhead_mib = 450 MiB`.

### 2.2 Full-Host Container Inventory and In-Flight Headroom Deduction

Let `C_exp` be running experiment containers and `E_ext` be all other
running task containers on the host, so the full host task-container set is
`C_all = C_exp U E_ext` (disjoint union).

At every admission check **and** before every verifier (`test.sh`) launch,
the scheduler queries `docker ps --filter "name=__env-main-1"` (all running
task containers), reads the host-wide `verifier_slots.json`, and inspects
`docker exec <cid> ps -ef` and `docker stats --no-stream` across **every**
container `c in C_all`:

1. Resolve `c`'s `task_id` in `task_regime_registry.json` to get
   `req_verifier_mib(c) = max(700, task_verifier_peak_mib(c) + 50)` (or
   `max_t req_verifier_mib(t)` if unknown).
2. Assign `role_budget(c) = req_verifier_mib(c)` to any container `c` that:
   - holds an acquired slot in `verifier_slots.json` (eliminating any
     TOCTOU gap before `test.sh` appears in `ps -ef`),
   - shows an active `test.sh` or `pytest` process in `ps -ef`, or
   - fails or times out `docker exec <cid> ps -ef` (fail-closed, leading to
     `WAIT_VERIFIER_CAPACITY`).
   Assign `role_budget(c) = 220 MiB` to all other running task containers.
3. Reserve unconsumed role-budget headroom across **all** containers on the
   host:

```text
in_flight_headroom_reserve_mib = sum_{c in C_exp U E_ext} max(0, role_budget(c) - rss(c))
```

### 2.3 Hard Admission Inequality

Before admitting any new pair on task `t`, all three inequalities must hold:

```text
projected_host_avail_mib   = host_avail_mib - (2 * 450) >= 2560 MiB
projected_commit_free_pct  = (commit_limit_mib - (commit_used_mib + 2 * 450)) / commit_limit_mib >= 0.20
projected_docker_avail_mib = docker_MemAvailable_mib - (2 * 220 + req_verifier_mib(t) + in_flight_headroom_reserve_mib) >= 1024 MiB
```

### 2.4 Concurrency Policy and Cell-Matching Rule

- **Default concurrency:** `default_concurrency_pairs = 2`.
- **Upper bound:** `max_concurrency_pairs = 3` is permitted **only** when
  no other task containers are running on the host (`len(E_ext) == 0`)
  **and** the Docker admission inequality holds with at least `1536 MiB`
  free margin.
- **Within-cell matching:** Within any `(model, task)` cell, all Phase A
  (`A/A`, control vs. control) and Phase B (`A/B`, treatment vs. control)
  pairs—and any historical baseline repeats included in the cell's noise
  floor—must execute at the **same achieved concurrency `c`**
  (`c_AA(m, t) == c_AB(m, t) == c`; see §5.3).

---

## 3. Scheduler and Pre-Verifier Semaphore State Machine

### 3.1 Host-Wide Pre-Verifier Two-Guard Semaphore

`verifier_slots.lock` and `verifier_slots.json` live in a shared host-wide
state directory (outside every individual run's working directory). No
container `c*` on task `t` may launch `bash /tests/test.sh` until **both**
guards pass atomically under an exclusive lock on `verifier_slots.lock`,
writing `c*`'s slot into `verifier_slots.json` before releasing the lock
(zero TOCTOU gap):

1. **Concurrency, Stale-Lock Recovery, and External Re-Check Guard:**
   Prune dead PIDs from `verifier_slots.json` via OS process-liveness
   checks (such as `os.kill(pid, 0)` / `OpenProcess` handle check), then
   re-check un-slotted external verifiers via live `docker exec <cid> ps -ef`
   inside the lock (with a `2.0 s` poll). Require
   `total_active_verifiers < max_concurrent_verifiers` (`2`).
2. **Live Pre-Verifier Docker Memory Guard:** Inside the lock before
   `test.sh`, re-query `/proc/meminfo` in the Docker host/VM and require:

```text
docker_MemAvailable_mib - (req_verifier_mib(t) + in_flight_headroom_reserve_mib_excluding_self) >= 1024 MiB
```

computed over `c in C_all \ {c*}` (including all other held slots in
`verifier_slots.json`).

If either guard fails, the runner enters `WAIT_VERIFIER_CAPACITY`, sleeps
`5.0 s` with jitter, and re-evaluates without dropping the workspace,
logging `pre_verifier_docker_avail_mib` and `active_external_verifiers` in
`job_meta.json` (`CHK-5`).

### 3.2 Per-Pair Lifecycle State Machine

```text
QUEUED
  -> ADMITTED (recorded in admission_queue.json)
  -> SOLVING (paired arms concurrent)
  -> WAIT_VERIFIER_CAPACITY (host-wide two-guard semaphore)
  -> VERIFYING (bash /tests/test.sh)
  -> SCORED (CHK-6 reconstruction verified)
  -> LEDGER_COMMITTED (appended to experiment_ledger.jsonl)
```

---

## 4. Failure Taxonomy, Transport Safety, and Retry Rules

### 4.1 Exhaustive Failure Taxonomy (Top-to-Bottom Precedence)

Every run is classified by evaluating rules **(1)–(10) strictly
top-to-bottom**; the first match governs. **Rule 5
(`BLOCKED_RECONSTRUCTION_MISMATCH`)** precedes Rules 6–9 so every scored
run must pass `CHK-6` before it can be marked `valid_for_comparison = True`.

| Prec. | Category | Detection Rule (Evaluated Top-to-Bottom) | Disposition |
|---:|---|---|---|
| **1** | `invalid_model_route` | `served_models != [requested_model]` or `len(served_models) == 0`. | `valid_for_comparison = False`; halts (`BLOCKED_MODEL_ROUTE`). |
| **2** | `infra_failure_mcp_startup_disconnect` | No match to (1); `tool_calls_total == 0` AND (`"MCP transport closed"` in session transcript OR non-zero exit / pipe EOF in container tool bridge stderr during initialization / `tools/list`). | `valid_for_comparison = False`; max `1` retry (`max_infra_retries = 1`). |
| **3** | `infra_failure_mcp_transport_disconnect` | No match to (1)–(2); `tool_calls_total > 0` AND (`"MCP transport closed before the tool responded"` in session transcript OR non-zero exit / pipe EOF in container tool bridge stderr), regardless of partial files in `/workspace/output/`. | `valid_for_comparison = False`; max `1` retry (`max_infra_retries = 1`). |
| **4** | `infra_failure_docker_or_verifier` | No match to (1)–(3); pre-exec Docker daemon error (`rc == 125` with daemon stderr prefix per §4.2), `OOMKilled == true`, or verifier harness failure (`/tests/test.sh` fails to write both `/logs/verifier/reward.txt` and `/logs/verifier/metrics.json`; a non-zero `pytest` exit that still writes both files is a normal scored outcome). | `valid_for_comparison = False`; max `1` retry (`max_infra_retries = 1`). |
| **5** | `BLOCKED_RECONSTRUCTION_MISMATCH` | No match to (1)–(4); both `/logs/verifier/reward.txt` and `/logs/verifier/metrics.json` exist, but `|reward - valid * (w_p * mean_p + w_h * hard_pass_rate + w_o * mean_objective)| > 1e-6` (`CHK-6`). | `valid_for_comparison = False`; halts (`BLOCKED_RECONSTRUCTION_MISMATCH`). |
| **6** | `solver_timeout` | No match to (1)–(5); `wall_sec >= timeout_sec`, container and tool bridge remained healthy until timeout kill, and `CHK-6` holds within `1e-6`. | `valid_for_comparison = True`; verifier grades workspace (`0.0` if missing); **never retried**. |
| **7** | `solver_failure_output_token_ceiling` | No match to (1)–(6); final assistant turn in `events.jsonl` satisfies `((outputTokens >= model_max_output_tokens) or (finish_reason == "length")) and (toolRequests == [])`, and `CHK-6` holds within `1e-6`. | `valid_for_comparison = True`; graded by verifier, reported per arm with score, **never retried as `infra_failure`**. |
| **8** | `solver_failure_zero_deliverables` | No match to (1)–(7); solver exited cleanly (`rc == 0`) before timeout without deliverables in `/workspace/output/` (or `valid == 0.0` with `ERR_NO_SUBMISSION`), and `CHK-6` holds within `1e-6`. | `valid_for_comparison = True`; verifier grades workspace (`0.0`); **never retried**. |
| **9** | `valid_scored` | No match to (1)–(8); solver exited cleanly (`rc == 0`), both `/logs/verifier/reward.txt` and `/logs/verifier/metrics.json` exist, and `CHK-6` holds within `1e-6`. | `valid_for_comparison = True`; no retry. |
| **10** | `BLOCKED_UNCLASSIFIED_FAILURE` | Residual catch-all: any run not matching (1)–(9) (for example non-zero solver exit with no transport error, no timeout, and no Docker/verifier failure). | `valid_for_comparison = False`; halts (`BLOCKED_UNCLASSIFIED_FAILURE`). |

### 4.2 Safe Container Tool-Call Error Handling

1. The container tool bridge wraps its entry point in a top-level exception
   handler so no unhandled exception tears down the stdio transport pipe.
2. **Idempotency and Exit Code `125` Disambiguation:** A single automatic
   `docker exec` retry (after `1.0 s` backoff) is permitted **only** when:
   - the tool call is read-only (`read_file`), **or**
   - `docker exec` fails before container execution with exit code `125`
     **and** `stderr` matches a Docker daemon error prefix
     (`"Error response from daemon"`, `"Cannot connect to the Docker daemon"`,
     or `"docker: Error"`).

   Non-idempotent `bash` and `write_file` errors inside the container are
   **never** retried; they are returned to the model as tool errors
   (`isError: true`).

### 4.3 Pair-Level Retry Semantics and Unresolved Missingness

1. **Append-Only Supersession:** A failed Attempt 1 (`infra_failure_*`,
   Precedence 2–4) remains in `experiment_ledger.jsonl` with `"attempt": 1`,
   `"valid_for_comparison": false`, `"excluded_from_primary_contrast": true`,
   and `"superseded_by_run_id": "<retry_run_id>"`.
2. **Same-Concurrency Retry and Temporal Offset:** Attempt 2 (`attempt = 2`,
   `infra_retries = 1`) must run at the **same concurrency level** as
   Attempt 1 and log
   `window_offset_sec = launch_utc(attempt_2) - launch_utc(paired_arm)`. If
   `window_offset_sec > 3600`, re-run **both** `treat` and `ctrl` together
   as a simultaneous pair and preserve the earlier valid arm in the ledger
   with `"superseded_by_run_id"` and `"excluded_from_primary_contrast": true`.
3. **Hard Retry Cap (`max_infra_retries = 1`) and `MISSING_INFRA_UNRESOLVED`:**
   If Attempt 2 also fails with `infra_failure_*`, no further retry is
   allowed (`MAX_INFRA_RETRIES_EXCEEDED`). Both arms are marked
   `pair_status = "MISSING_INFRA_UNRESOLVED"` and
   `"excluded_from_primary_contrast": true` (never imputed as `0.0`).
4. **Campaign Retry Asymmetry:** If
   `abs(sum(infra_retries_treat) - sum(infra_retries_ctrl)) >= 2`, record
   `INFRA_ASYMMETRY_WARNING = True` in `decision_evaluation.json`.

---

## 5. Sub-Metric Reconstruction, Noise Floor, and Decision Rules

### 5.1 Sub-Metric Extraction and Score Reconstruction (`CHK-6`)

Every scored run archives `/logs/verifier/metrics.json` and records the
task weights `(w_p, w_h, w_o)` from `task_regime_registry.json` alongside
`valid`, `feasible_all_scenarios`, `mean_p`, `hard_pass_rate`,
`mean_objective`, `register_recall`, `register_hard_recall`,
`Numerical_Score`, and `Deterministic_Rubric_Score`.

- **Default multi-component weights:** `(w_p, w_h, w_o) = (0.40, 0, 0.60)`,
  with `mean_objective` the item average of `G * O'`. This is the [official
  rule](https://github.com/google-research/ple/blob/40357c9/docs/rules.md),
  `s = 0.4 p + 0.6 G O'` per item. Corrected 2026-12-23 from
  `(0.40, 0.30, 0.30)`, which `tools/garage` still uses as its default.
- **Deterministic-only rubric tasks:** Tasks whose `metrics.json` reports
  only a single deterministic rubric score (for example
  `data-center-site-model`) use `(w_p, w_h, w_o) = (1.0, 0.0, 0.0)` with
  `mean_p` equal to that deterministic rubric score and `valid = 1.0`.

Before any scored run can be marked `valid_for_comparison = True`, the
runner verifies:

```text
|reward - valid * (w_p * mean_p + w_h * hard_pass_rate + w_o * mean_objective)| <= 1e-6
```

Any discrepancy `> 1e-6` halts under §4.1 Rule 5
(`BLOCKED_RECONSTRUCTION_MISMATCH`).

### 5.2 Partition into Ceiling Guardrail (`C_guard`) vs. Active Tuning (`C_tune`)

At a cell's achieved concurrency `c`, compute `IQR_AA+hist_base(m, t, c)`
using linear interpolation (`numpy.percentile(..., method="linear")` /
Hyndman-Fan Type 7; for `n = 2`, `IQR({x_1, x_2}) = |x_1 - x_2| / 2`).
Evaluated cells `E` partition cleanly into `E = C_guard U C_tune`:

- **Ceiling Guardrail Set (`C_guard`):** Cells with
  `mean_base(m, t) >= 0.98` and `IQR_AA+hist_base(m, t, c) <= 0.01`.
  - At `R = 1`: if `delta_1(m, t) >= -0.01`, status is **`GUARD_PASS`** (no
    repeat needed); if `delta_1(m, t) < -0.01`, status is
    **`PENDING_REPEAT`** (`R = 2`).
  - At `R = 2`: if `delta_2(m, t) < 0` and `mean_delta(m, t) < -0.01`,
    status is **`CONFIRMED_GUARD_LOSS`**; otherwise
    **`INCONCLUSIVE_GUARD_NOISE`**.
- **Active Tuning Set (`C_tune`):** Complement `E \ C_guard` (cells with
  `mean_base(m, t) < 0.98` or `IQR_AA+hist_base(m, t, c) > 0.01`).

### 5.3 Achieved Concurrency `c(p)` and Noise Floor `tau(m, t)`

For any pair `p`, achieved concurrency `c(p)` is the maximum number of
simultaneously active experiment pairs (`ADMITTED`, `SOLVING`,
`WAIT_VERIFIER_CAPACITY`, or `VERIFYING` in `admission_queue.json`)
overlapping pair `p`'s `[started_utc, completed_utc]` window, enforced
under the global queue lock so `c(p) == c` (the cell's target concurrency:
default `2`, or `3` only when `len(E_ext) == 0` and Docker free margin is
`>= 1536 MiB`).

- Within every cell `(m, t)`, Phase A `A/A` and Phase B `A/B` pairs **must**
  satisfy `c_AA(m, t) == c_AB(m, t) == c`.
- Historical baseline repeats in `historical_baseline_freeze.json` enter
  `IQR_AA+hist_base(m, t, c)` **only** when run at that same achieved
  concurrency `c`.

For `(m, t) in C_tune`, with quantization grid step
`Delta_grid(t) = w_p / N_checks(t)`, compute the non-circular noise floor
using **only** concurrency-matched Phase A `A/A` scores `(r_A1, r_A2)` and
frozen historical baseline repeats:

```text
tau(m, t) = max(IQR_AA+hist_base(m, t, c), |r_A1(m, t) - r_A2(m, t)|, 2 * Delta_grid(t), 0.020)
```

### 5.4 Per-Cell Replication State Machine (`R_max = 3`)

Let `delta_r = r_treat,r - r_ctrl,r` for repeat `r in {1, 2, 3}` and
`mean_delta = (1 / R) * sum_{r=1..R} delta_r`.

1. **Unresolved Missingness:** If any pair on cell `(m, t) in E` ends in
   `MISSING_INFRA_UNRESOLVED` (§4.3) before reaching a terminal state, the
   cell transitions immediately to **`UNRESOLVED_MISSING_INFRA`** and is
   excluded from the primary contrast.
2. **Replication Predicate (`needs_replication(m, t)` for `(m, t) in C_tune`
   with valid `R = 1`):** `True` if and only if at least one holds:
   1. `|r_A1 - r_A2| >= 0.020`
   2. `|valid_treat - valid_ctrl| == 1` OR
      `|feasible_all_scenarios_treat - feasible_all_scenarios_ctrl| == 1`
   3. `|register_recall_treat - register_recall_ctrl| >= 0.15`
   4. `|delta_1(m, t)| >= tau(m, t)`
3. **State Transitions (fresh repeats required for any confirmation):**
   - If `needs_replication == False`: **`INCONCLUSIVE_NOISE`** at `R = 1`.
   - If `needs_replication == True`:
     - **At `R = 1`:** **`PENDING_REPEAT`**.
     - **At `R = 2`:**
       - `delta_1 > 0` and `delta_2 >= +tau` and `mean_delta >= +tau` ->
         **`CONFIRMED_GAIN`**.
       - `delta_1 < 0` and `delta_2 <= -tau` and `mean_delta <= -tau` ->
         **`CONFIRMED_LOSS`**.
       - `delta_1 * delta_2 > 0` (same sign, neither threshold met) ->
         **`PENDING_REPEAT`** (`R = 3`).
       - `delta_1 * delta_2 <= 0` -> **`INCONCLUSIVE_GATE_NOISE`** if
         predicate (2) or (3) fired, else **`INCONCLUSIVE_NOISE`**.
     - **At `R = R_max = 3` (Terminal):**
       - At least one of `delta_2, delta_3 >= +tau`, `mean_delta >= +tau`,
         and at least `2` of the `3` repeats have `delta_r > 0` ->
         **`CONFIRMED_GAIN`**.
       - At least one of `delta_2, delta_3 <= -tau`, `mean_delta <= -tau`,
         and at least `2` of the `3` repeats have `delta_r < 0` ->
         **`CONFIRMED_LOSS`**.
       - Otherwise -> **`INCONCLUSIVE_GATE_NOISE`** if predicate (2) or
         (3) fired, else **`INCONCLUSIVE_NOISE`**.

### 5.5 Campaign-Level Multi-Cell Decision Rules and Efficiency Guardrail

Every campaign evaluates into one of **four** mutually exclusive,
collectively exhaustive outcomes:

1. **`HALT_BLOCKED_OR_INSUFFICIENT_CELLS`:** Any run triggers a `BLOCKED_*`
   halt (`BLOCKED_MODEL_ROUTE`, `BLOCKED_FREEZE_HASH_MISMATCH`,
   `BLOCKED_RECONSTRUCTION_MISMATCH`, `BLOCKED_UNCLASSIFIED_FAILURE`), OR
   any cell in `E` is in `UNRESOLVED_MISSING_INFRA`, OR `|C_tune| == 0`.
2. **`HOLD_FOR_REPEATS`:** Not in (1), and at least one cell in
   `C_tune U C_guard` is in `PENDING_REPEAT`.
3. **`ADVANCE_TO_CONFIRMATION`:** Not in (1)–(2) (`0` cells in
   `PENDING_REPEAT`, `|C_tune| >= 1`), and **all five** conditions hold:
   - **(a)** `0` cells in `C_guard` in `CONFIRMED_GUARD_LOSS`.
   - **(b)** `0` cells in `C_tune` in `CONFIRMED_LOSS`.
   - **(c)** `count(CONFIRMED_GAIN) >= min(|C_tune|, max(2, ceil(0.50 * |C_tune|)))`.
   - **(d)** `median_{(m, t) in C_tune}(mean_delta(m, t) / tau(m, t)) >= +0.50`.
   - **(e) Efficiency Guardrail:** Across valid concurrency-matched A/B
     pairs `p`:
     `median_p(wall_treat,p / wall_ctrl,p) <= 1.25` **and**
     `median_p(tok_treat,p / tok_ctrl,p) <= 1.25`, where
     `tok = sum_turns(inputTokens + outputTokens)` in `events.jsonl`.
4. **`STOP_REJECT` (Terminal Complement):** Not in (1)–(3):
   - `STOP_REJECT (CONFIRMED_REGRESSION)` if (a) or (b) fails.
   - `STOP_REJECT (STOP_NO_ADVANCE)` if (a)–(b) hold but (c), (d), or (e)
     fails.

Only a candidate reaching **`ADVANCE_TO_CONFIRMATION`** may run on the
confirmation-only holdout tasks (`CHK-7`).

---

## 6. Verification Gates (`CHK-1` through `CHK-8`)

| Gate | Requirement | Authoritative Section and Artifact |
|---|---|---|
| **`CHK-1`** | Pre-score freeze (`scores_at_freeze == 0`), runner startup SHA-256 pinning, manifest re-check before startup/admission/spawn, separate read-only ledger evaluator. | §1 (`T-2`); `freeze_manifest.json` |
| **`CHK-2`** | Strict served-model verification (`served_models == [requested_model]` across every assistant turn). | §1 (`T-3`), §4.1 Rule 1; served-model verification record |
| **`CHK-3`** | Hard capacity admission, full-host container inventory, same achieved concurrency per cell, and simultaneous counterbalanced pair launch (`skew <= 5.0 s`, `A = treat` / `B = ctrl`). | §1 (`T-1`, `T-6`), §2.2–§2.4; `admission_queue.json`, `experiment_ledger.jsonl` |
| **`CHK-4`** | Stale-PID lock recovery (§3.1 item 1), append-only ledger supersession, and `max_infra_retries = 1` cap (§4.3). | §1 (`T-7`), §3.1 item 1, §4.3; `verifier_slots.json`, `experiment_ledger.jsonl` |
| **`CHK-5`** | Host-wide pre-verifier two-guard semaphore (`total_active_verifiers < 2`, live Docker `MemAvailable` guard, `WAIT_VERIFIER_CAPACITY` without dropping workspace). | §3.1; `verifier_slots.json`, `job_meta.json` |
| **`CHK-6`** | Sub-metric score reconstruction within `1e-6` before any run counts as `valid_for_comparison = True` (including `(1.0, 0.0, 0.0)` weights for deterministic-only rubric tasks). | §4.1 Rule 5, §5.1; archived `metrics.json` |
| **`CHK-7`** | Holdout guard blocking confirmation-only tasks (e.g. `roof-deck-design`, `frame-extension-method`) from tuning by both `task_id` and `instruction.md` SHA-256. | §1 (`T-5`); `holdout_registry.json` |
| **`CHK-8`** | Judge calibration gate before enabling A/B testing on the 17 judge-dependent rubric tasks (`N >= 20` stratified frozen artifacts, `ICC(2,1) >= 0.85`, flip rate `<= 5%`, anchored `MAE <= 0.05`, `judge_model != solver_model`). | §1 (`T-4`); judge calibration record |

---

## 7. `v2.2.1` Bench Amendments, Idea Intake, and Multi-Model Governance

The frozen `v2.2.1` research architecture extends the frozen `v2.1.0` paired
A/B bench protocol above without modifying it in place, adding three binding
protocol amendments (`R1`, `R2`, `R4` amending §4.1 and §4.3), an end-to-end
idea intake loop, and a multi-model review layer:

- **Paired infra retries (`R2`):** Any retryable infrastructure failure on
  Attempt 1 invalidates the pair as a unit and re-runs **both** arms
  together inside the `<= 5.0 s` simultaneous launch window at matched host
  concurrency (`max 1` retry per logical slot), keeping primary contrasts
  strictly paired while tracking all physical spend and tokens.
- **Pre-first-turn startup disconnects (`R1`):** Verified transport,
  container, or bridge failures occurring *before* the model executes its
  first turn (positively evidenced by zero dispatched tool calls, zero
  workspace artifacts, zero turn/token telemetry, and a `<= 120 s` startup
  window) classify as retryable infrastructure failures rather than
  `BLOCKED_MODEL_ROUTE`; any observed model mismatch or post-turn
  attribution gap still fails closed immediately.
- **Solver vs. infrastructure OOM attribution (`R4`):** Task containers
  enforce finite memory limits with swap disabled. Confirmed solver-caused
  container OOM kills during solving score `0.0` as a resource regression
  (never retried), whereas host, Docker daemon, pre-solve, or verifier OOMs
  classify as retryable infrastructure failures and unattributable
  solver-phase OOMs fail closed.
- **Disciplined Idea Intake and Multiplicity Control:** Each control epoch
  begins with a fresh baseline `A/A` sweep. Official verifier outputs feed a
  deterministic failure miner, single-lever write-once Idea Cards carry
  payload-independent guard and fresh validation cells, hard per-epoch and
  cumulative caps plus a conditional empirical-null FWER audit curb
  cherry-picking, a multi-surface linter blocks holdout references and
  task-specific leakage, and winning promotions advance a versioned
  composite control manifest atomically via compare-and-swap (CAS).
- **3-Model Decision Council and Delegation Boundaries:** Every promotion,
  holdout confirmation/rollback, integrity adjudication, and future spec
  revision requires independent, tool-free, served-model-verified review
  across three distinct models (`claude-opus-5.5`, `gemini-4-neon`,
  `gpt-6.2-astra`) logged in the intake ledger. Clean `$0` tuning promotions
  and `$0` terminal holdout confirmation/rollbacks may proceed after
  unanimous `3/3 APPROVE` council sign-off and passing all mechanical gates
  with automatic safety-latch suspension on integrity or regression signals;
  any paid spend (`> $0`), holdout-exhausted continuation, gated-data
  external use, public/Kaggle submission, integrity-halt override, or
  destructive action remains strictly reserved for the repo owner.

---

## 8. Practice Capacity (operating note, not part of the frozen protocol)

The team and the exam agent are unchanged. Azure lets the **Racetrack** (our
name for the practice machines) run more independent practice cases at the
same time. It does not add agents or Decision Council voters.

**Two kinds of work.** A capacity probe checks how many practice runs can
usefully overlap. A screen is a quick, informal comparison of versions.
Neither is ever promotion evidence. Any result used to promote or confirm a
change must come from the formal paired protocol in §§1–7. This note waives
none of its rules.

**For Council packets.** Council members have no tools and cannot open links.
Whoever prepares an experiment-planning packet, or any packet that mentions a
probe or screen, must paste in the full text of this section.

**Starting target.** For approved probes across light, heavy and other task
classes, start with a target of **12 simultaneous individual runs**, subject
to preflight and resource safeguards. Twelve is a starting target, not
guaranteed capacity; go by the actual overlap observed. It is not 12 pairs, a
fixed ceiling or approval for extra resources. At admission, follow the
shared-host rule below and check headroom for every incoming run. Make sure
each earlier run on the host has either stopped or is accounted for in the
live resource checks before admitting the batch.

- Adjust the target up or down based on useful completions per hour, actual
  overlap, memory, CPU, network and model limits, and failures. Do this
  between screens, not during one, unless a safeguard requires it.
- Give each run its own separate state. Count every attempt, including
  failures and retries.
- Prepare the next authorized batch while work runs, without changing the load
  on a screen in progress. Once results are saved, release idle compute.
- If measurements show that more overlap gives more useful completions, use
  the room first for distinct challengers with one change each, within the
  existing idea caps. Repeat close results with matched attempts. Do not add
  runs just to fill slots.

**Final answer runs are separate.** Runs that make the sample answers for the
final submission follow their own checklist, one task at a time. The 12-run
target never applies to them and loosens none of their limits.

**Safeguards for every probe and screen.**

- **Readiness:** the [readiness gates](readiness.md) for task data, model
  access and spending still apply.
- **Holdouts:** never use a confirmation-only holdout task, whether matched by
  task ID or by instruction hash (`CHK-7`).
- **Judge:** do not use judge-dependent tasks to compare quality until the
  judge passes calibration (`CHK-8`).
- **Host limits:** the memory budgets, container inventory and
  [admission checks](#23-hard-admission-inequality) still apply. So do the
  [verifier safeguards](#31-host-wide-pre-verifier-two-guard-semaphore)
  (`CHK-5`), including at most two active verifiers per host. Admit and
  dispatch one batch at a time on each host. Before admitting a batch, wait
  until each previously dispatched run on that host has either stopped or
  is accounted for in the live resource checks. Count every incoming run
  in the admission check, each with its own reserve. The thresholds are unchanged.
- **Shared hosts:** practice and formal work never overlap on a host. For
  either kind of work, ownership starts at admission (or at dispatch if there
  is no separate admission) and lasts until all admitted or dispatched work
  of that kind on the host is complete. Do not admit or dispatch either kind
  while the other owns the host. If operators cannot coordinate that handoff,
  use separate hosts. After practice work stops, count any of its task
  containers that are still running as external under
  [§2.2](#22-full-host-container-inventory-and-in-flight-headroom-deduction).

**Example screen (illustrative).** This is slot arithmetic, not a ranking or a
recommended test size. Twelve individual slots can hold either:

| Versions | Attempts each | Total |
|---|---|---|
| Frozen baseline + 3 challengers, each with one change | 3 | 12 |
| Frozen baseline + 2 challengers, each with one change | 4 | 12 |

To keep a screen fair:

- Use one shared non-holdout task, or the same predetermined set of
  non-holdout tasks. Run every version on each predeclared task with the
  same number of attempts per version, including any repeats.
- Match the model, effort, input version, grader version, limits and load.
- Interleave the versions in the launch order.
- Screen for reliability on light cases and assess quality on harder practice
  problems.

**Formal gates still apply.** The 12-run target does not change them:

- [Paired concurrency](#24-concurrency-policy-and-cell-matching-rule): 2 pairs
  by default, 3 only under the existing conditions, with A/A and A/B at the
  same load.
- [Confirmation repeats](#54-per-cell-replication-state-machine-r_max--3) and
  [cost limits](#55-campaign-level-multi-cell-decision-rules-and-efficiency-guardrail).
- [Holdout and judge gates](#6-verification-gates-chk-1-through-chk-8).
- [Decision Council approval and owner-only spending](#7-v221-bench-amendments-idea-intake-and-multi-model-governance).

**Deciding what to do next.** Nothing in this note replaces the champion. Do
not promote from a probe, a screen, one lucky score or a proxy model (a
stand-in for the target model).

- **Promising screen:** only a matched screen can nominate a change for a
  fresh formal comparison on the target model, with the full paired A/A,
  A/B, confirmation, holdout and Council gates. Screen attempts never count
  as formal repeats.
- **No clear gain:** keep the existing champion and learn from the failure
  patterns.
- **Two inconclusive screen rounds:** pause rewrites and diagnose the cause
  instead of looping. This pause applies to screens only. It does not change
  the formal repeat rules.
