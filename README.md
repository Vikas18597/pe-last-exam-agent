# pe-last-exam-agent

Our entry in the Kaggle and Google competition
[**Agent Harness on Physical-Engineering's Last Exam**](https://www.kaggle.com/competitions/physical-engineerings-last-exam)
(PLE). Deadline: **5 Jan 2027, 23:59 UTC**.

## What the competition is

PLE tests real engineering work: structural, civil, electrical and
mechanical tasks with drawings, spreadsheets and specs. Examples include
sizing cables, writing a foundation memo and routing building services
into a 3D model. A model on its own cannot do this work. It needs a
**harness**: the program around the model that gives it tools (run a
command, read a file, write a file) and decides when it is done.

We write the harness. Stage 2 requires one of 11 sponsored models.
Local dev runs can use our own model (see
[development model options](docs/competition-notes.md#using-a-model-of-our-own-local-runs-only)).

There are two stages:

1. **Stage 1 (writeup):** a Kaggle Writeup of at most 2,000 words, plus a
   GitHub commit with our harness and its results on the 29 public dev
   tasks. Judges score the writeup, and the top 100 go on.
2. **Stage 2 (hidden run):** the organizers run our harness 3 times on 56
   hidden tasks and pay for the model. Prizes go to the top 3 scores among
   entries that give the best score for their cost.

Full rules, sources and research: [`docs/competition-notes.md`](docs/competition-notes.md).

## Our goal

- Get into the top 100 with a clear writeup built on honest failure
  analysis.
- Then land on the score-cost frontier with a cheap model and a harness
  that gets more out of it.

The plan, budget and open questions are in [`docs/plan.md`](docs/plan.md).
Prompt and harness experiments follow
[`docs/experiment-architecture.md`](docs/experiment-architecture.md).
The to-do list is [GitHub Issues](https://github.com/Vikas18597/pe-last-exam-agent/issues).

## Repo layout

| Path | What |
|---|---|
| `README.md` | This file |
| `AGENTS.md` | Rules and memory for AI coding agents working here |
| `docs/competition-notes.md` | Cited facts: rules, harness interface, scoring, state of the art, the Copilot question |
| `docs/experiment-architecture.md` | Paired A/A and A/B experiment protocol (v2.1.0): isolation, capacity guards, failure taxonomy, noise floor and decision gates |
| `docs/plan.md` | Status, work items, calendar, budget, risks |
| `docs/readiness.md` | Gates before scored runs and submission; the repo owner's open decisions |
| `docs/writeup-outline.md` | Plan for each Stage 1 Writeup section |

Planned entry files live at the repo root: `submission.yaml` and
`serve.py`, copied from the kit's `minimal` sample with its
`taskbridge.py`. The sample and its licence notice are covered in
[plan §3](docs/plan.md#3-first-three-work-items).

## How to run things

Nothing runs yet. The official tools live in
[google-research/ple](https://github.com/google-research/ple). Once the
dev environment exists (the dev slot in [plan §4](docs/plan.md#4-calendar):
a Linux toolbox container on Docker Desktop, with `uv` and Harbor), the
main commands run from a checkout of that repo, with this entry repo next
to it. These are Linux paths inside that environment ([kit commands](https://github.com/google-research/ple/blob/main/kit/README.md#checking-an-entry-locally);
[dev runs](https://github.com/google-research/ple/blob/main/eval/README.md#run-the-dev-set)):

```sh
uv run python -m kit check ../pe-last-exam-agent        # is the entry valid?
uv run python eval/run.py ../pe-last-exam-agent         # run dev tasks and write artifacts/
uv run python -m kit artifacts ../pe-last-exam-agent    # are the artifacts valid?
```

## Deliberately not here yet

- Root entry files (`submission.yaml`, `serve.py`, `taskbridge.py`): plan
  [§3](docs/plan.md#3-first-three-work-items).
- The offline fixture (plan work item 1): invented problems only.
- `artifacts/` from dev runs: made by `eval/run.py`, committed only for
  the final submission.
- `LICENSE`: MIT or Apache-2.0, the repo owner's choice (Apache-2.0
  recommended; see [`docs/readiness.md`](docs/readiness.md#submission-release)).
  Required before submission.
- The run log `runs.md`: created with the first evaluation run.
- The Writeup itself: only its outline exists
  ([`docs/writeup-outline.md`](docs/writeup-outline.md)).
- Dev task data: never committed (see `AGENTS.md`).
