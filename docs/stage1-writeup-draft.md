# Restraint Over Scaffolding: Diagnosing the Hard-Gate Cliff in Physical-Engineering Agent Harnesses

- **Submission Commit SHA:** `[TBD: FINAL-40-CHAR-SUBMISSION-SHA]` *(audited Wave 21 baseline: `955103379ff73f980be9ae08121141f7a14b8f32`)*
- **Repository:** `https://github.com/Vikas18597/pe-last-exam-agent` (Apache-2.0) | **Stage-2 Model:** `google-cloud/gemini-4-neon` (`REASONING_EFFORT="high"`)
- **Draft Status:** Stage-1 draft (`2026-12-21`); remaining dev coverage and final figures are pending before the 2027-01-03 freeze.

---

## 1. Executive Summary

Our Stage-2 submission packages a deliberately minimal, prefix-cache-stable harness (`serve.py`, `harness/agent.py`) pinned to **`google-cloud/gemini-4-neon`** at **`REASONING_EFFORT="high"`**, with an 86-word frozen system prompt (`harness/prompts/system_baseline.txt`, SHA-256 `7e302627...`) and a bounded read-only mechanical pre-exit gate (`harness/pre_exit_gate.py`, SHA-256 `5df53d39...`). All optional extensions (`HARNESS_SURGICAL_TOOLS`, `HARNESS_OVERFLOW_ELISION`, `HARNESS_TIME_PACING`, `d_evg`, `cc_evg`) ship **OFF by default**.

The local Copilot CLI ACP driver (`W18-N0`) measured the frozen **`N0` control**, not the packaged Stage-2 entry. The [run log](../runs.md) records the empirical results; costs use Stage-2 reference rates, not live Vertex spend:
- **10-task `checks` slice:** **`0.5392`** at **`$5.91/task`** (`1.91x` Wave 14 `gemini-4-hydrogen` `0.2823`; `90.2%` weighted cache hit; `0` OOMs).
- **4-task multi-seed core slice (`DCSM`, `HRLCC`, `CWFP`, `MVCS`):** **`0.5817`** at **`$5.19/task`** (`1,879 s` mean wall time).

**Core finding:** No intervention earned promotion over frozen `N0`: six screens, a blind pairwise judge (`50.0%` accuracy), and a deterministic audit (`0/4` triggers overall). The **Hard-Gate Cliff** persisted: cheaper `W18-B2` (`-5.7%`) scored lower; other reported cost increases ranged from `+11.3%` to `+102.2%`.

---

## 2. Core Engineering Insight: The Hard-Gate Cliff *(Criteria 1 & 2 — 50/100)*

### 2.1 Scoring Physics and Early `mean_p` Saturation

