# Prompt pipeline

Give it a collection of prompts. It runs each one through the official
evaluator, next to the frozen prompt, and writes down how each did. It never
asks questions. To run one prompt alone, see
[one run without the baseline](#one-run-without-the-baseline).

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
   for the `sha256` fields. `input.path` is the task's own folder: it must be
   named after the task ID and hold `task.toml`. The official runner is
   pointed at exactly this folder. That `task.toml` must say
   `grading = "checks"` under `[metadata]`: the official runner goes by it, not
   by our config. Anything else, or nothing, is refused.
3. The repo owner fills in the authorization. It must say `approved`, must not
   have expired, must match the config exactly and must confirm the three
   [readiness gates](../../docs/readiness.md). `models` lists each approved
   model ID with the one address it may use. The example is deliberately not
   approved.

`scorer.score_map` says where this task's grader saves each graded item, and
which checks it must save. Read both from the grader in the approved local task
folder, before any result exists. Never guess them and never copy them from a
result. `file` is relative to the trial folder and must be `result.json` or start
with `verifier/`, because only those files are kept. The rest are JSON pointers:
`items` holds the graded items, and the others are looked up inside each item.

Saved checks alone cannot show that the grader left one out: the average may stay
the same, and so may the number of checks. So `expected` is required. It is the
full list, made in advance:

| Part of `expected` | What to write |
|---|---|
| `items` | every item, every check in it, and `true` when that check is hard |
| `forfeits_fail_gate` | `true` or `false`: does forfeiting a hard check that was met also fail the gate? `"no_forfeits"` when the task never takes credit away |
| `answers` | `"true-or-false"`: you confirmed that the grader gives no part marks |
| `saved_decimals` | `null` when the grader saves the score without rounding, else the number of decimals (at least 6) |
| `source` | what the list was read from: the same `input_sha256` and `scorer_revision` as in the rest of the config, and `files`, the SHA-256 of each grader file by its path in the task folder |

`registered` points to a second object of `true` or `false` per check. A check
that is met but not registered forfeits its credit. It must be a separate record,
and `checks` must hold the answers from before any forfeit. It is `null` only
together with `"no_forfeits"`.

The names are private, so keep them in the gitignored config only. If any part is
missing, unclear, made for another input or scorer, or a grader file differs,
nothing starts. The same goes for a name, or any other setting, with a character
that cannot be saved as UTF-8, such as a lone `\ud800`. The pipeline can check
that the list belongs to these exact files. It cannot check that you read them
correctly.

**Which graders can be proven.** The layout decides, not the task's name:

| How the grader saves its answers | Result |
|---|---|
| Items by ID, each with one yes or no per named check, and no forfeits | can be proven |
| The same, plus a separate record of which checks were registered | can be proven |
| Ready counts per item, such as "7 of 9 met" | refused: a count cannot show which check is missing |
| A list of items without IDs | refused: nobody can tell which item is missing |
| One total, or only averages | refused: a total cannot prove itself |
| Yes or no answers that already include forfeits | refused: "never met" and "forfeited" look the same |
| Part marks for a check | refused |
| A score rounded to fewer than 6 decimals | refused: it cannot be held to 0.000001 |
| Extra or missing items or checks in the result | the run counts, its score stays unverified |
| Graded by a judge model | refused |

| Field | Meaning in the [official rule](https://github.com/google-research/ple/blob/40357c9/docs/rules.md) |
|---|---|
| `checks` | every constraint by name: `true` when met, before any forfeit |
| `registered` | every constraint by name: `false` when its credit is forfeited |
| `gate` | true when every hard constraint is met. The pipeline works this out itself and the grader's answer must agree; `null` if the grader saves none |
| `objective` | the raw objective `O` |
| `naive_objective` | the baseline `O_naive`; `null` when the task has none |

`scorer.result_glob` says where a run writes its result, starting from the
run's work folder. It must end in `/result.json`, stay below that folder (no
`..`) and spell out every level (no `**`).

`state_dir` must be on a disk that survives a shutdown, with at least
`resources.min_free_disk_mib` free. The pipeline can detect a memory-only
folder on Linux. It cannot tell whether a cloud disk is deleted with its
machine, so check that yourself.

`route.model_base_url` is required and must equal the approved address of the
model. A `google-cloud/` model gets it as `MODEL_PROXY_URL`, an
`openai-compatible/` model as `--model-base-url`. Any difference is refused
before a run starts.

Keep keys in the file named by `route.env_file`. For a `google-cloud/` model
the pipeline reads that file for one reason: the official runner lets a
`MODEL_PROXY_URL` in it win. Leave that line out, or write it once, plainly,
with the approved address. Nothing from the file is printed or copied.

`limits.run_timeout_sec` is how long one run may take before it is stopped. The
example allows 9 hours (32400 seconds):

| Part | Hours | From |
|---|---|---|
| Agent | 6 | the official [agent limit](https://github.com/google-research/ple/blob/40357c9/eval/run.py) (`AGENT_TIMEOUT_SEC`) |
| Building task images | 1 | the official build limit (`LOCAL_BUILD_SEC`) |
| Start-up, grading and cleanup | 2 | our allowance, the same margin the official [clean-up](https://github.com/google-research/ple/blob/40357c9/kit/stack.py) gives a run (`SWEEP_AGE_SEC`) |

**A shorter limit can stop a healthy run.** That run is recorded as `timed_out`.
It still counts against the approved attempts and credits, and nothing in the
batch is compared. Allow more for a task whose own grader needs longer. This
limit is not a spending cap. Changing it in a config you already use makes new
runs, because runs with different limits are not comparable.

Without `--model`, the model and effort must equal the ones in the pinned
entry's `submission.yaml`. See [choosing a model](#choosing-a-model) to run
another one.

If anything is missing, the command lists **every** problem at once, starts
nothing and exits with 2.

## Choosing a model

```sh
python -m tools.prompt_pipeline prompts/ --model openai-compatible/claude-opus-5.5
```

The whole batch, frozen prompt included, then runs on that model. No separate
entry revision is needed: the model line and `model_base_url` are changed in each
run's private copy only. `submission.yaml` in the repo stays as it is.

The official runner checks `submission.yaml` before it looks at
`--model-base-url`. For an `openai-compatible/` model it wants a
`model_base_url` with `https://` and a public DNS name. What the private copy
gets depends on the approved address:

- **A public `https://` address** is written there as it is.
- **An address on this computer** (`http://localhost` or `http://127.0.0.1`,
  such as our adapter's `http://localhost:8765/v1`) cannot stand there. The copy
  gets a fixed placeholder, `https://local-adapter-placeholder.invalid/v1`, as
  the [official guide](https://github.com/google-research/ple/blob/40357c9/docs/local-models.md#settings)
  describes. No such host can exist, so nothing can be sent to it. It is refused
  as an address to approve or use.
- **Any other address** is refused before anything starts.

Either way every run gets exactly the approved address as `--model-base-url`,
and that is the only model address it uses. A `google-cloud/` model must not
have the field, so it is left out. An entry that already names the chosen model
is not changed; its own `model_base_url` must pass the official rule.

The supported IDs are listed in [`models.py`](models.py). To use one:

1. Give it a block under `models` in the config: the name it answers with
   (`served_as`), its key file and its address. For an `openai-compatible/`
   model that is the address of its [adapter](../copilot_adapter/README.md).
   A local one is accepted and does not need to be made public. The model in
   `config.model` uses `route` instead and must not be repeated there. The
   `models` block is optional.
2. The repo owner lists the exact ID and address under `models` in the
   authorization.

The command refuses, before any run starts, a model that is unsupported, not
approved or not set up, or whose `served_as` names a different model. It never
falls back to another one. The effort stays the one the pinned entry declares;
a model that would not keep it is refused.

If another model answers, the outcome is `model_mismatch`: new runs stop and
nothing is compared.

Each model has its own runs, so results are never mixed. **Use the same
`--model` when you restart.** Without it, the command means the default
model's batch.

## One run without the baseline

```sh
python -m tools.prompt_pipeline prompt.txt --candidate-only
```

This plans one run of one new prompt, so an approval for one run is
enough. All other checks stay the same. It shows no gain or loss: the summary
has no baseline and the comparison is `withheld` with the reason `no_baseline`.

- It refuses more than one prompt, the frozen prompt, `repeats` above 1 and
  `--repeat-label`.
- It never submits a second run. If the runner stops after reserving the run but
  before it starts, the outcome is `never_started` and the run still counts
  against the approval. No other batch starts it again either. Only runs that
  were planned in a paired batch get a second try after such a stop.
- To restart, use the same command, with `--candidate-only` and the same `--model`.
- With the same settings, a prompt run this way cannot join a paired batch
  later, unless you add `--repeat-label NAME` to start a new one. A prompt from
  a paired batch without a label cannot be run this way.

## What it does

1. Checks the whole batch, including that no prompt contains task text.
2. Plans every attempt: `repeats` per prompt, plus the frozen prompt as the
   baseline unless `--candidate-only` is set.
3. For each attempt, makes a private copy of the entry with only the prompt,
   its hash pin and any chosen model with its address changed. The real
   `harness/` files are never touched.
4. Starts at most `limits.max_active` runs (never more than 2) and only when
   memory allows and no other task containers are running. The rest wait.
   `limits.admission_wait_sec` limits only waits that our own runs do not
   explain. Right before each start it checks the input and the model address
   again, and saves the list of expected checks with the task, input, scorer and
   scoring rule in `state/contracts/`. The ledger, our append-only record of
   runs, notes the list's fingerprint when it reserves the run. If that fails,
   the run does not start.
5. When a run ends, copies the official result and grader files to
   `state/proof/` before anything else, whether the run worked or not. The
   copy records the attempt, job, prompt, model, input and scorer.
6. Decides whether **the run worked**: the right task, model and input, and a
   reward that the official `results.json` marks as measured for this exact
   trial. That file must also name the approved tasks folder. If it does not,
   the outcome is `input_unconfirmed`. A solver that failed or left no files
   can still have a measured run; see [Results](#results).
7. Separately decides whether **the score is proven**, by rebuilding it from
   every item in that copy and holding it against the list saved in step 4.
   The config is not used for this, so a later change to it proves nothing.
8. Stops leftover containers that belong to its own finished runs, even when
   saving failed.
9. Writes evidence per attempt and one summary per batch.

## Restarting

The batch runs in its own background process. Closing the terminal does not
stop it. Run the same command again at any time:

| Situation | What the same command does |
|---|---|
| Batch still running | Waits up to `lock_wait_sec`, then exits with 2 if it is still busy. Starts nothing twice. |
| Batch finished | Prints the same totals. Starts nothing. |
| Runner crashed | Picks up runs that are still going, then starts the rest. |
| Runner crashed while saving a result | Saves and checks that result. Does not repeat the run. |
| A score could not be proven | Checks the kept files again, for example after you restored one from a backup. Does not repeat the run. |
| The list or the scoring rule in the config changed after a run started | Refuses with 2 and changes nothing, unless a run is [still open](#still-open). |
| A run started before lists were saved at launch | Refuses with 2, unless a run is [still open](#still-open). Its earlier records stay as they are. That run can never be proven, and this command does not repeat it. |
| A run's fate is unknown | Marks it `uncertain`. It is never started again and keeps its slot and containers. |

<a id="still-open"></a>In the two cases that refuse with 2, a run of the batch may still be open. Then the
command starts nothing new, finishes that run under its own list if it had one,
and writes the summary. An `uncertain` run counts as open too, but it stays
`uncertain` until you close it. The exit code is then the usual one: `1` while
anything is unfinished, `uncertain` or unproven.

- To repeat a finished batch on purpose, add `--repeat-label NAME`.
- Listing the same prompt twice means two intended attempts.
- A corrected list counts only for new runs. To use one after a run, add
  `--repeat-label NAME`, without `--candidate-only`. The new runs, baseline
  included, need room in the approval.
- To stop new runs, create a file called `STOP` in the state folder. Runs
  already started still finish. Delete the file to go on.
- To close an `uncertain` run, first check that it and its containers have
  really stopped. Then write `{"stopped": true}` to
  `state/attempts/<attempt>/<launch>/resolved.json` and run the command
  again. It becomes `lost`, never a score.

## Results

`state/batches/<batch>/summary.json` has one row per prompt and one set of
totals. Each attempt has two separate answers:

- `outcome`: did the run work? `complete` means the official runner measured
  it. The solver itself may still have failed.
- `score_check`: is the score proven? `verified` means the pipeline rebuilt it
  from every graded item to within 0.000001, and the grader saved exactly the
  checks on the list that was fixed before the run.

`score` is filled in only when it is verified. Otherwise there is a `reason` and
a `next_step`. The grader's own number is left out and stays in the private
[kept files](#private-files).

| Reason | Meaning |
|---|---|
| `run_not_complete` | There is no finished run to check. |
| `no_list_before_launch` | No list was fixed before this run. That is final. |
| `list_missing`, `list_changed`, `list_of_another_run` | The saved list is gone, edited or belongs to another run. |
| `components_missing` | A name on the list, or a field in an item, was not saved where `score_map` says. |
| `components_malformed` | A saved value cannot be used, or the grader saved a name that is not on the list. |
| `score_mismatch` | The items do not add up to the reward. A reward that the grader rounded by more than 0.000001 also ends here. |
| `records_disagree` | The official files contradict each other, or a saved `gate` contradicts the hard checks. |
| `evidence_not_saved` | The files could not be copied. |
| `proof_missing`, `proof_changed`, `proof_of_another_run`, `evidence_changed` | The kept files are gone, edited or from another run. |
| `unsupported_rule` | The task has no documented rule per item. |

Totals that agree with each other are not proof. A number next to the score
with no documented meaning is counted as `unexplained_values`. It is kept, but
never used, and it neither proves nor spoils a score.

The screen shows totals only: how many runs worked, how many scores are verified,
the average of a prompt once all its scores are verified, its comparison, and
fixed reason codes. `--audit` also shows each verified score. Prompts are named by
their position in the batch, starting at 1, because their names could be private;
files in a folder count in name order. The screen never shows names of checks,
single answers, unverified numbers or the text of an error. After a crash it
shows a fixed code, and the details go to `private-errors.log` in the run's
folder under `state/runners/`.

<a id="private-files"></a>**Keep all of `state/` private, on the approved machine.** Only what the screen
shows is meant to be shared.

- `state/evidence/` has one file per attempt. It holds no task or prompt text, but
  it does hold the number the grader reported, proven or not.
- `state/contracts/`, `state/proof/`, `state/attempts/` and `state/runners/` hold
  private content, such as names of checks, grader files and prompts.
- The ledger and old summaries can hold numbers from before lists were fixed at
  launch. Those are not proven.

To prove every saved score again later:

```sh
python -m tools.prompt_pipeline --audit
```

It needs only `state/`; from the config it reads just `state_dir`. It starts
nothing and changes no result. **Run it before shutting down or deleting a
machine**, and keep `state/` if anything is unproven.

One failed run does not cancel the others. New runs stop only for a cause they
all share: lost access, the wrong model, a changed or unconfirmed input, a key
file that now names another address (`route_changed`), a result or list that
could not be saved, a saved list that is gone or edited, a score that does not
add up, official files that contradict each other, an unreadable score while
none is verified yet, an expired approval, the `STOP` file, `uncertain` runs
that hold every slot, or a time, memory or disk limit. An unreadable score does
not stop the batch when that run shows `solver_failed: true` or
`artifacts_accepted: false`, because it says nothing about `score_map`.

A prompt is compared with the baseline only when **every** run in the batch is
complete, every score is verified and each pair has the same settings.
Otherwise the comparison says `withheld` and why. A real score of zero counts
as a score.

A solver that ran out of time or tokens, stopped with an error or left nothing
to grade also keeps its real score, zero or not. This follows the
[official runner](https://github.com/google-research/ple/blob/40357c9/eval/run.py),
which measures such runs and exits with 1 when the artifacts cannot be used.
The attempt then shows `solver_failed` or `artifacts_accepted: false` next to
the score. `artifacts_accepted: null` means that check could not be run. The
score must still be rebuilt from its items. These are never a score:

| Outcome | Meaning |
|---|---|
| `run_failed` | The official run failed and recorded no measured reward for this trial. |
| `not_measured` | The official records contradict each other about the reward. |
| `agent_failed` | The solver failed and no model is on record as having answered. |
| `artifacts_rejected` | The official run reported success, but its artifacts are not accepted. |
| `timed_out` | Our own `limits.run_timeout_sec` ended the run. |

Exit codes: `0` all runs complete and all scores verified, `1` finished with
failures or gaps, `2` not ready. `--audit` uses the same codes.

## What only a live run can prove

- That a run on a chosen model works end to end. For Opus 5.5 through our
  adapter that includes the run's container reaching the adapter on this
  computer, which plain Linux Docker does not allow
  ([adapter limits](../copilot_adapter/README.md)).
- The exact name a model answers with. A wrong `served_as` gives
  `model_mismatch`, and that run still counts against the approved attempts.
- Where the official run writes `result.json` and records the model that
  answered. Set `scorer.result_glob` and `scorer.served_models_pointer` from a
  real result. Wrong values give a failure, not a score.
- That the grader really saves every item, and where. The public documents name
  the grader's files but not the fields inside. If it does not save them, the
  score stays unverified.
- That `kit artifacts` accepts a run of one task, and that the launcher works
  offline from a fresh checkout copy.
- That the pinned evaluator takes `--tasks-dir` and records it in
  `results.json` above the trial folder. If it does not, no run is credited.
- That two hours are enough for this task's grader and clean-up.
- That the grader still saves every item when the solver left nothing. If it
  does not, that score stays unverified and the comparison is withheld, but the
  other prompts still run.
- That a timed-out run cleans up in time. It gets 180 seconds after the
  interrupt; the official runner allows itself 120. On Windows the run is ended
  at once, with no time to clean up.
- Memory on Docker Desktop. Off Linux, `resources.probe` must be a command that
  prints `host_avail_mib`, `commit_limit_mib`, `commit_used_mib` and
  `docker_avail_mib` as JSON.
- Spending. The pipeline reserves the worst case per attempt, but only the
  named external meter can cut off real spending.
- After a computer restart, runs that were going become `uncertain`.
- Tasks graded by a judge model are refused.

## Tests

```sh
python -m unittest tests.test_prompt_pipeline_proof tests.test_prompt_pipeline_components tests.test_prompt_pipeline tests.test_prompt_pipeline_candidate_only
```

The first two files cover the score rule with numbers worked by hand; the second
of them is about the list of expected checks. The third drives the real command,
and the fourth does so for `--candidate-only`. Only the official checkout,
Docker and the memory probe are stand-ins.
