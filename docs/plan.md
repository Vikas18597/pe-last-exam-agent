# Plan of action - PLE agent harness

**Last updated: 2026-11-28 (review corrections).** Deadline: **2027-01-05, 23:59 UTC** (38 days
from today). Facts and sources live in
[`competition-notes.md`](competition-notes.md). This file says what we will
do, in what order, and what it costs. The to-do list itself is GitHub
Issues; each step below becomes one Issue when it starts.

## 1. Goal

1. **Stage 1:** a writeup in the top 100. That is what gets us into the
   hidden-set run ([notes §3](competition-notes.md#3-stage-1-the-writeup-rubric-100-points)).
   Half the points (Insight 25 + Engineering reasoning 25) come from
   careful failure analysis, not from a top score.
2. **Stage 2:** a mean hidden score of at least 0.138 at a low cost per
   task, so we land on the score-cost Pareto frontier
   ([notes §4](competition-notes.md#4-stage-2-hidden-set-run-cost-and-the-prize-rule)).
   A realistic target is a cheap model (Gemini 4 Hydrogen or Gemini 3.8
   Flash) with a harness that beats the reference harnesses for that model.

Why cheap models: on the reference leaderboard, Hydrogen reaches 0.43-0.44
on the hidden set at about $4.8-7.7 per task. Neon reaches 0.52 at about
$10.7-18 ([notes §10](competition-notes.md#10-state-of-the-art)). We cannot
afford many Neon dev runs (§4 below), and the frontier rewards cheap
entries for 2nd and 3rd place.

## 2. Phases

### Phase 0 - captain actions (blocking; no agent can do these)

- [ ] Join the competition and accept the rules on Kaggle, with your own
  account. The CLI says you have not yet.
- [ ] Ask for access to the Hugging Face dataset
  `google/physical-engineerings-last-exam` and make a read-only `HF_TOKEN`.
- [ ] Turn off Copilot model training for your account at
  `github.com/settings/copilot`, before any task data goes through Copilot
  ([notes §11.4](competition-notes.md#114-what-githubs-terms-say-about-automated-agentic-use)).
- [ ] Set Copilot's additional-usage budget to $0 with "stop usage when
  budget limit is reached", so practice can never add charges.
- [ ] Answer the questions in §7.

### Phase 1 - first three dispatchable steps

**Step 1. Set up the dev environment (needs approval to install; location
pending captain decision).**
- This PC has only a `C:` drive, and the captain avoids installing on
  `C:`. The install location (an extra drive, an external disk, `C:` after
  all, or another machine) is pending a captain decision (§7, Q3).
- Install WSL 2 with its disk image at the chosen location, then Docker
  Desktop with its data folder there. Give Docker at least 6 CPUs and
  16.25 GB RAM.
  Check first that this PC has that much free.
- Inside WSL, on the Linux file system: install `uv` and
  `uv tool install harbor==0.20.0 --with websockets`; set
  `git config core.autocrlf input`.
- Clone `google-research/ple` next to this repo (not inside it).
- Run the commands below from that upstream checkout, using WSL paths
  ([kit commands](https://github.com/google-research/ple/blob/main/kit/README.md#checking-an-entry-locally);
  [dev runs](https://github.com/google-research/ple/blob/main/eval/README.md#run-the-dev-set)).
- Done when `uv run python -m kit check sample_submissions/minimal`
  runs and the Harbor smoke task passes. Record disk use (budget: about
  10 GB base images, plus about 17 GB per rubric world image).

**Step 2. Baseline harness on 2-3 dev tasks.**
- Adapt the [`custom-openai` sample](https://github.com/google-research/ple/tree/main/sample_submissions/custom-openai)
  into `submission.yaml`, `serve.py` and `harness.py` at this repo's root,
  with its dependencies and Apache-2.0 notice kept. Do not put the entry
  in `harness/`: the submitted entry must be the repo root
  ([kit layout](https://github.com/google-research/ple/blob/main/kit/README.md#what-you-submit)).
- Choose 2-3 dev tasks that are graded by scripts only (`checks`), so no
  judge model is needed.
- Point the harness at the model the captain approves in §7 (Q5), using
  `openai-compatible/` or `gemini/` and `--env-file`.
- Run `uv run python eval/run.py ../pe-last-exam-agent` on those tasks
  with `--tasks` and `--env-file`. Log the run in the run log (§5) with
  score, tokens, cost and wall time.
- Done when one task returns a graded score and the run is logged.

**Step 3. One-day spike: can Copilot drive a PLE task?**
- Question: can `serve.py` drive the Copilot SDK (Python), with PLE's
  `exec`, `read_file` and `write_file` mapped to SDK custom tools, and the
  captain's token passed in through `--env-file`?
- Test it on the `minimal` smoke task first, then one `checks` task.
- Check, in order: (a) does it run behind the evaluator's one-host egress
  proxy, without bypassing it; (b) can it use BYOK to point at
  `MODEL_BASE_URL`, as Stage 2 would need; (c) does `--usage-output-file`
  or the SDK report tokens we can turn into PLE costs; (d) does the
  install fit in 30 minutes and 2 GiB.
- Output: a go or no-go note in `competition-notes.md` §11, with evidence.
  Stop at the end of one day either way. No proxies on Copilot's internal
  endpoint (route D) and no bridge (route C).

Steps 2 and 3 both need Step 1. Step 3 does not need Step 2.

### Phase 2 - full baseline (target by 12 Dec)

- Run all 29 dev tasks on our harness, 2 runs, on the approved dev model.
- Record per-task scores, costs and failure types (no task text).
- Pick and record the judge for `rubric` and `checks-judge` tasks. The
  default is Opus 5.5 with an explicit judge endpoint or model proxy.
  Without either, a local-only entry uses its own model. Set
  `JUDGE_MODEL` explicitly if choosing a different judge, and name the
  judge in the writeup ([notes §9](competition-notes.md#using-a-model-of-our-own-local-runs-only)).

### Phase 3 - improve and measure (12-26 Dec)

- One change at a time (ablations), each measured over at least 2 runs.
- First ideas, chosen from Gemma lessons and the reference leaderboard:
  - a tool-call and time budget, with a rule to produce the deliverable
    early (Gemma agents edited late; notes §12);
  - plan, then verify against the task's own checks before `done`
    (the `plan-verify` sample is a starting point);
  - cheap engineering helpers in `/opt/harness` (unit conversion, a
    calculator, file readers for drawings and spreadsheets) that fit in
    2 CPUs and 4 GB;
  - context compaction tuned for 6-hour tasks;
  - prompt caching to cut cost (Claude needs explicit cache breakpoints).
- Second model for the cross-model criterion: run the best version on a
  second model (any model counts; notes §3).
- Make the score-vs-cost curve: same harness at 2-3 budget levels.

### Phase 4 - freeze and submit (27 Dec-3 Jan)

- Switch `model_api` to the chosen `google-cloud/<id>` and set the
  `name`.
- Keep `submission.yaml`, `serve.py` and `harness.py` at this repo's root.
  Produce root `artifacts/` with
  `uv run python eval/run.py ../pe-last-exam-agent`. Run
  `uv run python -m kit check ../pe-last-exam-agent` and
  `uv run python -m kit artifacts ../pe-last-exam-agent`; check the
  512 MiB / 10,000 file limits
  ([notes §2](competition-notes.md#2-what-we-must-submit)).
- Add the `LICENSE`, install the ple-submission GitHub App (this repo is
  private), and note that the repo must go public at close.

## 3. Writeup schedule (aim: submitted by 3 Jan, 2 days early)

| Date | Writeup milestone |
|---|---|
| 12 Dec | Outline with the 5 criteria as headings; pick the walkthrough task for criterion 2 |
| 19 Dec | Architecture diagram; first failure breakdown from the Phase 2 baseline |
| 22 Dec | Score-vs-cost plot and the ablation table |
| 29 Dec | Full draft under 2,000 words; cover image |
| 1 Jan | Freeze the final commit; SHA at the top of the writeup |
| 3 Jan | Submit on Kaggle; re-check `uv run python -m kit check ../pe-last-exam-agent` on the frozen SHA |
| 5 Jan | Hard deadline, 23:59 UTC. Only fixes if something broke |

## 4. Budget

**Default: $0.** No paid API calls without the captain's written approval
(see [`AGENTS.md`](../AGENTS.md#non-negotiables)).

Costs per run of all 29 dev tasks, at the reference harnesses' list prices
([notes §11.6](competition-notes.md#116-cost-and-feasibility-of-practice-under-copilot)):

| Model | Per task | One run | Plan (2 baseline + ~6 ablation runs + 2 on a 2nd model) |
|---|---:|---:|---:|
| Gemini 3.8 Flash | about $2.4 | about $70 | about $700 |
| Gemini 4 Hydrogen | about $3.8 | about $111 | about $1,100 |
| Gemini 4 Neon | about $13 | about $377 | about $3,800 |

Ways to cut this:
- Run ablations on a subset of 8-10 tasks, not all 29. That is about a
  third of the cost.
- Start with `checks` tasks, which need no judge tokens.
- Use Copilot credits where route B works (Pro+ = about 18 Hydrogen tasks
  a month; notes §11.6).

The Google Cloud $300 trial is **not a model funding option for us**.
For trial signups or paid upgrades on or after 16 Nov 2026, the credit
does not cover Vertex AI/Gemini services. It also excludes managed
partner models and Gemini API costs. So it cannot fund `kit/model_proxy`
([Google Cloud trial terms](https://cloud.google.com/free/docs/free-cloud-features#during-free-trial);
[proxy backend](https://github.com/google-research/ple/blob/main/docs/models.md#running-google-cloud-models-on-your-machine)).

Compute: one local slot (6 CPUs, 16.25 GB). Tasks can take up to 6 hours
each, so a full serial run can take days. Disk at the chosen install location: about 10 GB plus
about 17 GB for each rubric world image built.

## 5. How we measure progress

- **Main number:** mean dev score across all tasks, averaged over at least
  2 runs, with cost per task next to it.
- **Noise rule** (from Gemma; notes §12): a change counts only if its mean
  gain is bigger than the spread between our own repeated runs. Until we
  measure that spread, treat gains under 0.03 as noise.
- **Run log:** every evaluation run gets one row in `runs.md` (to be
  created with the first run): date, git SHA, model, task set, judge,
  number of runs, mean score, cost per task, tokens, wall time, notes.
  Raw run outputs stay in a gitignored folder.
- **Failure log:** for each failed task, a short category (wrong number,
  missing file, timeout, bad tool use, broke a hard constraint) without
  task text. This feeds the writeup's failure figure.

## 6. Risks

| Risk | Effect | What we do |
|---|---|---|
| Copilot cannot act as the model (route B fails) | No free practice model | Captain picks a fallback (Q5); plan already assumes this is likely |
| No approved spend | No scored dev runs, so no artifacts and no entry | Ask Q5 now; Phase 0 |
| Docker and WSL 2 on this PC | 6 CPUs and 16.25 GB needed per slot; may be too tight | Check free resources in Step 1; run one slot |
| Disk: 17 GB world images; this PC has only `C:` | The install location may fill, or no good location exists | Captain picks the location (Q3); build only images for tasks we run |
| Slow runs (up to 6 hours per task) | Few runs before the deadline | Use short subsets; run overnight |
| Rule ambiguity (dataset pledge, model switching) | Possible disqualification | Follow the staff rulings in notes §9; disclose every model and judge in the writeup |
| Only 38 days | Rushed writeup | Writeup schedule starts 12 Dec |

## 7. Questions for the captain

1. **Rules:** will you join the competition and accept the rules on Kaggle
   (your account has not yet)?
2. **Data:** will you request Hugging Face access to the dataset and make
   an `HF_TOKEN`?
3. **Install:** may we install WSL 2, Docker Desktop, `uv` and Harbor,
   and where? This PC has only a `C:` drive, so the install location is
   pending your decision.
4. **Copilot:** which Copilot plan are you on (Free, Pro, Pro+ or Max)?
   Will you turn off training and set the extra-usage budget to $0?
5. **Dev model and spend:** Copilot is unlikely to work as the dev model
   (notes §11). Which fallback do you approve: a paid Gemini API key with
   a monthly cap, or another eligible option from notes §11.7? The Google
   Cloud trial cannot fund our model calls (§4). What is the spending cap?
6. **Final model:** are you happy to aim for a cheap model (Hydrogen or
   Flash) rather than the top-scoring Neon?
7. **Team:** solo, or will you add teammates (up to 5)?
8. **Licence:** MIT or Apache-2.0 for our code? (The rules allow either.)

## Change log

- 2026-11-28: first plan, from the bootstrap research.
- 2026-11-28: review corrections. Commands name the entry directory;
  entry files stay at the repo root. Dropped trial funding. Corrected
  judge defaults, image build allowance and the open-weight comparison
  in the notes. No evaluation run.