PLE `checks` tasks use a hard-gated reward. Wave 20 Run-4 reconstructed every grade with zero error under [`CHK-6`](experiment-architecture.md#51-sub-metric-extraction-and-score-reconstruction-chk-6):

`reward = valid * (0.40 * mean_p + 0.30 * hard_pass_rate + 0.30 * mean_objective)`

*(multi-subcase tasks aggregate subcase feasibility into `hard_pass_rate` and `mean_objective`; deterministic rubric-only tasks like `data-center-site-model` (`DCSM`) weight `(1.0, 0.0, 0.0)` with `mean_p` equal to that score and `valid = 1.0`).*

Forensics across 21+ non-holdout runs isolate two regimes:
- **Turn-1 `N0` already saturates `mean_p`:** In the 10-task `W18-N0` cohort, the mean was `0.8439` (`HRLCC 0.96–0.98`, `MVCS 0.87–0.96`, `CWFP 0.81–0.86`). File formatting and most standalone checks already pass.
- **The remaining `0.60` hard-pass + objective reward (`0.30 * hard_pass_rate + 0.30 * mean_objective`) sits behind binary hard gates:**
  - `HRLCC`: hard gates `H07` and `H14` distinguish three runs (`0.3857`, `0.6929`, `0.9818`) spanning `0.5961`.
  - `CWFP`: hard gates `H03`, `H12`, and `H17` remained unmet (`hard_pass_rate = 0.0`) across tested arms.
  - `MVCS`: hard gates `H01`, `H02`, `H03`, and `H07` (with `H07` unmet across tested arms) kept `hard_pass_rate` and `mean_objective` suppressed across runs.

`[TBD: Figure 2 — 29-Task Failure Breakdown Chart (after W21-2)]`

### 2.2 Six Empirical Screens: Five KILLs and One PIVOT

All six local ACP screens enforced frozen `CHK-1` hashes, `CHK-2` model pinning, and token reconciliation. Costs use [fixed Stage-2 Neon rates](competition-notes.md#5-sponsored-models-and-fixed-stage-2-prices).

| # | Wave / Arm | Single Lever Tested | Slice (`n`) | Score vs `N0` (`Δ`) | Ref USD (`vs N0`) | Verdict | Mechanistic Root Cause |
|---:|---|---|---|---:|---:|---|---|
| 1 | `W18-A-S0` (`ic_w17_e1`) | Turn-2 obligation-closure scaffold | `SDS, WDS, D26, DCSM` (4) | `0.4623` vs `0.4645` (`-0.0022`) | `$4.92` (`+11.3%`) | **KILL** | Closed gaps in the self-ledger on `SDS` without detecting omissions in the inputs; triggered a false-positive Turn 2 on `DCSM`. |
| 2 | `W18-B2` (`fc4_v2`) | Turn-2 input-grounded register-accuracy gate | `SDS, WDS, MVCS, DCSM` (4) | `0.4833` vs `0.4878` (`-0.0045`) | `$4.63` (`-5.7%`) | **KILL** | Local improvements did not clear the hard gates or improve overall reward. |
| 3 | `W18-C2` (`fc3`) | Warm-cache Turn-2 executable re-derivation (`paired`) | `HRLCC, DCSM, CWFP, MVCS` (4) | `0.4934 -> 0.4934` (`+0.0000`) | `$6.82` (`HRLCC` T2 `$1.32`) | **KILL** | **Warm-cache assumption echo:** Turn 2 encoded the same Turn-1 shortcuts in its self-checks without improving verifier outcomes. |
| 4 | `W19-B-T1D` (`t1d`) | `+71`-word Turn-1 verification checklist prompt | `HRLCC, DCSM, CWFP, MVCS` (8) | `0.5538` vs `0.5817` (`-0.0279`) | `$6.76` (`+30.2%`) | **KILL** | No hard-gate breakthrough. Open-ended rework raised wall time `+55.8%` and timed out `MVCS s2` (`5401 s`, `$13.21`). |
| 5 | `W19-C-Xhigh` (`xhigh`) | Native reasoning effort `high -> xhigh` | `HRLCC, DCSM, CWFP, MVCS` (4) | Seed 1 `0.5847` vs historical multi-seed `N0` `0.5817` (`+0.0030`, unpaired) | `$10.50` (`+102.2%`) | **KILL** | `582k` thought tokens did not clear the recurring cliff gates. Cost doubled (`CWFP $17.18`), latency rose `+81.2%`, and `CWFP` timed out (`5397 s`). |
| 6 | `W20-R4` (`cc_evg`, `9551033`) | Cold `low` executable verifier + same-session Turn-2 repair (`600 s` cap, `paired`) | `HRLCC, DCSM, CWFP, MVCS` (4) | `0.5142 -> 0.5142` (`+0.0000`) | `$6.90` (`1.329x` historical `N0`) | **PIVOT** | Turn 2 inspected `HRLCC` and `CWFP` but made no edits despite having time left. The cold `low` verifier flagged `DCSM` and missed `MVCS`. |

**`W19-B-Dlite`**, a blind pairwise judge on `W19-A1` seeds, scored `6/12` (`50.0%`) and `0/4` on `HRLCC`. **`W20-R2 d_evg`** triggered on none of four runs overall and missed the observed failures on `HRLCC`, `CWFP`, and `MVCS`.

**Restraint beats over-engineering under variance:** Single-seed noise on `n=4` was **`~0.07`** (`HRLCC` swung `0.6604` across `N0` seeds: `0.9818` vs `0.3214`). **Paired `T1_snapshot` vs `T2_final` grading** (`W18-C2`, `W20-R4`) measured repair lift without conflating it with Turn-1 variance.

### 2.3 PE Workflow Walkthrough (`HRLCC`)

A licensed engineer audits operating bounds, builds a first-principles model, verifies coupled margins, and compiles consistent deliverables. On `HRLCC`, `H14` was unmet in the `0.6929` run. In `W18-C2-a1`, unchanged `N0` cleared `H07` and `H14` in Turn 1 (`hard_pass_rate = 1.0`, `mean_objective = 0.993`), reaching **`0.9818` (`+0.2889` vs `0.6929`)**. At `valid = 1`, these rounded figures imply `mean_p ≈ 0.960` for this run. This favors Turn-1 quantitative verification over post-hoc self-critique.

---

## 3. Stage-2 Architecture, Wire-Format Rigor & Reproducibility *(Criterion 5 — 15/100)*

```text
Evaluator Relay (WS) <─> serve.py (taskbridge.py) <─> harness/agent.py
                                                       ├─ Tools: bash, read_file, write_file
                                                       ├─ Lazy MCP: mcp_list_tools (paginated), mcp_call_tool
                                                       ├─ Rules: Gemini implicit cache, xhigh/max->high, thought_signature
                                                       └─ Gate: gate_bridge.py -> pre_exit_gate.py (<=1 fix)
Egress Sidecar (1 host) ─> google-cloud/gemini-4-neon (OpenAI-compat HTTP)
```

`[TBD: Figure 1 — Architecture Diagram & Cover Image]`

- **Prefix-cache-stable loop (`harness/agent.py`, `model_rules.py`):** Append-only history, canonically sorted schemas/MCP lists, zero `cache_control` keys on Gemini, and `xhigh`/`max -> high` clamping. Local ACP cache hits: `W18-N0` weighted `90.2%`; `W20-R4 cc_evg` `90.7%` in Turn 1 and `94.8%` in Turn 2. Neither measured packaged Stage-2 caching.
- **Lazy MCP discovery (`harness/tools.py`):** `mcp_list_tools` returns bounded, sorted pages; `mcp_call_tool` invokes discovered tools. The model never needs the full catalog upfront.
- **Bounded gate & cancel:** `harness/gate_bridge.py` runs frozen `pre_exit_gate.py` read-only (`RLIMIT_AS` + ZIP caps, fail-open). On WebSocket `cancel`, `third_party/ple/taskbridge.py` gives the handler time to finish, cancels it if still active, and sends `done` with only `final_message` (handler reply, saved summary, or fallback). Token counts use separate `usage` frames. The evaluator allows `10 s`.

### `W21-0` Kit Conformance & Real-HTTP Wire Audit (`main @ 9551033`)

The [mock-HTTP audit](../runs.md) used `google-research/ple @ 5cf736f` at `₹0`, without a live model:
- **Official Kit (`kit validate`/`build`/`check --cancel-test`):** **PASS (`exit 0`)** in all three arms: **(D)** Default, **(S)** Surgical, **(B)** All-3 PR-2 ON.
- **6/6 Gemini wire checks passed over real HTTP against the mock:** (1) verbatim `extra_content.google.thought_signature` replay for assistant messages and parallel `tool_calls` on `openai==3.26.1`; (2) schema sanitization; (3) `reasoning_effort="high"` without `cache_control`; (4) `xhigh`/`max` clamping; (5) fault recovery; (6) WebSocket cancellation: the mock observed `cancel -> done` in `0.002 s`, with partial `final_message` in `done` and usage reported separately.

---

## 4. Cross-Model Generalizability *(Criterion 3 — 15/100)*

We ran two models on four deterministic tasks with the same `N0` prompt at `high` effort. **These runs used Copilot's loop, not the submitted agent**, so they do not show that our agent carries over to other models. USD figures are Stage-2 references. Hydrogen is an older, separate baseline:

| Model (`N0`) | Scope | `DCSM` | `HRLCC` | `CWFP` | `MVCS` | 4-t Mean | 10-t Mean | Ref USD | Cache | Wall |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `gemini-4-neon` (`W18-N0`) | 10-t + 4-t | `1.0000` | `0.6654` | `0.3222` | `0.3392` | `0.5817` | `0.5392` | `$5.19` (`$5.91` 10-t) | `90.2%` | `1,879 s` |
| `claude-opus-5.5` (`W19-A1`, `W21-7`) | 4-t × 3 seeds | `1.0000` | `0.6919` | `0.3370` | `0.3624` | `0.5978` | — | `$6.12` | `94.8%` | `1,790 s` |
| `gemini-4-hydrogen` (`W14`) | 10-t ref | `1.0000` | `0.3714` | `0.2444` | `0.3521` | `0.4920` | `0.2823` | `$2.95` eq. | — | — |

The Neon and Opus scores were within noise. Neither model met `CWFP` `H03`/`H12`/`H17` or `MVCS` `H07`.

**One change, two models.** `T1D`, the Turn-1 checklist, is the only change we tested on both. The [rules fixed before the Opus runs](../runs.md#w21-7-t1d-on-opus-55) put validity before gain. `T1D` helps Opus only if the mean gain is at least `0.07` and at least two tasks beat their baseline in both seeds.

| Model | `N0` | `T1D` (8 runs) | Gain | Ref cost vs `N0` | Time vs `N0` |
|---|---:|---:|---:|---:|---:|
| Neon (Dec 18, not re-run) | `0.5817` | `0.5538` | `-0.0279` | `+30.2%` | `+55.8%` |
| Opus 5.5 (Dec 22) | `0.5978` | `0.5965` | `-0.0013` | `+6.7%` | `+5.6%` |

All eight Opus treatment runs were valid, and the model and settings checks passed. The gain fell short and only one task beat its baseline in both seeds: **no detectable gain**. We did not establish that any change helped both models. `HRLCC` alone ranged from `0.39` to `1.00` across Opus controls. Three task images were rebuilt and one pair started 75 s apart; we counted neither as a changed setting, and counting either would make the result "Cannot tell".

---

## 5. Cost-Performance & Latency Frontier *(Criterion 4 — 20/100)*

| Campaign / Reference | Model + Harness | Scope | Score | Ref USD/Task | Wall | Provenance |
|---|---|---|---:|---:|---:|---|
| **`W18-N0` (Champion, 10-t)** | `gemini-4-neon` + `N0` (`high`) | 10 `checks` | **`0.5392`** | **`$5.91`** | `2,470 s` | Local ACP practice |
| **`W18-N0` (Champion, 4-t)** | `gemini-4-neon` + `N0` (`high`) | 4 core | **`0.5817`** | **`$5.19`** | `1,879 s` | Local ACP multi-seed |
| `W18-B2` / `W18-A-S0` | `gemini-4-neon` + T2 gates | 4 `checks` | `0.4833` / `0.4623` | `$4.63` / `$4.92` | `1,904` / `2,143 s` | Local ACP — **KILL** |
| `W20-R2` (`d_evg`) | `gemini-4-neon` + det. gate | 4 core | `0.5780` | `$6.11` | `2,151 s` | Local ACP — **RETIRE** |
| `W19-A1` (`Opus 5.5`) | `claude-opus-5.5` + `N0` | 4 core (8) | `0.5600` | `$6.14` | `1,812 s` | Local ACP — **KILL** |
| `W19-B-T1D` / `W18-C2` (`fc3`) | `gemini-4-neon` + T1 / warm T2 | 4 core | `0.5538` / `0.4934` | `$6.76` / `$6.82` | `2,928` / `2,668 s` | Local ACP — **KILL** |
| `W20-R4` (`cc_evg`) | `gemini-4-neon` + cold `low` verifier and T2 | 4 core | `0.5142` | `$6.90` | `2,457 s` | Local ACP — **PIVOT** |
| `W19-C-Xhigh` (`xhigh`) | `gemini-4-neon` + `xhigh` | 4 core, Seed 1 | `0.5847` | `$10.50` | `3,406 s` | Local ACP — **KILL** |
| *[BenchLM](https://ple-bench.com/leaderboard), Dec 19* | `Neon + hermes` | 29 dev / 85 all | *`0.599` / `0.550`* | *`$13.01` / `$16.38`* | *`~71 min`* | *Organizer (not ours)* |
| *BenchLM, Dec 19* | `Neon + agy` / `claude-code` | 85 all | *`0.535` / `0.534`* | *`$9.69` / `$9.76`* | *`50 / 49 min`* | *Organizer (not ours)* |

`[TBD: Figure 3 — Score-vs-Cost Pareto Frontier Plot]`

Output tokens drive **`53.3%`** of `W18-N0` cost, uncached input **`32.0%`**, cached input **`14.7%`** (`90.2%` hit). The Turn-1 checklist raised reference costs on both models (see Criterion 3). Against historical multi-seed `N0`, `xhigh` Seed 1 cost `+102.2%` for an unpaired `+0.0030`, not an effort-effect estimate. The cheaper `W18-B2` also scored lower than its control. On a smaller slice, `N0` cost **`~0.45x`** the organizer's `hermes` dev reference per task.

---

## 6. Provenance, Limitations & Residual-Risk Disclosures

1. **Dev vs. Stage-2 Boundary:** `W18`–`W20` and `W21-7` scores ran at `₹0` via our local personal GitHub Copilot CLI ACP driver (`tools/acp/acp_single_session_driver.py`), **not** Stage-2 `serve.py` against Vertex AI. Per organizer ruling ([Kaggle `discussion/757726`](https://www.kaggle.com/competitions/physical-engineerings-last-exam/discussion/757726)), personal subscriptions and alternate models are allowed for dev iteration and Criterion 3 when disclosed. All `checks` runs used `judge = none` (`gemini-4-neon` judged only the falsified `W19-B-Dlite` test).
2. **`artifacts/` Integrity (`W21-0`):** Historical `W18-N0` ACP deliverables were deleted post-grading; we **never** commit ACP outputs as Stage-1 `artifacts/` or forge `manifest.json` `harness.tree`. Our `W21-0` 1-task canary (`DCSM`) passed `kit artifacts` (`exit 0`, `accepted: true`); official final-commit `artifacts/` will be generated natively by `eval/run.py` running `serve.py`.
3. **Pre-Freeze Milestones (by 2027-01-03):**
   - **Live Vertex canary deferred:** The [current dev plan](plan.md#7-budget-and-resources) does not schedule another paid canary. The planned checks were live `thought_signature` replay, bare `{"type": "object"}` `mcp_call_tool.arguments` acceptance on a real MCP task, implicit cache rate, and `max_output_tokens=32_000` headroom.
   - **`[TBD: W21-2 — Official 29/29 Dev Artifacts]`:** Run `eval/run.py` on all 29 dev tasks for `gemini-4-neon`, including confirmation-only `roof-deck-design` and `frame-extension-method`. Opus coverage for Criterion 3 is four tasks, not 29. Pass `kit artifacts` within the [submission limits](competition-notes.md#2-what-we-must-submit), watch Solar `nextcloud_browser` ([google-research/ple#14](https://github.com/google-research/ple/issues/14)), disclose `JUDGE_MODEL`, and freeze the final 40-char commit SHA.
