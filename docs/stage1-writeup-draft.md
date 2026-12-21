# Restraint Over Scaffolding: Diagnosing the Hard-Gate Cliff in Physical-Engineering Agent Harnesses

- **Submission Commit SHA:** `[TBD: FINAL-40-CHAR-SUBMISSION-SHA]` *(audited Wave 21 baseline: `955103379ff73f980be9ae08121141f7a14b8f32`)*
- **Repository:** `https://github.com/Vikas18597/pe-last-exam-agent` (Apache-2.0) | **Stage-2 Model:** `google-cloud/gemini-4-neon` (`REASONING_EFFORT="high"`)
- **Draft Status:** Judge-ready Stage-1 draft (`2026-12-21`, `<2,000` words); `[TBD: W21-1]` and `[TBD: W21-2]` mark pending live Vertex canary, remaining dev coverage, and final figures before the 2027-01-03 freeze.

---

## 1. Executive Summary

Our Stage-2 submission packages a deliberately minimal, prefix-cache-stable harness (`serve.py`, `harness/agent.py`) pinned to **`google-cloud/gemini-4-neon`** at **`REASONING_EFFORT="high"`**, with an 86-word frozen system prompt (`harness/prompts/system_baseline.txt`, SHA-256 `7e302627...`) and a bounded read-only mechanical pre-exit gate (`harness/pre_exit_gate.py`, SHA-256 `5df53d39...`). All optional extensions (`HARNESS_SURGICAL_TOOLS`, `HARNESS_OVERFLOW_ELISION`, `HARNESS_TIME_PACING`, `d_evg`, `cc_evg`) ship **OFF by default**.

In local development evaluations (`W18-N0`), this unmodified **`N0` champion** scored:
- **10-task `checks` slice:** **`0.5392`** at **`$5.91/task`** Stage-2 parity cost (`1.91x` Wave 14 `gemini-4-hydrogen` `0.2823`; `90.2%` weighted cache hit; `0` OOMs).
- **4-task multi-seed core slice (`DCSM`, `HRLCC`, `CWFP`, `MVCS`):** **`0.5817`** at **`$5.19/task`** (`1,879 s` mean wall time).

**Core finding:** Across **six controlled empirical falsifications**—plus a blind LLM pairwise judge (`50.0%` accuracy) and deterministic post-exit auditing (`0/4` triggers)—**no intervention earned promotion over frozen `N0`**. The **Hard-Gate Cliff** persisted: the cheaper `W18-B2` (`-5.7%`) scored lower, while reported cost increases ranged from `+11.3%` to `+102.2%`. On high-variance engineering benchmarks (`~0.07` single-seed noise on `n=4`), paired measurement and disciplined falsification outperform over-engineering.

---

## 2. Core Engineering Insight: The Hard-Gate Cliff *(Criteria 1 & 2 — 50/100)*

### 2.1 Scoring Physics and Early `mean_p` Saturation

Deterministic PLE `checks` tasks follow a steep binary-gated reward verified to `|err| <= 1e-6` (`CHK-6 == 0.0` across all 11 verified Wave 20 Run-4 `test.sh` grades):

`reward = valid * (0.40 * mean_p + 0.30 * hard_pass_rate + 0.30 * mean_objective)`

*(multi-subcase tasks aggregate subcase feasibility into `hard_pass_rate` and `mean_objective`; deterministic rubric-only tasks like `data-center-site-model` (`DCSM`) weight `(1.0, 0.0, 0.0)` with `mean_p` equal to that score and `valid = 1.0`).*

