# Evaluation Run Log

All task-score results below are **local practice/screen results** (local ACP runs unless noted as a packaged `eval/run.py` canary), not official dev or leaderboard scores. The `google-cloud/` IDs identify Stage-2 model references, not the route used for ACP runs. `calib (acc)` is adjudicator accuracy, not task reward; `conformance` is an offline/mock-HTTP evaluator-kit audit (`₹0`), not a PLE task score. [Stage-2 reference cost](docs/competition-notes.md#5-sponsored-models-and-fixed-stage-2-prices) is in USD and separate from cash spend. Reference cost and mean wall time are per task unless the row says `/call` or `/arm`.

| Date (UTC) | Run ID | Git SHA | Model | Mode / Effort | Task IDs | Judge | Runs | Local Score Type | Mean Score | Ref USD | Cash Spend | Tokens / Cache Hit | Mean Wall Time (s) | Decision |
|---|---|---|---|---|---|---|---:|---|---:|---:|---:|---|---:|---|
| 2026-12-17 | `W18-N0` | `295dcae` | `google-cloud/gemini-4-neon` | `control` / `high` | `SDS`, `WDS`, `MVCS`, `D26`, `DCSM`, `DHMR`, `DHMR-O`, `CWFP`, `HRLCC`, `DHDT` | `none` | 10 | practice | 0.5392 | 5.91 | ₹0 | 66,357,285 / 90.2% | 2,470.1 | GO |
| 2026-12-17 | `W18-A-S0` | `295dcae` | `google-cloud/gemini-4-neon` | `ic_w17_e1` / `high` | `SDS`, `WDS`, `D26`, `DCSM` | `none` | 4 | screen | 0.4623 | 4.92 | ₹0 | 21,897,745 / 90.0%-92.6% | 2,143.0 | KILL |
| 2026-12-17 | `W18-B2` | `295dcae` | `google-cloud/gemini-4-neon` | `fc4_v2` / `high` | `SDS`, `WDS`, `MVCS`, `DCSM` | `none` | 4 | screen | 0.4833 | 4.63 | ₹0 | 16,261,746 / 89.2% | 1,904.4 | KILL |
| 2026-12-17 | `W18-C2` | `4aa0795` | `google-cloud/gemini-4-neon` | `fc3` / `high` | `HRLCC`, `DCSM`, `CWFP`, `MVCS` | `none` | 4 | screen | 0.4934 | 6.82 | ₹0 | 34,858,186 / 90.5% | 2,667.8 | KILL |
| 2026-12-17 | `W19-A1` | `4aa0795` | `google-cloud/claude-opus-5-5` | `control` / `high` | `HRLCC`, `DCSM`, `CWFP`, `MVCS` | `none` | 8 | screen | 0.5600 | 6.14 | ₹0 | 63,472,143 / 92.1% | 1,812.0 | KILL |
| 2026-12-18 | `W19-B-Dlite` | `8a37260` | `google-cloud/gemini-4-neon` | `dlite_judge` / `high` | `HRLCC`, `MVCS`, `CWFP` | `gemini-4-neon` | 12 | calib (acc) | 0.5000 | $0.64/call | ₹0 | 2,639,130 / 72.2% | 379.1 s/call | FAIL |
| 2026-12-18 | `W19-B-T1D` | `8a37260` | `google-cloud/gemini-4-neon` | `t1d` / `high` | `HRLCC`, `DCSM`, `CWFP`, `MVCS` | `none` | 8 | screen | 0.5538 | 6.7613 | ₹0 | 61,780,455 / 87.4% | 2,927.5 | KILL |
| 2026-12-18 | `W19-C-Xhigh` | `48dedc7` | `google-cloud/gemini-4-neon` | `control` / `xhigh` | `HRLCC`, `DCSM`, `CWFP`, `MVCS` | `none` | 4 | screen | 0.5847 | 10.5009 | ₹0 | 40,898,063 / 87.8% | 3,405.9 | KILL |
| 2026-12-20 | `W20-R1-Smoke` | `912c358` | `google-cloud/gemini-4-neon` | `cc_evg (ver=high, 300s)` / `high` | `DCSM` | `none` | 1 | smoke | 1.0000 | 1.7340 | ₹0 | 1,281,620 / 89.6% (T1) | 586.3 | HALT (PR-6) |
| 2026-12-20 | `W20-R2-DEVG` | `954dc18` | `google-cloud/gemini-4-neon` | `d_evg` / `high` | `DCSM`, `HRLCC`, `CWFP`, `MVCS` | `none` | 4 | screen | 0.5780 | 6.1058 | ₹0 | 28,013,116 / 79.2%-93.9% | 2,151.0 | RETIRE |
| 2026-12-20 | `W20-R2-CCEVG` | `954dc18` | `google-cloud/gemini-4-neon` | `cc_evg (ver=low, 300s)` / `high` | `DCSM`, `HRLCC`, `CWFP`, `MVCS` | `none` | 4 | screen | 0.5214 | 6.6486 | ₹0 | 27,633,669 / 88.7%-92.8% (T1) | 2,204.3 | HOLD (PR-7) |
| 2026-12-21 | `W20-R3-CCEVG` | `d75ee99` | `google-cloud/gemini-4-neon` | `cc_evg (ver=low, 300s)` / `high` | `DCSM`, `HRLCC` *(Pair 1; Pair 2 halted)* | `none` | 2 | screen | 0.6643 | 3.9189 | ₹0 | 9,387,371 / 96.6% (HRLCC T2) | 1,661.9 | HOLD (PR-8) |
| 2026-12-21 | `W20-R4-CCEVG` | `9551033` | `google-cloud/gemini-4-neon` | `cc_evg (ver=low, 600s T2)` / `high` | `DCSM`, `HRLCC`, `CWFP`, `MVCS` | `none` | 4 | screen | 0.5142 | 6.9018 | ₹0 | 32,362,070 / 90.7% T1, 94.8% T2 | 2,457.4 | PIVOT |
| 2026-12-21 | `W21-0-KitAudit` | `9551033` | `google-cloud/gemini-4-neon` *(mock HTTP)* | `kit check --cancel-test` (Arms D/S/B) + 6 wire checks | `smoke`, `mcp`, `cancel`, `DCSM` *(canary)* | `none` | 3 | conformance | — | 0.00 | ₹0 | mock (0 live) | 65.3 s/arm | PASS |
| 2026-12-21 | `W21-1` | `7712cca` | `google-cloud/gemini-4-neon` | `eval/run.py` *(capped live canary)* / `high` | `data-center-site-model` (`DCSM`) | `none` | 1 | practice (canary) | 1.0000 | 3.87 | $4.52 metered (~$3.87 est.) | 1,120,713 / 22.4% | 4,234.0 | CAPPED |
| 2026-12-22 | `W21-8` | `a0bd69c` | `google-cloud/gemini-4-neon` *(mock HTTP)* | `kit check --cancel-test` / `high` | `smoke`, `mcp`, `cancel` | `none` | 1 | conformance | — | 0.00 | ₹0 | mock (0 live) | — | PASS |
| 2026-12-22 | `W21-7-T1D` | `4aa0795` | `google-cloud/claude-opus-5-5` | `t1d` / `high` | `HRLCC`, `DCSM`, `CWFP`, `MVCS` | `none` | 8 | screen | 0.5965 | 6.5286 | ₹0 | 68,400,341 / 94.9% | 1,890.4 | NO DETECTABLE GAIN |
| 2026-12-22 | `W21-7-N0` | `4aa0795` | `google-cloud/claude-opus-5-5` | `control` / `high` | `HRLCC`, `DCSM`, `CWFP`, `MVCS` | `none` | 4 | screen (control) | 0.6735 | 6.0731 | ₹0 | 33,592,410 / 95.4% | 1,745.0 | BASELINE |

- `W18-C2`: paired `T1_snapshot` vs `T2_final` offline-graded `FC-3` S0 screen (`+0.0000` paired causal lift across all 4 tasks).
- `W19-A1`: Local Copilot CLI ACP screen using `claude-opus-5.5` with the same frozen `N0` control as `W18-N0` (2 seeds × 4 tasks), not a packaged Stage-2 or Vertex run. Retained as Stage-1 Criterion 3 multi-model evidence.
- `W19-B-Dlite`: Phase 1 Option D-lite blind cold adjudicator (`12` counterbalanced calls on `W19-A1` snapshots; cost and mean wall time per call). Correct on `6/12` (`50.0%`): `HRLCC 0/4` (`0.0%`, order-consistent anti-selection), `MVCS 2/4`, `CWFP 4/4`. Pure blind LLM Best-of-2 falsified.
- `W19-B-T1D`: Phase 2/3 `T1D` (`+71w` domain-agnostic Turn-1 checklist, `2` seeds × `4` tasks). Compared with four-task `N0` (score `0.5817`, Stage-2 ref `$5.19/task`), score fell by `0.0279`, cost rose `30.2%`, and mean wall time rose `55.8%`. One timeout (`MVCS s2` at `$13.21`), `0/4` `CWFP`/`MVCS` hard-gate breakthroughs, `0` OOMs, `0` holdouts, `0` shingles.
- `W19-C-Forensics`: offline zero-Docker synthesis across `21` historical non-holdout runs (`DCSM` `1.0000` ceiling guardrail; recurring hard-gate cliffs on `CWFP`, `MVCS`, and `HRLCC`), isolating warm-cache self-check confirmation bias, coupled tabular/rollup completeness drift, and harness context/tooling gaps vs upstream reference harnesses.
- `W19-C-Xhigh`: Seed-1 `gemini-4-neon --effort xhigh` circuit-breaker `KILL` (Seed 2 halted). Against historical multi-seed four-task `N0` (`0.5817`, `$5.1934/task`, `1,879.3 s`), Seed 1 scored `0.5847` (`+0.0030` unpaired), with `+102.2%` Stage-2 reference cost (`$10.5009/task`) and `+81.2%` mean wall time (`3,405.9 s`). Cleared none of the recurring cliff gates and incurred one 90-minute timeout (`CWFP`); per-task scores `DCSM=1.0000`, `HRLCC=0.6786`, `CWFP=0.3306`, `MVCS=0.3296`; `0` OOMs, `0` holdouts, `0` shingles.
- `W20` (`PR-4`..`PR-8`, Local Eval Run-1..Run-4, `ple-practice` DinD `c=2`, `₹0`):
  - `PR-4` (`631db47`): Introduced the shared default-off `cc_evg` verifier and driver plumbing (unit-tested only; no scored evaluation run).
  - `W20-R1-Smoke` (`912c358`, `PR-5`): Step-0 `DCSM` smoke proved `N0` Turn-1 parity (`1.0000`, `CHK-6=0.0`), atomic `--export-t1-archive`, and PR-3 byte-exact SHA-256 rollback, but halted Phase 1 when the cold verifier (`--effort high`, `300 s` cap) timed out (`INCONCLUSIVE`), exposing three driver/pricing bugs fixed in **PR-6** (`954dc18`).
  - `W20-R2-DEVG` & `W20-R2-CCEVG` (`954dc18`, `PR-6`): `d_evg` triggered on `0/4` runs overall, detected none of the observed failures on `HRLCC`/`CWFP`/`MVCS`, and was **retired** (`+0.0000` paired gain). `cc_evg` (`verifier=low`, `0/4` `INCONCLUSIVE`, `$0.1866/task` verifier cost) triggered `3/4` repairs, but Copilot CLI's resetting `turnId="0"` caused `3/3` premature `turn_attribution_unverified` rollbacks before `cc_evg_after` ran — fixed in **PR-7** (`d75ee99`).
  - `W20-R3-CCEVG` (`d75ee99`, `PR-7`): Passed Step-0A planted-defect `DCSM` repair (`0.4120 -> 1.0000 -> 1.0000`, `+0.5880`, accepted, `$1.0042`) and Step-0B clean `DCSM` guardrail (`1.0000 -> 1.0000`, `$2.5739`) with `0` `turn_attribution_unverified`. Phase 1 Pair 1 (`DCSM=1.0000` skipped; `HRLCC=0.3286 -> 0.3286` cancelled at `300.05 s` without edits) halted Pair 2 on a cancelled-Turn-2 `CHK-2` attribution bug. **PR-8** (`9551033`) fixed cancelled-frame `CHK-2` by requiring attributable route evidence and failing closed on ambiguity. Separately, it added [`--turn2-sub-deadline-cap-s`](tools/acp/README.md#default-off-turn-2-posture), set to `600 s` for Run-4, and `before_reason`/`after_reason` receipt logging.
  - `W20-R4-CCEVG` (`9551033`, `PR-8`): 100% instrumentation-clean 4-task Seed-1 paired `cc_evg` screen (`4/4` `CHK-2=True`, `11/11` `test.sh` grades `CHK-6 == 0.0`, `7/7` exported archives SHA-256 verified, `0` `INCONCLUSIVE`, `0` `turn_attribution_unverified`, `0` timeouts/OOMs/leaks, peak DinD RAM `1.4522 GiB`). Per-task `T1 -> T2_cand -> T2_final`: `DCSM 1.0000 -> 1.0000 -> 1.0000` (cold-verifier false positive, edited without gain, `+$0.7362` overhead), `HRLCC 0.3857 -> 0.3857 -> 0.3857` (`272.3 s`, no edits, rolled back), `CWFP 0.3361 -> 0.3361 -> 0.3361` (`108.1 s`, no edits, rolled back), `MVCS 0.3349 -> null -> 0.3349` (cold-verifier false negative, T2 skipped). Mean `0.5142 -> 0.5142` (`+0.0000` paired gain) at `$6.9018/task` (`1.329x` four-task `N0` `$5.1934/task`). Triggered pre-locked `PIVOT-1` and `PIVOT-3`: **decisive `PIVOT` retiring same-session Turn-2 `cc_evg` and cold-`low` verifiers**.
- `W21-0-KitAudit` (`9551033`, `ple @ 5cf736f`, `Python 3.12.13` / `openai==3.26.1` / `websockets==15.0.1`, `₹0` local mock HTTP + `--network none`): `kit validate`, `kit build`, and `kit check --cancel-test` **PASS (`exit 0`)** across all 3 arms — **(D)** Production Default, **(S)** Surgical Only, **(B)** All-3 PR-2 ON — across `8/8` runnable stages (`15` allowed, `0` refused egress connections, `0` dirty files, `0` lingering containers). **6/6 Real-HTTP Gemini Wire Checks PASS:** (1) verbatim `extra_content.google.thought_signature` replay on assistant messages and parallel `tool_calls` (Turns 1–3, `openai==3.26.1`); (2) schema sanitization; (3) `reasoning_effort="high"` with no `cache_control`; (4) `xhigh`/`max` clamped to `high`; (5) fault recovery (`429/500/503`, empty choices, malformed tool JSON); (6) WebSocket cancel: the mock audit observed `cancel -> done` in `0.002 s`, with partial `final_message` in `done` and usage reported separately. The audit also observed byte-stable prefixes, `tool_choice="none"` wrap-up, signature-preserving overflow elision, 144-tool MCP pagination, and fail-closed `length`/`content_filter`. `artifacts/` 1-task canary (`DCSM`) passed `kit artifacts` (`exit 0`, `accepted: true`) both layout-only and with kit-format `manifest.json`; provenance audit confirmed historical `W18-N0` ACP deliverables were deleted post-run and established the strict rule that official final-commit `artifacts/` must be produced by `uv run python eval/run.py ../pe-last-exam-agent` running packaged `serve.py` (never forging `manifest.json` on Copilot ACP outputs).
- `W21-1` (`7712cca`, packaged `eval/run.py` live paid canary on `data-center-site-model` / `DCSM`, `google-cloud/gemini-4-neon`, `REASONING_EFFORT=high`, judge `none`): **CAPPED** at the `$4.50` host metering relay cutoff (`$4.52` metered conservative; `~$3.87` estimated actual, a separate figure). Input-token cache hit rate `22.45%` (`229,884` of `1,024,019` input tokens). Scored a **local practice score of `1.000`** (not an official dev or leaderboard score), with a **nonzero harness exit** (turn 16 local HTTP `402` from the relay), `15` turns (`15` HTTP `200` `tool_calls` turns, **zero `stop` turns**), `1,024,019` input (`229,884` cached) and `96,694` output tokens, `4,234 s` Harbor wall time (`4,395 s` total `eval/run.py`), and `18` allowed / `0` refused egress connections. `kit artifacts` was **accepted** (`exit 0`, `accepted: true`, `harness=same`, `dev_set=same`, `edited=[]`). Two upstream HTTP `503` responses (`202 s` and `183 s`) were silently retried inside `openai.AsyncOpenAI` without logging `transient model error`, motivating the W21-2 single-owner deadline-aware retry fix. Canary artifacts were not committed.
- `W21-8` (`a0bd69c`, `ple @ 40357c967e22240509792623c54ffd4a61e044d3`, `₹0` scripted local fake model): `kit validate` **PASS** and `kit check --cancel-test` **PASS (`exit 0`)** on `submission.yaml`, files, build, model, listen, smoke, MCP and cancel. Its one warning is that there is no `artifacts/` folder yet. `kit artifacts` therefore refused the commit (`exit 1`, `0` of `29` dev tasks), as expected before the dev pass. All `8` harness requests were non-streamed and sent `reasoning_effort="high"`, so the new gateway default (`xhigh` for Neon) does not apply to us. The vendored `protocol.py`, `taskbridge.py` and `LICENSE` are byte-identical to the new pin. The only local kit change was a package-mirror setting in the builder image, needed on this network.

## W21-1a v2 live wire-format handshake

Paid live API handshake with Gemini 4 Neon at Google's OpenAI-compatible
`/v1beta/openai/chat/completions` endpoint. Synthetic inputs only, zero
Docker, and no scored or official evaluation. Confirmed spend was
**$0.0118** (worst-case estimate **$0.0421**).

Probe P1 used the production wrap-up shape: verbatim assistant message,
tool result, and trailing user `WRAP_UP_NOTE`, with `wrap_up=True`,
`tool_choice="none"`, and tools retained. It returned HTTP 200 in 36.10 s
with `finish_reason="stop"` and zero tool calls. P2 was skipped.
See [Gemini usage accounting](docs/competition-notes.md#gemini-usage-accounting)
for the token counter discrepancy and how the harness handles it.

## W21-7: T1D on Opus 5.5

`T1D` is the 71-word Turn-1 checklist that did not help Gemini 4 Neon on Dec 18 (`W19-B-T1D`). This four-task practice screen used the same prompt on `claude-opus-5.5` in Copilot's loop. Neon was not re-run.

**Result: no detectable gain.**

Rules fixed before the runs. The baseline is the mean of a task's three `N0` runs.

- **Helps Opus:** the four-task mean gain is at least `0.07`, and at least two tasks beat their baseline in both seeds.
- **Cannot tell:** fewer than six valid `T1D` runs, a wrong served model, or changed settings.
- **No detectable gain:** anything else.

Check **Cannot tell** first, regardless of gain. Control drift is reported separately and does not void the result.

| Task | `N0` (Dec 17, Dec 17, Dec 22) | Baseline | `T1D` seeds 1, 2 | `T1D` mean | Gain | Beats baseline in both seeds |
|---|---|---:|---|---:|---:|---|
| `DCSM` | 1.000000, 1.000000, 1.000000 | 1.000000 | 1.000000, 1.000000 | 1.000000 | +0.000000 | no |
| `HRLCC` | 0.385714, 0.692857, 0.997139 | 0.691903 | 0.692857, 0.692857 | 0.692857 | +0.000954 | yes |
| `CWFP` | 0.344444, 0.327778, 0.338889 | 0.337037 | 0.341667, 0.327778 | 0.334723 | -0.002314 | no |
| `MVCS` | 0.371800, 0.357196, 0.358105 | 0.362367 | 0.358636, 0.358105 | 0.358371 | -0.003996 | no |
| **Mean** | | **0.597827** | | **0.596488** | **-0.001339** | **1 of 4** |

Every new run, in schedule order. All 12 are valid: each was served only by `claude-opus-5.5` and recorded Copilot CLI `1.0.128`, `high` effort, and the memory cap on. No run was flagged for a wrong model or changed settings. There were no timeouts, retries or out-of-memory stops.

| Pair | Task | Prompt | Seed | Score | Credits | Ref USD | Solver time (s) | Valid |
|---:|---|---|---:|---:|---:|---:|---:|---|
| 1 | `HRLCC` | `T1D` | 1 | 0.692857 | 782.3 | 7.2919 | 1,623.7 | yes |
| 1 | `DCSM` | `N0` | 3 | 1.000000 | 193.6 | 1.8256 | 583.1 | yes |
| 2 | `CWFP` | `T1D` | 1 | 0.341667 | 715.9 | 6.8202 | 2,797.0 | yes |
| 2 | `MVCS` | `N0` | 3 | 0.358105 | 877.5 | 8.2584 | 2,038.2 | yes |
| 3 | `HRLCC` | `N0` | 3 | 0.997139 | 721.7 | 6.7137 | 2,058.4 | yes |
| 3 | `DCSM` | `T1D` | 1 | 1.000000 | 190.7 | 1.8046 | 572.1 | yes |
| 4 | `CWFP` | `N0` | 3 | 0.338889 | 789.6 | 7.4947 | 2,300.4 | yes |
| 4 | `MVCS` | `T1D` | 1 | 0.358636 | 1,194.4 | 10.5871 | 2,386.4 | yes |
| 5 | `MVCS` | `T1D` | 2 | 0.358105 | 946.4 | 8.9579 | 2,319.5 | yes |
| 5 | `CWFP` | `T1D` | 2 | 0.327778 | 780.6 | 6.7794 | 2,881.2 | yes |
| 6 | `DCSM` | `T1D` | 2 | 1.000000 | 223.4 | 2.1546 | 829.8 | yes |
| 6 | `HRLCC` | `T1D` | 2 | 0.692857 | 841.0 | 7.8333 | 1,713.9 | yes |

- **Cost and time:** against the three-run baseline, reference cost rose `6.7%` (`$6.12` to `$6.53` per task) and solver time rose `5.6%` (`1,790 s` to `1,890 s`).
- **Cache:** the combined `N0` cache hit rate is `94.8%` by input tokens (90,338,019 cached of 95,288,090 input tokens); the older `W19-A1` row's `92.1%` averages per-run rates, while that cohort's token-weighted rate is `94.5%`.
- **Control drift:** the new `N0` mean is `0.6735` against `0.5600` on Dec 17. Nearly all of it is one `HRLCC` run. Against the Dec 17 controls alone the gain is `+0.0365`, still under `0.07`.
- **Credits:** `8,259.3` included Copilot credits with the smoke call, from each session's own usage. The cap was `12,000`. The shared account counter showed a smaller drop (`5,785`) just after the last run; we have not proved why.
- **Settings judgment:** the fixed rules name a missing memory cap and a different CLI version as changed settings. They do not name rebuilt task images or uneven pair starts. Before any scores, we recorded that three task images had been rebuilt as a possible source of control drift. Pair 2 began 75 s apart because the laptop was low on memory, so we judged that gap after it happened. We counted neither difference as a settings change. Counting either one would make the outcome **Cannot tell**. The late start did not meet [the general paired-launch rule](docs/experiment-architecture.md#1-threat-model-and-isolation-guarantees); this verdict applies only to the W21-7 practice screen.
- **After-the-fact checks:** leaving out both pair 2 runs gives `-0.0036` with seven valid `T1D` runs and two remaining `MVCS` controls. Using only the Dec 22 controls from the same session as `T1D` gives `-0.0770`. Neither check replaces the fixed baseline.
