# Project agent memory

This file is the project's committed home for project-intrinsic agent
knowledge: rules, commands and sharp edges that should travel with the code.

## What this repo is

Our entry in the Kaggle **Agent Harness on Physical-Engineering's Last
Exam** competition (`physical-engineerings-last-exam`, deadline
**2027-01-05 23:59 UTC**). We build a harness (`submission.yaml`,
`serve.py`, `taskbridge.py`) that the official evaluator runs on engineering
tasks. Only planning docs exist so far. Read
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
- Every harness idea gets two AI reviews and three-model practice tests
  on invented problems before and after it is built
  ([`docs/plan.md`](docs/plan.md#2-how-we-work)).

## Commands

None in this repo yet. Upstream, from a `google-research/ple` checkout on
Linux (on this PC, inside the Linux toolbox container), with this entry
repo next to it:

```sh
uv run python -m kit check ../pe-last-exam-agent        # entry validity
uv run python eval/run.py ../pe-last-exam-agent         # dev runs -> artifacts/
uv run python -m kit artifacts ../pe-last-exam-agent    # artifact validity
```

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
- Copilot is not a model endpoint for the evaluator, and its credits cost
  about list price (notes §11).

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
