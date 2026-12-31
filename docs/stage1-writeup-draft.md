# Almost Right Earns 0.4 at Most: What Our Agent Learned from an Engineering Exam

- **Commit:** `[PLACEHOLDER 1: FINAL 40-CHARACTER COMMIT SHA]`
- **Code:** <https://github.com/Vikas18597/pe-last-exam-agent> (Apache-2.0)
- **Stage 2 model:** `google-cloud/gemini-4-neon`, high reasoning effort

![Cover](figures/cover.png)

## The short version

Our AI agent reads engineering files, calculates, writes deliverables and checks them. None of eight experiments showed a detectable gain.

How does an agent notice the one requirement it got wrong? Asked to look again, it tended to repeat its assumptions.

Most tasks have **hard gates**: requirements that must all be met. Miss one and that scenario (a case the task is graded on) earns at most 0.4 out of 1. Across 12 measured tasks, failed gates blocked up to **82% of the missed points**.

*Practice runs* used GitHub Copilot CLI: our instruction, but Copilot's loop. *The submitted agent* wrote its deliverables before our spending cap stopped the live run. Our scores are local, not official.

## 1. One task, start to finish

![Figure 1: how the submitted agent works](figures/figure-1-agent.png)

The agent is one conversation with one model. Its 86-word instruction says: read first, calculate with code, save files, then reopen and check them. Before replying, a best-effort check looks for empty new or changed files and for some missing files that the reply names by full path. It has no required-file list. It opens ZIP, JSON, CSV and TSV, not IFC models. It is skipped when time is running out or the run is cancelled. Inspection errors alone do not block the reply.

Our example is **`data-center-site-model`**: design a workable data-center site and deliver it as an IFC file, a standard 3D building-model format. The submitted agent scored **1.000**, meeting all 17 design constraints with no file or geometry errors. It took 15 turns (model replies).

| A practising engineer | Our agent | Where it falls short |
|---|---|---|
| Reads the brief and lists what must fit and what must stay apart | Began with short tool calls, up to five at once | Was not asked for a list a reviewer could tick off |
| Tries layouts by calculation before drawing | Spent turns 5-10 mostly reasoning, once for 18 minutes | One reply used 97% of its length limit |
| Draws the model | Wrote the IFC file in turn 11 | The grader found nothing wrong |
| Checks the drawing, not the intention | Ran a separate checking script on the finished file in turn 12, then reopened the file | Same conversation, so the checker could share the designer's mistakes |
| Has a colleague review and sign | Nothing | No licensed engineer reviewed it |
| Sends it with a cover note | Delivered files, but no closing summary | Our own $4.50 spending guard stopped the run first |

The guard refused call 16 after the model's own checker ran. The agent exited with an error before its file check. Despite that recorded error, the graders scored the files and the contest's artifact checker accepted them.

A harder example is **`heat-rejection-life-cycle-cost`**: choose replacement cooling equipment and estimate its lifetime cost. Chasing savings can break a resource limit; staying inside it can miss the savings target. An engineer would check both margins. In one practice run, 27 of 28 checks passed in every scenario. The energy estimate was off, and the agent missed the savings target by 3% in one of two scenarios. That blocked up to 0.30 points.

## 2. Where the points go, and what we tried

![Figure 2: where points are lost on 12 tasks](figures/figure-2-lost-points.png)

For tasks with hard gates, the public scoring rule is:

> score = 0.4 × (share of checks passed) + 0.6 × (1 if every hard gate passes, otherwise 0) × (design quality)

Scores are averaged over scenarios. Three of the 12 have no hard gates. The other 17 public tasks need an AI judge, and we have not measured them.

Seven of the 12 answers failed a gate in every scenario and scored between 0.26 and 0.35. Three causes stand out.

**The answer was incomplete, not wrong.** Four tasks ask for a table listing each requirement and how it was met. In `seismic-diaphragm-shear` (earthquake forces in floors and walls), every failed hard gate was a missing table row; the design itself met every hard limit. The wind version, `wind-diaphragm-shear`, lost 8 of its 12 failed checks to table rows. `division-26-specifications` (electrical specifications) mostly failed on coverage and cross-references. *We tried* a second pass asking "did you cover everything?" and another comparing the tables with the source files. *Result:* some gaps closed, but average scores did not rise. The agent could not see what was never on its list.

**The same wrong assumption was used twice.** `cooling-water-flush-plan` asks for a plan to clean a data hall's cooling pipes before use. In seven runs on two models, the requirement table was complete, yet no scenario passed every gate. The plans assumed equipment could do more than it can. In the five harder scenarios they came out 35-55% cheaper than any workable plan. *We tried* making the agent recompute its answer with new code. *Result:* it reported no violations and changed nothing, because the new code held the old assumption.

**Several limits had to hold together.** Besides the cooling example above, `mv-conveyance-study` (routing medium-voltage cables across a site) failed its structures gate in all seven runs we reviewed. *We tried* more reasoning and a separate checker. *Result:* neither cleared that gate.

Two gate failures remain: `roof-deck-design`, where some strength checks failed in every scenario, and `data-hall-device-takeoff`, a priced equipment list whose failed checks we did not record.

**Every change we tested:**

