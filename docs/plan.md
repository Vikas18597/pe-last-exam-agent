# Plan of action - PLE agent harness

**Last updated: 2026-12-20 (Wave 20 PR-3 ACP repair summary checks).**
Deadline: **2027-01-05, 23:59 UTC** (33 days from the 3 Dec plan). The
[internal submission freeze](#4-calendar) leaves about 60 hours for recovery.
Facts and sources live in
[`competition-notes.md`](competition-notes.md). Gates and owner decisions
live in [`readiness.md`](readiness.md). The Writeup plan lives in
[`writeup-outline.md`](writeup-outline.md). This file says what we will
do, in what order, and what it costs. The to-do list itself is GitHub
Issues; each work item below becomes one Issue when it starts.

## Status (20 Dec 2026)

- **Joined:** the repo owner has entered the competition. The Kaggle CLI
  shows `userHasEntered: true` (3 Dec).
- **Entry:** Wave 20 PR-1 packages the Neon foundation; see
  [notes §6](competition-notes.md#6-the-harness-interface) for the runtime
  contract and safety limits. The 14 Dec fake-model `kit check` covered
  the earlier Hydrogen package, not this Neon revision. `artifacts/`
  still await the first scored dev runs.
  Licence approval is recorded in [readiness](readiness.md#submission-release).
- **Local ACP champion & Wave 19-C / Wave 20 status:** frozen `N0` remains
  the sole Pareto-dominant local champion. The [Stage-2 manifest](../submission.yaml)
  reuses its model and effort, not its [ACP harness](../tools/acp/README.md)
  or scores. Wave 19-C closed both tracks: the offline forensics are complete
  and the `xhigh` screen stopped after the Seed-1 circuit breaker (`KILL`).
  The [run log](../runs.md) owns the local results and forensics.
  Pre-Dec-22 engineering follows a 4-PR architectural sequence leading
  into Dec 22 Azure single-lever A/B runs: **PR-1** (Stage-2 Neon foundation,
  `model_rules` Gemini family fix, 144-tool `mcp_list_tools` pagination, Wave
  19-C logging), **PR-2** ([opt-in harness features](competition-notes.md#opt-in-harness-features),
  merged), **PR-3** (shared `D-EVG` `.xlsx` verification gate and byte-exact
  snapshot/rollback wired behind default-OFF `HARNESS_D_EVG` and ACP
  `--mode d_evg`), and **PR-4** (`CC-EVG` cold-context executable verifier
  behind flags). PR-3 repair admission preserves formula caches and rejects
  malformed CSV/TSV output in both runtimes. D-EVG rollback reports success
  only after checking the final workspace generation. ACP rejects repairs
  without a nonblank final follow-up reply.
  See the [calendar](#4-calendar) for the separate code and submission freezes.
- **Offline CI:** automation is configured; setup and commands are in the
  [README](../README.md#how-to-run-things).
- **ACP practice tooling:** see the [local driver guide](../tools/acp/README.md)
  for usage accounting, workspace verification, and live prerequisites.
- **This PC:** Docker Desktop 4.101.0 is installed and its engine works
  (Hyper-V engine; `docker run hello-world` passed, 3 Dec). Its VM has
  about 2 GB memory by default; one dev slot needs 6 CPUs and 16.25 GB.
  WSL 2 is not planned. The dev tools are being tested in a Linux toolbox
  container on Docker Desktop, with nothing installed on Windows. Memory
  and image storage still wait for `runtime-location`
  ([readiness](readiness.md)).
- **Open owner decisions:** `data-permission`, `runtime-location`,
  `model-access-budget`, `submission-release`. They block scored runs and
  the final submission, not the offline work below.
- **Changed from 28 Nov:** the Copilot-runtime spike is off the critical
  path (see [Later ideas](#later-ideas)). Large paid sweeps are replaced by
  small gated experiments. The old fixed noise cutoff is dropped (§5).

## 1. Goal

1. **Stage 1:** a Writeup in the top 100. That is what gets us into the
   hidden-set run ([notes §3](competition-notes.md#3-stage-1-the-writeup-rubric-100-points)).
   Half the points (Insight 25 + Engineering reasoning 25) come from
   careful failure analysis, so we aim for evidence we can explain, not
   just a headline dev score.
2. **Stage 2:** a mean hidden score of at least 0.138 at a low cost per
   task, so we land on the score-cost Pareto frontier
   ([notes §4](competition-notes.md#4-stage-2-hidden-set-run-cost-and-the-prize-rule)).
   The frontier is not "score divided by cost": an entry is on it when no
   other entry is both cheaper (or equal) and better (or equal), with one
   strictly better.

**Strategy:** one model. The harness inspects the inputs, produces the
deliverable early, checks units, constraints and file format, and
finishes inside its budget. The packaged model and reasoning level are pinned
in [`submission.yaml`](../submission.yaml). A different model requires a
separate experiment; it is not an owner gate.

## 2. How we work

Set by the repo owner on 3 Dec.

1. **Review before build.** Every harness idea is first critiqued by two
   independent AI reviewers on different models: Claude Opus 5.5 and
   Gemini 4 Neon. Only then is it built.
2. **Practice-test after build.** Every built idea is practice-tested by
   three separate agents on Gemini 4 Neon, Gemini 4 Hydrogen and Claude
   Opus 5.5, because the competition scores harnesses across many models.
3. **Practice tests are $0.** They use invented problems, never
   competition task data. Their results are qualitative only: not a PLE
   score and not cross-model evidence for the Writeup. Scored runs need a
   separately approved model API (`model-access-budget`).
4. **One change at a time.** Each change is compared with the version
   before it under the same settings.

Work item 1 (offline fixture with a verify-before-done gate) was the
first idea reviewed. On 3 Dec both reviewers said "go, with changes";
§3 tracks its implementation and the later packaging decision.

## 3. First three work items

| # | Dates and owner | Output | Acceptance and stop rule |
|---|---|---|---|
| 1 | 3-4 Dec; implementer | **Offline fixture with a verify-before-done gate**, now implemented by the packaged baseline with a [local mock evaluator](../tests/mock_evaluator.py) and [scripted fake model](../tests/fakes.py). Invented inputs only; no PLE data, external network or real model calls. | The [offline tests](../tests/) cover protocol, cancellation, session isolation, MCP, model errors, gate behavior and cache accounting. Runtime contracts are in [notes §6](competition-notes.md#6-the-harness-interface). Passing is a mock/smoke result, **not a PLE score**. |
| 2 | 4-5 Dec; implementer and coordinator | **Readiness checklist and Writeup outline:** [`readiness.md`](readiness.md) and [`writeup-outline.md`](writeup-outline.md). Needs no environment work. | Every gate labelled confirmed, unknown or held; no task data exposed. If not done by 5 Dec, continue fixture and documentation only. |
| 3 | Earliest 5 Dec, only after every gate it needs is clear; evaluator operator | **Tiny dev pilot.** One, at most two, safe public dev `checks` tasks, comparing a preregistered single-lever candidate with the frozen packaged control under the [experiment protocol](experiment-architecture.md). | At most 2 tasks x 2 arms x 2 repetitions = **8 task runs**. Pair launch, concurrency and ordering follow the protocol. Start with one pair. Stop at once for doubt about terms, an incompatible endpoint, an exhausted included allowance, any unexpected charge, a protocol error or an unsafe task. |

Notes on the work items:

- **Packaged control:** the original 3 Dec gate-on/gate-off pilot design is
  superseded by the packaged harness, which retains the frozen Wave 11 prompt
  and gate; see
  [runtime behavior](competition-notes.md#6-the-harness-interface).
- **Future comparisons:** construct and freeze the candidate and control
  according to the [experiment protocol](experiment-architecture.md). The
  submission server itself is not an A/B campaign runner.
- **The harness stays general.** It never does task-specific unit checks
  (fair play; [notes §6](competition-notes.md#6-the-harness-interface)).
- Offline scripted defects prove the fixture's wiring, **not** a score gain.
  A real pilot gets its own log.

**Pilot limits, per trial and identical across arms:** 30 minutes, 20
tool calls, 24k cumulative input tokens and 4k output tokens. Cash cap
**$0**. Run only while an included allowance remains and the cap can be
enforced; otherwise make no call. These are short diagnostic runs, not
full six-hour benchmark results.

**Scale rule:** first we need a clean smoke run, a correctly formatted
finish and a known cost. Then grow to 4-6 paired tasks only when the
[campaign decision and efficiency gates](experiment-architecture.md#55-campaign-level-multi-cell-decision-rules-and-efficiency-guardrail)
permit it, with no new hard-constraint or format failures and within a
cost ceiling set in advance. This is not permission to spend. A subset
cannot support claims about all 29 dev tasks or the hidden set.

## 4. Calendar

| Dates | Owner and milestone |
|---|---|
| **3-5 Dec** | Implementer: offline fixture (item 1), readiness checklist and Writeup outline (item 2). Coordinator: bring the four owner decisions to the repo owner together, once. No installs or scored runs. |
| **6-12 Dec** | Operator, only once the gates allow: set up one Linux dev slot; run the smoke, proxy and cancel checks; then the tiny pilot (item 3). **8 Dec checkpoint:** if the endpoint or resources are still missing, reforecast the calendar. Do not promise the old 12 Dec full baseline. |
| **13-19 Dec** | Operator and analyst: one reference pass over all 29 dev tasks; repeat a small A/B subset; a second-model comparison aiming at all 29. Label unmeasured tasks, the actual judge and the coverage. Make the architecture and failure figures. |
| **20-26 Dec** | Analyst: keep at most one supported improvement; repeat disputed pairs; measure 2-3 budget levels only if the allowance permits. Make the score-cost plot and the engineering walkthrough. **20 Dec checkpoint:** if lawful access or evidence is too thin, cut the scope explicitly. Never invent results or spend. |
| **27 Dec-2 Jan** | Maintainer and writer: target code freeze 29 Dec; only release-blocking fixes after that target; full draft by 30 Dec. After `submission-release` is approved, run the final export, artifact check, clean rebuild, smoke test, and model, SHA and access checks on the submission candidate. |
| **3 Jan 2027** | Repo owner: hard internal submission freeze by **12:00 UTC (17:30 IST)**. If the candidate SHA changed, repeat the release checks and update the Writeup SHA before submitting. Submit the checked entry and matching Writeup; confirm the submitted state, SHA and repo access. |
| **4-5 Jan** | Recovery buffer only. Any corrected commit needs the same checks and a matching Writeup SHA. No last-minute unmeasured feature. |

**Dev slot setup (6-12 Dec, after `runtime-location`).** Upstream says
that on Windows everything runs inside WSL 2, on the Linux file system,
with `git config core.autocrlf input`
([notes §9](competition-notes.md#9-development-environment)). Our plan:
build the Linux toolbox (Debian, git, `uv`, Harbor 0.20.0, the upstream
checkout) as a container on Docker Desktop, and run the same commands and
done-checks inside it. WSL 2 only as a last resort. Give Docker
at least 6 CPUs and 16.25 GB. Install `uv` and
`uv tool install harbor==0.20.0 --with websockets`, and clone
`google-research/ple` next to this repo. Done when
`uv run python -m kit check sample_submissions/minimal` runs, the Harbor
smoke task passes, and the proxy and cancel checks pass. Record disk use.
`uv run python -m kit validate ../pe-last-exam-agent` checks only
`submission.yaml` and needs no Docker; it does not replace the other
checks.

## 5. How we measure progress

- **Experiment protocol:** paired A/A and A/B experiments follow the
  finalized v2.1.0 architecture in
  [`experiment-architecture.md`](experiment-architecture.md) (frozen
  controls, concurrency matching, capacity guards, failure taxonomy,
  score reconstruction, noise floor `tau`, confirmation repeats, holdout
  isolation and judge calibration).
- **Main number:** mean dev score, averaged over repeated runs, with cost
  per task next to it.
- **Noise and confirmation:** use the
  [noise-floor and replication rules](experiment-architecture.md#52-partition-into-ceiling-guardrail-c_guard-vs-active-tuning-c_tune).
  Measurements from other competitions are not PLE evidence.
- **Run log:** every evaluator run gets one row in [`runs.md`](../runs.md):
  date, git SHA, model, task set, judge, number of runs,
  mean score, cost per task, tokens, wall time, notes. No task text. Raw
  run outputs stay in a gitignored folder.
- **Ledger fields** for each trial (kept with the run log): date; entry,
  kit and dataset revisions; arm, task ID and seed; model, judge and
  reasoning level; the budget and actual input (including cache reads and
  writes), output, cache-read and cache-write tokens; score, elapsed time,
  API, format and validation errors; failure category. Uncached input is
  input minus cache reads
  ([kit `usage` definition](https://github.com/google-research/ple/blob/5cf736f/sample_submissions/taskbridge.py)).
  Keep cash spent separate from organizer or list-price cost.
- **Settings:** set budgets and reasoning level explicitly; do not inherit
  a gateway's maximum. Never blindly retry an `HTTP 400`.
- **Failure log:** for each failed task, a short category (wrong number,
  missing file, timeout, bad tool use, broke a hard constraint) without
  task text. This feeds the Writeup's failure figure.

## 6. Writeup schedule

Section by section plan: [`writeup-outline.md`](writeup-outline.md).

| Date | Writeup milestone |
|---|---|
| 3-5 Dec | Outline with the 5 criteria as headings (work item 2) |
| 19 Dec | Architecture diagram; first failure breakdown from the 29-task reference pass; pick the walkthrough task |
| 26 Dec | Score-vs-cost plot, ablation table, cross-model table, engineering walkthrough |
| 30 Dec | Full draft under 2,000 words; cover image |
| 2 Jan | Run release checks on the submission candidate; put its SHA at the top of the Writeup |
| 3 Jan | Follow the [submission freeze and SHA checks](#4-calendar) |
| 4-5 Jan | [Recovery buffer](#4-calendar) |

## 7. Budget and resources

**Default: $0 new spend.** No paid API calls without the repo owner's
written approval (see [`AGENTS.md`](../AGENTS.md#non-negotiables)). No
paid route is approved. Electricity and storage still have a cost.

**Resource arithmetic (estimates, not promises).** One dev slot, run
serially: 6 CPUs and 16.25 GB RAM. Images: about 10 GB of base images
plus 12 rubric world images at about 17 GB each, so **214 GB** before
overhead; allow **250-300 GB** for full coverage, and build only the
images we need at first. Worst case, one pass over the 29 dev tasks takes
**174 hours** plus setup and grading. Two models once: **348 hours (14.5
days)**. Twice: **696 hours (29 days)**. So many unconditional full sweeps
are not realistic.

**Organizer reference numbers (theirs, not ours).** The organizers ran
each model-harness pair three times at high or max reasoning
([notes §10](competition-notes.md#10-state-of-the-art)):

| Model and reference harness | Dev score, cost per task | Hidden score, cost per task |
|---|---|---|
| Gemini 4 Neon, hermes | 0.599, $13.01 | 0.525, $18.13 |
| Gemini 4 Hydrogen, pi | 0.502, $3.82 | - |
| Gemini 3.8 Flash, claude-code | 0.303, $2.43 | 0.272, $2.61 |

These do not predict our scores or our bill. At those sizes, eight
reference-sized runs would cost about **$19-$104**, and two 29-task
passes at $2.43-$3.82 per task about **$141-$222**, before judges,
retries and setup. Our pilot has lower caps, so its scores are not
comparable. Real entitlements, prices and hard caps decide. Token cost is
`(uncached input x input rate + cache reads x read rate + output x output rate) / 1,000,000`,
plus judge-token cost. For cache writes, replace their normal input charge
with their write charge.

The Google Cloud $300 trial is **not a model funding option for us**
([notes §11.7](competition-notes.md#117-alternatives-and-their-costs)).

## 8. Risks

| Risk | Effect | What we do |
|---|---|---|
| No lawful compatible endpoint at $0 | No scored dev runs, so no artifacts and no entry | `model-access-budget` decision; offline work continues; 8 Dec checkpoint |
| This PC cannot host a slot (Docker VM about 2 GB, little free RAM, only `C:`) | No dev runs here | `runtime-location` decision; one slot only; build only the images we need |
| The toolbox may fail a kit stage on Docker Desktop (for example nested Docker or memory) | No dev slot on this PC | Free toolbox test first; then more Docker memory or another Linux machine; WSL 2 last |
| Dataset terms not reviewed | Possible rule breach | `data-permission` decision before any task data is used |
| Slow runs (up to 6 hours per task) | Few runs before the deadline | Short capped pilots; 20 Dec scope check |
| Rule ambiguity (dataset pledge, model switching) | Possible disqualification | Follow the staff rulings in notes §9; disclose every model and judge in the Writeup |
| Deadline pressure | Rushed Writeup | Outline now; follow the [calendar](#4-calendar) for the freezes and recovery buffer |

## 9. Owner decisions

The repo owner's open decisions and every gate are in
[`readiness.md`](readiness.md), grouped under `data-permission`,
`runtime-location`, `model-access-budget` and `submission-release`.
Reversible choices (the fixture, one slot, the small loop, pilot order,
candidate models) are not owner decisions.

## Later ideas

Not on the critical path. Follow [§2](#2-how-we-work) for reviews and
practice tests. Only one supported improvement is kept (20-26 Dec).

- A tool-call and time budget, with a rule to produce the deliverable
  early (Gemma agents edited late; notes §12).
- Plan, then verify against the task's own checks before `done` (the
  `plan-verify` sample is a starting point).
- Cheap engineering helpers in `/opt/harness` (unit conversion, a
  calculator, file readers for drawings and spreadsheets) that fit in
  2 CPUs and 4 GB.
- Tune [opt-in context elision](competition-notes.md#opt-in-harness-features) for 6-hour tasks.
- A Copilot-runtime harness (route B in
  [notes §11.5](competition-notes.md#115-ways-copilot-could-fit-ranked)).
  Unproven; removed from the critical path on 3 Dec.

**Before the 3 Jan submission freeze:** verify the pinned model in
[`submission.yaml`](../submission.yaml); produce root `artifacts/` with `eval/run.py`; run
`kit check` and `kit artifacts`; respect the artifact limits
([notes §2](competition-notes.md#2-what-we-must-submit)); confirm the remaining
[`submission-release` gates](readiness.md#submission-release).

## Change log

- 2026-11-28: first plan, from the bootstrap research.
- 2026-11-28: review corrections. Commands name the entry directory;
  entry files stay at the repo root. Dropped trial funding. Corrected
  judge defaults, image build allowance and the open-weight comparison
  in the notes. No evaluation run.
- 2026-11-28: documentation housekeeping. Separated final and dev model
  rules, clarified entry requirements and replaced repeated details with
  pointers to their owner sections. No evaluation run.
- 2026-12-03: synced to the 3 Dec plan. Joined confirmed; Docker engine
  works on this PC, WSL 2 not installed. New first three work items, pilot
  limits, ledger, scale rule, calendar with 8 Dec and 20 Dec checkpoints,
  resource arithmetic and organizer reference numbers. Added the review
  and practice-test method. Phase 0 and the captain questions became
  [`readiness.md`](readiness.md); the Writeup outline moved to 3-5 Dec.
  Copilot spike and the fixed 0.03 noise cutoff dropped. No evaluation
  run.
- 2026-12-03: work item 1 updated to the design two model reviews passed
  ("go, with changes"). Arm A is the kit's `minimal` sample with
  `taskbridge.py`, not `custom-openai`; acceptance is now protocol and
  robustness tests against a mock evaluator; the arm B gate is capped and
  reversible; practice tests are qualitative only. No evaluation run.
- 2026-12-03: WSL 2 not planned for this PC; dev tools to run in a Linux
  toolbox container on Docker Desktop (free test under way); WSL 2 is a
  last-resort fallback. No evaluation run.
- 2026-12-04: removed personal account and allowance attribution from the
  Copilot notes. Corrected artifact manifest mismatches to warnings with
  grading as is, distinct from possible fair-play disqualification. Gate
  status and planned work are unchanged. No evaluation run.
- 2026-12-04: clarified ledger token totals and cost accounting so cache
  reads and writes are charged once at their own rates. Gate status and
  planned work are unchanged. No evaluation run.
- 2026-12-07: replaced conflicting review and practice-test timing
  summaries with pointers to §2. Gate status and planned work are
  unchanged. No evaluation run.
- 2026-12-13: documented the finalized v2.1.0 paired experiment
  architecture in [`experiment-architecture.md`](experiment-architecture.md)
  and added concise operating rules to [`AGENTS.md`](../AGENTS.md). Gate
  status and planned work are unchanged. No evaluation run.
- 2026-12-13: aligned active pilot, fixture and scale-rule arm labels with
  v2.1.0: A is treatment; B is frozen control. Historical entries above
  retain their original labels. No readiness gate changed or evaluation
  run executed.
- 2026-12-13: replaced stale noise and scale-rule summaries with pointers
  to the authoritative experiment decision rules. No readiness gate
  changed or evaluation run executed.
- 2026-12-14: packaged clean Week-1 Stage-2 submission server (`submission.yaml`,
  `serve.py`, `requirements.txt`, `third_party/ple/`, minimal `harness/`)
  faithful to the frozen Wave 11 `RETAIN_HYDROGEN` baseline
  (`google-cloud/gemini-4-hydrogen`, `reasoning_effort=high`, frozen
  `system_baseline.txt`, frozen `pre_exit_gate.py`, prefix-preserving
  prompt caching + explicit `cache_control` support). Verified offline with
  unit tests and local fake-model `kit check` ($0 paid spend). Root
  `LICENSE` remains held for owner decision; no readiness gate changed or
  scored evaluation run executed.
- 2026-12-15: repo owner approved Apache-2.0 for root `LICENSE`; added
  root `LICENSE`, confirmed the `Licence: Apache-2.0 or MIT` gate in
  [`readiness.md`](readiness.md), and updated `README.md`. No scored
  evaluation run executed.
- 2026-12-15: addressed seven packaging review findings: removed context
  compaction and unused runtime modes, rejected incomplete model replies,
  preserved snapshot-unavailable and gate-error status, sorted combined tool
  schemas, and connected protocol tests to observed results. Frozen prompt,
  frozen gate and vendored kit files remain unchanged. No readiness gate
  changed, paid API call made or evaluation run executed.
- 2026-12-15: addressed five follow-up packaging findings: moved frozen gate
  evaluation into server memory behind bounded read-only probes and file reads,
  propagated terminal model errors in main and repair loops, rejected explicit
  invalid MCP arguments before initialization, and removed unused model-family
  branches and reasoning-disable aliases. Frozen artifacts and vendored kit
  files remain unchanged. No readiness gate changed, paid API call made or
  evaluation run executed.
- 2026-12-15: corrected worker cleanup to drain stdout/stderr after kill, with
  bounded transport closure and reaping when draining stalls. Removed prompt-cache
  policy overrides from settings, request shaping and the submission environment;
  Claude always receives explicit ephemeral breakpoints and Hydrogen uses implicit
  prefix caching. Added offline regressions for buffered output and model-selected
  caching. Frozen artifact hashes and vendored kit files remain unchanged. No
  readiness gate changed, paid API call made or evaluation run executed.
  Focused offline checks passed 28 of 29 tests, including both new regressions
  and frozen contracts. The existing >10 MB chunked-read test exhausted its
  30-second gate budget on this Windows host after 142 container probe/chunk
  commands; a focused diagnostic reproduced the worker timeout. That path is
  unchanged, and no gate budget was relaxed.
- 2026-12-15: distinguished worker memory exhaustion from deliverable defects and
  partial template snapshots at the frozen gate's execution boundary. Added
  offline fault-injection coverage for JSON/CSV/TSV decoding, parsing and template
  assembly, ZIP construction/checking/reads, and a Linux memory-limit regression.
  Buffered cleanup coverage now consumes more than 1 MiB before cancellation or
  timeout. Frozen artifacts remain untouched. No readiness gate changed, paid
  API call made or evaluation run executed.
- 2026-12-15: corrected stale licence, pilot-design and vendoring references;
  replaced duplicate runtime summaries with pointers to notes §6 and documented
  the server entry point. No readiness gate changed or evaluation run executed.
- 2026-12-16: added [offline CI](../.github/workflows/ci.yml) and fail-fast
  scripted-model exhaustion with regression coverage. Updated
  [offline test usage](../README.md#how-to-run-things). No readiness gate changed
  or evaluation run executed.
- 2026-12-16: isolated ACP review tightened usage attribution, Turn-2 admission,
  rollback, and receipt content. A second pass treats missing usage counters as
  unknown, accepts only `end_turn` as success, fails closed on conflicting model
  evidence, snapshots pre-existing deliverables, and keeps rollback out of hidden
  directories. No readiness gate changed or evaluation run executed.
- 2026-12-16: ACP review separated reported and derived counters, checked event
  coverage and model attribution, failed closed stdio promptly, and narrowed
  snapshot replacement and restore writes. No readiness gate changed or live
  evaluation ran.
- 2026-12-16: ACP review restored frameless Turn-1 route proof, required evidence
  for event coverage and cache accounting, and aligned Turn-2 admission, wire
  budget, and snapshot ownership. No readiness gate changed or live evaluation ran.
- 2026-12-17: updated [ACP practice tooling](../tools/acp/README.md) for newer
  Copilot usage events and container-state recovery, with
  [offline regressions](../tests/test_acp_telemetry.py). No readiness gate
  changed or live evaluation ran.
- 2026-12-17: added two local ACP practice/screen records to the
  [run log](../runs.md), labeled separately from official dev and leaderboard
  scores. No readiness gate changed or scored dev run executed.
- 2026-12-18: logged the W18-C2 and W19-A1 screens in the [run log](../runs.md)
  and added Opus [Stage-2 reference pricing](competition-notes.md#5-sponsored-models-and-fixed-stage-2-prices)
  to local telemetry. No readiness gate or submission behavior changed.
- 2026-12-18: logged Wave 19-B outcomes in the [run log](../runs.md), updated
  [Wave 19-C status](#status-19-dec-2026), and clarified the two freezes in the
  [calendar](#4-calendar). No readiness gate or submission behavior changed.
- 2026-12-18: Wave 20 PR-1 (Stage-2 Neon foundation). Switched `submission.yaml`
  and `harness/config.py` to `google-cloud/gemini-4-neon` (`high`), generalized
  `harness/model_rules.py` `family()` to match all Gemini models, added
  deterministic pagination/filtering to `mcp_list_tools` in `harness/tools.py`
  with 144/256-tool regression coverage, logged Wave 19-C forensics and the
  `W19-C-Xhigh` Seed-1 circuit-breaker `KILL` in [`runs.md`](../runs.md), and
  recorded the pre-Dec-22 4-PR build sequence. Frozen `system_baseline.txt`,
  `pre_exit_gate.py`, and vendored PLE files remain untouched. No readiness gate
  changed or scored dev run executed.
- 2026-12-18: Wave 20 PR-1 review fixed oversized MCP catalog responses and
  Unicode filtering, documented the Neon/high pin, and strengthened manifest
  and 144/256-tool request coverage.
- 2026-12-18: Wave 20 PR-1 follow-up review added offline Neon/high wire-request
  coverage, separated Hydrogen packaging checks and ACP results from the Neon
  submission, and pinned LF checkout for touched Markdown files.
- 2026-12-18: clarified the [packaged runtime contract](competition-notes.md#6-the-harness-interface)
  and replaced duplicate local results with a run-log pointer. No readiness
  gate changed or evaluation run executed.
- 2026-12-18: fixed the [offline Neon/high wire test](../tests/test_manifest_and_frozen.py)
  to use `httpx2`, the transport installed by the pinned OpenAI SDK.
- 2026-12-19: Wave 20 PR-2 review tightened elision, exact-match edits,
  truncation notices, and retry pacing. Added frozen baseline request and
  `serve.py` WebSocket regression coverage. No readiness gate changed.
- 2026-12-19: Wave 20 PR-2 follow-up review limited elision to paired tool
  results and corrected truncation guidance for oversized lines.
- 2026-12-19: documented the [PR-2 opt-ins](competition-notes.md#opt-in-harness-features)
  and corrected the build sequence to reflect the decision to defer automatic
  file spill.
- 2026-12-19: Wave 20 PR-3 (shared `D-EVG` + byte-exact deliverable
  snapshot/rollback). Added pure-stdlib [`harness/snapshot.py`](../harness/snapshot.py)
  and [`harness/d_evg.py`](../harness/d_evg.py) composing on top of untouched
  frozen `pre_exit_gate.py`, wired behind default-OFF `HARNESS_D_EVG` in
  Stage-2 (`serve.py` / `harness/agent.py` / `harness/gate_bridge.py`) and
  opt-in `--mode d_evg` in [`tools/acp/acp_single_session_driver.py`](../tools/acp/acp_single_session_driver.py),
  with offline unit and WebSocket end-to-end tests in
  [`tests/test_d_evg_and_rollback.py`](../tests/test_d_evg_and_rollback.py).
  Frozen artifacts and `submission.yaml` remain untouched; no readiness gate
  changed or scored evaluation run executed.
- 2026-12-19: Wave 20 PR-3 review bounded ZIP reads on both D-EVG paths,
  enforced workbook package integrity, separated display limits from repair
  decisions, and added full regular-file rollback and input preservation.
  Stage-2 logs and ACP receipts contain only D-EVG codes and counts.
- 2026-12-19: Wave 20 PR-3 follow-up rejects package and ZIP-member
  regressions, shares the bounded archive bytes across verifier passes, and
  restores directory shapes through no-follow container file operations.
  ACP keeps D-EVG input templates out of public helper staging.
- 2026-12-19: Wave 20 PR-3 review preserves missing citations and artifact
  presence across repair, validates chart sheets and numeric cells, and
  makes archive read-limit findings non-actionable. The shared rollback paths
  preserve unchanged files and restore recorded modes and symlinks.
  Stage-2 distinguishes cancellation before, during, and after rollback.
- 2026-12-19: Wave 20 PR-3 review checks every archive member for read
  failures, validates spreadsheet value structure, and protects pre-repair
  directories. Both verifier paths use deterministic read order. Stage-2
  carries citations forward, bounds pre-repair capture by the wrap-up
  deadline, and dispatches rollback cleanup without link targets.
- 2026-12-19: Wave 20 PR-3 review rejects malformed spreadsheet cell structure
  and checks readable structured ZIP members even when a sibling fails CRC.
  Exact citations, shared read limits, stable snapshot reads, and deadline
  checks through worker startup close the remaining repair admission gaps.
- 2026-12-19: Wave 20 PR-3 review binds the visible workspace and absent
  citations at capture, compares exact defect locations, and preserves verified
  findings on a file-read failure. ACP skips D-EVG when its initial template
  budget is exceeded without blocking Turn 1.
- 2026-12-19: Wave 20 PR-3 review rejects ambiguous worksheet coordinates and
  compares workbook-part readability independently of workbook XML errors.
  Archive checks retain verified member findings after budget exhaustion.
  ACP checks both summaries for citations and skips D-EVG when strict root
  checks fail; citations to unchanged inputs do not count as deliverables.
- 2026-12-19: Wave 20 PR-3 review preserved verified sheet and archive
  sibling findings, bound invalid workbook bytes to the verdict, and checked
  ZIP member lengths and worksheet structure. Stage-2 rolls back unfinished
  repair summaries; citations honor configured workspaces and ACP stages only
  the D-EVG sources each action needs.
- 2026-12-19: Wave 20 PR-3 review preserved worksheet identities and contents
  against removal or emptying, verified ZIP stream lengths, and kept sibling
  findings on malformed XML. ACP and Stage-2 budget reads in the same order;
  ACP uses the shared repair verdict and isolates optional template capture.
- 2026-12-19: Wave 20 PR-3 review rejects misplaced worksheet data, preserves
  readable ZIP siblings, and recognizes quoted paths with spaces. Rollback
  replaces unreadable destinations.
- 2026-12-20: Wave 20 PR-3 review [preserves cited hidden inputs and directory modes](competition-notes.md#opt-in-harness-features),
  retains readable ZIP siblings, recognizes colons in quoted POSIX citations,
  and removes the [legacy manifest from ACP D-EVG](../tools/acp/README.md).
- 2026-12-20: Wave 20 PR-3 [checks explicitly cited hidden ZIP members and recovers rollback access per subtree](competition-notes.md#opt-in-harness-features).
- 2026-12-20: Wave 20 PR-3 [rejects unverified formula repairs, counts cited
  hidden ZIP content, and restores absent workspace roots](competition-notes.md#opt-in-harness-features).
- 2026-12-20: Wave 20 PR-3 [preserves verified formula caches, rejects malformed
  CSV/TSV quotes, and requires complete quoted citations](competition-notes.md#opt-in-harness-features).
  [ACP](../tools/acp/README.md) keeps readiness checks in legacy modes.
- 2026-12-20: Wave 20 PR-3 [tracks empty formula errors, bounds finding
  display, and normalizes rollback inventory roots](competition-notes.md#opt-in-harness-features).
  [ACP D-EVG](../tools/acp/README.md) stages only the helpers each action uses.
- 2026-12-20: Wave 20 PR-3 [rejects unstable snapshots, bounds defect identities,
  preserves logical table columns, and counts unreadable ZIP members separately](competition-notes.md#opt-in-harness-features).
  [ACP D-EVG](../tools/acp/README.md) no longer boots legacy readiness or installs public helpers.
- 2026-12-20: Wave 20 PR-3 [binds repair acceptance to the inspected workspace,
  keeps workbook-part findings independent, and prioritizes actionable defects](competition-notes.md#opt-in-harness-features).
  Full-workspace ACP rollback requires the episode snapshot identity.
- 2026-12-20: Wave 20 PR-3 [verifies final D-EVG rollback bytes and modes,
  isolates sheet mapping defects, and bounds JSON path display during traversal](competition-notes.md#opt-in-harness-features).
  [ACP](../tools/acp/README.md) rejects late Turn-1 citation changes and keeps
  legacy rollback on its existing per-file hash checks.
- 2026-12-20: Wave 20 PR-3 [rolls back ACP repairs without a final
  follow-up reply](competition-notes.md#opt-in-harness-features).
