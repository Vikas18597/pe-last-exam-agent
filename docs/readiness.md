# Readiness checklist

**Last updated: 2026-12-23.** One row per gate between us and a scored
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
| Copilot training off before any task data touches Copilot | **confirmed** | 23 Dec 2026: GitHub's published terms for the account in use were checked, and they rule out training on our data. | Any Copilot session that sees task data, including item 3 analysis |
| Training and data-sharing toggles off on the dev model provider | **held** | Owner confirmation needed. Organizers ask entrants to turn these off (notes §9) | Item 3 |

## `runtime-location`

The repo owner approves a Linux/container machine and an install and
storage location, or defers. No install or disruption is authorized
until then.

| Gate | Label | Evidence | Blocks |
|---|---|---|---|
| A working Docker engine on this PC | **confirmed** | Docker Desktop 4.101.0, Hyper-V engine; `docker run hello-world` passed, 3 Dec 2026 | Nothing now |
| Linux environment for runs | **confirmed** | Linux toolbox container (`ple-practice` / `ple-toolbox:latest`) on Docker Desktop ran `W21-0-KitAudit` (`kit check --cancel-test`) and the live `W21-1` `eval/run.py` + `kit artifacts` canary on `data-center-site-model`; `W21-8` repeated `kit check --cancel-test` on the newer kit `40357c9` (WSL 2 not installed) | Nothing for single-task canaries; full 29-task host sizing still waits on memory/storage below |
| Memory for one slot (6 CPUs, 16.25 GB) | **held** | Single-task `data-center-site-model` ran in `ple-practice`, but Docker Desktop's VM defaults remain below full 6-CPU / 16.25 GB slot sizing. Owner decides how much Docker may take for larger tasks | Full dev pass and heavy rubric images |
| Storage location for images (about 214-300 GB) | **held** | This PC has only `C:`. Owner decides the location ([plan §7](plan.md#7-budget-and-resources)) | Full 29-task pass and 12 rubric world images |
| Install `uv`, Harbor and the upstream `ple` checkout | **confirmed** | Installed inside the `ple-practice` Linux toolbox container (nothing installed on Windows); executed `W21-0-KitAudit` and `W21-1` ([run log](../runs.md)) | Nothing now |

## `model-access-budget`

The repo owner controls all paid spend and endpoint authorization. Standing
rule: no paid API calls without written repo-owner approval.

| Gate | Label | Evidence | Blocks |
|---|---|---|---|
| Prepaid Gemini API wallet and paid-spend approval rule | **confirmed** | Standing rule: no paid spend without written approval ([`AGENTS.md`](../AGENTS.md#non-negotiables)). A one-time prepaid Gemini API wallet of about USD 15.41 is funded for serial capped verification canaries only (`W21-1` used ~$3.87 est. / $4.52 metered); about USD 11 remains and is held in reserve | Any new paid calls without explicit owner approval |
| GitHub Copilot extra-usage control | **confirmed** | The adapter enforces its [call admission rules](../tools/copilot_adapter/README.md#what-it-does) without relying on an account setting. | Extra usage without repo owner approval |
| A lawful dev model endpoint the repo owner may use | **held** | The [free local-model route](plan.md#7-budget-and-resources) still needs approval for the specific endpoint. The repo owner approved GitHub Copilot for committed sample answers. The [connection check](../tools/copilot_adapter/README.md#live-proof) used invented tasks. Before using the adapter on an exam task, clear this checklist, get a clean 24-hour repeat of the [storage check](../tools/copilot_adapter/README.md#is-anything-stored), and merge the adapter with its tests passing. How GitHub's terms apply to a published entry is still unclear ([notes §11.5](competition-notes.md#115-ways-copilot-could-fit-ranked)). Using Azure still needs the repo owner to confirm the day. | First exam task through the adapter; scored dev runs on any unapproved endpoint, including pilots that do not commit artifacts |
| Endpoint speaks OpenAI Chat Completions with tool calls, streamed and not streamed | **unknown** | `W21-1` exercised non-streamed OpenAI Chat Completions with tool calls and thought-signature replay end-to-end via `eval/run.py` on `google-cloud/gemini-4-neon` ([run log](../runs.md)); streaming mode remains untested/unused | Streaming-mode changes (not used today) |
| Harness reaches only the one model host, through the evaluator proxy | **confirmed** | `W21-0-KitAudit` passed `kit check --cancel-test` (`15` allowed, `0` refused egress connections); `W21-8` passed it again on kit `40357c9`. The [live canary](../runs.md#w21-1-turn-by-turn) stayed within single-host egress (`18` allowed, `0` refused) until our spending cap stopped the agent with an error. `kit artifacts` separately accepted the files (`harness=same`, `dev_set=same`, `edited=[]`). | Nothing now |
| Prepaid wallet reserve tracked and spend cutoff enforced | **held** | Serial capped verification canaries run behind a host metering relay that refuses new model requests once the meter reaches the cutoff; the request in flight can still finish, so the metered total can slightly exceed it (`W21-1`: `$4.50` cutoff, `$4.52` metered, about USD 11 left in the ~USD 15.41 prepaid wallet, held in reserve). Free local-model runs do not wait for this gate | Further paid calls only |

## `submission-release`

The repo owner authorizes the licence, the App access, going public at
close and the submission itself. Licence approval, the App install and
approval to go public are recorded below; the remaining decisions still
need authorization.

| Gate | Label | Evidence | Blocks |
|---|---|---|---|
| Licence: Apache-2.0 or MIT | **confirmed** | Owner approved **Apache-2.0** on 2026-12-15; root `LICENSE` committed ([notes §1](competition-notes.md#1-timeline-and-entry-rules)) | Nothing now |
| ple-submission GitHub App installed for this repo only | **confirmed** | Installed on 2026-12-22; the owner's screenshot shows this as the only selected repo. Needed because the repo is private ([notes §2](competition-notes.md#2-what-we-must-submit)) | Nothing now |
| Approval to make the repo public after close | **confirmed** (approval only) | Owner approved it on 2026-12-23, only after 2027-01-05 23:59 UTC and only after a clean full-history scan for secrets and gated exam text. Neither the scan nor the switch has happened. If the scan finds anything, stop and tell the owner (notes §2) | Repo stays private until the close and a clean scan |
| Team and prize eligibility | **held** | Owner confirmation needed if relevant. Joining does not prove prize eligibility (notes §1) | Release |
| Final submission SHA in the Writeup and on Kaggle | **held** | No final commit yet. The owner authorizes the submission; the SHA is checked on 3 Jan | Release |
