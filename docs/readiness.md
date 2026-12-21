# Readiness checklist

**Last updated: 2026-12-21.** One row per gate between us and a scored
dev run or a valid submission. It replaces the old plan's "Phase 0" and
"Questions for the captain". Plan steps are in [`plan.md`](plan.md);
facts and sources in [`competition-notes.md`](competition-notes.md).

Labels:

- **confirmed**: checked, with evidence.
- **unknown**: not yet checked.
- **held**: waits on a repo owner decision.

Rows are grouped under the repo owner's four decisions. Only the repo
owner can settle a held row; agents never accept terms, change account
settings, install, spend or publish on his behalf. When a row changes,
update it here and in [`plan.md`](plan.md) in the same change.

Plan steps named below: **item 1** offline fixture, **item 2** this
checklist and the Writeup outline, **item 3** tiny dev pilot, **slot**
the 6-12 Dec dev slot setup, **release** the 27 Dec-2 Jan freeze and the
3 Jan submission ([plan §3-4](plan.md#3-first-three-work-items)). Items 1
and 2 are blocked by nothing here.

## `data-permission`

The repo owner reviews and accepts the current Hugging Face conditions if
he wants to, confirms approval and the dev use they permit, and checks the
model-training and data-sharing opt-outs before any task data is used.

| Gate | Label | Evidence | Blocks |
|---|---|---|---|
| Joined the competition on Kaggle; rules accepted on joining | **confirmed** | Kaggle CLI showed `userHasEntered: true` on 3 Dec 2026. Joining a Kaggle competition requires accepting its rules | Nothing now; it was needed for every scored step |
| Hugging Face dataset access approved | **unknown** | Owner confirmation needed. The dataset is gated ([notes §8](competition-notes.md#8-the-dev-data-and-its-licence)) | Item 3 and every dev run |
| Current Hugging Face access conditions reviewed and permitted dev use confirmed | **held** | Owner confirmation needed. The signed-out dataset card does not show the full current conditions; the pledge recorded on 28 Nov was not re-verified (notes §8) | Item 3 and every dev run |
| Copilot training off before any task data touches Copilot | **held** | Owner confirmation needed ([notes §11.4](competition-notes.md#114-what-githubs-terms-say-about-automated-agentic-use)) | Any Copilot session that sees task data, including item 3 analysis |
| Training and data-sharing toggles off on the dev model provider | **held** | Owner confirmation needed. Organizers ask entrants to turn these off (notes §9) | Item 3 |

## `runtime-location`

The repo owner approves a Linux/container machine and an install and
storage location, or defers. No install or disruption is authorized
until then.

| Gate | Label | Evidence | Blocks |
|---|---|---|---|
| A working Docker engine on this PC | **confirmed** | Docker Desktop 4.101.0, Hyper-V engine; `docker run hello-world` passed, 3 Dec 2026 | Nothing now |
| Linux environment for runs | **held** | Upstream runs Windows work inside WSL 2 ([notes §9](competition-notes.md#9-development-environment)). Our plan is a Linux toolbox container on Docker Desktop; a free test is under way. WSL 2 is not planned (last-resort fallback). Owner still decides `runtime-location` | Slot, item 3 |
| Memory for one slot (6 CPUs, 16.25 GB) | **held** | Docker's VM has about 2 GB by default; little RAM was free when checked on 3 Dec. Owner decides how much Docker may take | Slot, item 3 |
| Storage location for images (about 214-300 GB) | **held** | This PC has only `C:`. Owner decides the location ([plan §7](plan.md#7-budget-and-resources)) | Slot, item 3, the 29-task pass |
| Install `uv`, Harbor and the upstream `ple` checkout | **held** | Nothing installed. Waits on the rows above | Slot, item 3 |

## `model-access-budget`

The repo owner confirms a lawful, compatible endpoint and a remaining
included allowance at $0. Otherwise execution stays held, or he
explicitly authorizes a capped paid option later. Coding-agent access
alone is not enough.

| Gate | Label | Evidence | Blocks |
|---|---|---|---|
| $0 cash cap in force | **confirmed** | Standing rule: no paid calls without written approval ([`AGENTS.md`](../AGENTS.md#non-negotiables)). The [synthetic handshake](../runs.md#w21-1a-v2-live-wire-format-handshake) does not establish approval for paid dev runs | Any paid option |
| Copilot additional-usage budget at $0, stopping at the limit | **unknown** | Owner confirmation needed ([notes §11.3](competition-notes.md#113-models-prices-and-allowances)) | Practice tests that use Copilot credits |
| A lawful dev model endpoint the repo owner may use | **held** | Owner confirmation needed. Copilot is not a proven PLE endpoint (notes §11) | Item 3 |
| Endpoint speaks OpenAI Chat Completions with tool calls, streamed and not streamed | **unknown** | [Synthetic Gemini handshake](../runs.md#w21-1a-v2-live-wire-format-handshake) covered the non-streamed wrap-up shape, not both modes through a dev endpoint | Item 3 |
| Harness reaches only the one model host, through the evaluator proxy | **unknown** | Not tested; the proxy and cancel checks are part of the slot setup ([notes §6](competition-notes.md#6-the-harness-interface)) | Item 3 |
| Remaining included allowance known and the $0 cap enforceable | **held** | Owner confirmation needed. Without it, make no call | Item 3 and every later run |

## `submission-release`

The repo owner authorizes the licence, the App access, going public at
close and the submission itself. Licence approval is recorded below;
the remaining access and publication decisions still need authorization.

| Gate | Label | Evidence | Blocks |
|---|---|---|---|
| Licence: Apache-2.0 or MIT | **confirmed** | Owner approved **Apache-2.0** on 2026-12-15; root `LICENSE` committed ([notes §1](competition-notes.md#1-timeline-and-entry-rules)) | Nothing now |
| ple-submission GitHub App installed for this repo only | **held** | Owner decision. Needed because the repo is private ([notes §2](competition-notes.md#2-what-we-must-submit)) | Release |
| Repo made public when the competition closes | **held** | Owner decision (notes §2) | Release |
| Team and prize eligibility | **held** | Owner confirmation needed if relevant. Joining does not prove prize eligibility (notes §1) | Release |
| Final submission SHA in the Writeup and on Kaggle | **held** | No final commit yet. The owner authorizes the submission; the SHA is checked on 3 Jan | Release |
