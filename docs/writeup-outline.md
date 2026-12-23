# Writeup outline

**Planned 2026-12-03; statuses updated 2026-12-23.** Current text and evidence are in the
[Stage 1 draft](stage1-writeup-draft.md).

The Stage 1 Writeup is scored on five criteria worth 100 points
([notes §3](competition-notes.md#3-stage-1-the-writeup-rubric-100-points)).
This file says, for each criterion, what we hope to claim, what evidence
would back it, which figure or table shows it, and which plan step makes
it ([plan §3-4](plan.md#3-first-three-work-items)). A claim we cannot back
with our own measured evidence is dropped or reported as untested, never
invented.

## Fixed items

These are required or decided, whatever the results
([notes §2](competition-notes.md#2-what-we-must-submit), [§9](competition-notes.md#9-development-environment)):

| Item | Rule | Status |
|---|---|---|
| Commit SHA | The 40-character SHA of the submitted commit at the very top | placeholder until the final commit |
| Length | At most **2,000 words**; a submitted Writeup, not a draft | written; submission still to do |
| Cover image | In the Media Gallery | [made](figures/cover.png), not uploaded |
| Architecture diagram | Required figure | [made](figures/figure-1-agent.png) |
| Failure breakdown | Required figure | [made](figures/figure-2-lost-points.png); labels measured and unmeasured coverage |
| Score-versus-cost plot | Required figure | [made](figures/figure-3-score-vs-cost.png) |
| Ablation table | Our evidence for criterion 1 | written |
| Cross-model table | Our evidence for criterion 3 | See the [Stage 1 draft](stage1-writeup-draft.md) |
| One engineering walkthrough task | Our evidence for criterion 2 | written (`data-center-site-model`) |
| Every dev model and judge named | Required when dev runs used other models or a local judge (notes §9) | written; update if the sample answers use another model |
| Repo URL | Under Project Links | in the draft; add it on Kaggle |

## 1. Insight and failure analysis (25 points)

- **Claim we hope to make:** we know where our harness fails on the dev
  set and why, and one controlled change moved the score from A to B.
- **Evidence:** per-task outcomes and failure categories from the run log;
  a paired A/B with the same tasks, model, settings and budgets; the ideas
  that did not help.
- **Figure or table:** failure breakdown (required figure); ablation table.
- **Plan step:** item 3 (tiny pilot), then the 13-19 Dec reference pass
  and the 20-26 Dec improvement round.
- **Status:** see the [ablation results](stage1-writeup-draft.md#2-where-the-points-go-and-what-we-tried).

## 2. Engineering reasoning (25 points)

- **Claim we hope to make:** on one dev task, our harness follows the
  steps a licensed engineer would take: read the inputs, check units and
  constraints, then deliver.
- **Evidence:** a step-by-step walkthrough of one dev task, compared with
  a licensed engineer's workflow. We do not claim an engineer endorsed it.
  No task text beyond what the rules allow.
- **Figure or table:** an annotated walkthrough of the chosen task.
- **Plan step:** walkthrough task picked by 19 Dec; written 20-26 Dec.
- **Status:** written; no licensed engineer has reviewed it.

## 3. Cross-model generalizability (15 points)

See the [rubric](competition-notes.md#3-stage-1-the-writeup-rubric-100-points)
for the coverage target and the [Stage 1 draft](stage1-writeup-draft.md)
for the comparison and its limits.

## 4. Efficiency and scaling (20 points)

- **Claim we hope to make:** we know how dev score changes with the
  budget (tool calls, tokens, time) and where it stops improving.
- **Evidence:** the same harness at 2-3 budget levels, with tokens and
  cost per task from the run log.
- **Figure or table:** score-versus-cost plot (required figure), showing
  the plateau.
- **Plan step:** 20-26 Dec, only if the allowance permits.
- **Status:** written. No budget sweep was run, so the draft names no plateau.

## 5. Clarity and visuals (15 points)

- **Claim we hope to make:** an ML reader with no engineering background
  can follow the Writeup.
- **Evidence:** plain language, a headline result near the top, the
  required figures, and a word count under 2,000.
- **Figure or table:** cover image; architecture diagram (required figure).
- **Plan step:** architecture diagram by 19 Dec; full draft by 30 Dec.
- **Status:** written.
