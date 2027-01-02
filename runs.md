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
| 2026-12-21 | `W21-2a` | `9551033` | `google-cloud/gemini-4-neon` | `control` / `high` | `roof-deck-design` (`RDD`), `frame-extension-method` (`FEM`) *(holdouts, baseline only)* | `none` | 2 | practice | 0.5475 | 4.5096 | ₹0 | 9,968,387 / 91.6% | 1,857.7 | BASELINE |
| 2026-12-21 | `W21-1` | `7712cca` | `google-cloud/gemini-4-neon` | `eval/run.py` *(capped live canary)* / `high` | `data-center-site-model` (`DCSM`) | `none` | 1 | practice (canary) | 1.0000 | 3.87 | $4.52 metered (~$3.87 est.) | 1,120,713 / 22.4% | 4,234.0 | CAPPED |
| 2026-12-22 | `W21-8` | `a0bd69c` | `google-cloud/gemini-4-neon` *(mock HTTP)* | `kit check --cancel-test` / `high` | `smoke`, `mcp`, `cancel` | `none` | 1 | conformance | — | 0.00 | ₹0 | mock (0 live) | — | PASS |
| 2026-12-22 | `W21-7-T1D` | `4aa0795` | `google-cloud/claude-opus-5-5` | `t1d` / `high` | `HRLCC`, `DCSM`, `CWFP`, `MVCS` | `none` | 8 | screen | 0.5965 | 6.5286 | ₹0 | 68,400,341 / 94.9% | 1,890.4 | NO DETECTABLE GAIN |
| 2026-12-22 | `W21-7-N0` | `4aa0795` | `google-cloud/claude-opus-5-5` | `control` / `high` | `HRLCC`, `DCSM`, `CWFP`, `MVCS` | `none` | 4 | screen (control) | 0.6735 | 6.0731 | ₹0 | 33,592,410 / 95.4% | 1,745.0 | BASELINE |
| 2026-12-31 | `VM-1` | `dcfbd73` | `openai-compatible/claude-opus-5.5` | `eval/run.py` *(first VM run)*, `revision-check` prompt / `high` | `SDS` | `none` | 1 | practice | 0.3059 | — | ₹0 (650 included credits) | 11,702,025 / 97.4% | 1,915.8 | WORKS |
| 2026-12-31 | `R1-lost` | `ccb2aa3` | `openai-compatible/claude-opus-5.5` | `eval/run.py`, prompt comparison / `high` | `SDS`, `WDS`, `D26` | `none` | 6 | practice | not measured | — | ₹0 | 0 | — | LOST (model never reached) |
| 2026-12-31 | `R1-A1` | `c2bc882` | `openai-compatible/claude-opus-5.5` | `eval/run.py`, 4 prompts, 2 at once / `high` | `SDS`, `WDS`, `D26` | `none` | 12 | practice | 0.2979 | — | ₹0 (9,494 included credits) | 190,990,461 / 97.6% | 2,094.0 | COMPARISON |
| 2026-12-31 | `R1-A2` | `acf005b` | `openai-compatible/claude-opus-5.5` | `eval/run.py`, 4 prompts, 12 at once / `high` | `SDS`, `WDS`, `D26` | `none` | 12 | practice | 0.2984 | — | ₹0 (9,394 included credits) | 194,415,002 / 97.4% | 2,289.0 | COMPARISON |
| 2026-12-31 | `R1-REV` | `acf005b` | `openai-compatible/claude-opus-5.5` | `eval/run.py`, `revision_check`, 2 tries, 12 at once / `high` | `SDS`, `WDS`, `D26`, `MVCS`, `CWFP`, `HRLCC` | `none` | 12 | practice | 0.3655 | — | ₹0 (9,823 included credits) | 192,524,230 / 97.2% | 2,137.5 | NO CLEAR GAIN |
| 2026-12-31 | `R1-B` | `acf005b` | `openai-compatible/claude-opus-5.5` | `eval/run.py`, `current` and `step_by_step`, 2 tries, 12 at once / `high` | `MVCS`, `CWFP`, `HRLCC` | `none` | 12 | practice | 0.4198 | — | ₹0 (8,861 included credits) | 166,861,610 / 97.5% | 1,849.0 | NO CLEAR WINNER |
| 2026-12-31 | `R2-lost` | `acf005b` | `openai-compatible/claude-opus-5.5` | `eval/run.py`, `fix_1`, `fix_2`, `current`, stopped by order / `high` | `SDS`, `WDS`, `D26`, `MVCS`, `CWFP`, `HRLCC` | `none` | 12 | practice | not measured | — | ₹0 (4,383 included credits) | 60,043,144 / 95.3% | — | STOPPED (not counted) |
| 2026-12-31 | `R2-1Q` | `acf005b` | `openai-compatible/claude-opus-5.5` | `eval/run.py`, `fix_3`, `fix_1`, `fix_2` / `high` | `SDS`, `WDS`, `D26`, `MVCS`, `CWFP`, `HRLCC` | `none` | 18 | practice | 0.3725 | — | ₹0 (15,893 included credits) | 300,867,518 / 96.6% | 2,391.5 | COMPARISON |
| 2026-12-31 | `R2-2` | `acf005b` | `openai-compatible/claude-opus-5.5` | `eval/run.py`, `fix_2`, `fix_1`, 12 at once / `high` | `SDS`, `WDS`, `D26`, `MVCS`, `CWFP`, `HRLCC` | `none` | 12 | practice | 0.3333 | — | ₹0 (9,815 included credits) | 204,729,230 / 97.6% | 2,036.5 | COMPARISON |
| 2026-12-31 | `R2-2B` | `acf005b` | `openai-compatible/claude-opus-5.5` | `eval/run.py`, `fix_3` / `high` | `SDS`, `WDS`, `D26`, `MVCS`, `CWFP`, `HRLCC` | `none` | 6 | practice | 0.3297 | — | ₹0 (4,969 included credits) | 99,295,844 / 97.3% | 2,116.0 | COMPARISON |
| 2026-12-31 | `R2-S1` | `acf005b` | `openai-compatible/claude-opus-5.5` | `eval/run.py`, `fix_1`, tries 3-4, 36 at once / `high` | `SDS`, `WDS`, `D26`, `MVCS`, `CWFP`, `HRLCC` | `none` | 12 | practice | 0.3592 | — | ₹0 (10,160 included credits) | 203,559,856 / 97.4% | 2,790.5 | COMPARISON |
| 2026-12-31 | `R2-S2` | `acf005b` | `openai-compatible/claude-opus-5.5` | `eval/run.py`, `fix_2`, tries 3-4, 36 at once / `high` | `SDS`, `WDS`, `D26`, `MVCS`, `CWFP`, `HRLCC` | `none` | 12 | practice | 0.4142 | — | ₹0 (11,395 included credits) | 196,770,067 / 95.8% | 3,005.0 | COMPARISON |
| 2026-12-31 | `R2-S3` | `acf005b` | `openai-compatible/claude-opus-5.5` | `eval/run.py`, `fix_3`, tries 3-4, 36 at once / `high` | `SDS`, `WDS`, `D26`, `MVCS`, `CWFP`, `HRLCC` | `none` | 12 | practice | 0.3570 | — | ₹0 (10,040 included credits) | 202,325,150 / 97.4% | 2,427.5 | COMPARISON |
| 2027-01-01 | `R3-4` | `acf005b` | `openai-compatible/claude-opus-5.5` | `eval/run.py`, `fix_4` / `high` | `SDS`, `WDS`, `D26`, `MVCS`, `CWFP`, `HRLCC` | `none` | 12 | practice | 0.3783 | — | ₹0 (10,763 included credits) | 210,900,712 / 97.0% | 2,334.0 | COMPARISON |
| 2027-01-01 | `R3-5` | `acf005b` | `openai-compatible/claude-opus-5.5` | `eval/run.py`, `fix_5` / `high` | `SDS`, `WDS`, `D26`, `MVCS`, `CWFP`, `HRLCC` | `none` | 12 | practice | 0.3548 | — | ₹0 (10,004 included credits) | 196,112,928 / 97.3% | 2,141.0 | COMPARISON |
| 2027-01-01 | `R3-6` | `acf005b` | `openai-compatible/claude-opus-5.5` | `eval/run.py`, `fix_6` / `high` | `SDS`, `WDS`, `D26`, `MVCS`, `CWFP`, `HRLCC` | `none` | 12 | practice | 0.3724 | — | ₹0 (10,992 included credits) | 233,108,900 / 97.7% | 2,699.0 | COMPARISON |
| 2027-01-01 | `R3-C` | `acf005b` | `openai-compatible/claude-opus-5.5` | `eval/run.py`, `current`, tries 3-4 / `high` | `SDS`, `WDS`, `D26`, `MVCS`, `CWFP`, `HRLCC` | `none` | 12 | practice | 0.3393 | — | ₹0 (10,474 included credits) | 193,737,317 / 96.5% | 2,540.5 | COMPARISON |
| 2027-01-01 | `R3-O56` | `acf005b` | `openai-compatible/claude-opus-5.6` | `eval/run.py`, `current`, graded by Opus 5.6 / `high` | `SDS`, `WDS`, `D26` | `none` | 6 | practice | 0.4106 | — | ₹0 (4,709 included credits) | 54,125,863 / 90.9% | 3,584.0 | MODEL TEST |
| 2027-01-01 | `R4-7` | `acf005b` | `openai-compatible/claude-opus-5.5` | `eval/run.py`, `fix_7`, 36 at once / `high` | `SDS`, `WDS`, `D26`, `MVCS`, `CWFP`, `HRLCC` | `none` | 12 | practice | 0.3550 | — | ₹0 (10,542 included credits) | 247,388,275 / 98.3% | 2,738.5 | COMPARISON |
| 2027-01-01 | `R4-8` | `acf005b` | `openai-compatible/claude-opus-5.5` | `eval/run.py`, `fix_8`, 36 at once / `high` | `SDS`, `WDS`, `D26`, `MVCS`, `CWFP`, `HRLCC` | `none` | 12 | practice | 0.3383 | — | ₹0 (12,984 included credits) | 263,065,208 / 97.1% | 3,086.0 | COMPARISON |
| 2027-01-01 | `R4-9` | `acf005b` | `openai-compatible/claude-opus-5.5` | `eval/run.py`, `fix_9`, 36 at once / `high` | `SDS`, `WDS`, `D26`, `MVCS`, `CWFP`, `HRLCC` | `none` | 12 | practice | 0.3591 | — | ₹0 (11,305 included credits) | 240,239,305 / 97.7% | 2,741.0 | COMPARISON |
| 2027-01-01 | `R4-C` | `acf005b` | `openai-compatible/claude-opus-5.5` | `eval/run.py`, `current`, tries 5-6 / `high` | `SDS`, `WDS`, `D26`, `MVCS`, `CWFP`, `HRLCC` | `none` | 12 | practice | 0.3931 | — | ₹0 (10,063 included credits) | 216,454,669 / 97.8% | 1,900.0 | COMPARISON |
| 2027-01-01 | `R5-10` | `acf005b` | `openai-compatible/claude-opus-5.5` | `eval/run.py`, `fix_10`, 36 at once / `high` | `SDS`, `WDS`, `D26`, `MVCS`, `CWFP`, `HRLCC` | `none` | 12 | practice | 0.3319 | — | ₹0 (11,081 included credits) | 207,581,377 / 96.8% | 2,754.5 | COMPARISON |
| 2027-01-01 | `R5-11` | `acf005b` | `openai-compatible/claude-opus-5.5` | `eval/run.py`, `fix_11`, 36 at once / `high` | `SDS`, `WDS`, `D26`, `MVCS`, `CWFP`, `HRLCC` | `none` | 12 | practice | 0.3452 | — | ₹0 (10,111 included credits) | 208,474,833 / 97.6% | 2,116.0 | COMPARISON |
| 2027-01-01 | `R5-12` | `acf005b` | `openai-compatible/claude-opus-5.5` | `eval/run.py`, `fix_12`, 36 at once / `high` | `SDS`, `WDS`, `D26`, `MVCS`, `CWFP`, `HRLCC` | `none` | 12 | practice | 0.3255 | — | ₹0 (10,822 included credits) | 227,507,742 / 97.7% | 2,653.5 | COMPARISON |
| 2027-01-01 | `R6-13` | `acf005b` | `openai-compatible/claude-opus-5.5` | `eval/run.py`, `fix_13`, 36 at once / `high` | `SDS`, `WDS`, `D26`, `MVCS`, `CWFP`, `HRLCC` | `none` | 12 | practice | 0.1785 | — | ₹0 (25,142 included credits) | 95,321,077 / 95.2% | 2,350.5 | COMPARISON |
| 2027-01-01 | `R6-14` | `acf005b` | `openai-compatible/claude-opus-5.5` | `eval/run.py`, `fix_14`, 36 at once / `high` | `SDS`, `WDS`, `D26`, `MVCS`, `CWFP`, `HRLCC` | `none` | 12 | practice | 0.3604 | — | ₹0 (11,587 included credits) | 230,458,918 / 97.2% | 2,710.0 | COMPARISON |
| 2027-01-01 | `R6-15` | `acf005b` | `openai-compatible/claude-opus-5.5` | `eval/run.py`, `fix_15`, 36 at once / `high` | `SDS`, `WDS`, `D26`, `MVCS`, `CWFP`, `HRLCC` | `none` | 12 | practice | 0.3212 | — | ₹0 (19,594 included credits) | 239,347,332 / 97.0% | 3,665.0 | COMPARISON |
| 2027-01-01 | `R7-C` | `acf005b` | `openai-compatible/claude-sonnet-5.6` | `eval/run.py`, `current`, 6 tries / `high` | `SDS`, `WDS`, `D26`, `MVCS` | `none` | 24 | practice | 0.3107 | — | ₹0 (18,508 included credits) | 463,314,172 / 92.0% | 4,214.2 | COMPARISON |
| 2027-01-01 | `R7-reg` | `acf005b` | `openai-compatible/claude-sonnet-5.6` | `eval/run.py`, `r7_register`, 36 at once / `high` | `SDS`, `WDS`, `D26`, `MVCS` | `none` | 4 | practice | 0.2861 | — | ₹0 (shared 7,235 included credits with R7-rep and R7-int) | 196,346,962 / 94.1% (shared) | 3,550.5 | COMPARISON |
| 2027-01-01 | `R7-rep` | `acf005b` | `openai-compatible/claude-sonnet-5.6` | `eval/run.py`, `r7_reproduce`, 36 at once / `high` | `SDS`, `WDS`, `D26`, `MVCS` | `none` | 4 | practice | 0.2765 | — | ₹0 (shared, see R7-reg) | shared, see R7-reg | 4,741.5 | COMPARISON |
| 2027-01-01 | `R7-int` | `acf005b` | `openai-compatible/claude-sonnet-5.6` | `eval/run.py`, `r7_integrity`, 36 at once / `high` | `SDS`, `WDS`, `D26`, `MVCS` | `none` | 4 | practice | 0.3225 | — | ₹0 (shared, see R7-reg) | shared, see R7-reg | 4,029.0 | COMPARISON |
| 2027-01-02 | `R8-reg` | `acf005b` | `openai-compatible/claude-sonnet-5.6` | `eval/run.py`, `r7_register`, 3 more tries / `high` | `SDS`, `WDS`, `D26`, `MVCS` | `none` | 12 | practice | 0.2851 | — | ₹0 (7,590 included credits) | 210,596,405 / 93.3% | 4,367.0 | COMPARISON |
| 2027-01-02 | `R8-a` | `acf005b` | `openai-compatible/claude-sonnet-5.6` | `eval/run.py`, `r8_a`, 24 at once / `high` | `SDS`, `WDS`, `D26`, `MVCS` | `none` | 4 | practice | 0.3109 | — | ₹0 (shared 7,880 included credits with R8-b and R8-c) | 189,096,516 / 91.3% (shared) | 4,662.0 | COMPARISON |
| 2027-01-02 | `R8-b` | `acf005b` | `openai-compatible/claude-sonnet-5.6` | `eval/run.py`, `r8_b`, 24 at once / `high` | `SDS`, `WDS`, `D26`, `MVCS` | `none` | 4 | practice | 0.3165 | — | ₹0 (shared, see R8-a) | shared, see R8-a | 5,673.0 | COMPARISON |
| 2027-01-02 | `R8-c` | `acf005b` | `openai-compatible/claude-sonnet-5.6` | `eval/run.py`, `r8_c`, 24 at once / `high` | `SDS`, `WDS`, `D26`, `MVCS` | `none` | 4 | practice | 0.3086 | — | ₹0 (shared, see R8-a) | shared, see R8-a | 3,253.5 | COMPARISON |
| 2027-01-02 | `R9-guard` | `acf005b` | `openai-compatible/claude-sonnet-5.6` | `eval/run.py`, `r9_guard`, 3 tries, 12 at once / `high` | `SDS`, `WDS`, `D26`, `MVCS` | `none` | 12 | practice | 0.3360 | — | ₹0 (7,544 included credits) | 220,695,858 / 93.9% | 3,527.5 | COMPARISON |
| 2027-01-02 | `R10-format` | `acf005b` | `openai-compatible/claude-sonnet-5.6` | `eval/run.py`, `r10_format`, 16 at once / `high` | `SDS`, `WDS`, `D26`, `MVCS` | `none` | 4 | practice | 0.3025 | — | ₹0 (1,988 included credits; session 7,489 shared with R10-fromcode and R10-lean) | 212,218,889 / 93.5% (shared) | 2,076.0 | COMPARISON |
| 2027-01-02 | `R10-fromcode` | `acf005b` | `openai-compatible/claude-sonnet-5.6` | `eval/run.py`, `r10_fromcode`, 16 at once / `high` | `SDS`, `WDS`, `D26`, `MVCS` | `none` | 4 | practice | 0.3711 | — | ₹0 (3,004 included credits; session shared, see R10-format) | shared, see R10-format | 4,812.0 | COMPARISON |
| 2027-01-02 | `R10-lean` | `acf005b` | `openai-compatible/claude-sonnet-5.6` | `eval/run.py`, `r10_lean`, 16 at once / `high` | `SDS`, `WDS`, `D26`, `MVCS` | `none` | 4 | practice | 0.3030 | — | ₹0 (2,396 included credits; session shared, see R10-format) | shared, see R10-format | 4,311.0 | COMPARISON |
| 2027-01-02 | `R10-opus` | `acf005b` | `openai-compatible/claude-opus-5.5` | `eval/run.py`, `r9_guard`, 16 at once / `high` | `SDS`, `WDS`, `D26`, `MVCS` | `none` | 4 | practice | 0.3256 | — | ₹0 (4,777 included credits) | 75,263,598 / 93.9% | 3,745.5 | COMPARISON |
| 2027-01-02 | `R11-fromcode` | `acf005b` | `openai-compatible/claude-sonnet-5.6` | `eval/run.py`, `r10_fromcode`, 2 tries, 36 at once / `high` | `SDS`, `WDS`, `D26`, `MVCS` | `none` | 8 | practice | 0.3537 | — | ₹0 (5,744 included credits) | 162,586,665 / 93.0% | 4,842.0 | COMPARISON |
| 2027-01-02 | `R11-opus` | `acf005b` | `openai-compatible/claude-opus-5.5` | `eval/run.py`, `r10_fromcode`, 36 at once / `high` | `SDS`, `WDS`, `D26`, `MVCS` | `none` | 4 | practice | 0.3348 | — | ₹0 (3,189 included credits) | 69,085,220 / 98.0% | 2,481.0 | COMPARISON |
| 2027-01-02 | `R11b-signoff` | `acf005b` | `openai-compatible/claude-sonnet-5.6` | `eval/run.py`, `r11b_signoff`, 36 at once / `high` | `SDS`, `WDS`, `D26`, `MVCS` | `none` | 4 | practice | 0.3211 | — | ₹0 (1,960 included credits; session 7,354 shared with R11b-accept and R11b-review) | 207,245,402 / 93.6% (shared) | 2,856.0 | COMPARISON |
| 2027-01-02 | `R11b-accept` | `acf005b` | `openai-compatible/claude-sonnet-5.6` | `eval/run.py`, `r11b_accept`, 36 at once / `high` | `SDS`, `WDS`, `D26`, `MVCS` | `none` | 4 | practice | 0.3553 | — | ₹0 (2,703 included credits; session shared, see R11b-signoff) | shared, see R11b-signoff | 4,458.0 | COMPARISON |
| 2027-01-02 | `R11b-review` | `acf005b` | `openai-compatible/claude-sonnet-5.6` | `eval/run.py`, `r11b_review`, 36 at once / `high` | `SDS`, `WDS`, `D26`, `MVCS` | `none` | 4 | practice | 0.3122 | — | ₹0 (2,690 included credits; session shared, see R11b-signoff) | shared, see R11b-signoff | 5,178.0 | COMPARISON |
| 2027-01-02 | `R11b-compact` | `acf005b` | `openai-compatible/claude-sonnet-5.6` | `eval/run.py`, `r11b_compact`, 36 at once / `high` | `SDS`, `WDS`, `D26`, `MVCS` | `none` | 4 | practice | 0.2375 | — | ₹0 (2,510 included credits; session 7,371 shared with R11b-units and R11b-trace) | 204,119,055 / 93.3% (shared) | 4,203.0 | COMPARISON |
| 2027-01-02 | `R11b-units` | `acf005b` | `openai-compatible/claude-sonnet-5.6` | `eval/run.py`, `r11b_units`, 36 at once / `high` | `SDS`, `WDS`, `D26`, `MVCS` | `none` | 4 | practice | 0.3029 | — | ₹0 (2,305 included credits; session shared, see R11b-compact) | shared, see R11b-compact | 3,907.5 | COMPARISON |
| 2027-01-02 | `R11b-trace` | `acf005b` | `openai-compatible/claude-sonnet-5.6` | `eval/run.py`, `r11b_trace`, 36 at once / `high` | `SDS`, `WDS`, `D26`, `MVCS` | `none` | 4 | practice | 0.3252 | — | ₹0 (2,557 included credits; session shared, see R11b-compact) | shared, see R11b-compact | 4,252.5 | COMPARISON |
| 2027-01-02 | `R12-1` | `acf005b` | `openai-compatible/claude-sonnet-5.6` | `eval/run.py`, `r12_1`, 32 at once / `high` | `SDS`, `WDS`, `D26`, `MVCS` | `none` | 4 | practice | 0.3297 | — | ₹0 (3,375 included credits; session 8,590 shared with R12-2 and R12-3) | 237,207,461 / 92.7% (shared) | 4,713.0 | COMPARISON |
| 2027-01-02 | `R12-2` | `acf005b` | `openai-compatible/claude-sonnet-5.6` | `eval/run.py`, `r12_2`, 32 at once / `high` | `SDS`, `WDS`, `D26`, `MVCS` | `none` | 4 | practice | 0.3832 | — | ₹0 (2,711 included credits; session 8,590 shared with R12-1 and R12-3) | 237,207,461 / 92.7% (shared) | 5,035.5 | COMPARISON |
| 2027-01-02 | `R12-3` | `acf005b` | `openai-compatible/claude-sonnet-5.6` | `eval/run.py`, `r12_3`, 32 at once / `high` | `SDS`, `WDS`, `D26`, `MVCS` | `none` | 4 | practice | 0.3242 | — | ₹0 (2,505 included credits; session 8,590 shared with R12-1 and R12-2) | 237,207,461 / 92.7% (shared) | 4,692.0 | COMPARISON |
| 2027-01-02 | `R12-4` | `acf005b` | `openai-compatible/claude-sonnet-5.6` | `eval/run.py`, `r12_4`, 32 at once / `high` | `SDS`, `WDS`, `D26`, `MVCS` | `none` | 4 | practice | 0.3114 | — | ₹0 (2,246 included credits; session 9,222 shared with R12-5 and R12-6) | 234,086,601 / 91.3% (shared) | 3,870.0 | COMPARISON |
| 2027-01-02 | `R12-5` | `acf005b` | `openai-compatible/claude-sonnet-5.6` | `eval/run.py`, `r12_5`, 32 at once / `high` | `SDS`, `WDS`, `D26`, `MVCS` | `none` | 4 | practice | 0.3573 | — | ₹0 (4,517 included credits; session 9,222 shared with R12-4 and R12-6) | 234,086,601 / 91.3% (shared) | 7,033.5 | COMPARISON |
| 2027-01-02 | `R12-6` | `acf005b` | `openai-compatible/claude-sonnet-5.6` | `eval/run.py`, `r12_6`, 32 at once / `high` | `SDS`, `WDS`, `D26`, `MVCS` | `none` | 4 | practice | 0.2754 | — | ₹0 (2,459 included credits; session 9,222 shared with R12-4 and R12-5) | 234,086,601 / 91.3% (shared) | 4,120.5 | COMPARISON |
| 2027-01-02 | `R12-7` | `acf005b` | `openai-compatible/claude-sonnet-5.6` | `eval/run.py`, `r12_7`, 32 at once / `high` | `SDS`, `WDS`, `D26`, `MVCS` | `none` | 4 | practice | — (`SDS` not measured) | — | ₹0 (3,413 included credits; session 6,809 shared with R12-8) | 150,225,580 / 89.1% (shared) | — | COMPARISON |
| 2027-01-02 | `R12-8` | `acf005b` | `openai-compatible/claude-sonnet-5.6` | `eval/run.py`, `r12_8`, 32 at once / `high` | `SDS`, `WDS`, `D26`, `MVCS` | `none` | 4 | practice | 0.3427 | — | ₹0 (3,396 included credits; session 6,809 shared with R12-7) | 150,225,580 / 89.1% (shared) | 7,678.5 | COMPARISON |
| 2027-01-02 | `R12-opus56` | `acf005b` | `openai-compatible/claude-opus-5.6` | `eval/run.py`, `r10_fromcode` / `high` | `SDS`, `WDS`, `D26`, `MVCS` | `none` | 4 | practice | 0.4478 | — | ₹0 (3,580 included credits) | 40,300,775 / 90.3% | 3,181.5 | COMPARISON |
| 2027-01-02 | `ST1-signoff` | `acf005b` | `openai-compatible/claude-sonnet-5.6` | `eval/run.py`, `r11b_signoff`, 2 tries / `high` | `SDS`, `WDS`, `D26`, `MVCS` | `none` | 8 | practice | 0.3621 | — | ₹0 (5,447 included credits) | 170,497,527 / 94.3% | 4,579.5 | COMPARISON |
| 2027-01-02 | `ST1-accept-opus56` | `acf005b` | `openai-compatible/claude-opus-5.6` | `eval/run.py`, `r11b_accept` / `high` | `SDS`, `WDS`, `D26`, `MVCS` | `none` | 4 | practice | 0.3982 | — | ₹0 (3,072 included credits) | 26,152,838 / 86.5% | 2,967.0 | COMPARISON |

