# Competition notes - Physical-Engineering's Last Exam (PLE)

What we need to run and submit the entry, with sources. Most sources were
read between 27 Nov and 31 Dec 2026, with the upstream `ple` repo at
revision [`40357c9`][ple-pin] unless marked older. **If a source changes,
the source wins.** The [Kaggle page][k-overview] and [official rules][k-rules]
govern if they differ from the upstream repo. Older fuller notes are in
[git history](https://github.com/Vikas18597/pe-last-exam-agent/blob/72a5083ffa587b326e962f7713298672d68ae4b9/docs/competition-notes.md).

**Deadline: 2027-01-05, 23:59 UTC**, for both the Kaggle Writeup and the
GitHub commit ([Timeline][k-timeline]). Slug: `physical-engineerings-last-exam`.
The repo owner has joined. What is still open: [§11](#11-open-items).

## 1. Timeline and entry rules

- **Dates** ([Timeline][k-timeline]): Stage 1 judging done 19 Jan 2027 (top
  100 advance). Stage 2 done and winners announced 26 Jan 2027.
- **Teams**: at most 5 people, one submission per team. One account per
  person. Age, residency, export-control and employer-consent rules apply;
  joining does not prove prize eligibility ([Rules][k-rules]).
- **No private code sharing** outside the team ([Rules][k-rules]).
- **Outside data and models** must meet the "Reasonableness Standard" on
  cost and access. Competition data is "Competition Use Only"
  ([Rules][k-rules]; §8).
- **Licence**: Apache-2.0 or MIT for code, CC BY 4.0 for the writeup and
  docs ([Rules][k-rules] §5). Ours is Apache-2.0 ([`LICENSE`](../LICENSE)).

## 2. What we must submit

One **Kaggle Writeup** and one **GitHub commit**
([Submission Requirements and Evaluation][k-overview]):

- Writeup: at most **2,000 words**. It must cover all 5 rubric criteria
  (§3). It needs a Media Gallery cover image and **3 figures**: an
  architecture diagram, a score-vs-cost plot, and a failure breakdown on
  the 29 dev tasks. It can be un-submitted, edited and re-submitted until
  the deadline. Drafts are not judged.
- Put the repo URL under `Project Links`. Put the 40-character commit SHA
  (`git rev-parse HEAD`) at the top of the writeup.
- That commit must hold, at the repo root: `submission.yaml`, the
  `LICENSE`, and the unpacked `artifacts/` made by
  `uv run python eval/run.py ../pe-last-exam-agent`. It must pass
  `uv run python -m kit check ../pe-last-exam-agent` and
  `uv run python -m kit artifacts ../pe-last-exam-agent`. Run these from
  the upstream `ple` checkout on Linux, with this entry repo next to it
  ([`kit/README.md`][ple-kit]; [`eval/README.md`][ple-eval]).
- `uv run python -m kit validate ../pe-last-exam-agent` checks
  `submission.yaml` only and needs no Docker. It does not replace
  `kit check` or `kit artifacts` (3 Dec; [pinned `kit/README.md`][ple-kit-pin]).
- `artifacts/`: an unpacked folder, at most 512 MiB and 10,000 files. No
  Git LFS and no symlinks ([Evaluation][k-overview]). Repo history must
  stay under 1 GiB ([Guide][guide]).
- Per task (checked 4 Dec 2026; [pinned `docs/artifacts.md`][ple-artifacts-pin]): one
  task folder at most 256 MiB and 2,000 deliverable files; one deliverable
  file at most 95 MiB. A commit with no dev task holding usable artifacts
  is refused rather than scored 0. A manifest mismatch, including
  artifacts edited after export, gives a warning; the artifacts are then
  graded as is. This is not permission to hand-edit exported artifacts.
  Never hand-edit them or let the harness read them during a build or run.
  Upstream still says a harness that reads its own artifacts breaks the
  competition rules ([pinned `docs/artifacts.md`][ple-artifacts-pin]).
- A **private** repo must install the
  [ple-submission GitHub App](https://github.com/apps/ple-submission/installations/new)
  and stay private, shared with that app, until the deadline (5 Jan 2027,
  23:59 UTC), then be made public right after ([Submission
  Requirements][k-overview]; Addison Howard, Kaggle staff, FAQ
  [771070][f771070], read 31 Dec). It is installed for this repo.
- If dev scores came from a non-frontier local judge, the writeup must
  name the actual `JUDGE_MODEL` ([Submission Requirements][k-overview]).
  For local judge selection and defaults, see §9.
- Entries go only through Kaggle Writeups. Direct submission on
  ple-bench.com is closed ([Evaluation][k-overview]).

## 3. Stage 1: the writeup rubric (100 points)

From the [Evaluation][k-overview] tab:

| Criterion | Points | Judges look for |
|---|---:|---|
| 1. Insight and failure analysis | 25 | Real dev-set failures, controlled ablations ("we added X, score went A to B"), ideas that failed |
| 2. Engineering reasoning | 25 | One dev task walked through against a licensed engineer's workflow |
| 3. Cross-model generalizability | 15 | At least 2 models on the 29 dev tasks (local or personal models count); which changes help every model |
| 4. Efficiency and scaling | 20 | Dev score against compute budget; where it plateaus |
| 5. Clarity and visuals | 15 | Written for an ML reader with no engineering background; headline near the top; the 3 figures; under 2,000 words |

- The **top 100** writeups go to Stage 2. Entries must first pass the
  automatic `kit check ../pe-last-exam-agent` and
  `kit artifacts ../pe-last-exam-agent` checks. They may also be
  pre-screened on a few hidden tasks ([Evaluation][k-overview];
  [`kit/README.md`][ple-kit]).
- Any 2 models meet criterion 3. You do not need two paid cloud endpoints
  (Addison Howard, Kaggle staff, forum [757726][f757726], 11 Nov 2026).

## 4. Stage 2: hidden-set run, cost and the prize rule

From the [Evaluation][k-overview] tab unless noted:

- **56 hidden tasks**: 6 Structural, 9 Civil, 18 Electrical, 23 Mechanical.
- **Build**: the evaluator clones our commit and runs `install` once in a
  `debian:bookworm` container. Limit: 30 minutes; `/opt/harness` at most
  2 GiB compressed and 8 GiB unpacked. Internet is available only during
  `install` (3 Dec; [pinned `kit/README.md`][ple-kit-pin]).
- **Smoke test**: `serve` must bind `0.0.0.0:$PORT` within 120 s, write a
  test file and send `done`.
- **Reproducibility**: it grades our committed dev `artifacts/` and re-runs
  a random dev sample live. Entries that fail this, or hard-code outputs,
  are disqualified.
- **Per task**: our serve container gets 2 CPUs, 4 GB RAM, 512
  processes, a read-only root and `/opt/harness`, a writable 1 GB `/tmp`
  and `$HOME`, and **6 hours**, over a WebSocket. The task container is
  separate, with its own resources (3 Dec;
  [pinned `kit/README.md`][ple-kit-pin]; §9). A task with no `done` or
  `error` frame scores 0.
- **Token cap**: at most 100 million total tokens per task, input plus
  output (FAQ [771070][f771070], read 31 Dec). **Open:** a participant
  counted cached re-reads towards it; staff had neither confirmed nor
  corrected that in what we read.
- **Grading**: verification scripts for numbers, CAD/IFC geometry and
  constraints. An LLM judge (Claude Opus 5.5) for open-ended work. Each
  task scores 0.0-1.0.
- **Runs**: 3 independent runs of all 56 tasks (168 task runs).
- **Cost**: average cost per task, from token use at Model Garden prices.
  The forum price table in §5 is the one used.
- **Prize rule**: entries are placed on the performance-cost **Pareto
  frontier** of mean score against average cost. Prizes go to the **top 3
  by mean score among entries on that frontier**. An entry needs a mean of
  **at least 0.138**. Ties break on the Stage 1 score, then the earlier
  submission.
- **Faults**: evaluator faults and sponsored-endpoint rate limits or
  outages are retried with no penalty. Crashes and exhausting our own
  resources (for example the egress proxy's 256 MiB memory) count against us
  ([pinned `docs/protocol.md`][ple-protocol-pin]). So did `HTTP 400`
  responses and the 6-hour limit in the [older `docs/rules.md`][ple-rules-old];
  upstream has since removed that text.
- **Network**: in Stage 2 the proxy blocks custom API keys, outside model
  servers and web search. Google pays for the model.

Still unanswered on the forum (28 Nov): whether the organizers' reference
harnesses count as frontier points ([762002][f762002], [759266][f759266]),
and how cache writes and retries are costed ([759266][f759266]).

## 5. Sponsored models and fixed Stage 2 prices

The submission's `model_api` must name one of **12** `google-cloud/<id>`
models ([pinned `docs/models.md`][ple-models-pin], 22 Dec 2026). Gemini 4
Carbon, Neon and Hydrogen were added after launch, and
`google-cloud/gemini-helium` on 22 Dec. Not every model on the research
leaderboard is an eligible final model. The official kit accepts Helium
(FAQ [771070][f771070], read 31 Dec). Staff said there that support for
`google-cloud/claude-sonnet-5-6` and `google-cloud/claude-opus-5-6` is
coming "shortly". On 2 Jan 2027 the repo owner confirmed that
`google-cloud/claude-opus-5-6` is on Kaggle's allowed list (added after
launch), and the entry now names it. **Open:** on 2 Jan neither the pinned
kit (`40357c9`) nor upstream `main` listed it. `kit/models.py` rejects an
unlisted `google-cloud/<id>`, so `kit validate`, `kit check` and
`eval/run.py` fail on the entry until the kit adds the id.

Prices per million tokens, **fixed for the whole competition** (Addison
Howard, forum [761530][f761530], posted 24 Nov 2026, read again 31 Dec):

| `model_api` | Input | Output | Cached input |
|---|---:|---:|---:|
| `google-cloud/gemini-4-carbon` | $4.00 | $20.00 | $0.20 |
| `google-cloud/gemini-4-neon` | $3.00 | $15.00 | $0.15 |
| `google-cloud/gemini-4-hydrogen` | $1.50 | $7.50 | $0.075 |
| `google-cloud/gemini-4-argon` | $4.00 | $20.00 | $0.20 |
| `google-cloud/gemini-helium` | $1.50 | $7.50 | $0.075 |
| `google-cloud/gemini-3.8-flash` | $1.50 | $7.50 | $0.15 |
| `google-cloud/gemini-3.1-pro-preview` | $2.00 ($4.00 over 200K) | $12.00 ($18.00) | $0.20 ($0.40) |
| `google-cloud/gemma-4-26b` | $0.15 | $0.60 | $0.015 |
| `google-cloud/claude-opus-5-5` | $4.00 | $20.00 | $0.20 |
| `google-cloud/claude-sonnet-5-6` (not in the kit yet) | $2.00 | $10.00 | $0.10 |
| `google-cloud/claude-opus-5-6` (on Kaggle's list, added after launch; not in the kit at `40357c9`) | $4.00 | $20.00 | $0.20 |
| `google-cloud/gpt-oss-120b` | $0.09 | $0.36 | n/a |
| `google-cloud/glm-5.2` | $1.40 | $4.40 | $0.14 |
| `google-cloud/llama-4-maverick` | $0.35 | $1.15 | n/a |

How the model reaches our code: the evaluator proxy sets `MODEL_BASE_URL`
and `OPENAI_BASE_URL` (OpenAI Chat Completions), plus `ANTHROPIC_BASE_URL`
for Claude and `GOOGLE_GEMINI_BASE_URL` for Gemini. The key works only for
the declared model ([`docs/models.md`][ple-models]).

### Gemini effort levels

From the [pinned `docs/models.md`][ple-models-pin], 22 Dec 2026. "Default" is
what the model gateway and `kit/model_proxy` use when a harness request names
no level; "kit mapping" is what `kit/model_proxy` does on Chat Completions.
LLM judge calls are the one exception: they run at the model's standard
default (through `<model>-judge` on `kit/model_proxy`). If Claude Opus 5.5
refuses a judge request, the model gateway and `kit/model_proxy` send it once
to Claude Opus 5. This fallback applies only to judge requests, not harness
requests.

| Model | Accepted Chat Completions levels | Default | Kit mapping |
|---|---|---|---|
| Gemini 4 Neon, Gemini 4 Hydrogen | `low`, `medium`, `high`, `xhigh` | `xhigh` | `max` becomes `xhigh` |
| Gemini Helium | `minimal`, `low`, `medium`, `high`, `xhigh` | `xhigh` | `max` becomes `xhigh` |
| Gemini 4 Argon, Gemini 4 Carbon | `low`, `medium`, `high` | `high` | `max` and `xhigh` become `high` |

On the native Gemini API, Argon also accepts `MAX` for
`thinkingConfig.thinkingLevel`, but reasons less at `MAX` than at `HIGH`.

Other Gemini models and gpt-oss default to `high`; Claude and GLM default to
`max`. In the native Gemini API, all five models in the table reject
`thinkingBudget` (even `0`) with HTTP 400. In Chat Completions, a `thinking`
budget is ignored and the model uses its default level. All five allow up to
65,536 output tokens per standard request (32,768 when non-streaming for
Argon and Carbon) in a shared 1,048,576-token window.

**Our entry is stricter by choice.** [`harness/model_rules.py`](../harness/model_rules.py)
still lowers `xhigh` and `max` to `high` for every Gemini model, and it always
names a level, so the new `xhigh` default does not change our requests.

## 6. The harness interface

From the [Guide][guide], the [Agents][agents] page and the
[`ple` README][ple]:

- **`submission.yaml`** fields: `name` (2-39 characters), `model_api`,
  `install`, `serve`, `env`. Local-only `openai-compatible/` entries can
  also set `model_base_url` (§9; [`docs/models.md`][ple-models]).
  Unknown keys are rejected. At most 16 KiB. No secrets. `env` cannot
  override `PORT`, `HOME`, the proxy variables or the model variables
  ([`kit/README.md`][ple-kit]).
- **Serve container**: runs as uid 1000, at most 512 processes, listens on
  `0.0.0.0:$PORT`. Outbound traffic goes only through the egress proxy to
  the model's host ([`kit/README.md`][ple-kit]). The proxy closes a
  connection that is silent for 30 minutes ([`docs/models.md`][ple-models]).
- **Protocol** (WebSocket, JSON frames): the evaluator sends a `task` frame
  with the instruction, the workdir `/app`, limits (`agent_timeout_sec`
  21600, `exec_timeout_sec` 600, `max_output_bytes` 100000,
  `max_write_bytes` 10000000) and any MCP servers. The harness sends
  requests `exec`, `read_file`, `write_file` and `http` (MCP only), up to 8
  at once. Frames are up to 16 MiB; file content is base64. One-way
  messages: `log`, `usage`, `done{final_message}`, `error`. On `cancel` the
  harness must still send `done`; the evaluator keeps the WebSocket open
  for up to 10 seconds for it (3 Dec;
  [pinned `docs/protocol.md`][ple-protocol-pin]). More than 20 malformed
  frames end the session ([Agents][agents]).
- **Fair play** ([older `docs/rules.md`][ple-rules-old]; upstream now points
  to Kaggle for these): no hard-coded answers, no
  reading graders or our own artifacts during a run, no bypassing the
  egress proxy, no provider-hosted tools (they return `400`;
  [pinned `docs/models.md`][ple-models-pin]). Never log or
  keep hidden-task content.
- **Our packaged runtime**: [`submission.yaml`](../submission.yaml) pins
  `google-cloud/claude-opus-5-6` with `REASONING_EFFORT="high"` (Neon until
  2 Jan 2027; see [`runs.md`](../runs.md)). Startup
  checks the frozen prompt and gate hashes.
  - **Loop** ([agent](../harness/agent.py)): history is append-only so the
    prompt cache works, and tools run one at a time. Requests are not
    streamed and ask for at most 48,000 output tokens.
  - **Retries**: transient errors (`408`, `409`, `429`, `5xx`, lost
    connections) are retried within the time left; `400` and `402` are not.
    Replies cut at the output limit are retried twice, then the agent wraps
    up. A tool call in a cut reply never runs.
  - **Time**: slow tool timeouts are capped to protect the wrap-up reserve.
    This is best effort; a cut command can leave a partial file.
  - **File check before exit** ([gate bridge](../harness/gate_bridge.py)):
    after a final reply, the frozen gate reads the output files and may ask
    for one repair. If the check itself fails, the run goes on and the log
    says so.
  - **MCP tasks** ([tools](../harness/tools.py)): the model gets
    `mcp_list_tools` (paged) and `mcp_call_tool`, not each server's schemas.
  - **Cache and effort** ([model rules](../harness/model_rules.py)): Gemini
    caches by prefix; Claude gets explicit `cache_control` breakpoints.

### Gemini usage accounting

The [Wave 21 Phase 1a v2 handshake](../runs.md#w21-1a-v2-live-wire-format-handshake)
observed that Google's OpenAI-compatible Gemini endpoint omits
`completion_tokens_details.reasoning_tokens` while including hidden reasoning
tokens in `total_tokens`, but not in `completion_tokens`.
The [usage parser](../harness/model_client.py) counts a positive
`total_tokens - prompt_tokens - completion_tokens` remainder as output usage
only when all three explicit Chat Completions counters are nonnegative
integers and neither `completion_tokens_details.reasoning_tokens` nor
`output_tokens_details.reasoning_tokens` is present with a non-null value.
The [agent](../harness/agent.py) uses the original completion count for its
context-elision estimate, so inferred reasoning tokens affect usage reporting
without inflating the estimated replay size.

### Opt-in harness features

[`Settings.from_env`](../harness/config.py) reads these. Only the exact
lowercase value `true` turns a switch on. The submission sets none of them.

- **`HARNESS_OVERFLOW_ELISION`** ([code](../harness/context_elision.py)):
  replaces old tool outputs with short stubs at 70%, 85% and 95% of
  `HARNESS_CONTEXT_BUDGET_TOKENS` (default `1_000_000`), and after a
  context-overflow HTTP 400 if that frees space. Without it, overflow ends
  the run.
- **`HARNESS_SURGICAL_TOOLS`** ([code](../harness/tools.py)): adds an
  exact-match `edit_file` tool, line ranges in `read_file` and clearer
  truncation notices.
- **`HARNESS_TIME_PACING`** ([code](../harness/agent.py)): adds one note when
  at most 20% of the starting time is left.

## 7. Tasks and scoring

- 85 tasks in total: **29 public dev** and **56 hidden**. Dev split:
  Structural 4, Civil 9, Electrical 9, Mechanical 7 ([Data][k-data];
  [`eval/README.md`][ple-eval]).
- Each task runs in a container with the project's drawings, spreadsheets,
  specs and local services, and no internet ([Leaderboard][lb-dev]).
- Grading types: `checks` (scripts), `rubric` (LLM judge) and
  `checks-judge` (both) ([`docs/rules.md`][ple-rules]). Across all 85
  tasks: 29 automatic, 42 judge, 14 both ([Data][k-data]). The 29 dev
  tasks: 12 `checks`, 14 `rubric`, 3 both (3 Dec; public [HF dataset][hf]
  card). Pure `checks` tasks need no judge.
- Constraint tasks score `s = 0.4p + 0.6·G·O′`. Here `p` is the share of
  checks passed, `G` is a hard-constraint gate (breaking any hard
  constraint caps the item at 0.4), and `O′` is the objective compared with
  a naive baseline ([`docs/rules.md`][ple-rules]).
- A finished run keeps the grader's output next to `result.json`, in
  `verifier/`: `test-stdout.txt` and `grade.json`, `grade.log` or
  `GRADER_FAILED.txt` ([evaluator guide](https://github.com/google-research/ple/blob/40357c967e22240509792623c54ffd4a61e044d3/eval/README.md)). The fields inside
  `grade.json` are not publicly documented, so read them from the task's own
  grader before relying on them.

## 8. The dev data and its licence

- Hugging Face dataset `google/physical-engineerings-last-exam`, about
  956 MB. It is **gated**: you need an account, an approved request and an
  `HF_TOKEN` ([`eval/README.md`][ple-eval]).
- The access form asks you not to train on it, not to expose it to a model
  or agent while that model is being evaluated on PLE, and not to
  redistribute it ([HF dataset][hf], read 28 Nov).
- **Never commit dev task files or task text.** The one exception is the
  `artifacts/` folder that `eval/run.py` makes, because the competition
  requires it. Review figure excerpts and optional trajectories before
  release.

## 9. Development environment

From [`eval/README.md`][ple-eval] and [`docs/local-models.md`][ple-local]:

- Needs Linux, **Docker**, `uv` and Harbor 0.20.0
  (`uv tool install harbor==0.20.0 --with websockets`), and about 10 GB of
  disk for base images.
- The 12 rubric "world" images are about 17 GB each, so allow 214-300 GB for
  the full dev set.
- Each parallel slot needs **6 CPUs and 16.25 GB RAM**.
- Worst case, one serial run of all 29 tasks at 6 hours each is 174 hours.
  Building task images may add another hour to a run
  ([`eval/run.py`](https://github.com/google-research/ple/blob/40357c9/eval/run.py)).
- Use a Linux file system. Git for Windows clones often lose symlinks, which
  `kit check` refuses, and turn shell scripts to CRLF, which breaks them
  ([`eval/README.md`][ple-eval-pin]).

### Using a model of our own (local runs only)

From [`docs/models.md`][ple-models] and [`eval/README.md`][ple-eval]:

- `model_api` can be `openai/<m>`, `anthropic/<m>` or `gemini/<m>` (keys
  from our environment or `--env-file`). Or `openai-compatible/<m>` with an
  `https://` `model_base_url` on a public DNS name. Or
  `--model-base-url http://host:port/v1` for a server on our own machine. That
  flag only replaces the field: `submission.yaml` is checked first and must
  still hold a valid `model_base_url`
  ([local models](https://github.com/google-research/ple/blob/40357c9/docs/local-models.md#settings)).
- The kit specifies OpenAI Chat Completions with tool calls in both streamed
  and non-streamed modes. The [local adapter](../tools/copilot_adapter/README.md)
  only covers the non-streamed requests used by our packaged agent.
- The [agent](../harness/agent.py) recognizes llama-server's context-overflow
  HTTP 400; recovery requires `HARNESS_OVERFLOW_ELISION=true`.
- The serve container can reach **only that one model host**.
- `kit check ../pe-last-exam-agent` never marks such an entry ready to
  submit. We switch `model_api` to a `google-cloud/<id>` before the final
  commit.
- Judge selection: `JUDGE_BASE_URL` + `JUDGE_API_KEY`, else
  `MODEL_PROXY_URL` + `MODEL_PROXY_KEY`, else a local-only entry's own
  model endpoint and key. Unless set explicitly, `JUDGE_MODEL` defaults
  to `claude-opus-5-5` for the first two routes, but to the entry's model
  for the last route. A local Hydrogen entry without a judge endpoint or
  proxy is judged by Hydrogen, not Opus. Record the actual judge and
  disclose it in the writeup ([`eval/README.md`][ple-eval]).
- `kit/model_proxy/start.sh` is a LiteLLM proxy on Vertex AI. It bills
  **our own** Google Cloud project.

### Organizer rulings on dev models

- No Google Cloud billing account is needed. Artifacts may be made with
  "any self-hosted open-weight model ... or any personal LLM
  subscription/API key". A local judge is fine if the writeup names it;
  organizers re-score with the official judge (Addison Howard,
  [757726][f757726], 11 Nov; now on the [Evaluation][k-overview] tab).
- Making artifacts on a cheaper model and then switching `model_api` is
  accepted. Document both models in the writeup, and make sure the harness
  speaks the target model's API format (Addison Howard, [761330][f761330],
  24 Nov; FAQ [771070][f771070], read 31 Dec). Older kit wording on
  artifact and model consistency predates this ruling (3 Dec) and was
  removed upstream on 22 Dec. Keep the real provenance of every artifact and
  never relabel outputs as coming from another model.
- Not all 29 dev tasks must be run again after small late edits. The
  writeup must say which commit made which answers (FAQ [771070][f771070],
  read 31 Dec).
- Practice runs may use a personal API key or subscription only with
  provider training and data-sharing turned off (Arijit Ray,
  [757453][f757453], 19 Nov, on subscriptions; FAQ [771070][f771070], read
  31 Dec). Do not cite either as cover for our Copilot practice runs.
- In the same thread Arijit Ray also wrote that artifact generation "can
  only be run using the listed models" ([757453][f757453]). The later staff
  ruling ([761330][f761330]) and the Evaluation tab allow other models, so
  we follow those.
- No free credits are given (Rujun Han, [757726][f757726], 10 Nov).

## 10. State of the art

The organizers ran 7 public harnesses (claude-code, agy, pi, opencode,
hermes, codex, openhands) on every sponsored model. Each pair ran 3 times,
at the model's highest reasoning effort. Cost is at list price, including
cached reads ([Leaderboard][lb-dev]). Selected rows (score, cost per task):

| Model | Best dev (29 tasks) | Best hidden (56 tasks) | A cheaper strong pair (hidden) |
|---|---|---|---|
| Gemini 4 Neon | 0.599 hermes, $13.01 | 0.525 hermes, $18.13 | 0.519 claude-code, $10.71 |
| Claude Opus 5.5 | 0.551 claude-code, $17.30 | 0.486 openhands, $14.87 | 0.472 pi, $13.35 |
| Gemini 4 Carbon | 0.553 claude-code, $17.71 | 0.468 agy, $7.16 | |
| Gemini 4 Hydrogen | 0.502 pi, $3.82 | 0.437 hermes, $7.74 | 0.430 claude-code, $4.79 |
| Gemini 4 Argon | 0.473 claude-code, $7.62 | 0.411 claude-code, $8.51 | |
| Gemini 3.8 Flash | 0.303 claude-code, $2.43 | 0.282 openhands, $3.21 | 0.272 claude-code, $2.61 |
| Gemini 3.1 Pro | 0.135 claude-code, $4.61 | 0.148 hermes, $2.09 | |
| GLM 5.2 | 0.260 codex, $14.14 | 0.250 pi, $13.66 | |
| Gemma 4 26B | 0.053 openhands, $0.84 | 0.045 openhands, $0.61 | |
| gpt-oss 120B / Llama 4 Maverick | 0.045 / 0.007 | 0.046 / 0.007 | |

Read from the [Leaderboard][lb] and the [dev view][lb-dev] on 28 Nov 2026
(overall columns).

## 11. Open items

Only the repo owner can settle these. Agents never accept terms, change
account settings, spend or publish for him.

| Item | State |
|---|---|
| Hugging Face dataset access approved | Unknown; blocks every dev run |
| Current Hugging Face conditions read, and our dev use allowed | Open; blocks every dev run |
| Training and data sharing off at the dev model provider | Open for each provider used. Confirmed for GitHub Copilot on 23 Dec |
| A machine with enough memory and image storage (§9) | Open |
| Dev model endpoint approved | Open. GitHub Copilot is approved for committed sample answers through the [adapter](../tools/copilot_adapter/README.md). Before its first exam task, repeat the [storage check](https://github.com/Vikas18597/pe-last-exam-agent/blob/72a5083ffa587b326e962f7713298672d68ae4b9/tools/copilot_adapter/README.md#is-anything-stored) and get a clean result after 24 hours. How GitHub's terms apply to a published entry is unclear |
| Paid model calls | Not allowed without the repo owner's written approval |
| Repo made public | Approved, but only after the close and a clean full-history scan for secrets and exam text. If the scan finds anything, stop and tell the repo owner |
| Team and prize eligibility | Open |
| Final commit SHA in the Writeup | Open |
| Official kit accepts `google-cloud/claude-opus-5-6` (§5) | Open on 2 Jan 2027. The pinned kit and upstream `main` reject it. The final `artifacts/` run needs a kit that lists it, or the repo owner's decision |

[k-overview]: https://www.kaggle.com/competitions/physical-engineerings-last-exam/overview
[k-timeline]: https://www.kaggle.com/competitions/physical-engineerings-last-exam/overview/timeline
[k-rules]: https://www.kaggle.com/competitions/physical-engineerings-last-exam/rules
[k-data]: https://www.kaggle.com/competitions/physical-engineerings-last-exam/data
[guide]: https://ple-bench.com/competition/guide
[agents]: https://ple-bench.com/competition/agents
[lb]: https://ple-bench.com/leaderboard
[lb-dev]: https://ple-bench.com/leaderboard?set=dev
[ple]: https://github.com/google-research/ple
[ple-models]: https://github.com/google-research/ple/blob/main/docs/models.md
[ple-models-pin]: https://github.com/google-research/ple/blob/40357c967e22240509792623c54ffd4a61e044d3/docs/models.md
[ple-local]: https://github.com/google-research/ple/blob/main/docs/local-models.md
[ple-rules]: https://github.com/google-research/ple/blob/main/docs/rules.md
[ple-eval]: https://github.com/google-research/ple/blob/main/eval/README.md
[ple-kit]: https://github.com/google-research/ple/blob/main/kit/README.md
[ple-eval-pin]: https://github.com/google-research/ple/blob/40357c967e22240509792623c54ffd4a61e044d3/eval/README.md#platform-notes
[ple-pin]: https://github.com/google-research/ple/tree/40357c967e22240509792623c54ffd4a61e044d3
[ple-kit-pin]: https://github.com/google-research/ple/blob/40357c967e22240509792623c54ffd4a61e044d3/kit/README.md
[ple-artifacts-pin]: https://github.com/google-research/ple/blob/40357c967e22240509792623c54ffd4a61e044d3/docs/artifacts.md
[ple-rules-old]: https://github.com/google-research/ple/blob/5cf736f8b6e6f28eea71cae52de0c3bedaa88fa2/docs/rules.md
[ple-protocol-pin]: https://github.com/google-research/ple/blob/40357c967e22240509792623c54ffd4a61e044d3/docs/protocol.md
[hf]: https://huggingface.co/datasets/google/physical-engineerings-last-exam
[f757453]: https://www.kaggle.com/competitions/physical-engineerings-last-exam/discussion/757453
[f757726]: https://www.kaggle.com/competitions/physical-engineerings-last-exam/discussion/757726
[f759266]: https://www.kaggle.com/competitions/physical-engineerings-last-exam/discussion/759266
[f761330]: https://www.kaggle.com/competitions/physical-engineerings-last-exam/discussion/761330
[f761530]: https://www.kaggle.com/competitions/physical-engineerings-last-exam/discussion/761530
[f762002]: https://www.kaggle.com/competitions/physical-engineerings-last-exam/discussion/762002
[f771070]: https://www.kaggle.com/competitions/physical-engineerings-last-exam/discussion/771070
