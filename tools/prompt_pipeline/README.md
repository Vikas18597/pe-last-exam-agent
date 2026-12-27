# Prompt pipeline

Give it a collection of prompts. It runs each one through the official
evaluator, next to the frozen prompt, and writes down how each did. It never
asks questions.

```sh
python -m tools.prompt_pipeline prompts/
```

Run it from the repo root. `prompts/` can be any mix of:

- text files (one prompt each);
- folders of `.txt` or `.md` files;
- `.json` lists of strings or `{"name": ..., "prompt": ...}` objects.

The number of prompts is whatever is in there: one or many, same command.

This is a practice tool. Its scores are never official dev or leaderboard
scores, and it never names a winner to promote. Promotion follows the
[experiment protocol](../../docs/experiment-architecture.md).

**Status:** proven offline with invented data only. No live run has been
made. See [what only a live run can prove](#what-only-a-live-run-can-prove).

## Set up once

1. Copy `config.example.json` and `authorization.example.json` to
   `runs/prompt_pipeline/` as `config.json` and `authorization.json`. That
   folder is gitignored. Use `--config PATH` for another place. Paths inside
   the config are relative to the config file.
2. Fill in the config. `--digest PATH` prints the digest of a file or folder
   for the `sha256` fields.
3. The repo owner fills in the authorization. It must say `approved`, must not
   have expired, must match the config exactly and must confirm the three
   [readiness gates](../../docs/readiness.md). The example is deliberately
   not approved.

Keep keys in the file named by `route.env_file`. The pipeline passes on its
path and never reads or copies it.

The model and effort must equal the ones in the pinned entry's
`submission.yaml`. The pipeline refuses a mismatch; it does not switch models.

If anything is missing, the command lists **every** problem at once, starts
nothing and exits with 2.

## What it does

1. Checks the whole batch, including that no prompt contains task text.
2. Plans every attempt: `repeats` per prompt, plus the frozen prompt as the
   baseline.
3. For each attempt, makes a private copy of the entry with only the prompt
   and its hash pin changed. The real `harness/` files are never touched.
4. Starts at most `limits.max_active` runs (never more than 2) and only when
   memory allows and no other task containers are running. The rest wait.
5. Grades from the official result files only. It checks the task, the model
   that answered, the input, the artifacts and the score arithmetic.
6. Stops leftover containers that belong to its own finished runs.
7. Writes evidence per attempt and one summary per batch.

## Restarting

The batch runs in its own background process. Closing the terminal does not
stop it. Run the same command again at any time:

| Situation | What the same command does |
|---|---|
| Batch still running | Waits up to `lock_wait_sec`, then exits with 2 if it is still busy. Starts nothing twice. |
| Batch finished | Prints the same summary. Starts nothing. |
| Runner crashed | Picks up runs that are still going, then starts the rest. |
| A run's fate is unknown | Marks it `uncertain`. It is never started again and keeps its slot and containers. |

- To repeat a finished batch on purpose, add `--repeat-label NAME`.
- Listing the same prompt twice means two intended attempts.
- To stop new runs, create a file called `STOP` in the state folder. Runs
  already started still finish. Delete the file to go on.
- To close an `uncertain` run, first check that it and its containers have
  really stopped. Then write `{"stopped": true}` to
  `state/attempts/<attempt>/<launch>/resolved.json` and run the command
  again. It becomes `lost`, never a score.

## Results

`state/batches/<batch>/summary.json` has one row per prompt and one set of
totals. `state/evidence/` has one file per attempt. Neither holds task text or
prompt text. `state/attempts/` and `state/runners/` hold raw logs and prompts:
keep them local.

One failed run does not cancel the others. New runs stop only for a cause they
all share: lost access, the wrong model, a score that does not add up, a
changed input, an expired approval, the `STOP` file, or a time or memory limit.

A prompt is compared with the baseline only when **every** run in the batch is
complete and each pair has the same settings. Otherwise the comparison says
`withheld` and why. A real score of zero counts as a score.

Exit codes: `0` all complete, `1` finished with failures or gaps, `2` not
ready.

## What only a live run can prove

- Where the official run writes `result.json` and records the model that
  answered. Set `scorer.result_glob` and `scorer.served_models_pointer` from a
  real result. Wrong values give a failure, not a score.
- That `kit artifacts` accepts a run of one task, and that the launcher works
  offline from a fresh checkout copy.
- That offline Hugging Face mode makes the evaluator use the approved input
  revision.
- Memory on Docker Desktop. Off Linux, `resources.probe` must be a command that
  prints `host_avail_mib`, `commit_limit_mib`, `commit_used_mib` and
  `docker_avail_mib` as JSON.
- Spending. The pipeline reserves the worst case per attempt, but only the
  named external meter can cut off real spending.
- After a computer restart, runs that were going become `uncertain`.
- Tasks graded by a judge model are refused.

## Tests

```sh
python -m unittest tests.test_prompt_pipeline
```

They drive the real command. Only the official checkout, Docker and the memory
probe are stand-ins.