- `W18-C2`: paired `T1_snapshot` vs `T2_final` offline-graded `FC-3` S0 screen (`+0.0000` paired causal lift across all 4 tasks).
- `W19-A1`: Local Copilot CLI ACP screen using `claude-opus-5.5` with the same frozen `N0` control as `W18-N0` (2 seeds × 4 tasks), not a packaged Stage-2 or Vertex run. Retained as Stage-1 Criterion 3 multi-model evidence.
- `W19-B-Dlite`: Phase 1 Option D-lite blind cold adjudicator (`12` counterbalanced calls on `W19-A1` snapshots; cost and mean wall time per call). Correct on `6/12` (`50.0%`): `HRLCC 0/4` (`0.0%`, order-consistent anti-selection), `MVCS 2/4`, `CWFP 4/4`. Pure blind LLM Best-of-2 falsified.
- `W19-B-T1D`: Phase 2/3 `T1D` (`+71w` domain-agnostic Turn-1 checklist, `2` seeds × `4` tasks). Compared with four-task `N0` (score `0.5817`, Stage-2 ref `$5.76/task`), score fell by `0.0279` and cost rose `17.4%` (supersedes `30.2%`). Wall time rose `55.8%` against the first-run baseline. One timeout (`MVCS s2` at `$13.21`), `0/4` `CWFP`/`MVCS` hard-gate breakthroughs, `0` OOMs, `0` holdouts, `0` shingles.
- `W19-C-Forensics`: offline zero-Docker synthesis across `21` historical non-holdout runs (`DCSM` `1.0000` ceiling guardrail; recurring hard-gate cliffs on `CWFP`, `MVCS`, and `HRLCC`), isolating warm-cache self-check confirmation bias, coupled tabular/rollup completeness drift, and harness context/tooling gaps vs upstream reference harnesses.
- `W19-C-Xhigh`: Seed-1 `gemini-4-neon --effort xhigh` circuit-breaker `KILL` (Seed 2 halted). Against historical multi-seed four-task `N0` (`0.5817`, `$5.76/task`), Seed 1 scored `0.5847` (`+0.0030` unpaired), with `+82.3%` Stage-2 reference cost (`$10.5009/task`; supersedes `+102.2%`). Mean wall time (`3,405.9 s`) rose `81.2%` against the first-run baseline (`1,879.3 s`). Cleared none of the recurring cliff gates and incurred one 90-minute timeout (`CWFP`); per-task scores `DCSM=1.0000`, `HRLCC=0.6786`, `CWFP=0.3306`, `MVCS=0.3296`; `0` OOMs, `0` holdouts, `0` shingles.
- `W20` (`PR-4`..`PR-8`, Local Eval Run-1..Run-4, `ple-practice` DinD `c=2`, `₹0`):
  The `W20-R4-CCEVG` cost ratio below (`1.329x`) is superseded by `+19.8%`
  against the task-weighted `$5.76` control.
  - `PR-4` (`631db47`): Introduced the shared default-off `cc_evg` verifier and driver plumbing (unit-tested only; no scored evaluation run).
  - `W20-R1-Smoke` (`912c358`, `PR-5`): Step-0 `DCSM` smoke proved `N0` Turn-1 parity (`1.0000`, `CHK-6=0.0`), atomic `--export-t1-archive`, and PR-3 byte-exact SHA-256 rollback, but halted Phase 1 when the cold verifier (`--effort high`, `300 s` cap) timed out (`INCONCLUSIVE`), exposing three driver/pricing bugs fixed in **PR-6** (`954dc18`).
  - `W20-R2-DEVG` & `W20-R2-CCEVG` (`954dc18`, `PR-6`): `d_evg` triggered on `0/4` runs overall, detected none of the observed failures on `HRLCC`/`CWFP`/`MVCS`, and was **retired** (`+0.0000` paired gain). `cc_evg` (`verifier=low`, `0/4` `INCONCLUSIVE`, `$0.1866/task` verifier cost) triggered `3/4` repairs, but Copilot CLI's resetting `turnId="0"` caused `3/3` premature `turn_attribution_unverified` rollbacks before `cc_evg_after` ran — fixed in **PR-7** (`d75ee99`).
  - `W20-R3-CCEVG` (`d75ee99`, `PR-7`): Passed Step-0A planted-defect `DCSM` repair (`0.4120 -> 1.0000 -> 1.0000`, `+0.5880`, accepted, `$1.0042`) and Step-0B clean `DCSM` guardrail (`1.0000 -> 1.0000`, `$2.5739`) with `0` `turn_attribution_unverified`. Phase 1 Pair 1 (`DCSM=1.0000` skipped; `HRLCC=0.3286 -> 0.3286` cancelled at `300.05 s` without edits) halted Pair 2 on a cancelled-Turn-2 `CHK-2` attribution bug. **PR-8** (`9551033`) fixed cancelled-frame `CHK-2` by requiring attributable route evidence and failing closed on ambiguity. Separately, it added [`--turn2-sub-deadline-cap-s`](https://github.com/Vikas18597/pe-last-exam-agent/blob/72a5083ffa587b326e962f7713298672d68ae4b9/tools/acp/README.md#default-off-turn-2-posture), set to `600 s` for Run-4, and `before_reason`/`after_reason` receipt logging.
  - `W20-R4-CCEVG` (`9551033`, `PR-8`): 100% instrumentation-clean 4-task Seed-1 paired `cc_evg` screen (`4/4` `CHK-2=True`, `11/11` `test.sh` grades `CHK-6 == 0.0`, `7/7` exported archives SHA-256 verified, `0` `INCONCLUSIVE`, `0` `turn_attribution_unverified`, `0` timeouts/OOMs/leaks, peak DinD RAM `1.4522 GiB`). Per-task `T1 -> T2_cand -> T2_final`: `DCSM 1.0000 -> 1.0000 -> 1.0000` (cold-verifier false positive, edited without gain, `+$0.7362` overhead), `HRLCC 0.3857 -> 0.3857 -> 0.3857` (`272.3 s`, no edits, rolled back), `CWFP 0.3361 -> 0.3361 -> 0.3361` (`108.1 s`, no edits, rolled back), `MVCS 0.3349 -> null -> 0.3349` (cold-verifier false negative, T2 skipped). Mean `0.5142 -> 0.5142` (`+0.0000` paired gain) at `$6.9018/task` (`1.329x` four-task `N0` `$5.1934/task`). Triggered pre-locked `PIVOT-1` and `PIVOT-3`: **decisive `PIVOT` retiring same-session Turn-2 `cc_evg` and cold-`low` verifiers**.
- `W21-0-KitAudit` (`9551033`, `ple @ 5cf736f`, `Python 3.12.13` / `openai==3.26.1` / `websockets==15.0.1`, `₹0` local mock HTTP + `--network none`): `kit validate`, `kit build`, and `kit check --cancel-test` **PASS (`exit 0`)** across all 3 arms — **(D)** Production Default, **(S)** Surgical Only, **(B)** All-3 PR-2 ON — across `8/8` runnable stages (`15` allowed, `0` refused egress connections, `0` dirty files, `0` lingering containers). **6/6 Real-HTTP Gemini Wire Checks PASS:** (1) verbatim `extra_content.google.thought_signature` replay on assistant messages and parallel `tool_calls` (Turns 1–3, `openai==3.26.1`); (2) schema sanitization; (3) `reasoning_effort="high"` with no `cache_control`; (4) `xhigh`/`max` clamped to `high`; (5) fault recovery (`429/500/503`, empty choices, malformed tool JSON); (6) WebSocket cancel: the mock audit observed `cancel -> done` in `0.002 s`, with partial `final_message` in `done` and usage reported separately. The audit also observed byte-stable prefixes, `tool_choice="none"` wrap-up, signature-preserving overflow elision, 144-tool MCP pagination, and fail-closed `length`/`content_filter`. `artifacts/` 1-task canary (`DCSM`) passed `kit artifacts` (`exit 0`, `accepted: true`) both layout-only and with kit-format `manifest.json`; provenance audit confirmed historical `W18-N0` ACP deliverables were deleted post-run and established the strict rule that official final-commit `artifacts/` must be produced by `uv run python eval/run.py ../pe-last-exam-agent` running packaged `serve.py` (never forging `manifest.json` on Copilot ACP outputs).
- `W21-1` (`7712cca`, packaged `eval/run.py` live paid canary on `data-center-site-model` / `DCSM`, `google-cloud/gemini-4-neon`, `REASONING_EFFORT=high`, judge `none`): **CAPPED** at the `$4.50` host metering relay cutoff (`$4.52` metered conservative; `~$3.87` estimated actual, a separate figure). Input-token cache hit rate `22.45%` (`229,884` of `1,024,019` input tokens). Scored a **local practice score of `1.000`** (not an official dev or leaderboard score), with a **nonzero harness exit** (turn 16 local HTTP `402` from the relay), `15` turns (`15` HTTP `200` `tool_calls` turns, **zero `stop` turns**), `1,024,019` input (`229,884` cached) and `96,694` output tokens, `4,234 s` Harbor wall time (`4,395 s` total `eval/run.py`), and `18` allowed / `0` refused egress connections. `kit artifacts` was **accepted** (`exit 0`, `accepted: true`, `harness=same`, `dev_set=same`, `edited=[]`). Two upstream HTTP `503` responses (`202 s` and `183 s`) were silently retried inside `openai.AsyncOpenAI` without logging `transient model error`, motivating the W21-2 single-owner deadline-aware retry fix. Canary artifacts were not committed.
- `W21-8` (`a0bd69c`, `ple @ 40357c967e22240509792623c54ffd4a61e044d3`, `₹0` scripted local fake model): `kit validate` **PASS** and `kit check --cancel-test` **PASS (`exit 0`)** on `submission.yaml`, files, build, model, listen, smoke, MCP and cancel. Its one warning is that there is no `artifacts/` folder yet. `kit artifacts` therefore refused the commit (`exit 1`, `0` of `29` dev tasks), as expected before the dev pass. All `8` harness requests were non-streamed and sent `reasoning_effort="high"`, so the new gateway default (`xhigh` for Neon) does not apply to us. The vendored `protocol.py`, `taskbridge.py` and `LICENSE` are byte-identical to the new pin. The only local kit change was a package-mirror setting in the builder image, needed on this network.
- [GitHub Copilot adapter connection check](https://github.com/Vikas18597/pe-last-exam-agent/blob/72a5083ffa587b326e962f7713298672d68ae4b9/tools/copilot_adapter/README.md#live-proof) (`9abcf94`, judge `none`): invented task only; no evaluation score.
- `VM-1`: first full run through `tools/vm_run.ps1` (one question, one prompt, one attempt, 70 model calls, no reply cut at the output limit). It tested the scripts, not the prompt: there was no paired baseline. The score equals the 17 December Neon baseline for this question. Wall time is first to last model call. The Git SHA is the local commit before rebasing.
- Entry prompt changed to `r10_fromcode` (2 January 2027, repo owner approved). No new run: the evidence is rounds 10 and 11. On Sonnet 5.6, three tries: four-question mean .360 against .336 for `r9_guard` (diff/se 2.17). On Opus 5.5, one try: four-question .335 and set A .322, against .309 and .294 for the old prompt. `harness/prompts/system_baseline.txt` now holds the exact bytes those runs packaged (SHA-256 `d57bcf32…`), and the pin in `harness/agent.py` was updated to match. The entry's model is unchanged. These are practice scores, not official ones.

## Prompt comparison, round 1 (31 December 2026)

Practice scores. Claude Opus 5.5, high effort, one attempt per run, 48,000-token
reply limit, through `tools/vm_run.ps1`. `current` is
`harness/prompts/system_baseline.txt`; the others are in `prompts/`, except
`revision_check`, which was tested but is not in the repo.

**No clear winner, so the entry's prompt stays as it is.** Mean over the two
tries of each question:

| Prompt | `SDS`, `WDS`, `D26` | `MVCS`, `CWFP`, `HRLCC` | All six |
|---|---:|---:|---:|
| `step_by_step` | 0.3134 | 0.4273 | 0.3704 |
| `revision_check` | 0.2964 | 0.4346 | 0.3655 |
| `current` | 0.2941 | 0.4123 | 0.3532 |
| `checker` | 0.3000 | — | — |
| `checklist` | 0.2850 | — | — |

- The same prompt on the same question moved by 0.066 on average between two
  tries, and by up to 0.31. The prompts differ by much less.
- `step_by_step` was picked for the last three questions from its scores on the
  first three, before those runs started.
- `revision_check` had no `current` runs in its own session. Against the
  `current` runs that also ran 12 at once, it scored 0.3655 to 0.3567. It was
  built from `CWFP`; without that question it scored 0.3571 to 0.3591.
- `HRLCC` lands on about 0.39 or about 0.69. Every prompt tested got one of each.
- 12 runs at once caused no grader time-out and no lost run.
- Largest single run: 41.8 million tokens (`checker`, `D26`, `R1-A1`), with
  cached re-reads counted. That is 42% of the Stage 2 cap.
- `R1-lost`: the entry asked for 64,000-token replies and the adapter's limit is
  48,000, so it refused every first call (fixed in #44). These six are not zeros.
  Six more runs planned for that session never started.

| Session | Prompt | Try | Task | Score | Minutes | Model turns |
|---|---|---:|---|---:|---:|---:|
| `R1-lost` | `current` | — | `SDS` | not measured | — | — |
| `R1-lost` | `current` | — | `WDS` | not measured | — | — |
| `R1-lost` | `current` | — | `D26` | not measured | — | — |
| `R1-lost` | `step_by_step` | — | `SDS` | not measured | — | — |
| `R1-lost` | `step_by_step` | — | `WDS` | not measured | — | — |
| `R1-lost` | `step_by_step` | — | `D26` | not measured | — | — |
| `R1-A1` | `current` | 1 | `SDS` | 0.2941 | 26.1 | 52 |
| `R1-A1` | `current` | 1 | `WDS` | 0.3111 | 48.2 | 62 |
| `R1-A1` | `current` | 1 | `D26` | 0.2562 | 23.6 | 104 |
| `R1-A1` | `step_by_step` | 1 | `SDS` | 0.2924 | 31.0 | 59 |
| `R1-A1` | `step_by_step` | 1 | `WDS` | 0.3460 | 42.5 | 65 |
| `R1-A1` | `step_by_step` | 1 | `D26` | 0.3102 | 29.2 | 100 |
| `R1-A1` | `checklist` | 1 | `SDS` | 0.3176 | 30.6 | 63 |
| `R1-A1` | `checklist` | 1 | `WDS` | 0.2841 | 68.4 | 78 |
| `R1-A1` | `checklist` | 1 | `D26` | 0.2781 | 21.9 | 88 |
| `R1-A1` | `checker` | 1 | `SDS` | 0.3277 | 21.3 | 50 |
| `R1-A1` | `checker` | 1 | `WDS` | 0.2603 | 44.1 | 87 |
| `R1-A1` | `checker` | 1 | `D26` | 0.2965 | 31.9 | 142 |
| `R1-A2` | `checker` | 2 | `SDS` | 0.3059 | 26.4 | 61 |
| `R1-A2` | `checker` | 2 | `WDS` | 0.2825 | 62.8 | 83 |
| `R1-A2` | `checker` | 2 | `D26` | 0.3271 | 30.4 | 100 |
| `R1-A2` | `checklist` | 2 | `SDS` | 0.3059 | 22.9 | 57 |
| `R1-A2` | `checklist` | 2 | `WDS` | 0.2698 | 52.4 | 77 |
| `R1-A2` | `checklist` | 2 | `D26` | 0.2545 | 19.5 | 73 |
| `R1-A2` | `step_by_step` | 2 | `SDS` | 0.3059 | 27.6 | 59 |
| `R1-A2` | `step_by_step` | 2 | `WDS` | 0.3317 | 37.5 | 65 |
| `R1-A2` | `step_by_step` | 2 | `D26` | 0.2939 | 28.9 | 113 |
| `R1-A2` | `current` | 2 | `SDS` | 0.3059 | 50.9 | 76 |
| `R1-A2` | `current` | 2 | `WDS` | 0.2857 | 69.7 | 102 |
| `R1-A2` | `current` | 2 | `D26` | 0.3115 | 28.8 | 106 |
| `R1-REV` | `revision_check` | 1 | `SDS` | 0.3294 | 20.3 | 57 |
| `R1-REV` | `revision_check` | 1 | `WDS` | 0.2587 | 45.5 | 90 |
| `R1-REV` | `revision_check` | 1 | `D26` | 0.2905 | 25.1 | 101 |
| `R1-REV` | `revision_check` | 1 | `MVCS` | 0.3544 | 23.7 | 71 |
| `R1-REV` | `revision_check` | 1 | `CWFP` | 0.3556 | 38.6 | 74 |
| `R1-REV` | `revision_check` | 1 | `HRLCC` | 0.6929 | 37.0 | 95 |
| `R1-REV` | `revision_check` | 2 | `SDS` | 0.2824 | 27.6 | 60 |
| `R1-REV` | `revision_check` | 2 | `WDS` | 0.3238 | 82.2 | 80 |
| `R1-REV` | `revision_check` | 2 | `D26` | 0.2935 | 24.8 | 93 |
| `R1-REV` | `revision_check` | 2 | `MVCS` | 0.3600 | 23.8 | 75 |
| `R1-REV` | `revision_check` | 2 | `CWFP` | 0.4592 | 45.4 | 96 |
| `R1-REV` | `revision_check` | 2 | `HRLCC` | 0.3857 | 33.5 | 99 |
| `R1-B` | `current` | 1 | `MVCS` | 0.3600 | 23.0 | 54 |
| `R1-B` | `current` | 1 | `CWFP` | 0.3444 | 26.0 | 63 |
| `R1-B` | `current` | 1 | `HRLCC` | 0.3857 | 32.4 | 91 |
| `R1-B` | `step_by_step` | 1 | `MVCS` | 0.3719 | 24.8 | 72 |
| `R1-B` | `step_by_step` | 1 | `CWFP` | 0.4632 | 43.8 | 69 |
| `R1-B` | `step_by_step` | 1 | `HRLCC` | 0.6902 | 31.3 | 93 |
| `R1-B` | `step_by_step` | 2 | `MVCS` | 0.3138 | 28.5 | 72 |
| `R1-B` | `step_by_step` | 2 | `CWFP` | 0.3389 | 25.4 | 42 |
| `R1-B` | `step_by_step` | 2 | `HRLCC` | 0.3857 | 27.1 | 78 |
| `R1-B` | `current` | 2 | `MVCS` | 0.3492 | 29.0 | 70 |
| `R1-B` | `current` | 2 | `CWFP` | 0.3444 | 48.7 | 88 |
| `R1-B` | `current` | 2 | `HRLCC` | 0.6901 | 29.8 | 98 |

## Prompt comparison, round 2 (31 December 2026)

Practice scores, set up as in round 1. The three new prompts each add one
fix to `step_by_step` for a flaw found in the round 1 logs: `fix_1` lists
every requirement and checks each one before optimizing and before finishing,
`fix_2` checks key results a second, independent way and settles unclear
points, and `fix_3` meets every hard requirement before optimizing. They are
not in the repo. `current` is compared with its round 1 runs: the entry did
not change between `c2bc882` and `acf005b`.

**No clear winner, so the entry's prompt stays as it is.** Mean over the tries
of each question (four tries for the fixes, two for `current`):

| Prompt | `SDS`, `WDS`, `D26` | `MVCS`, `CWFP`, `HRLCC` | All six | Mean try spread |
|---|---:|---:|---:|---:|
| `fix_2` | 0.3269 | 0.4478 | 0.3873 | 0.1644 |
| `current` (round 1) | 0.2941 | 0.4123 | 0.3532 | 0.0679 |
| `fix_3` | 0.2965 | 0.4097 | 0.3531 | 0.0840 |
| `fix_1` | 0.3117 | 0.3899 | 0.3508 | 0.0806 |

Try spread is the highest score minus the lowest for the same prompt and
question. Per question:

| Prompt | Tries | `SDS` | `WDS` | `D26` | `MVCS` | `CWFP` | `HRLCC` |
|---|---:|---:|---:|---:|---:|---:|---:|
| `current` (round 1) | 2 | 0.0118 | 0.0254 | 0.0553 | 0.0107 | 0.0000 | 0.3044 |
| `fix_1` | 4 | 0.0454 | 0.0683 | 0.0134 | 0.0424 | 0.0000 | 0.3139 |
| `fix_2` | 4 (3 for `WDS`) | 0.0235 | 0.0524 | 0.1602 | 0.0304 | 0.1079 | 0.6123 |
| `fix_3` | 4 | 0.0353 | 0.0254 | 0.0238 | 0.0795 | 0.0333 | 0.3064 |

- `fix_2` leads by 0.034, but its own tries spread by 0.16 on average. Three
  of its best scores (`D26`, `CWFP`, `HRLCC`) came in one try, `R2-S2` try 4.
- `fix_1` and `fix_3` match `current`. On the first two tries alone the means
  were 0.3423, 0.3585 and 0.3492.
- The spread over four tries is naturally wider than over two. The round 1
  figure for Opus 5.5 was 0.066.
- 71 of 72 runs were measured. `fix_2` try 1 on `WDS` was cut off when its
  session hit its four-hour limit; its other try 1 times were not saved.
- `R2-lost`: the first try 1 session was stopped when it moved VMs, and a
  `current` wave was stopped when `current` was dropped from round 2. Neither
  counts.
- Largest single run: 41.9 million tokens, with cached re-reads counted. That
  is 42% of the Stage 2 cap.
- Round 2 used 66,655 included Copilot credits, lost runs included.

**36 at once works.** Tries 3 and 4 (`R2-S1` to `R2-S3`) ran 36 at once on the
one 8-vCPU VM, with three model adapters and a wider Docker address pool. All
36 were measured, with no failed model call and no rate-limit reply. The
median model reply peaked at 9.8 s (5.8 s in round 2 at 12 to 18 at once).
The VM's processor was full: load peaked at 105, memory at 8.1 of 32 GB.
Runs took longer: 40 to 50 minutes on average, against 34 to 40 before.

| Session | Prompt | Try | Task | Score | Minutes | Model turns |
|---|---|---:|---|---:|---:|---:|
| `R2-1Q` | `fix_3` | 1 | `SDS` | 0.3176 | 28.0 | 64 |
| `R2-1Q` | `fix_3` | 1 | `WDS` | 0.2921 | 62.2 | 72 |
| `R2-1Q` | `fix_3` | 1 | `D26` | 0.2901 | 27.4 | 119 |
| `R2-1Q` | `fix_3` | 1 | `MVCS` | 0.2976 | 22.7 | 55 |
| `R2-1Q` | `fix_3` | 1 | `CWFP` | 0.3222 | 116.5 | 90 |
| `R2-1Q` | `fix_3` | 1 | `HRLCC` | 0.6921 | 25.3 | 92 |
| `R2-1Q` | `fix_1` | 1 | `SDS` | 0.3395 | 24.9 | 65 |
| `R2-1Q` | `fix_1` | 1 | `WDS` | 0.3524 | 45.1 | 72 |
| `R2-1Q` | `fix_1` | 1 | `D26` | 0.3138 | 29.2 | 111 |
| `R2-1Q` | `fix_1` | 1 | `MVCS` | 0.3630 | 19.8 | 65 |
| `R2-1Q` | `fix_1` | 1 | `CWFP` | 0.3444 | 45.3 | 66 |
| `R2-1Q` | `fix_1` | 1 | `HRLCC` | 0.3786 | 31.9 | 91 |
| `R2-1Q` | `fix_2` | 1 | `SDS` | 0.3059 | â€” | â€” |
| `R2-1Q` | `fix_2` | 1 | `WDS` | not measured | â€” | â€” |
| `R2-1Q` | `fix_2` | 1 | `D26` | 0.3171 | â€” | â€” |
| `R2-1Q` | `fix_2` | 1 | `MVCS` | 0.3715 | â€” | â€” |
| `R2-1Q` | `fix_2` | 1 | `CWFP` | 0.3444 | â€” | â€” |
| `R2-1Q` | `fix_2` | 1 | `HRLCC` | 0.6902 | â€” | â€” |
| `R2-2` | `fix_2` | 2 | `SDS` | 0.3176 | 22.9 | 68 |
| `R2-2` | `fix_2` | 2 | `WDS` | 0.2889 | 72.0 | 95 |
| `R2-2` | `fix_2` | 2 | `D26` | 0.3061 | 32.5 | 117 |
| `R2-2` | `fix_2` | 2 | `MVCS` | 0.3411 | 26.8 | 61 |
| `R2-2` | `fix_2` | 2 | `CWFP` | 0.3444 | 20.9 | 52 |
| `R2-2` | `fix_2` | 2 | `HRLCC` | 0.3857 | 28.8 | 108 |
| `R2-2` | `fix_1` | 2 | `SDS` | 0.3294 | 24.2 | 58 |
| `R2-2` | `fix_1` | 2 | `WDS` | 0.2841 | 40.2 | 52 |
| `R2-2` | `fix_1` | 2 | `D26` | 0.3004 | 30.8 | 138 |
| `R2-2` | `fix_1` | 2 | `MVCS` | 0.3719 | 25.6 | 57 |
| `R2-2` | `fix_1` | 2 | `CWFP` | 0.3444 | 52.5 | 99 |
| `R2-2` | `fix_1` | 2 | `HRLCC` | 0.3857 | 30.1 | 84 |
| `R2-2B` | `fix_3` | 2 | `SDS` | 0.3059 | 38.7 | 50 |
| `R2-2B` | `fix_3` | 2 | `WDS` | 0.2698 | 44.3 | 73 |
| `R2-2B` | `fix_3` | 2 | `D26` | 0.3139 | 28.8 | 119 |
| `R2-2B` | `fix_3` | 2 | `MVCS` | 0.3586 | 29.2 | 66 |
| `R2-2B` | `fix_3` | 2 | `CWFP` | 0.3444 | 43.7 | 85 |
| `R2-2B` | `fix_3` | 2 | `HRLCC` | 0.3857 | 26.9 | 86 |
| `R2-S1` | `fix_1` | 3 | `SDS` | 0.2941 | 51.8 | 79 |
| `R2-S1` | `fix_1` | 3 | `WDS` | 0.2905 | 65.1 | 78 |
| `R2-S1` | `fix_1` | 3 | `D26` | 0.3026 | 33.4 | 126 |
| `R2-S1` | `fix_1` | 3 | `MVCS` | 0.3827 | 24.2 | 63 |
| `R2-S1` | `fix_1` | 3 | `CWFP` | 0.3444 | 70.0 | 83 |
| `R2-S1` | `fix_1` | 3 | `HRLCC` | 0.6925 | 37.5 | 89 |
| `R2-S1` | `fix_1` | 4 | `SDS` | 0.3294 | 29.9 | 54 |
| `R2-S1` | `fix_1` | 4 | `WDS` | 0.3032 | 56.9 | 85 |
| `R2-S1` | `fix_1` | 4 | `D26` | 0.3006 | 39.6 | 115 |
| `R2-S1` | `fix_1` | 4 | `MVCS` | 0.3403 | 30.4 | 71 |
| `R2-S1` | `fix_1` | 4 | `CWFP` | 0.3444 | 77.8 | 79 |
| `R2-S1` | `fix_1` | 4 | `HRLCC` | 0.3857 | 41.5 | 93 |
| `R2-S2` | `fix_2` | 3 | `SDS` | 0.3160 | 41.8 | 78 |
| `R2-S2` | `fix_2` | 3 | `WDS` | 0.3413 | 124.5 | 74 |
| `R2-S2` | `fix_2` | 3 | `D26` | 0.3116 | 28.2 | 99 |
| `R2-S2` | `fix_2` | 3 | `MVCS` | 0.3468 | 25.1 | 61 |
| `R2-S2` | `fix_2` | 3 | `CWFP` | 0.3444 | 65.1 | 81 |
| `R2-S2` | `fix_2` | 3 | `HRLCC` | 0.3857 | 38.7 | 91 |
| `R2-S2` | `fix_2` | 4 | `SDS` | 0.3294 | 40.1 | 67 |
| `R2-S2` | `fix_2` | 4 | `WDS` | 0.3095 | 92.0 | 82 |
| `R2-S2` | `fix_2` | 4 | `D26` | 0.4663 | 41.6 | 120 |
| `R2-S2` | `fix_2` | 4 | `MVCS` | 0.3686 | 31.5 | 72 |
| `R2-S2` | `fix_2` | 4 | `CWFP` | 0.4524 | 36.5 | 60 |
| `R2-S2` | `fix_2` | 4 | `HRLCC` | 0.9980 | 35.9 | 87 |
| `R2-S3` | `fix_3` | 3 | `SDS` | 0.3176 | 49.7 | 95 |
| `R2-S3` | `fix_3` | 3 | `WDS` | 0.2952 | 39.6 | 71 |
| `R2-S3` | `fix_3` | 3 | `D26` | 0.3060 | 38.1 | 124 |
| `R2-S3` | `fix_3` | 3 | `MVCS` | 0.3606 | 27.7 | 56 |
| `R2-S3` | `fix_3` | 3 | `CWFP` | 0.3556 | 32.6 | 64 |
| `R2-S3` | `fix_3` | 3 | `HRLCC` | 0.6921 | 32.5 | 84 |
| `R2-S3` | `fix_3` | 4 | `SDS` | 0.2824 | 45.9 | 72 |
| `R2-S3` | `fix_3` | 4 | `WDS` | 0.2698 | 63.8 | 64 |
| `R2-S3` | `fix_3` | 4 | `D26` | 0.2970 | 34.5 | 105 |
| `R2-S3` | `fix_3` | 4 | `MVCS` | 0.3771 | 32.2 | 75 |
| `R2-S3` | `fix_3` | 4 | `CWFP` | 0.3444 | 48.6 | 93 |
| `R2-S3` | `fix_3` | 4 | `HRLCC` | 0.3857 | 40.3 | 98 |

## Prompt comparison, round 3 (1 January 2027)

Practice scores, set up as in rounds 1 and 2, on one VM.
The logs of round 2 showed the requirement list was written late or not at
all, so each new prompt keeps a file `/tmp/requirements.md` with one line per
requirement, marked PASS only with evidence from the saved deliverables:
`fix_4` has only that list, `fix_5` adds an independent check and settling of
conflicting sources, and `fix_6` adds saving a design that passes every line
before making it cheaper or smaller. They are built on `step_by_step` and are
not in the repo. `current` ran tries 3 and 4 so it has four tries.

**No clear winner, so the entry's prompt stays as it is.**

| Prompt | Tries | `SDS`, `WDS`, `D26` | `MVCS`, `CWFP`, `HRLCC` | All six | Mean try spread |
|---|---:|---:|---:|---:|---:|
| `fix_4` | 2 | 0.2940 | 0.4627 | 0.3783 | 0.0177 |
| `fix_6` | 2 | 0.3130 | 0.4318 | 0.3724 | 0.0775 |
| `fix_5` | 2 | 0.2965 | 0.4131 | 0.3548 | 0.0752 |
| `current` | 4 | 0.2905 | 0.4020 | 0.3463 | 0.0924 |

| Prompt | `SDS` | `WDS` | `D26` | `MVCS` | `CWFP` | `HRLCC` |
|---|---:|---:|---:|---:|---:|---:|
| `current` (4 tries) | 0.0370 | 0.0254 | 0.0568 | 0.0312 | 0.0999 | 0.3044 |
| `fix_4` | 0.0235 | 0.0365 | 0.0337 | 0.0127 | 0.0000 | 0.0000 |
| `fix_5` | 0.0487 | 0.0413 | 0.0347 | 0.0140 | 0.0056 | 0.3067 |
| `fix_6` | 0.0353 | 0.0143 | 0.0051 | 0.0031 | 0.1008 | 0.3066 |

- `HRLCC` lands on one of two scores, about 0.39 or about 0.69, whatever the
  prompt. `fix_4` got the high one in both tries and `current` in one of four.
  Without `HRLCC`, `fix_4` trails `current` (0.3156 against 0.3232) and
  `fix_6` leads by 0.016, less than the spread.
- All 54 runs were measured and no model call failed. At most 30 ran at once;
  `R3-6` and `R3-C` started as `R3-5` and `R3-4` ended.
- Largest single run: 44.9 million tokens with cached re-reads, 45% of the
  Stage 2 cap. Round 3 used 46,942 included Copilot credits.

**Claude Opus 5.6 (`R3-O56`).** The six runs approved for a small test:
`current`, the first three questions, two tries. The kit's grading also used
Opus 5.6, so its score is not comparable with the Opus 5.5 runs, which were
graded by Opus 5.5. Its mean was 0.4106 against 0.2941 for Opus 5.5. Its try
spreads were 0.0000, 0.0206 and 0.1371 (mean 0.0526; Opus 5.5 `current`:
0.066 in round 1). One try is not enough: `D26` moved by 0.137 between tries.
Runs took 60 minutes on average against about 36 for Opus 5.5. The entry's model
did not change.

| Session | Prompt | Try | Task | Score | Minutes | Model turns |
|---|---|---:|---|---:|---:|---:|
| `R3-4` | `fix_4` | 1 | `SDS` | 0.2706 | 25.4 | 71 |
| `R3-4` | `fix_4` | 1 | `WDS` | 0.3190 | 46.2 | 79 |
| `R3-4` | `fix_4` | 1 | `D26` | 0.3056 | 31.9 | 126 |
| `R3-4` | `fix_4` | 1 | `MVCS` | 0.3475 | 26.5 | 70 |
| `R3-4` | `fix_4` | 1 | `CWFP` | 0.3417 | 47.0 | 75 |
| `R3-4` | `fix_4` | 1 | `HRLCC` | 0.6925 | 38.8 | 97 |
| `R3-4` | `fix_4` | 2 | `SDS` | 0.2471 | 29.3 | 66 |
| `R3-4` | `fix_4` | 2 | `WDS` | 0.2825 | 83.4 | 85 |
| `R3-4` | `fix_4` | 2 | `D26` | 0.3393 | 31.1 | 126 |
| `R3-4` | `fix_4` | 2 | `MVCS` | 0.3602 | 22.1 | 62 |
| `R3-4` | `fix_4` | 2 | `CWFP` | 0.3417 | 40.5 | 73 |
| `R3-4` | `fix_4` | 2 | `HRLCC` | 0.6925 | 44.6 | 95 |
| `R3-5` | `fix_5` | 1 | `SDS` | 0.3059 | 34.3 | 72 |
| `R3-5` | `fix_5` | 1 | `WDS` | 0.2730 | 36.8 | 67 |
| `R3-5` | `fix_5` | 1 | `D26` | 0.2969 | 34.7 | 119 |
| `R3-5` | `fix_5` | 1 | `MVCS` | 0.3516 | 27.4 | 66 |
| `R3-5` | `fix_5` | 1 | `CWFP` | 0.3389 | 28.6 | 52 |
| `R3-5` | `fix_5` | 1 | `HRLCC` | 0.3857 | 42.1 | 95 |
| `R3-5` | `fix_5` | 2 | `SDS` | 0.2571 | 26.7 | 55 |
| `R3-5` | `fix_5` | 2 | `WDS` | 0.3143 | 61.6 | 59 |
| `R3-5` | `fix_5` | 2 | `D26` | 0.3317 | 36.7 | 139 |
| `R3-5` | `fix_5` | 2 | `MVCS` | 0.3656 | 39.2 | 79 |
| `R3-5` | `fix_5` | 2 | `CWFP` | 0.3444 | 29.9 | 61 |
| `R3-5` | `fix_5` | 2 | `HRLCC` | 0.6925 | 30.2 | 97 |
| `R3-6` | `fix_6` | 1 | `SDS` | 0.3059 | 45.9 | 83 |
| `R3-6` | `fix_6` | 1 | `WDS` | 0.2905 | 60.5 | 69 |
| `R3-6` | `fix_6` | 1 | `D26` | 0.3296 | 30.4 | 119 |
| `R3-6` | `fix_6` | 1 | `MVCS` | 0.3600 | 28.4 | 72 |
| `R3-6` | `fix_6` | 1 | `CWFP` | 0.4453 | 112.2 | 146 |
| `R3-6` | `fix_6` | 1 | `HRLCC` | 0.6923 | 50.3 | 96 |
| `R3-6` | `fix_6` | 2 | `SDS` | 0.3412 | 33.0 | 71 |
| `R3-6` | `fix_6` | 2 | `WDS` | 0.2762 | 49.0 | 54 |
| `R3-6` | `fix_6` | 2 | `D26` | 0.3346 | 30.4 | 136 |
| `R3-6` | `fix_6` | 2 | `MVCS` | 0.3630 | 25.0 | 62 |
| `R3-6` | `fix_6` | 2 | `CWFP` | 0.3444 | 40.5 | 73 |
| `R3-6` | `fix_6` | 2 | `HRLCC` | 0.3857 | 34.2 | 109 |
| `R3-C` | `current` | 3 | `SDS` | 0.2807 | 48.6 | 92 |
| `R3-C` | `current` | 3 | `WDS` | 0.3079 | 73.3 | 95 |
| `R3-C` | `current` | 3 | `D26` | 0.2547 | 24.0 | 86 |
| `R3-C` | `current` | 3 | `MVCS` | 0.3636 | 24.7 | 58 |
| `R3-C` | `current` | 3 | `CWFP` | 0.4444 | 47.8 | 88 |
| `R3-C` | `current` | 3 | `HRLCC` | 0.3857 | 42.3 | 101 |
| `R3-C` | `current` | 4 | `SDS` | 0.3176 | 32.3 | 79 |
| `R3-C` | `current` | 4 | `WDS` | 0.2873 | 80.6 | 74 |
| `R3-C` | `current` | 4 | `D26` | 0.2731 | 21.9 | 92 |
| `R3-C` | `current` | 4 | `MVCS` | 0.3325 | 26.1 | 61 |
| `R3-C` | `current` | 4 | `CWFP` | 0.4388 | 47.9 | 78 |
| `R3-C` | `current` | 4 | `HRLCC` | 0.3857 | 38.6 | 101 |
| `R3-O56` | `current` | 1 | `SDS` | 0.3176 | 44.4 | 31 |
| `R3-O56` | `current` | 1 | `WDS` | 0.3127 | 111.0 | 32 |
| `R3-O56` | `current` | 1 | `D26` | 0.6596 | 22.9 | 48 |
| `R3-O56` | `current` | 2 | `SDS` | 0.3176 | 37.8 | 30 |
| `R3-O56` | `current` | 2 | `WDS` | 0.3333 | 118.0 | 36 |
| `R3-O56` | `current` | 2 | `D26` | 0.5225 | 24.3 | 46 |

## Prompt comparison, round 4 (1 January 2027)

Practice scores, set up as in rounds 1 to 3, at most 36 at once on one VM,
graded by the Opus 5.5 judge. The logs of round 3 showed requirement lines
grouped together and marked PASS without proof, checks that reused the design
code, and concerns left as caveats. Each new prompt keeps `fix_6`'s rule (save
a design that passes every line before making it cheaper or smaller) and adds
one remedy: `fix_7` marks each line PASS, FAIL or UNSURE and never counts
UNSURE as PASS, `fix_8` checks the saved deliverables with new code and checks
the requirements register both ways, and `fix_9` checks that the deliverables
agree with each other and counts any caveat as FAIL. They are built on
`step_by_step` and are not in the repo. `current` ran tries 5 and 6 so it has
six tries.

**No clear winner, so the entry's prompt stays as it is.**

| Prompt | Tries | `SDS`, `WDS`, `D26` | `MVCS`, `CWFP`, `HRLCC` | All six | Without `HRLCC` | Mean try spread |
|---|---:|---:|---:|---:|---:|---:|
| `current` | 6 | 0.2926 | 0.4311 | 0.3619 | 0.3265 | 0.1014 |
| `fix_9` | 2 | 0.3015 | 0.4167 | 0.3591 | 0.3230 | 0.0628 |
| `fix_7` | 2 | 0.2956 | 0.4143 | 0.3550 | 0.3181 | 0.0654 |
| `fix_8` | 2 | 0.3174 | 0.3592 | 0.3383 | 0.3288 | 0.0142 |

| Prompt | `SDS` | `WDS` | `D26` | `MVCS` | `CWFP` | `HRLCC` |
|---|---:|---:|---:|---:|---:|---:|
| `current` (6 tries) | 0.0370 | 0.0444 | 0.0568 | 0.0419 | 0.1214 | 0.3071 |
| `fix_7` | 0.0118 | 0.0381 | 0.0265 | 0.0089 | 0.0000 | 0.3071 |
| `fix_8` | 0.0353 | 0.0016 | 0.0215 | 0.0243 | 0.0028 | 0.0000 |
| `fix_9` | 0.0000 | 0.0254 | 0.0165 | 0.0276 | 0.0000 | 0.3071 |

- `HRLCC` again lands on about 0.39 or about 0.69 whatever the prompt;
  `current` got the high one in three of six tries. Without it the four
  prompts are within 0.011 of each other.
- `fix_8` is best on the first three questions (+0.025 over `current`), less
  than `current`'s spread there (0.046).
- All 48 runs were measured and no model call failed. 36 ran at once; `R4-C`
  started when `R4-9` ended. Round 4 used 44,894 included Copilot credits.

**Opus 5.6 graded again by the Opus 5.5 judge.** The six `R3-O56` answers
were graded again with the kit's `--regrade` replay, on copies of the run
folders, with `claude-opus-5.5` as judge. All six scores came back the same
to six decimals (mean 0.4106). The graders of `SDS`, `WDS` and `D26` are
code checks and never call the judge model, so the round 3 comparison (Opus
5.6 0.4106 against Opus 5.5 0.2926 over six tries) was already like for
like. The entry's model did not change.

| Session | Prompt | Try | Task | Score | Minutes | Model turns |
|---|---|---:|---|---:|---:|---:|
| `R4-7` | `fix_7` | 1 | `SDS` | 0.3059 | 43.6 | 75 |
| `R4-7` | `fix_7` | 1 | `WDS` | 0.2889 | 63.9 | 95 |
| `R4-7` | `fix_7` | 1 | `D26` | 0.2805 | 36.6 | 142 |
| `R4-7` | `fix_7` | 1 | `MVCS` | 0.3547 | 30.6 | 83 |
| `R4-7` | `fix_7` | 1 | `CWFP` | 0.3444 | 97.4 | 135 |
| `R4-7` | `fix_7` | 1 | `HRLCC` | 0.3857 | 36.5 | 85 |
| `R4-7` | `fix_7` | 2 | `SDS` | 0.3176 | 26.6 | 60 |
| `R4-7` | `fix_7` | 2 | `WDS` | 0.3270 | 70.4 | 109 |
| `R4-7` | `fix_7` | 2 | `D26` | 0.2540 | 43.2 | 122 |
| `R4-7` | `fix_7` | 2 | `MVCS` | 0.3635 | 33.0 | 68 |
| `R4-7` | `fix_7` | 2 | `CWFP` | 0.3444 | 33.7 | 85 |
| `R4-7` | `fix_7` | 2 | `HRLCC` | 0.6929 | 32.2 | 96 |
| `R4-8` | `fix_8` | 1 | `SDS` | 0.3042 | 39.1 | 78 |
| `R4-8` | `fix_8` | 1 | `WDS` | 0.2968 | 57.0 | 80 |
| `R4-8` | `fix_8` | 1 | `D26` | 0.3451 | 40.4 | 148 |
| `R4-8` | `fix_8` | 1 | `MVCS` | 0.3338 | 40.9 | 93 |
| `R4-8` | `fix_8` | 1 | `CWFP` | 0.3444 | 97.7 | 73 |
| `R4-8` | `fix_8` | 1 | `HRLCC` | 0.3857 | 54.9 | 117 |
| `R4-8` | `fix_8` | 2 | `SDS` | 0.3395 | 35.4 | 75 |
| `R4-8` | `fix_8` | 2 | `WDS` | 0.2952 | 63.6 | 67 |
| `R4-8` | `fix_8` | 2 | `D26` | 0.3236 | 39.6 | 144 |
| `R4-8` | `fix_8` | 2 | `MVCS` | 0.3581 | 31.8 | 76 |
| `R4-8` | `fix_8` | 2 | `CWFP` | 0.3472 | 69.8 | 98 |
| `R4-8` | `fix_8` | 2 | `HRLCC` | 0.3857 | 47.0 | 105 |
| `R4-9` | `fix_9` | 1 | `SDS` | 0.3176 | 36.2 | 83 |
| `R4-9` | `fix_9` | 1 | `WDS` | 0.2698 | 58.6 | 81 |
| `R4-9` | `fix_9` | 1 | `D26` | 0.3125 | 33.1 | 107 |
| `R4-9` | `fix_9` | 1 | `MVCS` | 0.3526 | 34.0 | 64 |
| `R4-9` | `fix_9` | 1 | `CWFP` | 0.3444 | 51.3 | 99 |
| `R4-9` | `fix_9` | 1 | `HRLCC` | 0.3857 | 63.3 | 130 |
| `R4-9` | `fix_9` | 2 | `SDS` | 0.3176 | 30.8 | 63 |
| `R4-9` | `fix_9` | 2 | `WDS` | 0.2952 | 71.0 | 109 |
| `R4-9` | `fix_9` | 2 | `D26` | 0.2960 | 59.1 | 138 |
| `R4-9` | `fix_9` | 2 | `MVCS` | 0.3802 | 35.5 | 80 |
| `R4-9` | `fix_9` | 2 | `CWFP` | 0.3444 | 41.2 | 65 |
| `R4-9` | `fix_9` | 2 | `HRLCC` | 0.6929 | 34.1 | 104 |
| `R4-C` | `current` | 5 | `SDS` | 0.3160 | 27.6 | 66 |
| `R4-C` | `current` | 5 | `WDS` | 0.2698 | 42.5 | 73 |
| `R4-C` | `current` | 5 | `D26` | 0.3043 | 32.9 | 144 |
| `R4-C` | `current` | 5 | `MVCS` | 0.3658 | 22.1 | 63 |
| `R4-C` | `current` | 5 | `CWFP` | 0.4658 | 36.2 | 68 |
| `R4-C` | `current` | 5 | `HRLCC` | 0.6929 | 25.6 | 90 |
| `R4-C` | `current` | 6 | `SDS` | 0.2824 | 27.1 | 73 |
| `R4-C` | `current` | 6 | `WDS` | 0.3143 | 42.1 | 64 |
| `R4-C` | `current` | 6 | `D26` | 0.2945 | 29.8 | 129 |
| `R4-C` | `current` | 6 | `MVCS` | 0.3743 | 23.4 | 71 |
| `R4-C` | `current` | 6 | `CWFP` | 0.3444 | 44.3 | 77 |
| `R4-C` | `current` | 6 | `HRLCC` | 0.6929 | 26.4 | 101 |

## Prompt comparison, round 5 (1 January 2027)

Practice scores, set up as in rounds 1 to 4, 36 at once on one VM. From this
round `current` is not run again; new prompts are compared with its six
pooled tries. The new prompts target the kinds of grader items most often lost
on `SDS`, `WDS` and `D26` (design checks that fail, and checks missing from the
requirements register): `fix_10` writes its own check script from the sources
before designing, `fix_11` lists every clause of the sources and maps it both
ways to requirements, deliverables and register rows, and `fix_12` first makes
the design pass every requirement and only then improves it. They are built on
`step_by_step` and are not in the repo.

**No clear winner, so the entry's prompt stays as it is.**

| Prompt | Tries | `SDS`, `WDS`, `D26` | `MVCS`, `CWFP`, `HRLCC` | All six | Without `HRLCC` | Mean try spread |
|---|---:|---:|---:|---:|---:|---:|
| `current` | 6 | 0.2926 | 0.4311 | 0.3619 | 0.3265 | 0.1014 |
| `fix_11` | 2 | 0.3241 | 0.3663 | 0.3452 | 0.3371 | 0.0359 |
| `fix_10` | 2 | 0.3050 | 0.3587 | 0.3319 | 0.3211 | 0.0123 |
| `fix_12` | 2 | 0.2891 | 0.3618 | 0.3255 | 0.3134 | 0.0401 |

- `fix_11` leads on the first three questions mostly because of one `D26` try
  (0.4619), the first run of those three questions to pass any hard check.
  Without `HRLCC` it leads `current` by 0.011, less than `current`'s spread.
- `HRLCC` got the low score (about 0.39) in all six round 5 tries.
- All 36 runs were measured and no model call failed. Round 5 used 32,014
  included Copilot credits.

| Session | Prompt | Try | Task | Score | Minutes | Model turns |
|---|---|---:|---|---:|---:|---:|
| `R5-10` | `fix_10` | 1 | `SDS` | 0.3176 | 27.4 | 66 |
| `R5-10` | `fix_10` | 1 | `WDS` | 0.3175 | 56.3 | 67 |
| `R5-10` | `fix_10` | 1 | `D26` | 0.2822 | 38.3 | 163 |
| `R5-10` | `fix_10` | 1 | `MVCS` | 0.3600 | 24.6 | 68 |
| `R5-10` | `fix_10` | 1 | `CWFP` | 0.3361 | 39.0 | 68 |
| `R5-10` | `fix_10` | 1 | `HRLCC` | 0.3857 | 39.6 | 87 |
| `R5-10` | `fix_10` | 2 | `SDS` | 0.3412 | 39.2 | 77 |
| `R5-10` | `fix_10` | 2 | `WDS` | 0.2905 | 140.2 | 79 |
| `R5-10` | `fix_10` | 2 | `D26` | 0.2809 | 34.4 | 117 |
| `R5-10` | `fix_10` | 2 | `MVCS` | 0.3433 | 25.9 | 55 |
| `R5-10` | `fix_10` | 2 | `CWFP` | 0.3417 | 44.6 | 79 |
| `R5-10` | `fix_10` | 2 | `HRLCC` | 0.3857 | 41.4 | 103 |
| `R5-11` | `fix_11` | 1 | `SDS` | 0.3059 | 28.4 | 77 |
| `R5-11` | `fix_11` | 1 | `WDS` | 0.3095 | 43.6 | 88 |
| `R5-11` | `fix_11` | 1 | `D26` | 0.2795 | 36.8 | 116 |
| `R5-11` | `fix_11` | 1 | `MVCS` | 0.3688 | 27.6 | 65 |
| `R5-11` | `fix_11` | 1 | `CWFP` | 0.3417 | 33.9 | 81 |
| `R5-11` | `fix_11` | 1 | `HRLCC` | 0.3857 | 32.0 | 84 |
| `R5-11` | `fix_11` | 2 | `SDS` | 0.2941 | 24.9 | 67 |
| `R5-11` | `fix_11` | 2 | `WDS` | 0.2937 | 52.7 | 94 |
| `R5-11` | `fix_11` | 2 | `D26` | 0.4619 | 34.5 | 117 |
| `R5-11` | `fix_11` | 2 | `MVCS` | 0.3742 | 28.4 | 69 |
| `R5-11` | `fix_11` | 2 | `CWFP` | 0.3417 | 39.5 | 78 |
| `R5-11` | `fix_11` | 2 | `HRLCC` | 0.3857 | 40.9 | 114 |
| `R5-12` | `fix_12` | 1 | `SDS` | 0.3176 | 40.4 | 64 |
| `R5-12` | `fix_12` | 1 | `WDS` | 0.3175 | 76.7 | 72 |
| `R5-12` | `fix_12` | 1 | `D26` | 0.2936 | 33.8 | 110 |
| `R5-12` | `fix_12` | 1 | `MVCS` | 0.3194 | 32.7 | 68 |
| `R5-12` | `fix_12` | 1 | `CWFP` | 0.3722 | 48.0 | 84 |
| `R5-12` | `fix_12` | 1 | `HRLCC` | 0.3857 | 47.3 | 109 |
| `R5-12` | `fix_12` | 2 | `SDS` | 0.2706 | 28.5 | 72 |
| `R5-12` | `fix_12` | 2 | `WDS` | 0.2381 | 74.7 | 77 |
| `R5-12` | `fix_12` | 2 | `D26` | 0.2971 | 34.9 | 125 |
| `R5-12` | `fix_12` | 2 | `MVCS` | 0.3830 | 39.7 | 95 |
| `R5-12` | `fix_12` | 2 | `CWFP` | 0.3250 | 31.2 | 61 |
| `R5-12` | `fix_12` | 2 | `HRLCC` | 0.3857 | 42.8 | 127 |

## Prompt comparison, round 6 (1 January 2027)

Practice scores, set up as in round 5: 36 at once on one VM, new prompts
compared with `current`'s six pooled tries. All three are built on
`step_by_step` and are not in the repo: `fix_13` has the agent write an
independent check script and test it on deliberately broken copies,
`fix_14` checks every graded item separately, and `fix_15` maps each clause
of the sources both ways and fixes the register's format.

**No winner, so the entry's prompt stays as it is.**

| Prompt | Tries | `SDS`, `WDS`, `D26` | `MVCS`, `CWFP`, `HRLCC` | All six | Without `HRLCC` | Mean try spread |
|---|---:|---:|---:|---:|---:|---:|
| `current` | 6 | 0.2926 | 0.4311 | 0.3619 | 0.3265 | 0.1014 |
| `fix_14` | 2 | 0.2928 | 0.4281 | 0.3604 | 0.3247 | 0.0887 |
| `fix_15` | 2 | 0.2866 | 0.3558 | 0.3212 | 0.3083 | 0.0178 |
| `fix_13` | 2 | 0.2294 | 0.1276 | 0.1785 | 0.2142 | 0.1539 |

- `fix_14` ties `current`: +0.0002 on the first three questions, -0.0015 on
  all six.
- `fix_13` is not a fair score. All 12 of its runs were stopped by the
  adapter's credit cap (the 25,000-credit session limit, and the
  2,500-credit per-task limit for some), so several answers were cut short
  or missing. It used the most credits of any prompt so far.
- No `SDS` or `WDS` run passed a hard check; this has held since round 3.
- All 36 runs were measured. Round 6 used 56,323 included Copilot credits.

| Session | Prompt | Try | Task | Score | Minutes | Model turns |
|---|---|---:|---|---:|---:|---:|
| `R6-13` | `fix_13` | 1 | `SDS` | 0.3042 | 39.1 | 53 |
| `R6-13` | `fix_13` | 1 | `WDS` | 0.3095 | 40.4 | 41 |
| `R6-13` | `fix_13` | 1 | `D26` | 0.0000 | 37.8 | 63 |
| `R6-13` | `fix_13` | 1 | `MVCS` | 0.3519 | 39.3 | 61 |
| `R6-13` | `fix_13` | 1 | `CWFP` | 0.3417 | 39.1 | 46 |
| `R6-13` | `fix_13` | 1 | `HRLCC` | 0.0000 | 38.8 | 74 |
| `R6-13` | `fix_13` | 2 | `SDS` | 0.2706 | 40.2 | 54 |
| `R6-13` | `fix_13` | 2 | `WDS` | 0.2667 | 39.7 | 49 |
| `R6-13` | `fix_13` | 2 | `D26` | 0.2253 | 37.3 | 82 |
| `R6-13` | `fix_13` | 2 | `MVCS` | 0.0722 | 38.1 | 51 |
| `R6-13` | `fix_13` | 2 | `CWFP` | 0.0000 | 39.7 | 22 |
| `R6-13` | `fix_13` | 2 | `HRLCC` | 0.0000 | 40.6 | 77 |
| `R6-14` | `fix_14` | 1 | `SDS` | 0.2941 | 41.4 | 82 |
| `R6-14` | `fix_14` | 1 | `WDS` | 0.3016 | 106.8 | 93 |
| `R6-14` | `fix_14` | 1 | `D26` | 0.2556 | 37.9 | 127 |
| `R6-14` | `fix_14` | 1 | `MVCS` | 0.3609 | 34.9 | 90 |
| `R6-14` | `fix_14` | 1 | `CWFP` | 0.3417 | 55.8 | 82 |
| `R6-14` | `fix_14` | 1 | `HRLCC` | 0.3857 | 35.2 | 120 |
| `R6-14` | `fix_14` | 2 | `SDS` | 0.3059 | 43.9 | 83 |
| `R6-14` | `fix_14` | 2 | `WDS` | 0.2984 | 43.5 | 83 |
| `R6-14` | `fix_14` | 2 | `D26` | 0.3011 | 30.9 | 117 |
| `R6-14` | `fix_14` | 2 | `MVCS` | 0.3211 | 29.8 | 79 |
| `R6-14` | `fix_14` | 2 | `CWFP` | 0.4669 | 38.5 | 79 |
| `R6-14` | `fix_14` | 2 | `HRLCC` | 0.6921 | 43.4 | 113 |
| `R6-15` | `fix_15` | 1 | `SDS` | 0.2824 | 48.9 | 74 |
| `R6-15` | `fix_15` | 1 | `WDS` | 0.2921 | 95.5 | 110 |
| `R6-15` | `fix_15` | 1 | `D26` | 0.2649 | 44.7 | 103 |
| `R6-15` | `fix_15` | 1 | `MVCS` | 0.3195 | 43.1 | 72 |
| `R6-15` | `fix_15` | 1 | `CWFP` | 0.3389 | 60.8 | 87 |
| `R6-15` | `fix_15` | 1 | `HRLCC` | 0.3857 | 49.9 | 113 |
| `R6-15` | `fix_15` | 2 | `SDS` | 0.2924 | 59.1 | 85 |
| `R6-15` | `fix_15` | 2 | `WDS` | 0.2825 | 110.1 | 77 |
| `R6-15` | `fix_15` | 2 | `D26` | 0.3055 | 51.8 | 127 |
| `R6-15` | `fix_15` | 2 | `MVCS` | 0.3658 | 45.1 | 75 |
| `R6-15` | `fix_15` | 2 | `CWFP` | 0.3389 | 60.6 | 105 |
| `R6-15` | `fix_15` | 2 | `HRLCC` | 0.3857 | 63.4 | 112 |

## Prompt comparison, round 7 (1 January 2027)

Practice scores on a new dev model: the search runs used
`claude-sonnet-5.6` through the Copilot adapter, not `claude-opus-5.5`.
That makes them cheaper, so `current` could have six real tries in the same
batch. Four questions (`SDS`, `WDS`, `D26`, `MVCS`), 36 runs at once on one
VM: `current` six times, and three new prompts, written from scratch and
not in the repo, once each. `r7_register` makes the agent check its
register against the sources and the checks it ran, `r7_reproduce` has it
recompute every reported value, and `r7_integrity` combines both and keeps
the existing layout.

**No winner, so the entry's prompt stays as it is.** A new prompt counts as
better only if it beats `current`'s mean by more than `current`'s own
try-to-try spread on a question; none did on any question.

| Prompt | Tries | `SDS` | `WDS` | `D26` | `MVCS` | `SDS`, `WDS`, `D26` | All four |
|---|---:|---:|---:|---:|---:|---:|---:|
| `current` (mean) | 6 | 0.3056 | 0.2897 | 0.4025 | 0.2450 | 0.3326 | 0.3107 |
| `current` spread (max - min) | 6 | 0.0487 | 0.0746 | 0.1847 | 0.4129 | | |
| `r7_register` | 1 | 0.2941 | 0.3429 | 0.5073 | 0.0000 | 0.3814 | 0.2861 |
| `r7_reproduce` | 1 | 0.3059 | 0.2762 | 0.5240 | 0.0000 | 0.3687 | 0.2765 |
| `r7_integrity` | 1 | 0.3059 | 0.2794 | 0.3528 | 0.3519 | 0.3127 | 0.3225 |

- `r7_register` leads on the first three questions (+0.049), but that is
  inside the spread, and it scored 0 on `MVCS`.
- `current` on the first three questions: 0.3326 with `claude-sonnet-5.6`,
  0.4106 with `claude-opus-5.6` (2 tries) and 0.2926 with
  `claude-opus-5.5` (6 tries). Sonnet scores are not comparable with the
  entry's model and do not change it.
- The judge does not matter for these four questions: `MVCS`'s grader made
  no model calls, and regrading its 8 earlier answers with a
  `claude-opus-5.5` judge gave the same scores.
- No `SDS` or `WDS` run passed a hard check; this has held since round 3.
- All 36 runs were measured. One (`current` try 2, `SDS`) reached the
  adapter's 2,500-credit per-task limit after 238 minutes and was graded
  from the answer it had saved. Round 7 used 25,743 included Copilot
  credits.

| Session | Prompt | Try | Task | Score | Minutes | Model turns |
|---|---|---:|---|---:|---:|---:|
| `R7-C` | `current` | 1 | `SDS` | 0.3176 | 39.7 | 42 |
| `R7-C` | `current` | 1 | `WDS` | 0.2587 | 129.3 | 46 |
| `R7-C` | `current` | 1 | `D26` | 0.3382 | 35.8 | 77 |
| `R7-C` | `current` | 1 | `MVCS` | 0.3447 | 57.5 | 80 |
| `R7-C` | `current` | 2 | `SDS` | 0.3176 | 238.2 | 77 |
| `R7-C` | `current` | 2 | `WDS` | 0.3111 | 91.4 | 53 |
| `R7-C` | `current` | 2 | `D26` | 0.5229 | 35.2 | 83 |
| `R7-C` | `current` | 2 | `MVCS` | 0.0000 | 21.6 | 34 |
| `R7-C` | `current` | 3 | `SDS` | 0.2807 | 67.5 | 50 |
| `R7-C` | `current` | 3 | `WDS` | 0.3333 | 90.5 | 44 |
| `R7-C` | `current` | 3 | `D26` | 0.4990 | 30.7 | 84 |
| `R7-C` | `current` | 3 | `MVCS` | 0.3578 | 36.1 | 53 |
| `R7-C` | `current` | 4 | `SDS` | 0.3059 | 114.5 | 68 |
| `R7-C` | `current` | 4 | `WDS` | 0.2778 | 140.9 | 58 |
| `R7-C` | `current` | 4 | `D26` | 0.3579 | 38.9 | 90 |
| `R7-C` | `current` | 4 | `MVCS` | 0.0000 | 20.9 | 29 |
| `R7-C` | `current` | 5 | `SDS` | 0.2824 | 84.7 | 62 |
| `R7-C` | `current` | 5 | `WDS` | 0.2667 | 106.6 | 54 |
| `R7-C` | `current` | 5 | `D26` | 0.3419 | 40.2 | 99 |
| `R7-C` | `current` | 5 | `MVCS` | 0.3547 | 43.4 | 64 |
| `R7-C` | `current` | 6 | `SDS` | 0.3294 | 24.7 | 52 |
| `R7-C` | `current` | 6 | `WDS` | 0.2905 | 117.3 | 43 |
| `R7-C` | `current` | 6 | `D26` | 0.3549 | 39.0 | 102 |
| `R7-C` | `current` | 6 | `MVCS` | 0.4129 | 41.1 | 70 |
| `R7-reg` | `r7_register` | 1 | `SDS` | 0.2941 | 40.6 | 51 |
| `R7-reg` | `r7_register` | 1 | `WDS` | 0.3429 | 115.2 | 42 |
| `R7-reg` | `r7_register` | 1 | `D26` | 0.5073 | 60.0 | 98 |
| `R7-reg` | `r7_register` | 1 | `MVCS` | 0.0000 | 20.9 | 30 |
| `R7-rep` | `r7_reproduce` | 1 | `SDS` | 0.3059 | 79.0 | 62 |
| `R7-rep` | `r7_reproduce` | 1 | `WDS` | 0.2762 | 164.1 | 42 |
| `R7-rep` | `r7_reproduce` | 1 | `D26` | 0.5240 | 45.6 | 85 |
| `R7-rep` | `r7_reproduce` | 1 | `MVCS` | 0.0000 | 27.4 | 30 |
| `R7-int` | `r7_integrity` | 1 | `SDS` | 0.3059 | 59.3 | 48 |
| `R7-int` | `r7_integrity` | 1 | `WDS` | 0.2794 | 132.0 | 49 |
| `R7-int` | `r7_integrity` | 1 | `D26` | 0.3528 | 38.8 | 86 |
| `R7-int` | `r7_integrity` | 1 | `MVCS` | 0.3519 | 38.5 | 61 |

## Prompt comparison, round 8 (1-2 January 2027)

Practice scores with `claude-sonnet-5.6`, the same four questions, and
`current`'s six round 7 tries as the baseline (no new `current` runs). 24
runs at once on one VM: three new prompts once each, and `r7_register`
three more times to check its round 7 lead. `r8_a` lets the submitted
register drive which checks run, `r8_b` builds every reported result from
a computed row, and `r8_c` is a minimal change with a structural check. All
three also tell the agent not to stop early or hand in placeholder files.

**No winner, so the entry's prompt stays as it is.** No prompt beat
`current`'s mean by more than `current`'s spread on any question.

| Prompt | Tries | `SDS` | `WDS` | `D26` | `MVCS` | `SDS`, `WDS`, `D26` | All four |
|---|---:|---:|---:|---:|---:|---:|---:|
| `current` (round 7 mean) | 6 | 0.3056 | 0.2897 | 0.4025 | 0.2450 | 0.3326 | 0.3107 |
| `current` spread (max - min) | 6 | 0.0487 | 0.0746 | 0.1847 | 0.4129 | | |
| `r7_register` (mean, round 7 + 8) | 4 | 0.3029 | 0.3222 | 0.4296 | 0.0865 | 0.3516 | 0.2853 |
| `r8_a` | 1 | 0.2824 | 0.2794 | 0.3425 | 0.3392 | 0.3014 | 0.3109 |
| `r8_b` | 1 | 0.3176 | 0.2556 | 0.3455 | 0.3475 | 0.3062 | 0.3165 |
| `r8_c` | 1 | 0.2824 | 0.2762 | 0.3427 | 0.3332 | 0.3004 | 0.3086 |

- `r7_register`'s lead did not hold up. Over 4 tries it scores 0.3516 on
  the first three questions, against 0.3326 for `current`. That gap is
  about one standard error, well inside `current`'s own try-to-try range
  (0.297-0.384). It scored 0 on `MVCS` in 3 of 4 tries, so it is behind
  on all four questions.
- Those `MVCS` zeros happen when the agent stops after about 20-30 minutes
  and hands in an empty register and a placeholder report. This happened
  in 2 of 6 `current` tries, 3 of 4 `r7_register` tries, and none of the
  three new prompts. The new "do not stop early" wording is the one clear
  gain this round, but these are single tries.
- The new prompts' targets did not move: `SDS` register hard recall
  0.67-0.73 (`current` 0.63-0.83), `WDS` agreement failures stayed at the
  21-failure pattern, and `WDS` geometry failures stayed at 7 of 7 items.
  The `D26` format losses were 0-4 (`current` 1-10).
- All 24 runs were measured, none reached the 2,500-credit per-task limit,
  and round 8 used 15,470 included Copilot credits. A first launch of the
  three new prompts was stopped before any model call, because the prompt
  files changed just after it started. It was restarted with the final
  files.

| Session | Prompt | Try | Task | Score | Minutes | Model turns |
|---|---|---:|---|---:|---:|---:|
| `R8-reg` | `r7_register` | 2 | `SDS` | 0.3176 | 70.6 | 61 |
| `R8-reg` | `r7_register` | 2 | `WDS` | 0.3127 | 145.6 | 57 |
| `R8-reg` | `r7_register` | 2 | `D26` | 0.4953 | 32.6 | 85 |
| `R8-reg` | `r7_register` | 2 | `MVCS` | 0.0000 | 19.1 | 29 |
| `R8-reg` | `r7_register` | 3 | `SDS` | 0.2824 | 158.6 | 55 |
| `R8-reg` | `r7_register` | 3 | `WDS` | 0.2651 | 72.4 | 39 |
| `R8-reg` | `r7_register` | 3 | `D26` | 0.3564 | 40.6 | 99 |
| `R8-reg` | `r7_register` | 3 | `MVCS` | 0.3461 | 27.0 | 56 |
| `R8-reg` | `r7_register` | 4 | `SDS` | 0.3176 | 51.3 | 56 |
| `R8-reg` | `r7_register` | 4 | `WDS` | 0.3683 | 187.2 | 52 |
| `R8-reg` | `r7_register` | 4 | `D26` | 0.3593 | 39.3 | 103 |
| `R8-reg` | `r7_register` | 4 | `MVCS` | 0.0000 | 29.1 | 26 |
| `R8-a` | `r8_a` | 1 | `SDS` | 0.2824 | 104.5 | 53 |
| `R8-a` | `r8_a` | 1 | `WDS` | 0.2794 | 133.7 | 59 |
| `R8-a` | `r8_a` | 1 | `D26` | 0.3425 | 28.7 | 70 |
| `R8-a` | `r8_a` | 1 | `MVCS` | 0.3392 | 43.9 | 49 |
| `R8-b` | `r8_b` | 1 | `SDS` | 0.3176 | 101.2 | 66 |
| `R8-b` | `r8_b` | 1 | `WDS` | 0.2556 | 211.8 | 55 |
| `R8-b` | `r8_b` | 1 | `D26` | 0.3455 | 31.7 | 88 |
| `R8-b` | `r8_b` | 1 | `MVCS` | 0.3475 | 33.5 | 46 |
| `R8-c` | `r8_c` | 1 | `SDS` | 0.2824 | 35.8 | 56 |
| `R8-c` | `r8_c` | 1 | `WDS` | 0.2762 | 124.2 | 47 |
| `R8-c` | `r8_c` | 1 | `D26` | 0.3427 | 27.9 | 69 |
| `R8-c` | `r8_c` | 1 | `MVCS` | 0.3332 | 29.0 | 45 |

## Prompt comparison, round 9 (2 January 2027)

Practice scores with `claude-sonnet-5.6`, the same four questions, and
`current`'s six round 7 tries as the baseline. `r9_guard` is `current` plus
one sentence from round 8 that tells the agent not to stop early or hand in
placeholder files. It ran 3 times on each question, 12 runs at once.

**No winner, so the entry's prompt stays as it is.** The rule for a winner
is a better four-question mean, beyond try-to-try noise, with the first three
questions no worse. `r9_guard`'s lead is too small to be more than noise, so
no `claude-opus-5.5` check was run.

| Prompt | Tries | `SDS` | `WDS` | `D26` | `MVCS` | `SDS`, `WDS`, `D26` | All four |
|---|---:|---:|---:|---:|---:|---:|---:|
| `current` (round 7 mean) | 6 | 0.3056 | 0.2897 | 0.4025 | 0.2450 | 0.3326 | 0.3107 |
| `current` spread (max - min) | 6 | 0.0487 | 0.0746 | 0.1847 | 0.4129 | | |
| `r9_guard` (mean) | 3 | 0.2941 | 0.2799 | 0.4169 | 0.3530 | 0.3303 | 0.3360 |

- All-four mean per try: `r9_guard` 0.316, 0.357 and 0.335, against
  0.235-0.368 for `current`. The gap of +0.025 is about 1.3 standard
  errors, which is inside noise. On the first three questions the gap is
  -0.002, about 0.1 standard errors.
- The whole lead comes from `MVCS`, where the agent did not stop early in any
  of the 3 tries. `current` stopped early and scored 0 in 2 of its 6 tries.
  Over rounds 8 and 9 the added sentence has been used 6 times on `MVCS`
  with no early stop.
- All 12 runs were measured, none reached the 2,500-credit per-task limit,
  and round 9 used 7,544 included Copilot credits.

| Session | Prompt | Try | Task | Score | Minutes | Model turns |
|---|---|---:|---|---:|---:|---:|
| `R9-guard` | `r9_guard` | 1 | `SDS` | 0.2941 | 40.7 | 51 |
| `R9-guard` | `r9_guard` | 1 | `WDS` | 0.2698 | 122.7 | 44 |
| `R9-guard` | `r9_guard` | 1 | `D26` | 0.3522 | 30.4 | 85 |
| `R9-guard` | `r9_guard` | 1 | `MVCS` | 0.3465 | 24.2 | 52 |
| `R9-guard` | `r9_guard` | 2 | `SDS` | 0.2706 | 58.6 | 90 |
| `R9-guard` | `r9_guard` | 2 | `WDS` | 0.2698 | 109.5 | 44 |
| `R9-guard` | `r9_guard` | 2 | `D26` | 0.5352 | 26.6 | 75 |
| `R9-guard` | `r9_guard` | 2 | `MVCS` | 0.3519 | 26.3 | 47 |
| `R9-guard` | `r9_guard` | 3 | `SDS` | 0.3176 | 67.3 | 76 |
| `R9-guard` | `r9_guard` | 3 | `WDS` | 0.3000 | 142.2 | 42 |
| `R9-guard` | `r9_guard` | 3 | `D26` | 0.3633 | 27.3 | 83 |
| `R9-guard` | `r9_guard` | 3 | `MVCS` | 0.3606 | 29.7 | 53 |

## Prompt comparison, round 10 (2 January 2027)

Practice scores on the same four questions. `r9_guard` from round 9 is now
the prompt to beat in the `claude-sonnet-5.6` search. Three new prompts each
add one sentence to it: `r10_format`, `r10_fromcode` and `r10_lean`. Each
ran once on each question. At the same time, `r9_guard` ran once on each
question with `claude-opus-5.5` to check whether its lead holds on the
stronger model. That made 16 runs at once.

**No change to the entry's prompt yet.** `r10_fromcode` scored clearly
above `r9_guard`, but from a single try, so round 11 runs it twice more on
`claude-sonnet-5.6` and once on `claude-opus-5.5`. `r10_format` and
`r10_lean` scored clearly worse. On `claude-opus-5.5`, `r9_guard` scored
above the earlier `current` tries; whether the entry switches is the repo
owner's decision.

| Prompt | Model | Tries | `SDS` | `WDS` | `D26` | `MVCS` | `SDS`, `WDS`, `D26` | All four |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| `r9_guard` (round 9 mean) | Sonnet 5.6 | 3 | 0.2941 | 0.2799 | 0.4169 | 0.3530 | 0.3303 | 0.3360 |
| `r10_format` | Sonnet 5.6 | 1 | 0.2706 | 0.2571 | 0.3376 | 0.3447 | 0.2885 | 0.3025 |
| `r10_fromcode` | Sonnet 5.6 | 1 | 0.3176 | 0.3000 | 0.4893 | 0.3774 | 0.3690 | 0.3711 |
| `r10_lean` | Sonnet 5.6 | 1 | 0.2588 | 0.2556 | 0.3512 | 0.3464 | 0.2885 | 0.3030 |
| `current` (earlier tries) | Opus 5.5 | 4-6 | 0.3005 | 0.2930 | 0.2876 | 0.3576 | 0.2937 | 0.3087 |
| `r9_guard` | Opus 5.5 | 1 | 0.3294 | 0.3286 | 0.2915 | 0.3530 | 0.3165 | 0.3256 |

- Against `r9_guard`'s three tries, `r10_fromcode`'s all-four gap is about
  3.6 standard errors and its first-three gap about 3.1. `r10_format` and
  `r10_lean` are both about 3.4 standard errors below on all four. One try
  can be lucky, which is why round 11 repeats it.
- On `claude-opus-5.5`, `r9_guard` beat the mean of the earlier `current`
  tries by 0.017 on all four and 0.023 on the first three. Every question
  stayed inside `current`'s try-to-try range.
- No run stopped early on `MVCS`. All 16 runs were measured, and none reached
  the 2,500-credit per-task limit. One model call dropped its connection and
  the run carried on.
- Round 10 used 12,266 included Copilot credits: 7,489 for the
  `claude-sonnet-5.6` runs and 4,777 for the `claude-opus-5.5` runs.

| Session | Prompt | Model | Task | Score | Minutes | Model turns | Credits |
|---|---|---|---|---:|---:|---:|---:|
| `R10-format` | `r10_format` | Sonnet 5.6 | `SDS` | 0.2706 | 15.9 | 54 | 291 |
| `R10-format` | `r10_format` | Sonnet 5.6 | `WDS` | 0.2571 | 72.0 | 46 | 463 |
| `R10-format` | `r10_format` | Sonnet 5.6 | `D26` | 0.3376 | 27.3 | 89 | 820 |
| `R10-format` | `r10_format` | Sonnet 5.6 | `MVCS` | 0.3447 | 23.2 | 44 | 414 |
| `R10-fromcode` | `r10_fromcode` | Sonnet 5.6 | `SDS` | 0.3176 | 116.7 | 68 | 1,147 |
| `R10-fromcode` | `r10_fromcode` | Sonnet 5.6 | `WDS` | 0.3000 | 147.9 | 50 | 560 |
| `R10-fromcode` | `r10_fromcode` | Sonnet 5.6 | `D26` | 0.4893 | 30.3 | 82 | 817 |
| `R10-fromcode` | `r10_fromcode` | Sonnet 5.6 | `MVCS` | 0.3774 | 25.9 | 56 | 480 |
| `R10-lean` | `r10_lean` | Sonnet 5.6 | `SDS` | 0.2588 | 56.6 | 42 | 432 |
| `R10-lean` | `r10_lean` | Sonnet 5.6 | `WDS` | 0.2556 | 175.3 | 50 | 722 |
| `R10-lean` | `r10_lean` | Sonnet 5.6 | `D26` | 0.3512 | 23.7 | 90 | 734 |
| `R10-lean` | `r10_lean` | Sonnet 5.6 | `MVCS` | 0.3464 | 31.8 | 45 | 508 |
| `R10-opus` | `r9_guard` | Opus 5.5 | `SDS` | 0.3294 | 43.0 | 71 | 689 |
| `R10-opus` | `r9_guard` | Opus 5.5 | `WDS` | 0.3286 | 154.4 | 90 | 2,003 |
| `R10-opus` | `r9_guard` | Opus 5.5 | `D26` | 0.2915 | 27.9 | 132 | 1,257 |
| `R10-opus` | `r9_guard` | Opus 5.5 | `MVCS` | 0.3530 | 24.4 | 63 | 829 |

## Prompt comparison, round 11 and 11b (2 January 2027)

Practice scores on the same four questions. Round 11 repeats
`r10_fromcode`, round 10's best single try. It ran twice more on
`claude-sonnet-5.6` and once on `claude-opus-5.5`. Round 11b ran at the same
time. It tried six new prompts once each on `claude-sonnet-5.6`. Each one is
`r10_fromcode` plus one sentence: `r11b_signoff`, `r11b_accept`,
`r11b_review`, `r11b_compact`, `r11b_units` and `r11b_trace`. That made
36 runs at once.

**No change to the entry's prompt yet.** The repeat tries confirm
`r10_fromcode`, but only narrowly. It is now the prompt to beat in the
`claude-sonnet-5.6` search. None of the six round 11b prompts beat it. On
`claude-opus-5.5`, `r10_fromcode` scored above the earlier `current` tries.
Whether the entry switches is the repo owner's decision.

| Prompt | Model | Tries | `SDS` | `WDS` | `D26` | `MVCS` | `SDS`, `WDS`, `D26` | All four |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| `r9_guard` (round 9 mean) | Sonnet 5.6 | 3 | 0.2941 | 0.2799 | 0.4169 | 0.3530 | 0.3303 | 0.3360 |
| `r10_fromcode` (round 11 tries) | Sonnet 5.6 | 2 | 0.3235 | 0.2452 | 0.5062 | 0.3398 | 0.3583 | 0.3537 |
| `r10_fromcode` (rounds 10 and 11) | Sonnet 5.6 | 3 | 0.3216 | 0.2635 | 0.5005 | 0.3523 | 0.3619 | 0.3595 |
| `r11b_signoff` | Sonnet 5.6 | 1 | 0.3294 | 0.2921 | 0.6629 | 0.0000 | 0.4281 | 0.3211 |
| `r11b_accept` | Sonnet 5.6 | 1 | 0.2941 | 0.2794 | 0.5172 | 0.3305 | 0.3636 | 0.3553 |
| `r11b_review` | Sonnet 5.6 | 1 | 0.2706 | 0.2889 | 0.3587 | 0.3305 | 0.3061 | 0.3122 |
| `r11b_compact` | Sonnet 5.6 | 1 | 0.3176 | 0.2968 | 0.3356 | 0.0000 | 0.3167 | 0.2375 |
| `r11b_units` | Sonnet 5.6 | 1 | 0.2471 | 0.2984 | 0.3426 | 0.3237 | 0.2960 | 0.3029 |
| `r11b_trace` | Sonnet 5.6 | 1 | 0.3059 | 0.3127 | 0.3487 | 0.3335 | 0.3224 | 0.3252 |
| `current` (earlier tries) | Opus 5.5 | 4-6 | 0.3005 | 0.2930 | 0.2876 | 0.3576 | 0.2937 | 0.3087 |
| `r9_guard` (round 10) | Opus 5.5 | 1 | 0.3294 | 0.3286 | 0.2915 | 0.3530 | 0.3165 | 0.3256 |
| `r10_fromcode` | Opus 5.5 | 1 | 0.3395 | 0.3175 | 0.3079 | 0.3746 | 0.3216 | 0.3348 |

- With all three tries, `r10_fromcode` is about 2.2 standard errors above
  `r9_guard` on all four questions and about 2.4 on the first three. That is
  just over the bar of about 2. The two round 11 tries alone were lower than
  round 10's first try, mainly on `WDS`.
- No round 11b prompt beat `r10_fromcode` on all four questions.
  `r11b_accept` roughly tied it. The other five were clearly lower.
  `r11b_signoff` had the best first-three score so far (0.4281, from `D26`),
  but it stopped early on `MVCS` and scored 0 there.
- Two of the 24 round 11b runs stopped early on `MVCS` (`r11b_signoff` and
  `r11b_compact`). None of the 12 round 11 runs did.
- On `claude-opus-5.5`, `r10_fromcode` beat the mean of the earlier `current`
  tries by 0.026 on all four and 0.028 on the first three. It was 0.009 above
  `r9_guard` on all four, from one try each, which is too close to separate.
- All 36 runs were measured. None reached the 2,500-credit per-task limit,
  and no model call failed.
- Rounds 11 and 11b used 23,658 included Copilot credits: 5,744 for the
  `r10_fromcode` `claude-sonnet-5.6` repeats, 3,189 for `claude-opus-5.5`,
  and 14,725 for round 11b. The two `r10_fromcode` repeat tries ran the same
  prompt at once, so their credits cannot be split per run.

| Session | Prompt | Model | Task | Score | Minutes | Model turns | Credits |
|---|---|---|---|---:|---:|---:|---:|
| `R11-fromcode` | `r10_fromcode` | Sonnet 5.6 | `SDS` | 0.3294 | 93.6 | 67 | — |
| `R11-fromcode` | `r10_fromcode` | Sonnet 5.6 | `SDS` | 0.3176 | 127.5 | 65 | — |
| `R11-fromcode` | `r10_fromcode` | Sonnet 5.6 | `WDS` | 0.2365 | 110.1 | 37 | — |
| `R11-fromcode` | `r10_fromcode` | Sonnet 5.6 | `WDS` | 0.2540 | 151.9 | 56 | — |
| `R11-fromcode` | `r10_fromcode` | Sonnet 5.6 | `D26` | 0.5125 | 38.0 | 93 | — |
| `R11-fromcode` | `r10_fromcode` | Sonnet 5.6 | `D26` | 0.4998 | 51.9 | 94 | — |
| `R11-fromcode` | `r10_fromcode` | Sonnet 5.6 | `MVCS` | 0.3305 | 29.3 | 46 | — |
| `R11-fromcode` | `r10_fromcode` | Sonnet 5.6 | `MVCS` | 0.3491 | 43.3 | 77 | — |
| `R11-opus` | `r10_fromcode` | Opus 5.5 | `SDS` | 0.3395 | 34.1 | 67 | 609 |
| `R11-opus` | `r10_fromcode` | Opus 5.5 | `WDS` | 0.3175 | 66.5 | 90 | 657 |
| `R11-opus` | `r10_fromcode` | Opus 5.5 | `D26` | 0.3079 | 35.9 | 110 | 1,118 |
| `R11-opus` | `r10_fromcode` | Opus 5.5 | `MVCS` | 0.3746 | 28.9 | 78 | 805 |
| `R11b-signoff` | `r11b_signoff` | Sonnet 5.6 | `SDS` | 0.3294 | 74.2 | 68 | 621 |
| `R11b-signoff` | `r11b_signoff` | Sonnet 5.6 | `WDS` | 0.2921 | 66.2 | 47 | 301 |
| `R11b-signoff` | `r11b_signoff` | Sonnet 5.6 | `D26` | 0.6629 | 30.1 | 80 | 754 |
| `R11b-signoff` | `r11b_signoff` | Sonnet 5.6 | `MVCS` | 0.0000 | 19.9 | 21 | 284 |
| `R11b-accept` | `r11b_accept` | Sonnet 5.6 | `SDS` | 0.2941 | 63.6 | 70 | 737 |
| `R11b-accept` | `r11b_accept` | Sonnet 5.6 | `WDS` | 0.2794 | 122.6 | 60 | 637 |
| `R11b-accept` | `r11b_accept` | Sonnet 5.6 | `D26` | 0.5172 | 67.5 | 86 | 835 |
| `R11b-accept` | `r11b_accept` | Sonnet 5.6 | `MVCS` | 0.3305 | 43.5 | 49 | 494 |
| `R11b-review` | `r11b_review` | Sonnet 5.6 | `SDS` | 0.2706 | 171.7 | 77 | 1,056 |
| `R11b-review` | `r11b_review` | Sonnet 5.6 | `WDS` | 0.2889 | 109.7 | 49 | 470 |
| `R11b-review` | `r11b_review` | Sonnet 5.6 | `D26` | 0.3587 | 30.3 | 73 | 643 |
| `R11b-review` | `r11b_review` | Sonnet 5.6 | `MVCS` | 0.3305 | 33.5 | 63 | 521 |
| `R11b-compact` | `r11b_compact` | Sonnet 5.6 | `SDS` | 0.3176 | 72.5 | 57 | 705 |
| `R11b-compact` | `r11b_compact` | Sonnet 5.6 | `WDS` | 0.2968 | 148.8 | 72 | 765 |
| `R11b-compact` | `r11b_compact` | Sonnet 5.6 | `D26` | 0.3356 | 35.5 | 74 | 678 |
| `R11b-compact` | `r11b_compact` | Sonnet 5.6 | `MVCS` | 0.0000 | 23.4 | 28 | 362 |
| `R11b-units` | `r11b_units` | Sonnet 5.6 | `SDS` | 0.2471 | 59.6 | 55 | 577 |
| `R11b-units` | `r11b_units` | Sonnet 5.6 | `WDS` | 0.2984 | 130.1 | 43 | 438 |
| `R11b-units` | `r11b_units` | Sonnet 5.6 | `D26` | 0.3426 | 42.8 | 92 | 886 |
| `R11b-units` | `r11b_units` | Sonnet 5.6 | `MVCS` | 0.3237 | 28.0 | 52 | 404 |
| `R11b-trace` | `r11b_trace` | Sonnet 5.6 | `SDS` | 0.3059 | 106.3 | 66 | 831 |
| `R11b-trace` | `r11b_trace` | Sonnet 5.6 | `WDS` | 0.3127 | 93.4 | 54 | 410 |
| `R11b-trace` | `r11b_trace` | Sonnet 5.6 | `D26` | 0.3487 | 42.9 | 79 | 812 |
| `R11b-trace` | `r11b_trace` | Sonnet 5.6 | `MVCS` | 0.3335 | 40.9 | 58 | 504 |

## Prompt comparison, round 12 (2-3 January 2027)

Practice scores on the same four questions. Round 12 tried eight new
prompts once each on `claude-sonnet-5.6`, `r12_1` to `r12_8`, in three
sessions of at most 12 runs. Each is compared with `r10_fromcode`'s three
`claude-sonnet-5.6` tries from rounds 10 and 11. At the same time
`r10_fromcode` ran once on `claude-opus-5.6`, and a second VM ran a first
batch of challengers: `r11b_signoff` twice on `claude-sonnet-5.6` and
`r11b_accept` once on `claude-opus-5.6`.

**No change to the entry's prompt yet.** `r12_2` beat `r10_fromcode` on
`claude-sonnet-5.6` by about 5 standard errors on all four questions, from
one try. It now runs twice on `claude-opus-5.6`, the model the entry is
moving to, before anyone proposes it for the entry.

| Prompt | Model | Tries | `SDS` | `WDS` | `D26` | `MVCS` | `SDS`, `WDS`, `D26` | All four |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| `r10_fromcode` (rounds 10 and 11) | Sonnet 5.6 | 3 | 0.3216 | 0.2635 | 0.5005 | 0.3523 | 0.3619 | 0.3595 |
| `r12_1` | Sonnet 5.6 | 1 | 0.3176 | 0.2460 | 0.3389 | 0.4164 | 0.3008 | 0.3297 |
| `r12_2` | Sonnet 5.6 | 1 | 0.3176 | 0.2905 | 0.5086 | 0.4163 | 0.3722 | 0.3832 |
| `r12_3` | Sonnet 5.6 | 1 | 0.3294 | 0.3000 | 0.3339 | 0.3335 | 0.3211 | 0.3242 |
| `r12_4` | Sonnet 5.6 | 1 | 0.2824 | 0.2825 | 0.3443 | 0.3363 | 0.3031 | 0.3114 |
| `r12_5` | Sonnet 5.6 | 1 | 0.2941 | 0.2841 | 0.5020 | 0.3491 | 0.3601 | 0.3573 |
| `r12_6` | Sonnet 5.6 | 1 | 0.2941 | 0.3032 | 0.5045 | 0.0000 | 0.3673 | 0.2754 |
| `r12_7` | Sonnet 5.6 | 1 | not measured | 0.2873 | 0.3535 | 0.3497 | — | — |
| `r12_8` | Sonnet 5.6 | 1 | 0.2824 | 0.2683 | 0.5148 | 0.3055 | 0.3552 | 0.3427 |
| `r11b_signoff` | Sonnet 5.6 | 2 | 0.2942 | 0.2865 | 0.5142 | 0.3533 | 0.3650 | 0.3621 |
| `r10_fromcode` | Opus 5.5 | 1 | 0.3395 | 0.3175 | 0.3079 | 0.3746 | 0.3216 | 0.3348 |
| `r10_fromcode` | Opus 5.6 | 1 | 0.3059 | 0.3095 | 0.8180 | 0.3579 | 0.4778 | 0.4478 |
| `r11b_accept` | Opus 5.6 | 1 | 0.3059 | 0.3175 | 0.6420 | 0.3276 | 0.4218 | 0.3982 |

- `r12_2` was 0.024 above `r10_fromcode` on all four questions (about 5.0
  standard errors) and 0.010 above on the first three (about 3.5). That
  clears the bar of about 2, but it is a single try.
- `r12_5` roughly tied `r10_fromcode`. The other five measured prompts were
  lower. `r12_6` stopped early on `MVCS` and scored 0 there; it was the only
  early stop of the 31 measured runs.
- `r12_7`'s `SDS` run is not measured, and is not counted as 0. It was still
  running after about five hours when the PC side of its session reached its
  five-hour limit and closed the model link. It was then stopped, and the
  kit marks it unmeasured. So `r12_7` has no four-question or first-three
  score.
- On `claude-opus-5.6`, `r10_fromcode` scored 0.113 above its
  `claude-opus-5.5` try on all four questions, mostly from `D26`. Both are
  single tries.
- The two `r11b_signoff` tries roughly tied `r10_fromcode` (about 0.5
  standard errors). In round 11b its one try had stopped early on `MVCS`;
  neither try here did. `r11b_accept` on `claude-opus-5.6` was 0.050 below
  `r10_fromcode` on the same model.
- None of the runs reached the 2,500-credit per-task limit, and no model call
  failed.
- Round 12 used 24,621 included Copilot credits. `r10_fromcode` on
  `claude-opus-5.6` used 3,580, and the second VM's first batch used 8,519.
  The two `r11b_signoff` tries ran the same prompt at once, so their credits
  cannot be split per run.

| Session | Prompt | Model | Task | Score | Minutes | Model turns | Credits |
|---|---|---|---|---:|---:|---:|---:|
| `R12-1` | `r12_1` | Sonnet 5.6 | `SDS` | 0.3176 | 102.4 | 73 | 1,306 |
| `R12-1` | `r12_1` | Sonnet 5.6 | `WDS` | 0.2460 | 134.5 | 53 | 663 |
| `R12-1` | `r12_1` | Sonnet 5.6 | `D26` | 0.3389 | 40.7 | 99 | 880 |
| `R12-1` | `r12_1` | Sonnet 5.6 | `MVCS` | 0.4164 | 36.6 | 56 | 526 |
| `R12-2` | `r12_2` | Sonnet 5.6 | `SDS` | 0.3176 | 146.1 | 61 | 983 |
| `R12-2` | `r12_2` | Sonnet 5.6 | `WDS` | 0.2905 | 124.2 | 53 | 478 |
| `R12-2` | `r12_2` | Sonnet 5.6 | `D26` | 0.5086 | 38.0 | 82 | 859 |
| `R12-2` | `r12_2` | Sonnet 5.6 | `MVCS` | 0.4163 | 27.4 | 43 | 391 |
| `R12-3` | `r12_3` | Sonnet 5.6 | `SDS` | 0.3294 | 127.0 | 54 | 641 |
| `R12-3` | `r12_3` | Sonnet 5.6 | `WDS` | 0.3000 | 104.7 | 49 | 526 |
| `R12-3` | `r12_3` | Sonnet 5.6 | `D26` | 0.3339 | 38.2 | 76 | 793 |
| `R12-3` | `r12_3` | Sonnet 5.6 | `MVCS` | 0.3335 | 42.9 | 67 | 545 |
| `R12-4` | `r12_4` | Sonnet 5.6 | `SDS` | 0.2824 | 53.6 | 44 | 418 |
| `R12-4` | `r12_4` | Sonnet 5.6 | `WDS` | 0.2825 | 125.1 | 46 | 505 |
| `R12-4` | `r12_4` | Sonnet 5.6 | `D26` | 0.3443 | 39.2 | 97 | 813 |
| `R12-4` | `r12_4` | Sonnet 5.6 | `MVCS` | 0.3363 | 40.1 | 62 | 510 |
| `R12-5` | `r12_5` | Sonnet 5.6 | `SDS` | 0.2941 | 224.3 | 84 | 2,163 |
| `R12-5` | `r12_5` | Sonnet 5.6 | `WDS` | 0.2841 | 139.6 | 51 | 701 |
| `R12-5` | `r12_5` | Sonnet 5.6 | `D26` | 0.5020 | 37.3 | 91 | 827 |
| `R12-5` | `r12_5` | Sonnet 5.6 | `MVCS` | 0.3491 | 67.7 | 58 | 826 |
| `R12-6` | `r12_6` | Sonnet 5.6 | `SDS` | 0.2941 | 86.9 | 57 | 692 |
| `R12-6` | `r12_6` | Sonnet 5.6 | `WDS` | 0.3032 | 116.1 | 50 | 673 |
| `R12-6` | `r12_6` | Sonnet 5.6 | `D26` | 0.5045 | 45.0 | 89 | 833 |
| `R12-6` | `r12_6` | Sonnet 5.6 | `MVCS` | 0.0000 | 26.7 | 33 | 261 |
| `R12-7` | `r12_7` | Sonnet 5.6 | `SDS` | not measured | — | — | — |
| `R12-7` | `r12_7` | Sonnet 5.6 | `WDS` | 0.2873 | 173.5 | — | — |
| `R12-7` | `r12_7` | Sonnet 5.6 | `D26` | 0.3535 | 39.1 | — | — |
| `R12-7` | `r12_7` | Sonnet 5.6 | `MVCS` | 0.3497 | 36.0 | — | — |
| `R12-8` | `r12_8` | Sonnet 5.6 | `SDS` | 0.2824 | 148.8 | 64 | 1,008 |
| `R12-8` | `r12_8` | Sonnet 5.6 | `WDS` | 0.2683 | 272.1 | 56 | 1,035 |
| `R12-8` | `r12_8` | Sonnet 5.6 | `D26` | 0.5148 | 54.0 | 98 | 874 |
| `R12-8` | `r12_8` | Sonnet 5.6 | `MVCS` | 0.3055 | 37.0 | 53 | 479 |
| `R12-opus56` | `r10_fromcode` | Opus 5.6 | `SDS` | 0.3059 | 39.4 | 27 | 626 |
| `R12-opus56` | `r10_fromcode` | Opus 5.6 | `WDS` | 0.3095 | 112.4 | 36 | 1,001 |
| `R12-opus56` | `r10_fromcode` | Opus 5.6 | `D26` | 0.8180 | 31.8 | 54 | 1,429 |
| `R12-opus56` | `r10_fromcode` | Opus 5.6 | `MVCS` | 0.3579 | 28.5 | 25 | 523 |
| `ST1-signoff` | `r11b_signoff` | Sonnet 5.6 | `SDS` | 0.2824 | 91.8 | 51 | — |
| `ST1-signoff` | `r11b_signoff` | Sonnet 5.6 | `SDS` | 0.3059 | 112.0 | 55 | — |
| `ST1-signoff` | `r11b_signoff` | Sonnet 5.6 | `WDS` | 0.2762 | 91.9 | 59 | — |
| `ST1-signoff` | `r11b_signoff` | Sonnet 5.6 | `WDS` | 0.2968 | 154.9 | 56 | — |
| `ST1-signoff` | `r11b_signoff` | Sonnet 5.6 | `D26` | 0.5185 | 28.5 | 105 | — |
| `ST1-signoff` | `r11b_signoff` | Sonnet 5.6 | `D26` | 0.5100 | 32.4 | 98 | — |
| `ST1-signoff` | `r11b_signoff` | Sonnet 5.6 | `MVCS` | 0.3603 | 71.5 | 86 | — |
| `ST1-signoff` | `r11b_signoff` | Sonnet 5.6 | `MVCS` | 0.3464 | 27.6 | 53 | — |
| `ST1-accept-opus56` | `r11b_accept` | Opus 5.6 | `SDS` | 0.3059 | 16.2 | 20 | 306 |
| `ST1-accept-opus56` | `r11b_accept` | Opus 5.6 | `WDS` | 0.3175 | 107.7 | 24 | 807 |
| `ST1-accept-opus56` | `r11b_accept` | Opus 5.6 | `D26` | 0.6420 | 23.5 | 36 | 960 |
| `ST1-accept-opus56` | `r11b_accept` | Opus 5.6 | `MVCS` | 0.3276 | 50.4 | 26 | 998 |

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
- **Credits:** Usage was `8,259.3` AI credits including the smoke call, from each session's own usage, against a cap of `12,000`. A second reading just after the last run showed `5,785`; we have not proved why.
- **Settings judgment:** the fixed rules name a missing memory cap and a different CLI version as changed settings. They do not name rebuilt task images or uneven pair starts. Before any scores, we recorded that three task images had been rebuilt as a possible source of control drift. Pair 2 began 75 s apart because the laptop was low on memory, so we judged that gap after it happened. We counted neither difference as a settings change. Counting either one would make the outcome **Cannot tell**. The late start did not meet [the general paired-launch rule](https://github.com/Vikas18597/pe-last-exam-agent/blob/72a5083ffa587b326e962f7713298672d68ae4b9/docs/experiment-architecture.md#1-threat-model-and-isolation-guarantees); this verdict applies only to the W21-7 practice screen.
- **After-the-fact checks:** leaving out both pair 2 runs gives `-0.0036` with seven valid `T1D` runs and two remaining `MVCS` controls. Using only the Dec 22 controls from the same session as `T1D` gives `-0.0770`. Neither check replaces the fixed baseline.

The four-task `N0` mean by repeat was `0.5255`, `0.5945` and `0.6735`, with
the same requested settings, subject to the run differences above. That
spread is larger than any gain tested here.

## Twelve-task baseline

The 12 dev tasks graded only by scripts, one run each on Gemini 4 Neon at
`high` effort: ten from `W18-N0`, two from `W21-2a`. These are practice runs
in GitHub Copilot CLI's loop, not the submitted agent. `Loss type` identifies
the scoring case: `gate` (a hard requirement failed in every scenario),
`half-gate` (one of two scenarios failed, leaving an unassigned residual),
`quality` (only design quality was below full) or `none`.
[Figures](docs/figures/make_figures.py) read this table.

| Short | Task ID | Plain name | Score | Checks passed in every scenario | Loss type | Ref USD | Solver time (s) |
|---|---|---|---:|---:|---|---:|---:|
| `DCSM` | `data-center-site-model` | Data-center site model | 1.000000 | 19/19 | none | 2.1250 | 783.2 |
| `DHMR-O` | `data-hall-mep-routing-offset` | Data-hall services routing, offset grid | 0.944598 | 3/3 | quality | 6.8747 | 3,739.9 |
| `DHMR` | `data-hall-mep-routing` | Data-hall services routing | 0.923636 | 3/3 | quality | 6.3133 | 2,729.8 |
| `FEM` | `frame-extension-method` | Frame extension method | 0.809200 | 30/30 | quality | 2.7154 | 1,196.8 |
| `HRLCC` | `heat-rejection-life-cycle-cost` | Cooling plant life-cycle cost | 0.692857 | 27/28 | half-gate | 4.8107 | 1,939.6 |
| `MVCS` | `mv-conveyance-study` | Medium-voltage cable routes | 0.351853 | 23/28 | gate | 7.7418 | 2,590.1 |
| `CWFP` | `cooling-water-flush-plan` | Cooling-water flushing plan | 0.325000 | 18/24 | gate | 6.0960 | 2,204.2 |
| `SDS` | `seismic-diaphragm-shear` | Seismic floor and wall forces | 0.305882 | 26/34 | gate | 5.2348 | 2,184.9 |
| `DHDT` | `data-hall-device-takeoff` | Data-hall device takeoff | 0.295652 | not recorded | gate | 9.5682 | 4,564.1 |
| `WDS` | `wind-diaphragm-shear` | Wind roof and wall forces | 0.293651 | 24/36 | gate | 4.5469 | 2,055.4 |
| `RDD` | `roof-deck-design` | Roof deck design | 0.285714 | 20/28 | gate | 6.3038 | 2,518.5 |
| `D26` | `division-26-specifications` | Electrical specifications | 0.258416 | 21/45 | gate | 5.7668 | 1,910.1 |
| **Mean** | | | **0.540538** | | | **5.6748** | **2,368.0** |

- The score uses the share passed per scenario, so it need not match the
  count of checks that passed in every scenario.
- Under the public scoring rule ([notes §7](docs/competition-notes.md#7-tasks-and-scoring))
  the 12 tasks missed 5.514 points in total. The full design-quality share
  blocked by failed gates gives an upper bound of 4.500 (81.6%, or 0.375 per
  task). Fixing a gate can also recover check credit. Of the remaining
  gap, 0.684 is from failed checks and 0.323 from design quality. Another
  0.00714 is unassigned: including it with failed checks would give 0.691
  (about 0.058 per task); the design-quality part shown is 0.027 per task.
- Cost split of the ten `W18-N0` runs: output 53.3%, uncached input 32.0%,
  cached input 14.7%.

### Four-task baseline: repeats and matching cost

The four-task Neon baseline score (`0.5817`) and cost (**`$5.76`** per task)
are each the mean of four task means, using 11 first answers. The first run
of each task alone averaged `0.5924`, `$5.1934` and `1,879.3 s`. Added cost
against the task-weighted baseline is
`+17.4%` for `W19-B-T1D` (not `+30.2%`), `+82.3%` for `W19-C-Xhigh` (not
`+102.2%`), `+6.0%` for `W20-R2-DEVG` and `+19.8%` for `W20-R4-CCEVG` (not
`+32.9%`). No verdict changes.

| Task | First-answer scores | Mean score | First-answer ref USD | Mean USD |
|---|---|---:|---|---:|
| `DCSM` | 1.000000, 1.000000, 1.000000 | 1.0000 | 2.1250, 1.6956, 1.8596 | 1.8934 |
| `HRLCC` | 0.692857, 0.981775, 0.321429 | 0.6654 | 4.8107, 6.8640, 4.7617 | 5.4788 |
| `CWFP` | 0.325000, 0.319444 | 0.3222 | 6.0960, 7.6164 | 6.8562 |
| `MVCS` | 0.351853, 0.333081, 0.332664 | 0.3392 | 7.7418, 8.4994, 10.1932 | 8.8115 |
| **Mean** | | **0.5817** | | **5.76** |

The repeats are the first answers of the two `W18-C2` attempts, graded before
any second turn. A second `CWFP` repeat is left out because its first answer
was not graded separately. Times are not averaged: the PC slept during one run.

## What went wrong, in general terms

Check-level findings from the grading records, with no task text.

- **Requirement tables left incomplete** (`SDS`, `WDS`, `D26`, `MVCS`). In
  `SDS` all 5 failed hard checks were missing table rows (16 rows); 32 of 34
  physical checks passed. In `WDS` 8 of 12 failed checks were missing or wrong
  rows; 32 of 36 physical checks passed. `MVCS` left out 11 hard rows. In `D26`
  most failures were coverage, leftover text and cross-references; 10 of 12
  electrical simulation checks passed.
- **A shared wrong assumption** (`CWFP`). Seven runs on two models recorded
  every requirement, yet none met every hard requirement in any of the six
  scenarios. The three that failed every time cover equipment capability,
  discharge quality and equipment protection. In the five harder scenarios the
  proposed cost was 35-55% below the grader's lower bound for a workable plan.
- **Two limits that pull against each other** (`HRLCC`). The `0.6929` run
  passed 27 of 28 checks in every scenario. In one scenario its energy model was slightly off and
  it missed the required savings by 2.98%, blocking up to 0.30. The remaining
  0.00714 is consistent with `0.4 × (1/28) / 2`, one missed check in one
  scenario, but the recorded score does not isolate it from design quality.
  Other runs chased more savings and broke a resource limit instead.
- **Route geometry and structures** (`MVCS`). The structures check failed in
  all seven runs reviewed, on two models.
- **Strength below demand** (`RDD`). 6 of 21 hard checks failed in all six
  scenarios. This task is held out, so we did not try to fix it.
- **Not known** (`DHDT`). The failed checks were not recorded.

## W21-1: turn by turn

The submitted agent's one capped live run (`7712cca`), on
`data-center-site-model`, produced complete deliverables. The model ran its
own checking script; the relay cutoff prevented the harness's file check.
The agent exited with an error and the run records that status, but the
graders still scored the files at 1.000. `eval/run.py` itself exited 0, and
the contest's artifact checker accepted the files later.
Model calls took 4,220 s of the 4,234 s; tools took
under 10 s. The two upstream `503` errors cost 384.8 s.
What each of turns 1-10 did is not in our summary; the log holds task content, so
it stays out of git.

| Model turns | What happened |
|---|---|
| 1-4 | Short calls with little reasoning; turn 2 made five tool calls at once |
| 5-10 | Long reasoning between tool calls; turn 7 used 30,969 of the 32,000 output tokens allowed; the slowest reply (turn 10) took 1,089.8 s (18.2 min) |
| 11 | Wrote the IFC model (10,757 bytes, 166 entities) |
| 12 | Ran its own separate checker on the model |
| 13-15 | Reopened the model and listed the output folder |
| 16 | Refused by our own `$4.50` spending guard, so there was no closing summary |

The grader found no schema or geometry errors and 17 of 17 constraints met.
Reasoning used 58,843 of the 96,694 output tokens (60.9%). 22.4% of input came
from cache, against 59.7% for the `W18-N0` practice run of the same task, which
cost `$2.1250` and took 783.2 s.
