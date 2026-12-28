# Project agent memory

This file is the project's committed home for project-intrinsic agent
knowledge: rules, commands and sharp edges that should travel with the code.

## What this repo is

Our entry in the Kaggle **Agent Harness on Physical-Engineering's Last
Exam** competition (`physical-engineerings-last-exam`, deadline
**2027-01-05 23:59 UTC**). We build a harness (`submission.yaml`,
`serve.py`, `third_party/ple/taskbridge.py`, `harness/`) that the official
evaluator runs on engineering tasks. Read
[`docs/competition-notes.md`](docs/competition-notes.md) before changing
anything that affects the entry; it is the cited spec. Status, work items
and budget: [`docs/plan.md`](docs/plan.md). The official kit, evaluator and
samples live upstream in
[google-research/ple](https://github.com/google-research/ple), not here.

## Non-negotiables

- **Never commit competition task data.** The Hugging Face dev set is gated
  and its access pledge forbids redistribution and training; Kaggle data is
  "Competition Use Only" (notes §8). Keep task files and task text out of
  git; task IDs are fine. The only exception is the `artifacts/` folder made
  by `eval/run.py`, which the competition requires in the final commit.
- **Never log or keep hidden-task content** anywhere (official fair-play
  rule; notes §6).
- **No paid API calls and no spending without the captain's written
  approval.** That includes paid model keys, Vertex AI, and Copilot extra
  usage beyond the plan's included credits.
- **Record every evaluation run** in the run log (`runs.md`, created with
  the first run; format in [`docs/plan.md`](docs/plan.md#5-how-we-measure-progress)).
- **Copilot training must be off** on the captain's account before any task
  data goes through Copilot (notes §11.4).
- **No private code sharing outside the team** (Kaggle rules). Do not route
  Copilot through unofficial proxies (notes §11.5).
- Never accept the competition rules or dataset terms on the captain's
  behalf. Check [`docs/readiness.md`](docs/readiness.md) before any step
  that uses task data, installs, spends or publishes.
- Follow the review and practice-test method in
  [`docs/plan.md` §2](docs/plan.md#2-how-we-work).

## Experiment protocol (A/B prompt and harness changes)

Every formal prompt or harness experiment, meaning any run used as evidence
to promote or confirm a change, follows the frozen **v2.1.0** protocol
and its **v2.2.1** amendments in
[`docs/experiment-architecture.md`](docs/experiment-architecture.md).
Informal practice screens follow its §8, are never promotion evidence and
waive no safeguard.

Key formal operating rules:

- **Frozen control & pre-score freeze (`CHK-1`):** Keep the control prompt
  frozen. SHA-256 hash prompts, runner, container tool bridge, read-only
  ledger evaluator, prospective plan and registries before any scores are
  observed; pin runner SHA-256 at startup and re-verify before admission
  and spawn. Pin requested models and verify `served_models == [requested_model]`
  on every turn (`CHK-2`).
- **Paired A/A & A/B within each `(model, task)` cell (`CHK-3`):** Launch
  paired arms simultaneously (`skew <= 5.0 s`) on a pre-frozen 50/50
  counterbalanced order (`A = treat`, `B = ctrl`).
- **Concurrency default & matching:** Default concurrency is **2 pairs**.
  **3 pairs** is allowed only when no other task containers are running on
  the host (`len(E_ext) == 0`) and Docker headroom margin is `>= 1536 MiB`.
  Within any `(model, task)` cell, A/A, A/B and any historical baseline
  repeats used for noise calibration must run at the **same achieved
  concurrency `c`**.
- **Resource guards (`CHK-5`):** Reserve `220 MiB` per active solver
  container, `max(700, peak + 50)` MiB per active verifier and `450 MiB`
  host overhead per arm. Inventory **all** running task containers on the
  host (experiment plus external, failing closed on inspect error) and
  deduct unconsumed headroom. Before running `test.sh`, acquire the
  host-wide verifier semaphore (`< 2` concurrent verifiers, with stale-PID
  lock recovery) and verify live Docker `MemAvailable` leaves
  `>= 1024 MiB` free after reserving the verifier and other containers'
  headroom.
- **Failure classification & retries (`CHK-4`, amended by `v2.2.1` `R1`/`R2`/`R4` below):** Classify runs strictly
  top-to-bottom. Only positive transport, pre-exec Docker daemon or
  verifier-harness evidence, or `OOMKilled == true` (non-solver under `R4`),
  qualifies as `infra_failure_*` (regardless of partial output files); cap
  at `1` same-concurrency retry with append-only ledger supersession,
  marking persistent failure `MISSING_INFRA_UNRESOLVED`
  (never imputed as `0.0`). `solver_timeout`, `solver_failure_output_token_ceiling`
  and `solver_failure_zero_deliverables` are **solver failures** (scored,
  never retried as infra). In the container tool bridge, only read-only
  `read_file` or a pre-exec Docker daemon error (`rc == 125` with daemon
  stderr prefix) may retry once; non-idempotent `bash` and `write_file`
  errors are returned as tool errors and never retried.
- **Score reconstruction before counting (`CHK-6`):** Before any scored run
  counts as valid, verify
  `|reward - valid * (w_p * mean_p + w_h * hard_pass_rate + w_o * mean_objective)| <= 1e-6`
  (default weights `(0.40, 0, 0.60)`, with `mean_objective` the item average
  of `G * O'`, per the [official rule](https://github.com/google-research/ple/blob/40357c9/docs/rules.md);
  `tools/garage` still defaults to an older, wrong `0.40/0.30/0.30`, so pass
  the weights explicitly; tasks reporting only a
  deterministic rubric score such as `data-center-site-model` use
  `(1.0, 0.0, 0.0)` with `mean_p` equal to that score and `valid = 1.0`).
- **Noise floor, guardrails & confirmation repeats:** Partition cells into
  ceiling guardrails (`C_guard`: baseline mean `>= 0.98`, `IQR <= 0.01`)
  and active tuning (`C_tune`) with non-circular noise floor
  `tau(m,t) = max(IQR_AA+hist(m,t,c), |r_A1 - r_A2|, 2 * Delta_grid(t), 0.020)`.
  Confirm gains or losses only with **fresh repeats (`r >= 2`, `R_max = 3`)**
  and enforce the campaign promotion and `<= 1.25x` wall-time/token
  efficiency guardrails.
- **Holdouts & judge gate (`CHK-7`, `CHK-8`):** Holdout tasks (blocked by
  ID and instruction SHA-256) are **confirmation-only**. Judge-scored
  rubric tasks stay disabled for A/B testing until the judge passes
  calibration (`ICC(2,1) >= 0.85`, flip rate `<= 5%`, anchored
  `MAE <= 0.05`, `N >= 20`, judge model disjoint from solver models).
- **`v2.2.1` bench amendments & idea intake:** Retryable Attempt 1 infra
  failures re-run **both** arms together inside `<= 5.0 s` (`R2`);
  verified pre-first-turn startup/transport disconnects retry as infra
  while observed model mismatches still fail closed (`R1`); solver-caused
  container OOM during solving scores `0.0` while host/daemon/verifier OOM
  retries as infra (`R4`). Idea Intake changes one lever per hashed Idea
  Card with deterministic guard/fresh-validation cells, leakage linting,
  CAS control-epoch rollover, and mandatory tool-free 3-Model Decision
  Council receipts (`claude-opus-5.5`, `gemini-4-neon`, `gpt-6.2-astra`)
  logged before promotions, holdout confirmation/rollbacks, or spec
  changes. Paid spend (`> $0`), Kaggle submissions, integrity overrides,
  and destructive actions remain repo-owner-only.
- **Practice capacity (future agents and Council packet preparers):** Before
  planning a capacity probe or screen, read
  [architecture §8](docs/experiment-architecture.md#8-practice-capacity-operating-note-not-part-of-the-frozen-protocol).
  Its starting target is for individual practice runs, not pairs. Council
  members have no tools and cannot open links, so paste the full text of §8
  into every experiment-planning packet and any packet that mentions a probe
  or screen.
- **Score labels:** Never call a practice or proxy score an official dev or
  leaderboard score.

## Commands

From this repo root (offline unit tests covering submission server,
prompt caching, protocol, frozen Wave 11 contracts, and `tests/garage/`):

```sh
python -m unittest discover -s tests
```

Upstream, from a `google-research/ple` checkout on
Linux (on this PC, inside the Linux toolbox container), with this entry
repo next to it:

```sh
uv run python -m kit check ../pe-last-exam-agent        # entry validity
uv run python eval/run.py ../pe-last-exam-agent         # dev runs -> artifacts/
uv run python -m kit artifacts ../pe-last-exam-agent    # artifact validity
```

Practice runs for one or many prompts (needs an approved local config; read
its [README](tools/prompt_pipeline/README.md) first):

```sh
python -m tools.prompt_pipeline PROMPTS... [--model ID]    # restart with the same --model
python -m tools.prompt_pipeline --audit    # prove saved scores again; run before deleting a machine
```

It trusts a score only when it can rebuild it from every graded item, so it
refuses the total-only `(1.0, 0.0, 0.0)` tasks that `CHK-6` allows.

Kaggle CLI on Windows: `python -m kaggle ...` with `PYTHONIOENCODING=utf-8`.
Never print or commit the Kaggle token, `HF_TOKEN` or model keys; pass keys
with `--env-file` from a gitignored file.

## Sharp edges

- Dev runs need Linux files (symlinks, LF line endings, file modes), a
  local Docker engine and 6 CPUs / 16.25 GB RAM per slot; rubric world
  images are about 17 GB each (notes §9). Upstream runs Windows work
  inside WSL 2. Here WSL 2 is not planned (last-resort fallback); the same
  tools are being tested in a Linux toolbox container on Docker Desktop.
  Its VM has about 2 GB memory and there is only a `C:` drive. Nothing
  gets installed on Windows; the toolbox test only downloads Linux images
  into Docker. Memory and image storage wait for `runtime-location`
  ([`docs/readiness.md`](docs/readiness.md)).
- The serve container can reach **one** model host only, and the proxy
  drops connections silent for 30 minutes (notes §6, §9). Bypassing it is
  forbidden.
- Running a non-sponsored dev model makes `kit check ../pe-last-exam-agent`
  say "not ready";
  switch `model_api` to a `google-cloud/<id>` before the final commit, and
  name every dev model and judge in the writeup (notes §9).
- Claude models need explicit `cache_control` breakpoints, or caching (and
  cost savings) does not happen (upstream `docs/models.md`).
- Final commit limits: `artifacts/` at most 512 MiB and 10,000 files, no LFS
  or symlinks; repo history under 1 GiB (notes §2). Keep large outputs out
  of git until the final run.
- GitHub Copilot is not a model endpoint by itself. For local runs use the
  [Copilot adapter](tools/copilot_adapter/README.md), from a copy outside the
  entry checkout.

## Working across sessions

- The repo (docs, PRs and Issues) is the **only shared memory**. Anything
  not committed or filed as an Issue is invisible to the next session.
- Open questions and next steps live in
  [GitHub Issues](https://github.com/Vikas18597/pe-last-exam-agent/issues).
  `docs/plan.md` keeps the narrative and status and links to Issues; it is
  not a separate to-do list.
- PRs and Issues use plain language, short sentences, and say "repo owner"
  rather than "captain".

## Keep in sync (always update)

Any finding, decision or evaluation run must update, **in the same
change**:

- `docs/plan.md`: status, decisions, the "Last updated" line and the
  change log.
- `docs/readiness.md`: gate labels and evidence when a gate changes.
- `docs/competition-notes.md`: facts about the competition, the harness or
  the scorer, each with a source link.
- `runs.md`: one row per evaluation run (date, SHA, model, tasks, judge,
  runs, mean score, cost per task, tokens, wall time).
- `README.md` "Deliberately not here yet".

## Maintaining this file

Keep this file for knowledge useful to almost every future agent session in this project.
Do not repeat what the codebase already shows; point to the authoritative file or command instead.
Prefer rewriting or pruning existing entries over appending new ones.
When updating this file, preserve this bar for all agents and keep entries concise.