Forensics across 21+ non-holdout runs isolate two regimes:
- **Turn-1 `N0` already saturates `mean_p`:** `0.8439` mean across 10 `W18-N0` tasks (`HRLCC 0.96–0.98`, `MVCS 0.87–0.96`, `CWFP 0.81–0.86`). File formatting and most standalone checks already pass.
- **The remaining `0.60` hard-pass + objective reward (`0.30 * hard_pass_rate + 0.30 * mean_objective`) sits behind binary hard gates:**
  - `HRLCC`: hard gates `H07` and `H14` separate runs across a `0.307`–`0.660` cliff (`0.3857` vs `0.6929` vs `0.9818`).
  - `CWFP`: hard gates `H03`, `H12`, and `H17` remained unmet (`hard_pass_rate = 0.0`) across tested arms.
  - `MVCS`: hard gates `H01`, `H02`, `H03`, and `H07` (with `H07` unmet across tested arms) kept `hard_pass_rate` and `mean_objective` suppressed across runs.

`[TBD: Figure 2 — 29-Task Failure Breakdown Chart (after W21-2)]`

### 2.2 Six Controlled Empirical KILLs

All six experiments enforced frozen `CHK-1` hashes, `CHK-2` model pinning, exact 1-token reconciliation, and Stage-2 Neon fixed pricing (`$3.00` uncached input / `$0.15` cached read / `$15.00` output per 1M).

| # | Wave / Arm | Single Lever Tested | Slice (`n`) | Score vs `N0` (`Δ`) | Stage-2 USD (`vs N0`) | Verdict | Mechanistic Root Cause |
|---:|---|---|---|---:|---:|---|---|
| 1 | `W18-A-S0` (`ic_w17_e1`) | Turn-2 obligation-closure scaffold | `SDS, WDS, D26, DCSM` (4) | `0.4623` vs `0.4645` (`-0.0022`) | `$4.92` (`+11.3%`) | **KILL** | Closed gaps in the self-ledger on `SDS` without detecting omissions in the inputs; triggered a false-positive Turn 2 on `DCSM`. |
| 2 | `W18-B2` (`fc4_v2`) | Turn-2 input-grounded register-accuracy gate | `SDS, WDS, MVCS, DCSM` (4) | `0.4833` vs `0.4878` (`-0.0045`) | `$4.63` (`-5.7%`) | **KILL** | Improved register completeness on `SDS` without clearing the hard gate, and made the `WDS` register less accurate. |
| 3 | `W18-C2` (`fc3`) | Warm-cache Turn-2 executable re-derivation (`paired`) | `HRLCC, DCSM, CWFP, MVCS` (4) | `0.4934 -> 0.4934` (`+0.0000`) | `$6.82` (`HRLCC` T2 `$1.32`) | **KILL** | **Warm-cache assumption echo:** Turn 2 encoded the same Turn-1 shortcuts in its self-checks without improving verifier outcomes. |
| 4 | `W19-B-T1D` (`t1d`) | `+71`-word Turn-1 verification checklist prompt | `HRLCC, DCSM, CWFP, MVCS` (8) | `0.5538` vs `0.5817` (`-0.0279`) | `$6.76` (`+30.2%`) | **KILL** | Improved `MVCS` register completeness without clearing the hard gates. Open-ended rework raised wall time `+55.8%` and timed out `MVCS s2` (`5401 s`, `$13.21`). |
| 5 | `W19-C-Xhigh` (`xhigh`) | Native reasoning effort `high -> xhigh` | `HRLCC, DCSM, CWFP, MVCS` (4) | `0.5847` vs `0.5817` (`+0.0030`) | `$10.50` (`+102.2%`) | **KILL** | `582k` thought tokens did not clear the recurring cliff gates. Cost doubled (`CWFP $17.18`), latency rose `+81.2%`, and `CWFP` timed out (`5397 s`). |
| 6 | `W20-R4` (`cc_evg`, `9551033`) | Cold `low` executable verifier + same-session Turn-2 repair (`600 s` cap, `paired`) | `HRLCC, DCSM, CWFP, MVCS` (4) | `0.5142 -> 0.5142` (`+0.0000`) | `$6.90` (`1.329x N0`) | **PIVOT** | **Dual failure:** (a) Turn 2 inspected `HRLCC` (`272 s`) and `CWFP` (`108 s`), made no edits, and exited voluntarily with `5–8 min` unused; (b) the cold `low` verifier flagged `DCSM` (`1.0000`, `+$0.74` overhead) and missed `MVCS` (`0.3349`). |

