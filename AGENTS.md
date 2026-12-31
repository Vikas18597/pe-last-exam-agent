# Project agent memory

Our entry in the Kaggle **Agent Harness on Physical-Engineering's Last Exam**
competition (deadline **2027-01-05 23:59 UTC**). The official evaluator in
[google-research/ple](https://github.com/google-research/ple), pinned at
`40357c9`, runs and grades it. [`README.md`](README.md) has the layout and
commands. Read [`docs/competition-notes.md`](docs/competition-notes.md) before
changing anything that affects the entry.

## Non-negotiables

- **Never commit competition task data or task text.** Task IDs are fine. The
  only exception is the `artifacts/` folder made by `eval/run.py`.
- **Never log or keep hidden-task content.**
- **No paid API calls or other spending** without the repo owner's written
  approval. That includes Copilot usage beyond the plan's included credits.
- **Never accept rules or dataset terms for the repo owner.** Check the
  [open items](docs/competition-notes.md#11-open-items) before using task data,
  spending or publishing.
- **Training must be off** at any provider that sees task data.
- **No private code sharing** outside the team, and no unofficial Copilot proxies.
- **Record every evaluation run** in [`runs.md`](runs.md): date, SHA, model,
  tasks, judge, runs, score, cost, tokens and wall time. Never call a practice
  score an official one.
- Never print or commit tokens or keys. Pass them with `--env-file` from a
  gitignored file.

## Sharp edges

- Do not rebuild what `eval/run.py` does. It retries evaluator faults, grades
  and writes `results.json`.
- `harness/prompts/system_baseline.txt` and `harness/pre_exit_gate.py` are
  frozen and hash-pinned; startup fails if they change.
- `third_party/ple/` holds verbatim upstream files. Do not edit them.
- Runs need Linux files (symlinks, LF line endings, file modes).
- The serve container reaches **one** model host only. Bypassing the proxy is
  forbidden, and it drops connections silent for 30 minutes.
- A non-sponsored dev model makes `kit check` say "not ready". Switch
  `model_api` to a `google-cloud/<id>` before the final commit, and name every
  dev model and judge in the writeup.
- Final commit limits: `artifacts/` at most 512 MiB and 10,000 files, no LFS or
  symlinks; repo history under 1 GiB.
- Run the [Copilot adapter](tools/copilot_adapter/README.md) from a copy outside
  the entry checkout.
- `docs/figures/make_figures.py` reads tables from `runs.md` and notes §10; keep
  their headings.

## Working here

- The repo, PRs and [Issues](https://github.com/Vikas18597/pe-last-exam-agent/issues)
  are the only shared memory. Use plain language and say "repo owner".
- When a fact, open item or run changes, update the notes or `runs.md` in the
  same change.

## Maintaining this file

Keep this file for knowledge useful to almost every future agent session in this project.
Do not repeat what the codebase already shows; point to the authoritative file or command instead.
Prefer rewriting or pruning existing entries over appending new ones.
When updating this file, preserve this bar for all agents and keep entries concise.
