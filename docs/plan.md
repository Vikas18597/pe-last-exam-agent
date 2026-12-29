# Plan of action - PLE agent harness

**Last updated: 2026-12-30 (prompt pipeline: list of expected checks fixed before each run).**
Deadline: **2027-01-05, 23:59 UTC** (33 days from the 3 Dec plan). The
[internal submission freeze](#4-calendar) leaves about 60 hours for recovery.
Facts and sources live in
[`competition-notes.md`](competition-notes.md). Gates and owner decisions
live in [`readiness.md`](readiness.md). The Writeup plan lives in
[`writeup-outline.md`](writeup-outline.md). This file says what we will
do, in what order, and what it costs. The to-do list itself is GitHub
Issues; each work item below becomes one Issue when it starts.

## Status (21 Dec 2026)

- **Joined:** the repo owner has entered the competition. The Kaggle CLI
  shows `userHasEntered: true` (3 Dec).
- **Entry:** Wave 20 PR-1 packages the Neon foundation; see
  [notes §6](competition-notes.md#6-the-harness-interface) for the runtime
  contract and safety limits. `W21-0-KitAudit` passed `kit check --cancel-test`
  on the Neon revision across all three arms. `W21-1` ran a live capped
  `eval/run.py` canary on `data-center-site-model` (`7712cca`) that stopped
  at the relay spend cutoff with a nonzero harness exit. The files still
  scored 1.000 locally and `kit artifacts` accepted them. Final-commit
  `artifacts/` are still to come; which sample answers they hold is being decided.
- **Stage 1 writeup:** see the [draft](stage1-writeup-draft.md) for the
  remaining placeholders and the measured coverage.
- **Licence:** approval is recorded in [readiness](readiness.md#submission-release).
- **Local ACP champion & Wave 19-C / Wave 20 status:** frozen `N0` remains
  the sole Pareto-dominant local champion. The [Stage-2 manifest](../submission.yaml)
  reuses its model and effort, not its [ACP harness](../tools/acp/README.md)
  or scores. Wave 19-C closed both tracks: the offline forensics are complete
  and the `xhigh` screen stopped after the Seed-1 circuit breaker (`KILL`).
  The [run log](../runs.md) owns the local results and forensics.
  The original four-PR architecture sequence leads into Dec 22 Azure
  single-lever A/B runs: **PR-1** (Stage-2 Neon foundation,
  `model_rules` Gemini family fix, 144-tool `mcp_list_tools` pagination, Wave
  19-C logging), **PR-2** ([opt-in harness features](competition-notes.md#opt-in-harness-features),
  merged), **PR-3** (opt-in [D-EVG and workspace rollback](competition-notes.md#deterministic-extended-verification-d-evg)
  for Stage-2 and [local ACP](../tools/acp/README.md#default-off-turn-2-posture)),
  and **PR-4** ([CC-EVG](competition-notes.md#cold-context-executable-verifier-cc-evg)
  in Stage-2 and [local ACP](../tools/acp/README.md#default-off-turn-2-posture)).
  See the [calendar](#4-calendar) for the separate code and submission freezes.
- **Offline CI:** automation is configured; setup and commands are in the
  [README](../README.md#how-to-run-things).
- **Wave 21 Phase 1 & Phase 2 (`W21-1` / `W21-2`):** The
  [live wire-format handshake](../runs.md#w21-1a-v2-live-wire-format-handshake)
  and [Gemini usage accounting fix](competition-notes.md#gemini-usage-accounting)
  were followed by the `W21-1` live paid canary on `data-center-site-model`
  at commit `7712cca` (CAPPED at the `$4.50` relay cutoff: `$4.52` metered,
  `~$3.87` estimated actual; local practice score `1.000`, nonzero harness
  exit, `15` turns, zero `stop` turns; `kit artifacts` accepted with
  `harness=same`, `dev_set=same`, `edited=[]`; see [run log](../runs.md)).
  `W21-1` exposed silent retries inside `openai.AsyncOpenAI` on two upstream
  HTTP `503`s; **W21-2** disables SDK retries (`max_retries=0` default in
  `OpenAIModelClient`) and makes `Agent._call_with_recovery` the single
  deadline-aware, logged retry owner with explicit wrap-up exhaustion and
  single-attempt fail-open optional `CC-EVG` verification
  ([notes §6](competition-notes.md#6-the-harness-interface)).
- **`W21-6` tool time limits:** the execution timeouts sent for `bash` and
  MCP are capped at the time left before the final-answer reserve. The cap
  is best effort: the kit's staging, termination and cleanup can extend
  into the reserve. No recorded run is known to have lost final-answer
  time to slow tools; the history search was partial. Rules and limits are in
  [notes §6](competition-notes.md#6-the-harness-interface).
- **GitHub Copilot adapter:** the [local route](../tools/copilot_adapter/README.md)
  works on invented tasks. Exam use still waits on
  [readiness](readiness.md#model-access-budget).
- **Prompt pipeline:** [one command](../tools/prompt_pipeline/README.md) runs
  one or many prompts through the official evaluator for practice and
  compares each with the frozen prompt. It keeps the official grader files of
  every run and compares only scores it can rebuild from them and hold against
  a full list of checks fixed before the run. `--model` runs
  a whole batch on another supported and approved model. `--candidate-only`
  makes [one run without the baseline](../tools/prompt_pipeline/README.md#one-run-without-the-baseline).
  Every run is tied to the approved task folder and model address. It is proven
  offline with invented data. A live run still waits on [readiness](readiness.md).
  Opus 5.5 can use our adapter at its approved local address; the adapter does
  not need to be public.
- **`W21-9` output-limit recovery:** a model reply cut off at the output
  limit no longer ends the task at once. The harness retries within a small
  fixed allowance and never runs a tool call from a cut reply. Within a
  wrap-up, only one entered because time ran low can retry a cut, and it
  keeps the same API retry budget. This is a
  reliability change with no measured score effect. Rules are in
  [notes §6](competition-notes.md#6-the-harness-interface).
- **`W21-8` kit recheck:** our entry passes every `kit check --cancel-test`
  stage it can reach on upstream `40357c9`, using a local fake model at zero
  cost ([run log](../runs.md)). The only warning is that `artifacts/` does
  not exist yet. The vendored kit files did not
  change. The update added a twelfth model, corrected the Gemini effort levels
  ([notes §5](competition-notes.md#gemini-effort-levels)) and moved most rules
  to Kaggle ([notes, top](competition-notes.md)). Still open: someone must
  read the Kaggle rules page.
- **`W21-7`:** `T1D` gave no detectable gain on Opus 5.5 (`-0.0013` over
  four tasks). Model and settings checks passed under the
  [fixed practice rules](../runs.md#w21-7-t1d-on-opus-55).
- **Wave 20 follow-ups:** **PR-5** adds local ACP export. **PR-6** updates
  cold verification and ACP accounting. **PR-7** handles resetting ACP turn IDs
  and adds optional pre-rollback candidate export. **PR-8** updates the
  [local ACP driver](../tools/acp/README.md). See also the
  [opt-in Stage-2 settings](competition-notes.md#opt-in-harness-features).
- **This PC:** Docker Desktop 4.101.0 is installed and its engine works
  (Hyper-V engine; `docker run hello-world` passed, 3 Dec). The `ple-practice`
  Linux toolbox container on Docker Desktop (with `uv`, Harbor, and upstream
  `ple` inside the container; nothing installed on Windows) ran
  `W21-0-KitAudit` and the single-task `W21-1` canary. WSL 2 is not planned.
  Full 6-CPU / 16.25 GB slot memory and 214-300 GB image storage still wait
  for `runtime-location` ([readiness](readiness.md)).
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
| **13-19 Dec** | Operator and analyst: build the reference and A/B evidence for the writeup. The full reference pass was dropped; see the [writeup](stage1-writeup-draft.md) for measured coverage and the architecture and failure figures. |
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
- **Practice capacity:** probes and informal screens follow the
  [practice capacity operating note](experiment-architecture.md#8-practice-capacity-operating-note-not-part-of-the-frozen-protocol).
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
  ([kit `usage` definition](https://github.com/google-research/ple/blob/40357c967e22240509792623c54ffd4a61e044d3/sample_submissions/taskbridge.py)).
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
| 19 Dec | Architecture diagram; first failure breakdown; pick the walkthrough task |
| 26 Dec | Score-vs-cost plot, ablation table, cross-model table, engineering walkthrough |
| 30 Dec | Full draft under 2,000 words; cover image |
| 2 Jan | Run release checks on the submission candidate; put its SHA at the top of the Writeup |
| 3 Jan | Follow the [submission freeze and SHA checks](#4-calendar) |
| 4-5 Jan | [Recovery buffer](#4-calendar) |

## 7. Budget and resources

**Default: $0 new spend.** No paid API calls without the repo owner's
written approval (see [`AGENTS.md`](../AGENTS.md#non-negotiables)). A
one-time prepaid Gemini API wallet of about USD 15.41 is used for serial
capped verification canaries only (`W21-1` used about USD 3.87 estimated
actual / USD 4.52 metered); about USD 11 remains and is held in reserve
([readiness](readiness.md#model-access-budget)). Electricity and storage
still have a cost.

**Dev artifacts use the free local-model route.** The paid route is closed
after the [2026-12-22 UTC handshake refusal](competition-notes.md#using-a-model-of-our-own-local-runs-only).
The [endpoint authorization gate](readiness.md#model-access-budget) still applies.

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
  Untested; removed from the critical path on 3 Dec. The SDK bridge (route C)
  is now our [local adapter](../tools/copilot_adapter/README.md). It passed on
  invented tasks on 23 Dec and has not been used for exam tasks.

**Before the 3 Jan submission freeze:** verify the pinned model in
[`submission.yaml`](../submission.yaml); produce root `artifacts/` with `eval/run.py`; run
`kit check` and `kit artifacts`; respect the artifact limits
([notes §2](competition-notes.md#2-what-we-must-submit)); confirm the remaining
[`submission-release` gates](readiness.md#submission-release).

## Change log

- 2026-12-30: the [prompt pipeline](../tools/prompt_pipeline/README.md#set-up-once)
  now needs the full list of expected checks before a run starts, and ties it to
  the task, input, scorer and scoring rule. Before, a score could count as
  verified although the grader had left out a check, and the list could be
  changed after the run. Ready counts, lists without IDs and totals are now
  refused. Runs from before this change are never proven or repeated, and their
  records stay as they are. The screen shows only totals and fixed codes, and
  names prompts by position. Old configs need the new `expected` part. Review
  removed two report fields that told the reader nothing. The README now says to
  keep all of `state/` private, because evidence files hold the grader's own
  number, and gives the exit code when a run is still open. Testing found that a
  name with a character that cannot be saved as UTF-8 stopped the command with an
  unexpected error. It is now refused like any other unusable setting, before
  anything starts. Offline change; no evaluation was run.
- 2026-12-29: the [prompt pipeline](../tools/prompt_pipeline/README.md#one-run-without-the-baseline)
  takes `--candidate-only` for one run of one new prompt. Before, a baseline was
  always planned too, so an approval for one run was refused. Such a run is never
  compared or submitted twice. The default stays paired. Offline change; no
  evaluation was run.
- 2026-12-29: the [prompt pipeline](../tools/prompt_pipeline/README.md#set-up-once)
  can now prove a score when the grader keeps its items by ID, with one yes or
  no per named check, instead of a list with ready counts. The new `checks`
  setting in `score_map` says so; the pipeline counts the checks itself. Before,
  such a score stayed unverified. Existing maps work as before, and kept results
  are checked again without a new run. Offline change; no evaluation was run.
- 2026-12-28: in the [prompt pipeline](../tools/prompt_pipeline/README.md#results),
  a run whose solver failed or left nothing usable no longer stops the other
  prompts when its score cannot be read. Its score stays unverified and the
  comparison is withheld. An unreadable score from a healthy run still stops new
  runs while no score is verified. Offline change; no evaluation was run.
- 2026-12-28: the [prompt pipeline](../tools/prompt_pipeline/README.md#results)
  now keeps the real score of a run whose solver failed or left nothing to
  grade, as the official runner does. It needs the official record that the run
  was measured and a score rebuilt from its items. Before, one such run blocked
  every comparison in the batch. A malformed model address is now a listed
  problem instead of a crash. Offline change; no evaluation was run.
- 2026-12-28: the [prompt pipeline](../tools/prompt_pipeline/README.md#choosing-a-model)
  now accepts our adapter's local address. The private copy then holds a fixed
  placeholder that leads nowhere, and every run is given only the approved
  address. The example run limit went from 4 to 9 hours, because the official
  agent limit alone is 6. Real run, attempt and spending limits did not change.
  Offline change; no evaluation was run.
- 2026-12-28: the [prompt pipeline](../tools/prompt_pipeline/README.md#choosing-a-model)
  now writes the approved model address into each private copy that needs it,
  because the official runner requires it there. An address that runner would
  refuse is refused before anything starts. So is a task whose own `task.toml`
  does not say it is graded by checks only. Offline change; no evaluation was run.
- 2026-12-28: [prompt pipeline](../tools/prompt_pipeline/README.md) review
  fixes. Runs use the approved task folder and must prove it. The approval
  names each model's address. Bad paths are refused early. Waiting for our own
  runs no longer stops a batch, a crash no longer forgets lost access, and a
  timed-out run gets time to clean up. Offline change; no evaluation was run.
- 2026-12-28: the [prompt pipeline](../tools/prompt_pipeline/README.md#choosing-a-model)
  takes `--model ID`. The frozen prompt and every new prompt then run on that
  model, without a separate entry revision. Unsupported or unapproved models
  are refused before anything starts. The entry itself is unchanged. Offline
  change; no evaluation was run.
- 2026-12-28: the [prompt pipeline](../tools/prompt_pipeline/README.md#results)
  now reports "the run worked" and "the score is proven" separately. It keeps
  the grader files before clean-up, rebuilds each score from its items, says
  why when it cannot, and can repeat that check later with `--audit`. Tasks
  that report only a total are refused there. Offline change; no evaluation
  was run.
- 2026-12-27: added the [prompt pipeline](../tools/prompt_pipeline/README.md):
  a restartable practice batch for one or many prompts, tested offline only.
  No evaluation was run, so the run log and readiness gates are unchanged.
- 2026-12-25: Added a [practice capacity note](experiment-architecture.md#8-practice-capacity-operating-note-not-part-of-the-frozen-protocol)
  and a pointer in [`AGENTS.md`](../AGENTS.md). The formal protocol and
  readiness gates are unchanged. No evaluation run.

- 2026-12-23: Reconciled Stage 1 scope and result descriptions with the
  writeup and run log. No new evaluation run.

- 2026-12-23: Restored the separate relay prerequisite and figure setup
  in the Stage 1 writeup. Marked the higher-effort repeat as unpaired and
  clarified the agent diagram and score ceiling. No new evaluation run.

- 2026-12-23: Clarified the canary error and optional file check, limited
  the gate headroom claim to design quality, and corrected the precise Opus
  checklist mean and figure labels. No new evaluation run.

- 2026-12-23: Restored Stage 1 experiment caveats, documented the capped
  one-task reproducer and kit checks, and aligned the figures and run log
  on file-check limits and all-scenario counts. Kept practice provenance
  to GitHub Copilot CLI and clarified which runs the readiness gates block.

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
- 2026-12-19: Wave 20 PR-3 added [shared D-EVG and workspace rollback](competition-notes.md#deterministic-extended-verification-d-evg)
  with offline unit and WebSocket coverage in
  [`tests/test_d_evg_and_rollback.py`](../tests/test_d_evg_and_rollback.py).
  Frozen artifacts and `submission.yaml` remain untouched; no readiness gate
  changed or scored evaluation run executed.
- 2026-12-20: Wave 20 PR-3 review tightened [verification and rollback](competition-notes.md#deterministic-extended-verification-d-evg)
  and [ACP repair admission](../tools/acp/README.md#default-off-turn-2-posture).
- 2026-12-20: Wave 20 PR-4 added
  [CC-EVG](competition-notes.md#cold-context-executable-verifier-cc-evg) with
  [ACP opt-ins](../tools/acp/README.md#default-off-turn-2-posture) and
  offline coverage in [`tests/test_cc_evg.py`](../tests/test_cc_evg.py).
  Frozen artifacts (`system_baseline.txt`, `pre_exit_gate.py`), vendored PLE
  files, and `submission.yaml` remain untouched; no readiness gate changed or
  scored evaluation run executed.
- 2026-12-20: Wave 20 PR-4 review and documentation clarified the final
  [workspace guard and repair contract](competition-notes.md#cold-context-executable-verifier-cc-evg)
  and [ACP admission](../tools/acp/README.md#default-off-turn-2-posture).
- 2026-12-20: Wave 20 PR-5 added [ACP Turn-1 export](../tools/acp/README.md#immutable-turn-1-workspace-export---export-t1-archive)
  and [CC-EVG repair admission parity](../tools/acp/README.md#default-off-turn-2-posture).
  No readiness gate or submission behavior changed.
- 2026-12-20: Wave 20 PR-6 updated opt-in CC-EVG and ACP accounting.
  No readiness gate or submission default changed.
- 2026-12-21: Wave 20 PR-7 separated late Turn-1 usage from Turn-2 usage
  and reserved reinspection and rollback time before optional candidate export.
  No readiness gate or submission default changed.
- 2026-12-21: Wave 20 PR-8 updated cancelled-turn route proof, repair
  budgeting, and CC-EVG receipt diagnostics. See the
  [local ACP driver guide](../tools/acp/README.md).
- 2026-12-21: Wave 21 Phase 1a v2 corrected Gemini output accounting and
  added offline signature replay coverage. See the
  [handshake record](../runs.md#w21-1a-v2-live-wire-format-handshake).
- 2026-12-23: added the [GitHub Copilot adapter](../tools/copilot_adapter/README.md)
  without changing the packaged agent. Review tightened call admission and
  reply checks, and isolated the controls in the storage and memory probes.
- 2026-12-23: Finished the [Stage 1 writeup](stage1-writeup-draft.md) apart
  from the final SHA and the sample-answers paragraph. Added three figures and
  a cover drawn by [`make_figures.py`](figures/make_figures.py), and put the
  12-task results, repeats and failure groups in [`runs.md`](../runs.md).
  Corrected the cost quoted beside the four-task Neon score: `$5.76`, not
  `$5.19`. Corrected the [Copilot notes](competition-notes.md#11-can-github-copilot-be-the-dev-model)
  on terms, training, the SDK bridge, allowance and Neon. Dropped the 29-task
  Neon pass from the writeup. Corrected the default scoring weights in
  `AGENTS.md` and the [experiment rules](experiment-architecture.md#51-sub-metric-extraction-and-score-reconstruction-chk-6)
  to match the official rule; the `tools/garage` default still needs the same
  fix. No model runs; no readiness label changed.
- 2026-12-23: W21-9 review kept API retry counts across timed wrap-up
  continuations, stopped retries after a forced wrap-up cut, and prevented
  tool-call tails from completing a cut summary.
- 2026-12-23: W21-9 made the solver and the default pre-exit repair recover
  from replies cut off at the output limit. The output cap, timeouts, API retry
  schedule and flag defaults did not change, and other unexpected finish
  reasons still end with an error. This is a reliability change; no score was
  measured. Offline tests only; no model calls, and no readiness gate changed.
- 2026-12-23: Switched the [dev artifact plan](#7-budget-and-resources) and
  recorded the owner's [conditional approval to go public](readiness.md#submission-release).
- 2026-12-22: W21-7 decided: keep `N0`, do not adopt `T1D`, and report the
  Neon and Opus scores as within noise. W21-7 cost no cash and changed no
  submission default. See [readiness](readiness.md#submission-release) for
  the App installation.
- 2026-12-22: W21-8 rechecked the entry and docs against upstream `40357c9`.
  Each opt-in context-overflow re-send logs only its `context_elision` line;
  an unrecovered overflow still ends with the same final error.
  Offline tests and a local fake model only; no paid calls, and no readiness
  gate or submission default changed.
- 2026-12-22: W21-6 capped `bash` and MCP execution timeouts at the time left
  before the wrap-up reserve and skipped requests with less than 1 s left.
  Review made the `bash` cut notice visible on evaluator errors and clarified
  that kit overhead can extend into the reserve. File tools still always run.
  Decided: no extra allowance, no new time note to the model, and no gate or
  verifier change. Offline tests only; no paid calls, and no readiness gate
  or submission default changed.
- 2026-12-22: W21-2 review made retry logs track dispatches and checked the
  live deadline on overflow replays and Retry-After handoffs. A refused
  context-overflow replay stays terminal, and the default repair requires
  a fresh final ([runtime contract](competition-notes.md#6-the-harness-interface)).
- 2026-12-22: W21-2 review kept overflow errors content-free, put retry
  logging and model calls under one deadline, and distinguished wrap-up
  exhaustion by count or deadline from a fresh final.
- 2026-12-22: W21-2 review made retry logging best-effort: an admitted model
  call dispatches first, and pending retry logs are reaped on attempt exit.
- 2026-12-21: Wave 21 Phase 2 (`W21-2`) disabled hidden OpenAI SDK retries
  (`OpenAIModelClient` defaults to `max_retries=0`), made
  `Agent._call_with_recovery` the sole deadline-aware logged retry owner
  (solver-budget exhaustion enters wrap-up; wrap-up retries need 15 s left)
  with deadline-bounded wrap-up calls and single-attempt fail-open optional
  `CC-EVG` verification, added offline mock-HTTP attempt-count tests, and
  synced [`runs.md`](../runs.md), [`readiness.md`](readiness.md), and
  [`competition-notes.md`](competition-notes.md) with the `W21-1` live
  capped canary result (`7712cca`). Zero paid API calls; `submission.yaml`,
  `REASONING_EFFORT`, request `timeout`, streaming mode, and frozen artifacts
  remain unchanged.