Two controls reinforce this: **`W19-B-Dlite`** (blind cold pairwise judge on `W19-A1` seeds) scored `6/12` (`50.0%`) and **`0/4` on `HRLCC`** (anti-selecting infeasible runs with smoother prose and stronger narrative claims), while **`W20-R2 d_evg`** triggered `0/4` times on failing runs.

**Restraint beats over-engineering under variance:** Single-seed noise on `n=4` is **`~0.07`** (`HRLCC` swung `0.6604` across `N0` seeds: `0.9818` vs `0.3214`). Only **blind paired `T1_snapshot` vs `T2_final` grading** (`W18-C2`, `W20`) prevented Turn-1 noise from falsely promoting zero-lift scaffolds.

### 2.3 PE Workflow Walkthrough (`HRLCC`)

A licensed engineer (1) audits operating bounds, (2) builds a first-principles model, (3) verifies coupled quantitative margins, and (4) compiles consistent deliverables. On `HRLCC`, `N0` scored highly on standalone checks (`mean_p = 0.964–0.982`), yet small modeling discrepancies coincided with hard-gate misses (`H14` unmet at `0.6929`). When `W18-C2-a1` resolved those discrepancies during Turn 1, both `H07` and `H14` cleared (`hard_pass_rate = 1.0`, `mean_objective = 0.993`), reaching **`0.9818` (`+0.289`)** on the unchanged harness. Clearing the cliff demands Turn-1 quantitative verification, not post-hoc self-critique after anchoring.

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

- **Prefix-cache-stable loop (`harness/agent.py`, `model_rules.py`):** Append-only history, canonically sorted schemas/MCP lists, zero `cache_control` keys on Gemini (`90.2%` weighted cache hit on `W18-N0`; `94.8%` in Turn 2), and `xhigh`/`max -> high` clamping.
- **Lazy 144+ MCP pagination (`harness/tools.py`):** Two wrappers (`mcp_list_tools` sorted `offset`/`limit` pages `<30k` chars; `mcp_call_tool`) avoid inlining massive MCP catalogs.
- **Bounded gate & cancel (`harness/gate_bridge.py`):** Read-only async worker runs frozen `pre_exit_gate.py` (`RLIMIT_AS` + ZIP caps, fail-open). On WebSocket `cancel`, `serve.py` / `third_party/ple/taskbridge.py` cancels the active turn and sends `done` (carrying any accumulated partial reply and usage, or a fallback message if cancelled before a reply completes) within the evaluator's `10 s` grace window.

### `W21-0` Kit Conformance & Real-HTTP Wire Audit (`main @ 9551033`)

Audited against `google-research/ple @ 5cf736f` in `plebench-serve` (`Python 3.12.13`, `openai==3.26.1`, `websockets==15.0.1`) at `₹0` (local mock HTTP + `--network none`):
- **Official Kit (`kit validate`/`build`/`check --cancel-test`):** **PASS (`exit 0`)** across Arms **(D)** Default, **(S)** Surgical, and **(B)** All-3 PR-2 ON—`8/8` runnable stages (`submission.yaml`..`cancel`), egress sidecar (`15` allowed, `0` refused), `0` dirty files, `0` lingering containers.
- **6/6 Real-HTTP Gemini Wire Checks PASS:** (1) verbatim multi-turn replay of `extra_content.google.thought_signature` on assistant messages and parallel `tool_calls` (`Turns 1→2→3`, `openai==3.26.1`); (2) `0` forbidden JSON Schema keywords (`$ref`, `oneOf`, `additionalProperties`) or params; (3) byte-identical prefix SHA-256 across Turns 1–3 and `tool_choice="none"` wrap-up (`HARNESS_OVERFLOW_ELISION` byte-identical `<70%` and signature-preserving when active); (4) `144`-tool MCP pagination (`eng_tool_000..143`, `5` active tools); (5) recovery from `429/500/503`, transient empty choices, and malformed tool JSON, fail-closed `length`/`content_filter`, and in the `W21-0` mock cancel test flushed `cancel -> done` with partial `final_message` and `usage` in **`0.002 s`** (`<10 s` grace).

