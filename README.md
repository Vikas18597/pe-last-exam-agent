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

We write the harness. Stage 2 requires one of 12 sponsored models.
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
| `LICENSE` | Apache License 2.0; approval evidence is in [readiness](docs/readiness.md#submission-release) |
| `AGENTS.md` | Rules and memory for AI coding agents working here |
| `submission.yaml` | Stage-2 submission manifest pinned to `google-cloud/gemini-4-neon` (`REASONING_EFFORT=high`) |
| `serve.py` | Stage-2 harness WebSocket server entry point |
| `requirements.txt` | Pinned runtime dependencies (`openai`, `websockets`) |
| `third_party/ple/` | Verbatim vendored PLE kit files (`protocol.py`, `taskbridge.py`, `LICENSE`) |
| `harness/` | Stage-2 harness: [frozen baseline and opt-in features](docs/competition-notes.md#6-the-harness-interface) |
| `tools/garage/` | Idea Intake & Decision Council tooling (v2.2.1) |
| `tools/copilot_adapter/` | [Local model server](tools/copilot_adapter/README.md) that lets the agent use GitHub Copilot in local runs; not used by the submission |
| `tools/prompt_pipeline/` | [One command](tools/prompt_pipeline/README.md) that runs a collection of prompts through the official evaluator for practice; proven offline only |
| `tests/` | Offline unit tests for submission server, prompt caching, protocol, `pre_exit_gate.py`, the prompt pipeline, and `tests/garage/` |
| `docs/competition-notes.md` | Cited facts: rules, harness interface, scoring, state of the art, the Copilot question |
| `docs/experiment-architecture.md` | Paired A/A and A/B experiment protocol (v2.1.0 + v2.2.1): isolation, capacity guards, failure taxonomy, noise floor and decision gates |
| `docs/plan.md` | Status, work items, calendar, budget, risks |
| `docs/readiness.md` | Gates before scored runs and submission; the repo owner's open decisions |
| `docs/writeup-outline.md` | Plan for each Stage 1 Writeup section |
| `docs/stage1-writeup-draft.md` | The Stage 1 Writeup |
| `docs/figures/` | Writeup figures and the script that draws them (its own `requirements.txt`; not used by the agent) |

## How to run things

The evaluator installs and starts the server using [`submission.yaml`](submission.yaml).
In an environment already provisioned with its runtime dependencies and
evaluator-compatible model proxy settings, the entry point is:

```sh
python serve.py
```

This starts the WebSocket server, not an evaluation. Runtime settings, caching
and gate behavior are described in [notes §6](docs/competition-notes.md#6-the-harness-interface).
Task-data access and model calls still require the [readiness gates](docs/readiness.md).

For the offline Python suites, install runtime dependencies plus the test-only
`pyyaml` and `pytest` packages, then run from the repo root:

```sh
python -m pip install -r requirements.txt pyyaml pytest
python -m unittest discover -s tests -v
python -m pytest -v
```

Invoke pytest as a module so the repo root stays on its import path on Linux.
Test-only dependencies stay out of `requirements.txt` to keep the serve bundle
lean. Automated runs are configured in the [CI workflow](.github/workflows/ci.yml).

For offline adapter tests, see the [adapter README](tools/copilot_adapter/README.md#tests).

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

To compare one or many prompts in one go, see the
[prompt pipeline](tools/prompt_pipeline/README.md).

## Deliberately not here yet

- Individual MCP schemas as model-call tools: the model gets wrapper tools
  and discovers schemas through the [MCP catalog](docs/competition-notes.md#6-the-harness-interface).
- The [local ACP practice driver and its prerequisites](tools/acp/README.md)
  and the [local practice/screen ledger](runs.md) are not part of the
  submission harness.
- A live run of the [prompt pipeline](tools/prompt_pipeline/README.md#what-only-a-live-run-can-prove).
  It is tested offline only and still waits on the [readiness gates](docs/readiness.md).
- Exam runs through the local adapter are still gated by the
  [readiness checklist](docs/readiness.md#model-access-budget).
- Activation of the [opt-in harness features](docs/competition-notes.md#opt-in-harness-features)
  in the submission manifest.
- Prompt summarization, disable or shadow switches for the frozen pre-exit
  gate, reasoning-disable aliases, prompt-cache policy overrides, arbitrary
  turn caps and model-family overrides beyond Gemini/Claude: deliberately
  excluded from this package. See
  [runtime behavior](docs/competition-notes.md#6-the-harness-interface).
- `artifacts/` from dev runs: made by `eval/run.py`, committed only for
  the final submission. See the [capped canary record](runs.md#w21-1-turn-by-turn).
- The final Writeup: see the [Stage 1 draft](docs/stage1-writeup-draft.md).
- Dev task data: never committed (see `AGENTS.md`).
