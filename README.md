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
| `LICENSE` | Apache License 2.0 (repo owner approved 2026-12-15) |
| `AGENTS.md` | Rules and memory for AI coding agents working here |
| `submission.yaml` | Stage-2 submission manifest pinned to `google-cloud/gemini-4-hydrogen` (`REASONING_EFFORT=high`) |
| `serve.py` | Stage-2 harness WebSocket server entry point |
| `requirements.txt` | Pinned runtime dependencies (`openai`, `websockets`) |
| `third_party/ple/` | Verbatim vendored PLE kit files (`protocol.py`, `taskbridge.py`, `LICENSE`) |
| `harness/` | Minimal Wave 11 baseline harness (frozen `system_baseline.txt`, frozen `pre_exit_gate.py`, prefix-preserving prompt caching) |
| `tools/garage/` | Idea Intake & Decision Council tooling (v2.2.1) |
| `tests/` | Offline unit tests for submission server, prompt caching, protocol, `pre_exit_gate.py`, and `tests/garage/` |
| `docs/competition-notes.md` | Cited facts: rules, harness interface, scoring, state of the art, the Copilot question |
| `docs/experiment-architecture.md` | Paired A/A and A/B experiment protocol (v2.1.0 + v2.2.1): isolation, capacity guards, failure taxonomy, noise floor and decision gates |
| `docs/plan.md` | Status, work items, calendar, budget, risks |
| `docs/readiness.md` | Gates before scored runs and submission; the repo owner's open decisions |
| `docs/writeup-outline.md` | Plan for each Stage 1 Writeup section |

## How to run things

Run the offline unit test suite from the repo root (requires `websockets` and `pyyaml`; zero API calls):

```sh
python -m unittest discover -s tests
```

The official evaluator tools live in
[google-research/ple](https://github.com/google-research/ple). Inside the
Linux toolbox container (`ple-practice`), with this entry repo next to a
`google-research/ple` checkout ([kit commands](https://github.com/google-research/ple/blob/main/kit/README.md#checking-an-entry-locally);
[dev runs](https://github.com/google-research/ple/blob/main/eval/README.md#run-the-dev-set)):

```sh
uv run python -m kit check ../pe-last-exam-agent        # is the entry valid?
uv run python eval/run.py ../pe-last-exam-agent         # run dev tasks and write artifacts/
uv run python -m kit artifacts ../pe-last-exam-agent    # are the artifacts valid?
```

## Deliberately not here yet

- Prompt compaction, gate-disable/shadow modes, reasoning-disable aliases,
  prompt-cache policy overrides, arbitrary turn caps and model-family overrides
  beyond Hydrogen/Claude: deliberately excluded from this package. Caching is
  automatic: implicit prefixes for Hydrogen, explicit breakpoints for Claude.
- Repairs or template baselines from resource-exhausted gate checks: these
  checks fail open without treating valid deliverables as defective.
- `artifacts/` from dev runs: made by `eval/run.py`, committed only for
  the final submission.
- The run log `runs.md`: created with the first evaluation run.
- The Writeup itself: only its outline exists
  ([`docs/writeup-outline.md`](docs/writeup-outline.md)).
- Dev task data: never committed (see `AGENTS.md`).
