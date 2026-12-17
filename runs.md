# Evaluation Run Log

All scores are **local ACP practice/screen scores**, not official dev or leaderboard scores. [Stage-2 reference pricing](docs/competition-notes.md#5-sponsored-models-and-fixed-stage-2-prices) is separate from cash spend.

| Date (UTC) | Run ID | Git SHA | Model | Mode / Effort | Task IDs | Judge | Runs | Local Score Type | Mean Score | Ref USD / Task | Cash Spend | Tokens / Cache Hit | Mean s / Task | Decision |
|---|---|---|---|---|---|---|---:|---|---:|---:|---:|---|---:|---|
| 2026-12-17 | `W18-N0` | `295dcae` | `google-cloud/gemini-4-neon` | `control` / `high` | `SDS`, `WDS`, `MVCS`, `D26`, `DCSM`, `DHMR`, `DHMR-O`, `CWFP`, `HRLCC`, `DHDT` | `none` | 10 | practice | 0.5392 | 5.91 | ₹0 | 66,357,285 / 90.2% | 2,470.1 | GO |
| 2026-12-17 | `W18-A-S0` | `295dcae` | `google-cloud/gemini-4-neon` | `ic_w17_e1` / `high` | `SDS`, `WDS`, `D26`, `DCSM` | `none` | 4 | screen | 0.4623 | 4.92 | ₹0 | 21,897,745 / 90.0%-92.6% | 2,143.0 | KILL |
| 2026-12-17 | `W18-B2` | `295dcae` | `google-cloud/gemini-4-neon` | `fc4_v2` / `high` | `SDS`, `WDS`, `MVCS`, `DCSM` | `none` | 4 | screen | 0.4833 | 4.63 | ₹0 | 16,261,746 / 89.2% | 1,904.4 | KILL |
| 2026-12-17 | `W18-C2` | `4aa0795` | `google-cloud/gemini-4-neon` | `fc3` / `high` | `HRLCC`, `DCSM`, `CWFP`, `MVCS` | `none` | 4 | screen | 0.4934 | 6.82 | ₹0 | 34,858,186 / 90.5% | 2,667.8 | KILL |
| 2026-12-17 | `W19-A1` | `4aa0795` | `google-cloud/claude-opus-5-5` | `control` / `high` | `HRLCC`, `DCSM`, `CWFP`, `MVCS` | `none` | 8 | screen | 0.5600 | 6.14 | ₹0 | 63,472,143 / 92.1% | 1,812.0 | KILL |

- `W18-C2`: paired `T1_snapshot` vs `T2_final` offline-graded `FC-3` S0 screen (`+0.0000` paired causal lift across all 4 tasks; Turn-2 cost cap breached on `HRLCC`).
- `W19-A1`: 2-seed × 4-task `claude-opus-5.5` control screen retained as Stage-1 Criterion 3 multi-model evidence (`0.5600` vs `gemini-4-neon` multi-seed `0.5817`, `$6.14` vs `$5.19`/task).