| We added… | Result | Cost | Run |
|---|---|---:|---|
| A second pass: "did you cover everything?" | 0.465 → 0.462 | +11% | `W18-A-S0` |
| A second pass: compare tables with sources | 0.488 → 0.483 | −6% | `W18-B2` |
| Recompute the answer with new code | 0.493 → 0.493 | +18% | `W18-C2` |
| A 71-word planning checklist | 0.582 → 0.554; one timeout | +17% | `W19-B-T1D` |
| A higher reasoning setting | 0.582 → 0.585 (unpaired); one timeout, second repeat halted | +82% | `W19-C-Xhigh` |
| A script that checks file rules | Never triggered; zero paired gain | +6% | `W20-R2-DEVG` |
| A separate checker with no memory of the work | 0.514 → 0.514 | +20% | `W20-R4-CCEVG` |
| A judge choosing the better of two answers (calibration only) | Right 6 times in 12 | $0.64 a call | `W19-B-Dlite` |

*All rows used Gemini 4 Neon. Four tasks per row (different sets for the first two); the judge used three. Recomputing and both checkers have within-run scores. Other score changes compare separate runs. Neon's 0.582 and $5.76 baseline averages the four task means. Costs compare with control, not the checker step alone. Against the first baseline run, the checklist took 56% longer; higher reasoning, 81%. See the [run log](https://github.com/Vikas18597/pe-last-exam-agent/blob/main/runs.md).*

The file-checker run scored 0.578, not a change caused by the checker. The separate checker flagged a correct answer and missed a bad one, though it caught a planted error earlier. The judge picked the worse cooling answer all four times.

**Repeat scores moved more than any tested gain.** Three Claude Opus 5.5 repeats with the same requested settings averaged 0.53, 0.59 and 0.67. We removed the code for both checkers, and the submitted agent uses none of these additions.

## 3. Does it hold on a second model?

We ran the same four tasks on each model, at different times, with the same instruction and effort: site model, cooling cost, flushing plan and cable routes. These practice runs did not use the submitted agent's loop, so they do not show that our agent carries over to another model.

| Mean score | Neon (Dec 18, not rerun) | Opus 5.5 |
|---|---:|---:|
| No change | 0.582 | 0.598 |
| With the planning checklist | 0.554 | 0.596 |
| Change in cost | +17% | +7% |

**We found no detectable gain on either model.** The Opus checklist took 5.6% longer than control. Only one task improved in both rounds; the test required two and a mean gain of 0.07. Three task images were rebuilt and one pair started 75 seconds apart. We counted neither as a settings change; counting either makes the result **Cannot tell**. The [run log](https://github.com/Vikas18597/pe-last-exam-agent/blob/main/runs.md#w21-7-t1d-on-opus-55) details control drift.

The failure pattern did carry over. Both models failed the same three gates in the flushing plan, and the same structures gate in the cable study. That hints the difficulty lies in the tasks, but four of 29 cannot prove it.

## 4. Score against compute

![Figure 3: score against cost](figures/figure-3-score-vs-cost.png)

Costs use contest list prices except the live-run meter.

| Source | Tasks | Score | Cost per task |
|---|---|---:|---:|
| **Our practice runs**, Neon | 12, one run each | 0.541 | $5.67 |
| **Our submitted agent**, Neon, stopped by our cap | 1 | 1.000 | $4.52 metered; $3.87 estimated |
| *Organizers*, best Neon result | 29, three runs each | 0.599 | $13.01 |

Task sets differ, so these rows cannot be ranked. Our meter charged full price for cached input; the estimate uses the discounted rate.

**Where does spending stop helping?** No budget sweep, so no known plateau. One higher-reasoning repeat cost 82% more and scored 0.003 higher than earlier baseline runs, within the noise. This unpaired comparison cannot measure the effect of effort.

**How much is left?** Scores averaged 0.541 over 12 tasks, one run each. Fixing gates could add at most 0.375 in blocked design-quality points, and only at full quality. That's a ceiling, not a forecast. Failed checks account for about 0.058 if we include a small unassigned amount. Fixing gates can recover some check credit too. Another 0.027 is known design-quality loss. Our evidence suggests more spending on the same loop won't reach the ceiling.

**Where does the money go?** In ten practice runs, 53% paid for output, 32% for new input and 15% for reused input. On the site-model task our agent reused 22% of its input, against 60% in the practice tool, and cost about twice as much.

## 5. Reproducing this

The [live run `W21-1`](https://github.com/Vikas18597/pe-last-exam-agent/blob/main/runs.md#w21-1-turn-by-turn) used `7712cca` beside the official [`google-research/ple`](https://github.com/google-research/ple) checkout. A separate relay enforced our $4.50 cutoff; `eval/run.py` does not provide it.

```sh
uv run python eval/run.py ../pe-last-exam-agent --tasks data-center-site-model --trials 1 --attempts 1 --env-file FILE
```

These run no exam tasks. Before `kit check`, use a local stand-in proxy to avoid paid calls:

```sh
uv run python -m kit check ../pe-last-exam-agent --cancel-test
uv run python -m kit artifacts ../pe-last-exam-agent
```

- **Settings:** high effort, at most 32,000 output tokens per reply, optional features off.
- **Checked:** our stand-in check passed but warned of missing sample answers (`artifacts/`), so readiness is unproven. Later commits added connection and cut-off reply recovery, with no score measured since.
- **Figures:** Install with `python -m pip install -r docs/figures/requirements.txt`, then run `python docs/figures/make_figures.py`.
- **Grading:** scripts only. The AI judge was calibration-only.

`[PLACEHOLDER 2: COMMITTED SAMPLE ANSWERS]`

## What we would do next

Give the agent something outside its own reasoning to disagree with: a requirement list taken from the source files before design starts, and a second calculation built on different assumptions.
