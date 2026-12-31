# pe-last-exam-agent

Our entry in the Kaggle and Google competition
[**Agent Harness on Physical-Engineering's Last Exam**](https://www.kaggle.com/competitions/physical-engineerings-last-exam)
(PLE). Deadline: **5 Jan 2027, 23:59 UTC**.

PLE tests real engineering work: tasks with drawings, spreadsheets and specs.
A model cannot do this alone. It needs a **harness**: the program around the
model that gives it tools and decides when it is done. This repo is that
harness. The official evaluator in
[google-research/ple](https://github.com/google-research/ple) runs and grades it.

## What is here

| Path | What |
|---|---|
| `submission.yaml`, `serve.py`, `requirements.txt` | The entry: model, start command, dependencies |
| `harness/` | The agent |
| `third_party/ple/` | Unchanged files from the official kit |
| `prompts/` | Prompts to compare with `tools/run_prompts.py` |
| `tools/run_prompts.py` | Runs a set of prompts through the official evaluator; `--together` runs them at the same time, up to 12 runs |
| `tools/vm_run.ps1` | Does the same on a VM; `-ScoresOnly` brings back only the scores; `-CheckOnly` stops before the agent starts |
| `tools/copilot_adapter/` | [Local model server](tools/copilot_adapter/README.md) backed by GitHub Copilot; not part of the entry |
| `tests/` | Offline tests |
| `docs/competition-notes.md` | [Rules, scoring, environment and open items](docs/competition-notes.md) |
| `docs/stage1-writeup-draft.md`, `docs/figures/` | The Stage 1 writeup and its figures |
| `runs.md` | [Log of every evaluation run](runs.md) |

## Run it

Use Linux with Docker, 6 CPUs and 16.25 GB RAM
([details](docs/competition-notes.md#9-development-environment)). Put this repo
next to a `google-research/ple` checkout at `40357c9` and run from that checkout:

```sh
uv run python -m kit check ../pe-last-exam-agent        # is the entry valid?
uv run python eval/run.py ../pe-last-exam-agent         # run dev tasks, write artifacts/
uv run python -m kit artifacts ../pe-last-exam-agent    # are the artifacts valid?
```

Clear the [open items](docs/competition-notes.md#11-open-items) before using
task data or a model.

## Test it

```sh
python -m pip install -r requirements.txt pyyaml pytest
python -m unittest discover -s tests
npm test --prefix tools/copilot_adapter
```

## Deliberately not here yet

- `artifacts/`: made by `eval/run.py`, committed only for the final submission.
- Dev task data: never committed.