---

## 4. Cross-Model Generalizability *(Criterion 3 — 15/100)*

We compare our two primary frontier candidates—`google-cloud/gemini-4-neon` (`W18-N0`) and `google-cloud/claude-opus-5-5` (`W19-A1`, 2 counterbalanced seeds × 4 tasks = 8 Opus runs)—on identical unmodified `N0` (`--effort high`), alongside our earlier Wave 14 `google-cloud/gemini-4-hydrogen` 10-task reference baseline:

| Model (`google-cloud/*`) | Scope | `DCSM` | `HRLCC` | `CWFP` | `MVCS` | 4-t Mean | 10-t Mean | Stage-2 USD | Cache | Wall |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| **`gemini-4-neon`** (`W18-N0`) | 10-t + 4-t | `1.0000` | `0.6654` | `0.3222` | `0.3392` | **`0.5817`** | **`0.5392`** | **`$5.19`** (`$5.91` 10-t) | `90.2%` | `1,879 s` |
| **`claude-opus-5-5`** (`W19-A1`) | 4-t × 2 seeds | `1.0000` | `0.5393` | `0.3361` | `0.3645` | `0.5600` | `[TBD: W21-2, unmet]` | `$6.14` (`$6.57` CW) | `92.1%` | `1,812 s` |
| `gemini-4-hydrogen` (`W14`) | 10-t ref | `1.0000` | `0.3714` | `0.2444` | `0.3521` | `0.4920` | `0.2823` | `$2.95` eq. | — | — |

Both frontier models fail the **same opaque hard-gate IDs** (`CWFP` `H03`/`H12`/`H17`, `MVCS` `H07`, and `HRLCC` `H07`/`H14`, with a `0.3071` `HRLCC` seed swing), supporting a shared modeling bottleneck rather than a single-provider quirk. On the 4-task mean-score vs. Stage-2 cost plane, `Neon` Pareto-dominates `Opus 5.5` (`+0.0217` mean score, `-15.4%` cost), though `Opus 5.5` ran slightly faster (`1,812 s` vs `1,879 s`) and scored slightly higher on `CWFP` and `MVCS`. **`[TBD: W21-2]`** adds Neon `roof-deck-design` + `frame-extension-method` and full 29-task primary coverage; the second model's remaining coverage toward a full 29-task two-model comparison is currently **unmet** (`Opus 5.5` expansion pending in `W21-2`).

---

## 5. Cost-Performance & Latency Frontier *(Criterion 4 — 20/100)*

