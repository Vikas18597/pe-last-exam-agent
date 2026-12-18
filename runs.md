# Evaluation Run Log

All results are **local ACP practice/screen results**, not official dev or leaderboard scores. `calib (acc)` is adjudicator accuracy, not task reward. [Stage-2 reference cost](docs/competition-notes.md#5-sponsored-models-and-fixed-stage-2-prices) is in USD and separate from cash spend. Reference cost and mean wall time are per task unless the row says `/call`.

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

- `W18-C2`: paired `T1_snapshot` vs `T2_final` offline-graded `FC-3` S0 screen (`+0.0000` paired causal lift across all 4 tasks).
- `W19-A1`: 2-seed × 4-task `claude-opus-5.5` control screen retained as Stage-1 Criterion 3 multi-model evidence.
- `W19-B-Dlite`: Phase 1 Option D-lite blind cold adjudicator (`12` counterbalanced calls on `W19-A1` snapshots; cost and mean wall time per call). Correct on `6/12` (`50.0%`): `HRLCC 0/4` (`0.0%`, order-consistent anti-selection), `MVCS 2/4`, `CWFP 4/4`. Pure blind LLM Best-of-2 falsified.
- `W19-B-T1D`: Phase 2/3 `T1D` (`+71w` domain-agnostic Turn-1 checklist, `2` seeds × `4` tasks). Compared with four-task `N0` (score `0.5817`, Stage-2 ref `$5.19/task`), score fell by `0.0279`, cost rose `30.2%`, and mean wall time rose `55.8%`. One timeout (`MVCS s2` at `$13.21`), `0/4` `CWFP`/`MVCS` hard-gate breakthroughs, `0` OOMs, `0` holdouts, `0` shingles.
- `W19-C-Forensics`: offline zero-Docker synthesis across `21` historical non-holdout runs (`DCSM` `1.0000` ceiling guardrail; recurring hard-gate cliffs on `CWFP`, `MVCS`, and `HRLCC`), isolating warm-cache self-check confirmation bias, coupled tabular/rollup completeness drift, and harness context/tooling gaps vs upstream reference harnesses.
- `W19-C-Xhigh`: Seed-1 `gemini-4-neon --effort xhigh` circuit-breaker `KILL` (Seed 2 halted). Compared with four-task `N0` (`0.5817`, `$5.1934/task`, `1,879.3 s`), mean score was flat (`0.5847`, `+0.0030`), Stage-2 reference cost rose `+102.2%` (`$10.5009/task`), and mean wall time rose `+81.2%` (`3,405.9 s`). Cleared `0/5` recurring cliff hard gates with `1` 90-minute timeout (`CWFP`); per-task scores `DCSM=1.0000`, `HRLCC=0.6786`, `CWFP=0.3306`, `MVCS=0.3296`; `0` OOMs, `0` holdouts, `0` shingles.