| Campaign / Reference | Model + Harness | Scope | Score | USD/Task | Wall | Provenance |
|---|---|---|---:|---:|---:|---|
| **`W18-N0` (Champion, 10-t)** | `gemini-4-neon` + `N0` (`high`) | 10 `checks` | **`0.5392`** | **`$5.91`** | `2,470 s` | Local ACP practice |
| **`W18-N0` (Champion, 4-t)** | `gemini-4-neon` + `N0` (`high`) | 4 core | **`0.5817`** | **`$5.19`** | `1,879 s` | Local ACP multi-seed |
| `W18-B2` / `W18-A-S0` | `gemini-4-neon` + T2 gates | 4 `checks` | `0.4833` / `0.4623` | `$4.63` / `$4.92` | `1,904` / `2,143 s` | Local ACP — **KILL** |
| `W20-R2` (`d_evg`) | `gemini-4-neon` + det. gate | 4 core | `0.5780` | `$6.11` | `2,151 s` | Local ACP — **RETIRE** |
| `W19-A1` (`Opus 5.5`) | `claude-opus-5-5` + `N0` | 4 core (8) | `0.5600` | `$6.14` | `1,812 s` | Local ACP — **KILL** |
| `W19-B-T1D` / `W18-C2` (`fc3`) | `gemini-4-neon` + T1 / warm T2 | 4 core | `0.5538` / `0.4934` | `$6.76` / `$6.82` | `2,928` / `2,668 s` | Local ACP — **KILL** |
| `W20-R4` (`cc_evg`) | `gemini-4-neon` + cold-`low` T2 | 4 core | `0.5142` | `$6.90` | `2,457 s` | Local ACP — **PIVOT** |
| `W19-C-Xhigh` (`xhigh`) | `gemini-4-neon` + `xhigh` | 4 core | `0.5847` | `$10.50` | `3,406 s` | Local ACP — **KILL** |
| *Public Ref (Dec 19, `ple-bench.com`)* | `Neon + hermes` | 29 dev / 85 | *`0.599` / `0.550`* | *`$13.01` / `$16.38`* | *`~71 min`* | *Organizer (not ours)* |
| *Public Ref (Dec 19, `ple-bench.com`)* | `Neon + agy` / `claude-code` | 85 all | *`0.535` / `0.534`* | *`$9.69` / `$9.76`* | *`50 / 49 min`* | *Organizer (not ours)* |

`[TBD: Figure 3 — Score-vs-Cost Pareto Frontier Plot]`

Output tokens drive **`53.3%`** of `W18-N0` cost, uncached input **`32.0%`**, cached input **`14.7%`** (`90.2%` hit). The Turn-1 checklist and `xhigh` cost `+30.2%` and `+102.2%` for score changes of `-0.0279` and `+0.0030`, respectively. The cheaper `W18-B2` also scored lower than its control. On a smaller slice, `N0` cost **`~0.45x`** the organizer's `hermes` dev reference per task.

---

## 6. Provenance, Limitations & Residual-Risk Disclosures

1. **Dev vs. Stage-2 Boundary:** `W18`–`W20` scores ran at `₹0` via our local personal GitHub Copilot CLI ACP driver (`tools/acp/acp_single_session_driver.py`), **not** Stage-2 `serve.py` against Vertex AI. Per organizer ruling ([Kaggle `discussion/757726`](https://www.kaggle.com/competitions/physical-engineerings-last-exam/discussion/757726)), personal subscriptions and alternate models are allowed for dev iteration and Criterion 3 when disclosed. All `checks` runs used `judge = none` (`gemini-4-neon` judged only the falsified `W19-B-Dlite` test).
2. **`artifacts/` Integrity (`W21-0`):** Historical `W18-N0` ACP deliverables were deleted post-grading; we **never** commit ACP outputs as Stage-1 `artifacts/` or forge `manifest.json` `harness.tree`. Our `W21-0` 1-task canary (`DCSM`) passed `kit artifacts` (`exit 0`, `accepted: true`); official final-commit `artifacts/` will be generated natively by `eval/run.py` running `serve.py`.
3. **Pre-Freeze Milestones (by 2027-01-03):**
   - **`[TBD: W21-1 — Live Vertex Canary]`:** Verify live `thought_signature` replay, bare `{"type": "object"}` `mcp_call_tool.arguments` acceptance on a real MCP task, observed implicit cache rate, and `max_output_tokens=32_000` headroom.
   - **`[TBD: W21-2 — Official 29/29 Dev Artifacts & Second-Model Coverage]`:** Run `eval/run.py` on all 29 dev tasks (`12 checks`, `3 checks-judge`, `14 rubric` with `final_message.md`) for our primary model (`gemini-4-neon`), complete the currently unmet remaining second-model coverage (`claude-opus-5-5`) needed for a full 29-task Criterion 3 comparison, pass `kit artifacts` (`<=512 MiB` / `10,000` files), watch Solar `nextcloud_browser` (`google-research/ple#14`), disclose `JUDGE_MODEL`, and freeze the final 40-char commit SHA.

