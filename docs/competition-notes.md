# Competition notes - Physical-Engineering's Last Exam (PLE)

Distilled reference so a future session does not have to re-read every
official page. Every fact below links to its source. Sources were read on
27-28 Nov 2026 unless a line says otherwise; lines marked "3 Dec" were read
on 3 Dec 2026, upstream files at `ple` revision
[`5cf736f`][ple-pin-old] (main on 23 Nov 2026). On 22 Dec 2026 the pinned
links were rechecked and moved to [`40357c9`][ple-pin] (main that day);
links to the older revision are marked. Facts can change. When a
source changes, update this file in the same change (see
[`AGENTS.md`](../AGENTS.md#keep-in-sync-always-update)).

**Where the rules live now (22 Dec 2026).** Upstream cut
[`docs/rules.md`][ple-rules-pin] down to task scoring. For eligibility,
submission, ranking, dev-artifact and fair-play rules it points to the
[Kaggle page][k-overview] and [official rules][k-rules], and says Kaggle
governs if the two differ. The removed text covered fair play and how
harness failures count; it is still readable at the
[older revision][ple-rules-old]. We could not read the Kaggle rules page in
this recheck, so we do not know whether each removed rule still applies
there. Until someone checks, we keep to the fair-play list in
[§6](#6-the-harness-interface).

**Deadline: 2027-01-05, 23:59 UTC.** The Kaggle Writeup and the committed
GitHub repo (with dev-set `artifacts/`) are both due then
([Timeline][k-timeline]; `python -m kaggle competitions list -s "last exam"`
shows `2027-01-05 23:59:59`). Competition slug:
`physical-engineerings-last-exam`.

**Our entry status (3 Dec 2026).** The repo owner **has joined**. The
Kaggle CLI (`python -m kaggle competitions list -s
physical-engineerings-last-exam --format json`) shows
`userHasEntered: true` and `deadline: 2027-01-05T23:59:59` (it showed
`False` on 28 Nov). Each person needs their own Kaggle account and
accepts for themselves ([Rules][k-rules]). This GitHub repo is private.
Gates still open are in [`readiness.md`](readiness.md).

Main sources, used by short name below:

| Short name | What | URL |
|---|---|---|
| Overview / Evaluation / Timeline / Submission Requirements | Kaggle overview tabs | [kaggle.com/competitions/physical-engineerings-last-exam][k-overview] (read with `python -m kaggle competitions pages`) |
| Rules | Kaggle rules | [k-rules] |
| Data | Kaggle data tab | [k-data] |
| Guide / Agents | Organizer guide and coding-agent instructions | [ple-bench.com/competition/guide][guide], [/competition/agents][agents] |
| Leaderboard | Organizer-run reference results | [ple-bench.com/leaderboard][lb] (hidden set), [?set=dev][lb-dev] |
| `ple` repo | Official kit, evaluator, docs and samples (Apache-2.0) | [github.com/google-research/ple][ple] |
| Template | Starter entry | [physical-engineerings-last-exam/submission-template][template] |
| HF dataset | Dev task files | [huggingface.co/datasets/google/physical-engineerings-last-exam][hf] |
| Forum | Kaggle discussion | `kaggle.com/competitions/physical-engineerings-last-exam/discussion/<id>` |

---

## 1. Timeline and entry rules

- **Dates** ([Timeline][k-timeline]): start 9 Nov 2026. Final submission
  5 Jan 2027. Stage 1 judging done 19 Jan 2027 (top 100 advance). Stage 2
  done and winners announced 26 Jan 2027. All at 23:59 UTC.
- **Join and team-merger deadline** (3 Dec): the Timeline publishes no
  separate one. The Rules refer to an "Entry Deadline" whose date we did
  not confirm ([Timeline][k-timeline]; [Rules][k-rules]). It no longer
  matters for us: the repo owner has already joined.
- **Teams**: at most 5 people. One submission per team. Team mergers are
  allowed ([Rules][k-rules]).
- **Eligibility** (3 Dec): one account per person. Age, residency and
  export-control rules apply, and employer consent where needed. Joining
  does not by itself prove prize eligibility ([Rules][k-rules]).
- **Prizes**: 1st $250,000, 2nd $100,000, 3rd $50,000 ([Rules][k-rules]).
- **No private code sharing** outside the team. Public sharing on the forum
  is fine ([Rules][k-rules]).
- **Outside data and models** are allowed if they meet the "Reasonableness
  Standard" on cost and access ([Rules][k-rules]).
- **Data use**: "Competition Use Only" ([Rules][k-rules]). See §8 for the
  dataset's own access pledge.
- **Licence**: a winning entry is licensed Apache 2.0 or MIT for code and
  CC BY 4.0 for the writeup and docs ([Rules][k-rules] §5 "Winners'
  License"). The committed repo must
  carry an Apache-2.0 or MIT `LICENSE`
  ([Submission Requirements][k-overview]). The Rules summary names
  Apache-2.0; the detailed clause also allows MIT (3 Dec). Our licence is
  in the root [`LICENSE`](../LICENSE); owner approval is recorded under
  [`readiness.md`](readiness.md#submission-release).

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
  the upstream `ple` checkout on Linux (this PC's plan: §9), with this
  entry repo next to it
  ([`kit/README.md`][ple-kit]; [`eval/README.md`][ple-eval]).
  The server can use any language; `serve` names its command
  ([`kit/README.md`][ple-kit]). The kit does not require Python or any
  particular file names. Our entry uses the kit's `minimal` task bridge;
  its provenance and integrity checks are documented in
  [`third_party/ple/README.md`](../third_party/ple/README.md).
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
  competition rules ([pinned `docs/artifacts.md`][ple-artifacts-pin]). The
  hand-edit ban and the disqualification warning come from the
  [older `docs/rules.md`][ple-rules-old], since removed (see the top of this
  file).
- A **private** repo must install the
  [ple-submission GitHub App](https://github.com/apps/ple-submission/installations/new)
  and be made public when the competition closes ([Submission
  Requirements][k-overview]).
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
  that text has been removed upstream (see the top of this file).
- **Network**: in Stage 2 the proxy blocks custom API keys, outside model
  servers and web search. Google pays for the model.

What this means for us (our reading, not an official statement): the top
scorer is always on the frontier, because nothing beats it on score. Cost
matters for 2nd and 3rd place. A cheaper entry with an equal or higher
score pushes a dearer one off the frontier.

Still unanswered on the forum (28 Nov): whether the organizers' reference
harnesses count as frontier points ([762002][f762002], [759266][f759266]),
and how cache writes and retries are costed ([759266][f759266]).

## 5. Sponsored models and fixed Stage 2 prices

The submission's `model_api` must name one of **12** `google-cloud/<id>`
models ([pinned `docs/models.md`][ple-models-pin], 22 Dec 2026). Gemini 4
Carbon, Neon and Hydrogen were added after launch, and
`google-cloud/gemini-helium` on 22 Dec. Older text gives smaller counts: on
3 Dec the Kaggle Overview listed 11, while the Evaluation tab's "Minimum
Requirements" line and the organizer [Guide][guide] said 8. We have not
re-read those pages since. Not every model on the research leaderboard is
an eligible final model.

Prices per million tokens, **fixed for the whole competition** (Addison
Howard, forum [761530][f761530], 24 Nov 2026). The post predates Gemini
Helium, so we have no fixed competition price for that model:

| `model_api` | Input | Output | Cached input |
|---|---:|---:|---:|
| `google-cloud/gemini-4-carbon` | $4.00 | $20.00 | $0.20 |
| `google-cloud/gemini-4-neon` | $3.00 | $15.00 | $0.15 |
| `google-cloud/gemini-4-hydrogen` | $1.50 | $7.50 | $0.075 |
| `google-cloud/gemini-4-argon` | $4.00 | $20.00 | $0.20 |
| `google-cloud/gemini-helium` | not published | not published | not published |
| `google-cloud/gemini-3.8-flash` | $1.50 | $7.50 | $0.15 |
| `google-cloud/gemini-3.1-pro-preview` | $2.00 ($4.00 over 200K) | $12.00 ($18.00) | $0.20 ($0.40) |
| `google-cloud/gemma-4-26b` | $0.15 | $0.60 | $0.015 |
| `google-cloud/claude-opus-5-5` | $4.00 | $20.00 | $0.20 |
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
  to Kaggle for these, see the top of this file): no hard-coded answers, no
  reading graders or our own artifacts during a run, no bypassing the
  egress proxy, no provider-hosted tools (they return `400`;
  [pinned `docs/models.md`][ple-models-pin]). Never log or
  keep hidden-task content.
- **Our packaged runtime** (19 Dec; [agent](../harness/agent.py),
  [gate bridge](../harness/gate_bridge.py), [tools](../harness/tools.py)):
  The Stage-2 [manifest](../submission.yaml) pins `google-cloud/gemini-4-neon`
  with `REASONING_EFFORT="high"`.
  Startup verifies the frozen prompt and gate hashes, without override hooks.
  By default history is append-only for prefix caching; schemas are sorted
  and tools execute sequentially. Additional settings are described under
  [opt-in harness features](#opt-in-harness-features).
  After the model gives a final reply, the best-effort file check runs only
  if the session is neither cancelled nor in wrap-up. The
  [task bridge](../third_party/ple/taskbridge.py) sends the final summary
  separately from file collection. See the
  [W21-1 run record](../runs.md#w21-1-turn-by-turn) for an example of
  collection after an agent error.
  Terminal model errors, blank final replies and unexpected finish reasons
  such as `content_filter` end with an explicit error. The solver and default
  pre-exit repair try to recover replies cut off at the output limit
  (`finish_reason="length"`, `W21-9`):
  - **Any tool call in the cut reply:** no tool runs and the reply is dropped.
    A retry during ordinary work asks for smaller parts and complete calls.
    If the cut forces wrap-up, the discard notice is followed by the usual
    wrap-up note. A timed wrap-up retry asks for a full text summary with
    tools still off.
  - **Visible text only:** the raw reply stays in history and the model is
    asked to continue when there is a continuation retry. The parts are joined
    only for a completed final answer; a fragment is never published. A cut
    with tool calls or no visible output, or entry into wrap-up, drops earlier
    fragments from the final answer. If a continuation returns
    tool calls during ordinary work, the text tail does not replace the saved
    summary. In wrap-up, that reply ends with an incomplete-output error.
  - **No visible output:** the reply is dropped and the model is asked for a
    concise answer or fewer tool calls while tools are on.
  - **Allowance:** during ordinary work, two cuts in a row are each retried,
    and an accepted reply resets the count. The third forces one wrap-up.
    A cut in any forced wrap-up ends with the same error as before, including
    when API errors forced the wrap-up. A wrap-up entered because time ran low
    gets one concise retry, only while time remains, without resetting its
    API retry budget.
  - **Scope:** the opt-in `D-EVG` and `CC-EVG` repairs still handle a cut as
    a repair error, attempting rollback rather than retrying it.
  - **Records:** each cut in the solver or default repair logs one
    `output_limit_cut` line with its case and count, never its content. Its
    usage is still counted. Solver and repair requests remain non-streaming
    with a 32,000-token output cap.

  Known limit: a call that passes the 1,800-second client timeout is retried
  unchanged.
  `OpenAIModelClient` defaults to `max_retries=0` so `Agent._call_with_recovery`
  is the sole retry owner ([model client](../harness/model_client.py);
  [agent](../harness/agent.py)). Transient errors (`None`, `408`, `409`, `429`,
  `5xx`) retry with a `transient model error` log and back off with each
  sleep capped at 60 s, honoring numeric `Retry-After` headers within that
  cap. Remaining episode time bounds the sleep and is checked again just
  before dispatch. The model call starts before its best-effort retry log;
  any pending log send is cancelled and reaped when the attempt ends. A
  refused retry emits no retry line.
  A solver retry is sent only while
  more than the wrap-up reserve plus 5 s remains; when that budget runs out
  the harness enters wrap-up (carrying any pending `Retry-After`) instead of
  failing. This handoff and subsequent wrap-up retries require at least
  15 s at dispatch; the wrap-up phase allows up to six transient retries
  after its first call. Wrap-up exhaustion logs exactly one
  `wrap_up_exhausted` line with `reason=count` or `reason=deadline`, distinct
  from solver retry-budget exhaustion. Only the ordinary solver can return
  its latest nonempty assistant summary in this case; an empty summary or a
  repair with no fresh final ends with an error. Without a
  deadline the six-step schedule ends with an error. Non-transient statuses
  (such as `400` and `402`) fail fast, with one exception: when the opt-in
  `HARNESS_OVERFLOW_ELISION` is on, a context-overflow `400` that frees
  history re-sends the request after a `context_elision` log line (stages 1-3
  only), subject to the same deadline check. An elision re-send adds no
  `transient model error` line, regardless of outcome. An unrecovered overflow
  still ends with the same terminal error, without exposing upstream error
  text. Each model call is bounded by
  the remaining episode time, so the harness cannot overrun the deadline.
  Optional `CC-EVG` cold verification remains a single fail-open attempt
  without retries.
  When the task has a deadline, the harness caps the execution timeout it
  sends for slow tools ([tools](../harness/tools.py)). Just before each `bash`
  call and each MCP HTTP request (handshake, list page or tool call),
  the harness takes the whole seconds left before the reserve and lowers
  the timeout if needed.
  With less than 1 s left it sends nothing, and the tool call returns
  `error: not run, time is up`. A cut `bash` timeout is stated in the result
  header even if the evaluator reports an error. An `mcp_call_tool` request
  that times out is not retried; its error says the change may have been
  applied. File reads, writes and edits always run. Without a deadline
  nothing changes. This is best effort: the
  [pinned kit relay](https://github.com/google-research/ple/blob/40357c967e22240509792623c54ffd4a61e044d3/kit/relay.py)
  allows up to 60 s to copy a large script or HTTP payload into the container
  before execution, then waits for staged-file cleanup afterward. Staging,
  cleanup and termination overhead (5 s before a forced kill, plus a 10 s
  executor margin) can extend into the reserve. A cut command can leave a
  partial file.
  By default, the frozen gate evaluates read-only workspace metadata and
  file bytes in a bounded server-side async worker subprocess without sending
  snapshots or final replies in container commands. Probes stay below the
  pinned relay's [100,000-byte staging threshold](https://github.com/google-research/ple/blob/40357c967e22240509792623c54ffd4a61e044d3/kit/relay.py);
  metadata is paginated and incomplete scans are rejected. Files above the
  protocol's single-read limit use compressed chunks with bounded decompression
  validation and raw fallback, subject to the
  [bridge's file, total-read and decompressed-byte budgets](../harness/gate_bridge.py).
  Uncited dangling symlinks are skipped; cited missing files follow the
  [frozen gate's rules](../harness/pre_exit_gate.py).
  The gate is enforced when its baseline is available and time permits, with
  at most one repair pass. Snapshot or inspection failures fail open, but are
  reported as unavailable or `gate_error`, never as successful inspections;
  they do not request repairs. Worker timeout and cancellation
  cleanup keeps stdout/stderr draining after kill, with bounded pipe closure and
  reaping if draining stalls ([gate bridge](../harness/gate_bridge.py)).
  Address-space limiting uses `RLIMIT_AS` where supported; it is not available
  on Windows. ZIP decompression has a separate byte limit.
  Memory exhaustion while executing frozen rules aborts the whole worker as
  `RESOURCE_LIMIT`, rather than reporting format defects or retaining partial
  template baselines ([worker adapter](../harness/gate_bridge.py)).
  Prompt caching is selected automatically by model, without policy overrides:
  Gemini models use implicit prefixes and Claude always receives explicit
  ephemeral breakpoints. The request rules clamp `xhigh` and `max` to `high`
  for Gemini model IDs, with or without a provider prefix; Claude is not
  clamped. The Gemini clamp is our choice, not a kit limit: Neon, Hydrogen
  and Helium accept `xhigh` ([effort levels](#gemini-effort-levels)). Assistant messages retain thought signatures and signed thinking
  blocks, and cache telemetry is logged per turn and episode
  ([request rules](../harness/model_rules.py); [agent](../harness/agent.py)).
  On tasks with MCP servers, the model gets two MCP wrappers in addition to
  the workspace tools, not the server's individual tool schemas.
  `mcp_list_tools` takes `server` and defaults to `offset=0`
  and `limit=50` (offset is clamped to at least zero, limit to 1 through 100).
  Optional `query` matches a Unicode case-insensitive substring in the
  tool name or description. The page is sorted by name and returned as a
  JSON object with `server`, `total_tools`, `filtered_tools`, `offset`,
  `limit`, `returned`, `has_more`, `next_offset`, and `tools`. Each tool
  includes `name`, `description` (up to 500 characters), and `inputSchema`.
  To continue, pass `next_offset` with the same server and query; a null
  `next_offset` marks the end. A page may contain fewer than `limit` tools
  to stay within 30,000 characters; if its first entry cannot fit, the tool
  reports an error with the blocked offset instead of clipping JSON. Use
  `mcp_call_tool` to invoke a discovered tool ([tools](../harness/tools.py)).
- **Samples** in [`sample_submissions/`][ple-samples]: `minimal`,
  `custom-openai` (OpenAI Chat Completions on any model, with context
  compaction and deadline handling), `plan-verify`, `hermes-opus`,
  `pi-opus`, `agy-gemini` (wraps a closed-source CLI), `local-model`,
  `node-protocol`, and `taskbridge.py`. The [Template][template] is the Pi
  agent on Claude Opus 5.5, with dev artifacts ready to check.

For tooling outside the submission, see the
[local ACP practice driver](../tools/acp/README.md).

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

In addition to `MODEL_NAME` and `REASONING_EFFORT`,
[`Settings.from_env`](../harness/config.py) reads the feature settings below.
Only the exact lowercase value `true` enables a switch.
The [submission manifest](../submission.yaml) sets none of them, so the
default model requests preserve the frozen S0 wire format. Output-token,
wrap-up and tool-timeout settings still use fixed defaults; legacy
variables for those budgets and `PROMPT_CACHE_CONTROL` are ignored.

- **`HARNESS_OVERFLOW_ELISION`:** [Deterministic elision](../harness/context_elision.py)
  replaces only bodies paired with earlier assistant tool calls. It keeps
  the system prompt, task instruction, assistant messages, and tool-call IDs
  intact. Elision itself does not summarize or call a model.
  `HARNESS_CONTEXT_BUDGET_TOKENS` is validated as a positive integer at startup
  and defaults to `1_000_000` if unset or blank. Before the first attempt in
  a turn, the estimate selects the highest applicable stage; no proactive
  stage runs below 70%.

  | Stage | Estimated budget used | Keeps |
  |---|---:|---|
  | 1 | 70% or more | Latest four tool turns, the two most recent error outputs, and bodies shorter than 500 characters |
  | 2 | 85% or more | Latest two tool turns and the newest remaining error output |
  | 3 | 95% or more | Latest tool turn, plus a bounded list of resolved paths from successful `write_file` and `edit_file` calls |

  On a context-overflow HTTP 400, the [agent](../harness/agent.py) retries
  only if a later stage frees space and the deadline permits. Each reduction
  logs `context_elision: stage=<n> freed_chars=<k>`; an elision re-send does not
  add a `transient model error` line, regardless of outcome. The terminal
  `ModelError(400)` is unchanged if no stage frees space, the deadline stops
  a replay, or overflow persists after Stage 3. Without the switch, overflow
  stops the run without rewriting history.
- **`HARNESS_SURGICAL_TOOLS`:** The [workspace tools](../harness/tools.py)
  add `edit_file` to the three baseline tools. It replaces exact matches of
  nonempty text in an existing UTF-8 file and returns a JSON receipt with the
  resolved path, replacement count, line counts and bytes written. A count
  mismatch or invalid UTF-8 leaves the file unchanged. `expected_count`
  defaults to one; zero replaces all matches but still requires at least one.
  `read_file` accepts optional 1-based inclusive `start_line` and `end_line`.
  Both tools fetch the whole file first and obey the 10 MB
  [task bridge](../third_party/ple/taskbridge.py) limit; use bounded `bash`
  reads for larger files. Read truncation notices suggest narrower ranges,
  or byte/character offsets for oversized lines. `bash` distinguishes
  evaluator truncation from harness clipping, and sizes reported after
  evaluator truncation are captured sizes, not originals. It does not
  automatically spill output to a file.
- **`HARNESS_TIME_PACING`:** The [agent](../harness/agent.py) adds at most one
  user note per episode before an outbound attempt (including retries). It
  requires both an initial time reading above the wrap-up threshold and a
  current reading above that threshold but at most 20% of the initial budget,
  while not already wrapping up. It logs `time_pacing: noticed remaining_sec=...`.
- **`HARNESS_D_EVG`:** Selects [D-EVG](#deterministic-extended-verification-d-evg)
  instead of the baseline pre-exit flow. The [Stage-2 agent](../harness/agent.py)
  skips inspection if the initial workspace inventory is unavailable. It
  shares the pre-wrap-up deadline across inspection (including [worker
  startup](../harness/gate_bridge.py)), inventory and pre-repair capture, and
  requires a completed, nonblank repair summary. Rollback is incomplete if
  the evaluator cannot start a [`Session.exec`](../third_party/ple/taskbridge.py)
  command because the repair removed or replaced the workdir: the transport
  has no working-directory override. If evaluator cancellation prevents
  further file RPCs, the agent returns the pre-repair summary and distinguishes
  rollback not attempted, interrupted, or completed but unverified. It logs
  reason codes and counts, not artifact content.
- **`HARNESS_CC_EVG`:** Enables the
  [Cold-Context Executable Verifier (`CC-EVG`)](#cold-context-executable-verifier-cc-evg)
  after the usual pre-exit verification (`D-EVG` if selected). The
  [Stage-2 agent](../harness/agent.py) sends a fresh tool-free request to the
  solver's model with a fixed 16,000-output-token cap and counts its completed
  reply in session usage. `HARNESS_CC_EVG_VERIFIER_EFFORT` defaults to `low`,
  is validated and normalized at startup by
  [`effort_for`](../harness/model_rules.py), and does not change the solver's
  `REASONING_EFFORT`. Both gates share one repair turn. If the preceding gate
  used it, non-shadow CC-EVG logs `repair_budget_exhausted` with
  `repair_skipped=true` and makes no cold request.
- **`HARNESS_CC_EVG_SHADOW`:** With `HARNESS_CC_EVG=true`, records the CC-EVG
  verdict without a CC-EVG repair, even if the earlier gate used the repair
  turn, subject to the verifier deadline. This does not disable the earlier
  gate or skip the verifier script and its workspace guard. This switch
  alone has no effect.

### Cold-Context Executable Verifier (CC-EVG)

The [shared verifier](../harness/cc_evg.py) uses only the Python 3.12 standard
library in Stage-2 and the [local ACP driver](../tools/acp/README.md#default-off-turn-2-posture).

1. **Cold-context isolation:** The verifier prompt is built from the task
   instruction, a sorted workspace inventory that does not follow symlinks,
   and bounded UTF-8 text excerpts. Stage-2 supplies the raw evaluator
   instruction; for local runs see the
   [ACP input options](../tools/acp/README.md#cold-verifier-options).
   Neither runtime adds solver transcripts, reasoning, tool-call history, or
   final summaries.
2. **Executable verdict and workspace guard:** Both runtimes set aside
   time for script execution and cleanup before dispatching the cold request.
   The prompt targets 6 to 12 substantive engineering checks and a
   helper-driven script of at most 12,000 characters and 150 lines that reads
   the actual workspace files at runtime, not just the supplied excerpts.
   The reply must be a single JSON object, raw or in one lowercase `json`
   fence. The parser still accepts a `checklist` of 1 to 25 items with unique
   valid IDs and a syntactically valid Python 3.12 `verification_script` of up
   to 32,768 characters. It rejects oversized scripts rather than truncating
   them. The script runs in the task container with an allowlisted environment,
   bounded output capture, and a default 30 s subprocess timeout. `PASS`
   requires all assertions to pass; `FAIL` requires at least one failing
   assertion. Both require a zero exit and valid JSON results
   covering every ID exactly once. Invalid replies or results, timeout,
   nonzero exit, or a detected workspace change yield `INCONCLUSIVE`.
   The runner captures a byte-bounded snapshot before launch. After subprocess
   cleanup (POSIX process group or Windows Job Object), it compares entry
   metadata and file hashes across all configured roots, including roots
   absent at capture. Detected differences trigger [restoration](../harness/snapshot.py)
   even after timeout or crash; incomplete restoration is reported separately.
   This is a before-and-after guard, not a read-only mount or an OS sandbox.
   It shares the workspace exclusions of [D-EVG rollback](#deterministic-extended-verification-d-evg).
   The [Stage-2 relay](../harness/gate_bridge.py) sends only checklist IDs and
   returns each result once to limit payload size. For the protocol default
   cwd `/`, it uses `/app` if present, otherwise the first existing guarded root.
3. **Frozen-script monotonic comparison & rollback:** When `status == "FAIL"`
   outside shadow mode, repair requires a usable D-EVG baseline and a snapshot
   of the verified workspace generation. The warm solver receives only the
   failed assertion IDs, codes, and bounded details as repair findings. The
   runtime re-runs the **same script**, checked by SHA-256, without another
   verifier request. Acceptance requires a conclusive result with fewer
   failures and no assertion regressions, complete D-EVG evidence with no
   [deliverable regressions](#deterministic-extended-verification-d-evg),
   unchanged snapshot entries outside the D-EVG checked file set, and matching
   generations for the verdict and validation. D-EVG need not show progress
   of its own. On rejection, Stage-2 keeps the pre-repair summary, and both
   runtimes attempt byte-exact rollback when they can safely do so.
4. **Privacy-safe verdicts:** The shared receipt uses status, allowed reason
   codes, counts, checklist positions, a script hash prefix, and outcome flags.
   The [shared log formatter](../harness/cc_evg.py) omits the hash and includes
   `after_reason` only when non-null. Neither output includes verifier-generated
   labels, task prompts, solver text, or file excerpts.

For local runs, see the ACP guide's
[served-model evidence rules](../tools/acp/README.md#served-model-verification-chk-2)
and [Turn-2 budget](../tools/acp/README.md#default-off-turn-2-posture).

### Deterministic extended verification (D-EVG)

The [shared verifier](../harness/d_evg.py) builds on the frozen
[`pre_exit_gate.py`](../harness/pre_exit_gate.py) using only the Python standard
library. It checks `.xlsx` files, including `.xlsx` members in `.zip` files,
for package integrity, empty workbooks, malformed cell or string structure,
duplicate coordinates, misplaced data nodes, formula errors and placeholders.
It checks JSON, CSV and TSV output both as files and as ZIP members, rejects
malformed table quoting, and tracks table placeholders by row, column and
header.

ZIP members are checked individually for ambiguous names, unsupported
compression, CRC failures and malformed streams or lengths. A bad member
does not hide defects in readable siblings. Workbook part readability is
checked even when workbook XML is invalid or declares an unsupported encoding;
a bad sheet mapping or shared-string table does not prevent checks on
independently readable sheet content where the mapping permits it. Files or
members exceeding read limits are unverified, not repair targets. Exhausting
the defect identity budget marks inspection incomplete without discarding the
total count. The bounded display prioritizes concrete defects and truncates
long JSON paths without truncating their comparison identity.

Citations refer to exact paths under canonical workspace roots, including
explicit `archive.zip::member` references. Quote paths containing spaces or
colons on a single line. Explicitly cited hidden ZIP members count as archive
content and get the same bounded checks as visible members. An unreadable
archive or member is distinguished from a confirmed missing member. A
citation does not promote an unchanged or pre-existing hidden input to a
deliverable.

Only concrete defects can trigger a repair. Before allowing at most one turn,
the runtime takes a bounded snapshot of workspace file bytes and modes,
directory shapes and modes, and symlink targets, including hidden entries
except `.git`. Snapshot capture checks file versions and rechecks the inventory.
Repair is skipped if capture fails, if the visible inventory, inspected bytes
or absent citations no longer match, or if too little time remains.

Reinspection uses citations from both summaries. The exact defect occurrence
counts must strictly decrease without adding any new defect; restored read
coverage alone is not progress. The repair must preserve existing deliverables,
archive members, readable workbook parts and tracked sheets without emptying
previously populated worksheets. It must leave the inspection complete and
must not leave a still-present formula without a cached result where one was
previously observed, including a cached error. An explicit cached empty
string counts as a result. Both runtimes also check that pre-repair inputs
(including cited inputs and empty directories) are unchanged and that the
workspace inventory stays stable through reinspection and input verification.

On rejection, [rollback](../harness/snapshot.py) leaves matching files alone,
removes newly created entries in scope, and restores bytes, modes, symlink
targets and directory shapes without following workspace symlinks. It uses
temporary owner access when possible and continues restoring accessible
siblings if a subtree is blocked. Completion requires the final inventory to
match the snapshot, with file digests and modes verified between unchanged
inventory reads. Stage-2 also restores the absence of roots that did not
exist before repair. See the [local driver guide](../tools/acp/README.md#default-off-turn-2-posture)
for ACP-specific admission, snapshot ownership and receipt behavior.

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
- Example dev task kinds (our summary of the [Data][k-data] tab and the
  [HF dataset][hf] file tree, not task text): routing building services
  (MEP) into an IFC4 model; seismic and wind diaphragm shear; roof deck
  design; foundation strategy and settlement memos; low-voltage cable
  sizing; a medium-voltage conveyance study; electrical device takeoffs;
  Division 26 specifications; cooling-tower life-cycle cost; solar
  interconnection memos; fire-simulation validation.

## 8. The dev data and its licence

- Hugging Face dataset `google/physical-engineerings-last-exam`:
  955,890,108 bytes (about 956 MB), 33,416 files
  ([HF API](https://huggingface.co/api/datasets/google/physical-engineerings-last-exam)).
- It is tagged `cc-by-4.0` but is **gated**. The access form asks you to
  agree not to train or fine-tune on it, not to expose it to a model or
  agent while that model is being evaluated on PLE, and not to
  redistribute it ([HF dataset][hf]). Kaggle's [Data][k-data] tab points
  to it. `kaggle competitions files` lists only a 55-byte `NOTE.md`.
- Access needs a Hugging Face account, an access request and an
  `HF_TOKEN` ([`eval/README.md`][ple-eval]). We do not know whether the
  repo owner has asked for access.
- On 3 Dec the signed-out [HF dataset][hf] card did not show the full
  current access conditions, so the pledge above is the 28 Nov record, not
  a fresh check. The repo owner reviews the current conditions himself
  (`data-permission` in [`readiness.md`](readiness.md#data-permission)).
- The required `artifacts/` do not permit publishing dataset files or
  transcripts. Review figure excerpts and any optional trajectories before
  release.
- The organizers encourage testing open-source models on PLE (Rujun Han,
  forum [757453][f757453], 10 Nov). A thread asking what the "not expose"
  pledge covers ([762225][f762225], 27 Nov) has no answer yet.
- Our rule: **never commit dev task files or task text** (see
  [`AGENTS.md`](../AGENTS.md#non-negotiables)). The one exception is the
  `artifacts/` folder that `eval/run.py` makes, because the competition
  requires it.

## 9. Development environment

From [`eval/README.md`][ple-eval] and [`docs/local-models.md`][ple-local]:

- Needs **Docker**, `uv` and Harbor 0.20.0
  (`uv tool install harbor==0.20.0 --with websockets`), and about 10 GB of
  disk for base images.
- The 12 rubric "world" images are about 17 GB each. Each gets at least
  an hour before its local build times out. That is a timeout allowance,
  not a measured minimum build time ([`eval/README.md`][ple-eval]).
- Each parallel slot needs **6 CPUs and 16.25 GB RAM** for the full dev set
  (task container 2-4 CPUs and 4-12 GB; serve and egress containers 2 CPUs
  and 4.25 GB).
- Upstream says that on Windows everything runs inside **WSL 2**, on the
  Linux file system, with `git config core.autocrlf input`. Docker Desktop
  needs at least 6 CPUs and 16.25 GB.
- Why (accessed 4 Dec 2026): clones made with Git for Windows or kept on
  `/mnt/c` often set `core.symlinks=false`, which `kit check` refuses, and
  `core.autocrlf=true`, which turns shell scripts to CRLF line endings
  that break under Linux `bash` ([`eval/README.md`][ple-eval-pin]). `kit`
  keeps `0755`/`0644` file modes and builds on the local Docker daemon
  ([`kit/README.md`][ple-kit-pin]).
- **Our plan for this PC:** run the same Linux tools (git, `uv`, Harbor
  0.20.0, the `kit`, the upstream checkout) inside one Linux container on
  Docker Desktop, the "Linux toolbox". It is being tested at no cost.
  WSL 2 is not planned; it is a last-resort fallback for the repo owner.
- Worst case, one serial run of all 29 tasks at 6 hours each is 174 hours.
- **This PC** (checked 3 Dec): Docker Desktop 4.101.0 is installed and its
  engine works (Hyper-V engine; `docker run hello-world` passed). Its VM
  has about 2 GB memory by default, far below one slot's 16.25 GB, and
  little RAM was free when checked. WSL 2 is not installed and not
  planned (see above). The PC has only a `C:` drive. Where images go
  (about 214-300 GB) and how much memory Docker gets wait on the repo owner
  (`runtime-location` in [`readiness.md`](readiness.md#runtime-location)).
  This PC reports only an integrated AMD GPU; the 8 GB GPU in §11.7 is on
  a separate laptop.

### Using a model of our own (local runs only)

From [`docs/models.md`][ple-models] and [`eval/README.md`][ple-eval]:

- `model_api` can be `openai/<m>`, `anthropic/<m>` or `gemini/<m>` (keys
  from our environment or `--env-file`). Or `openai-compatible/<m>` with an
  `https://` `model_base_url` on a public DNS name. Or
  `--model-base-url http://host:port/v1` for a server on our own machine. That
  flag only replaces the field: `submission.yaml` is checked first and must
  still hold a valid `model_base_url`
  ([local models](https://github.com/google-research/ple/blob/40357c9/docs/local-models.md#settings)).
- One run can take much longer than the agent's 6 hours: building task images
  may take another hour
  ([`eval/run.py`](https://github.com/google-research/ple/blob/40357c9/eval/run.py)),
  and the kit assumes a trial ends within 2 hours after the agent limit
  ([`kit/stack.py`](https://github.com/google-research/ple/blob/40357c9/kit/stack.py)).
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
- Our one approved paid test call to `gemini-2.5-flash-lite` (Gemini API,
  2026-12-22 20:21 UTC) was refused with HTTP 404, "no longer available to
  new users". No task ran, and the bill is not yet confirmed. This tells us
  nothing about other models. What we do instead is in
  [plan §7](plan.md#7-budget-and-resources).

### Organizer rulings on dev models

- No Google Cloud billing account is needed. Artifacts may be made with
  "any self-hosted open-weight model ... or any personal LLM
  subscription/API key". A local judge is fine if the writeup names it;
  organizers re-score with the official judge (Addison Howard,
  [757726][f757726], 11 Nov; now on the [Evaluation][k-overview] tab).
- Making artifacts on a cheaper model and then switching `model_api` is
  accepted. Document both models in the writeup, and make sure the harness
  speaks the target model's API format (Addison Howard, [761330][f761330],
  24 Nov). Older kit wording on artifact and model consistency predates
  this ruling (3 Dec) and was removed upstream on 22 Dec. Keep the real provenance of every artifact and never
  relabel outputs as coming from another model.
- A personal subscription may serve the listed model. Entrants are asked
  to turn off provider training and data-sharing toggles (Arijit Ray,
  [757453][f757453], 19 Nov). The ruling is about personal subscriptions
  only. Do not cite it as cover for our Copilot practice runs.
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

Takeaways stated on the [dev view][lb-dev]:

- **The model matters most.** Averaged over all harnesses, model scores
  range from 0.003 to 0.566. Changing harness on one model moves its score
  by up to 0.272.
- **Cost varies more than score** for one model. Gemini 4 Neon costs
  $16.83 per task with codex and $7.18 with opencode.
- Different pairs lead in different disciplines.

Our reading: the top three dev pairs (0.599, 0.593, 0.591) are within
0.01 of each other, so small leaderboard gaps should not be read as real
differences (see the noise lesson in §12).

Other public work:

- A forum post reports DeepSeek V4.1 Flash runs on all 29 dev tasks
  ([758084][f758084]). These are self-reported, not official.
- One public harness repo:
  [givemehat/ple-harness](https://github.com/givemehat/ple-harness) (not
  reviewed; licence not checked).

## 11. Can GitHub Copilot be the dev model?

Our practice runs used GitHub Copilot CLI. Here is what the evidence says
about using Copilot as a model endpoint for the evaluator.

### Short answer

**Not as a drop-in model endpoint, and not for published entries yet.** No
documented route turns Copilot into the OpenAI-compatible endpoint that
`kit check ../pe-last-exam-agent` and `eval/run.py` need. Copilot is also
**not free** for this work: it is billed per token in AI credits, at about
list price. Copilot can (a) be our coding agent, (b) run practice tasks in
its own loop, as our [run log](../runs.md) does, and (c) answer our
harness's model calls through our [local adapter](../tools/copilot_adapter/README.md),
built on the [official SDK][sdk]. So far (c) has only run invented tasks
(23 Dec). The repo owner has approved it for our sample answers, but the first
exam task still waits for the [readiness gates](readiness.md#model-access-budget).
How the terms apply to a published entry is still unclear (§11.4-11.5).

### 11.1 What the evaluator accepts

For local model settings and endpoint requirements, see §9. Stage 2
requires a sponsored `google-cloud/<id>` model (§5).

### 11.2 What Copilot gives programmatically

- **Copilot CLI** has a non-interactive mode: `-p, --prompt <text>`
  ("Execute a prompt in non-interactive mode (exits after completion)"),
  plus `--allow-all-tools`, `--model`, and `--usage-output-file` to write
  usage as JSON (Copilot CLI 1.0.117 built-in help, `copilot help`). It is
  an **agent**, not a model endpoint.
- **Copilot SDK** (generally available; being renamed "Microsoft Copilot
  SDK"): Python, TypeScript, Go, .NET, Rust and Java libraries that embed
  "the same engine behind Copilot CLI", with custom tools, hooks and MCP.
  It needs a Copilot subscription unless used with BYOK ("bring your own
  key"). It signs in with a GitHub token (`COPILOT_GITHUB_TOKEN`,
  `GH_TOKEN` or `GITHUB_TOKEN`) or OAuth. "Billing ... is based on the
  same model as the Copilot CLI" ([copilot-sdk README][sdk]).
- **BYOK** in the CLI and SDK goes the other way: Copilot calls *your*
  provider (`openai`, `azure`, `anthropic` or `google`) through
  `COPILOT_PROVIDER_BASE_URL` and related settings (Copilot CLI help topic
  `providers-env`). It does not expose Copilot to other tools.
- **No documented OpenAI-compatible Copilot endpoint.** GitHub's one
  OpenAI-compatible inference API, **GitHub Models, was fully retired on
  30 Jul 2026**, inference API included ([docs.github.com/github-models][gh-models]).
  Third-party proxies that re-expose Copilot's internal endpoint as an
  OpenAI API are not documented by GitHub. We treat them as out of bounds
  (§11.4).

### 11.3 Models, prices and allowances

Copilot usage is measured in **GitHub AI Credits; 1 credit = $0.01**. Each
call costs its input, output and cached tokens at the model's per-token
price ([Usage-based billing for individuals][gh-billing];
[Models and pricing][gh-pricing]).

| Plan | Price per month | Included AI credits per month |
|---|---:|---:|
| Copilot Free | $0 | a small allowance; automatic model choice only |
| Copilot Pro | $10 | 1,500 (1,000 base + 500 flex) |
| Copilot Pro+ | $39 | 7,000 (3,900 base + 3,100 flex) |
| Copilot Max | $100 | 20,000 (10,000 base + 10,000 flex) |

- Credits reset at 00:00 UTC on the 1st of each month and do not carry
  over. Past the allowance, work stops unless an "additional usage" budget
  is set. A $0 budget with "Stop usage when budget limit is reached"
  prevents any charge ([billing][gh-billing]; [pricing][gh-pricing]).
- Rate limits exist, but GitHub does not publish numbers. It advises
  waiting and retrying, and cutting down "frequent or automated requests"
  ([Usage limits][gh-limits]).
- Sponsored models on Copilot's price list, per million tokens (input /
  cached / output) ([Models and pricing][gh-pricing]): Claude Opus 5.5
  $4.00 / $0.20 / $20.00 (plus $5.00 cache write); Gemini 4 Neon $3.00 /
  $0.15 / $15.00; Gemini 4 Hydrogen $1.50 / $0.075 / $7.50; Gemini 4 Argon
  and Carbon $2.00 / $0.10 / $10.00 (promotional); Gemini 3.8 Flash $0.75
  / $0.075 / $3.75 (promotional). Gemini 3.1 Pro, Gemma 4 26B, gpt-oss
  120B, GLM 5.2 and Llama 4 Maverick are **not** on Copilot's list. Being
  listed does not mean it runs: on 23 Dec Copilot refused Neon (`Model
  "gemini-4-neon" is not available`), though GitHub's docs still listed it.

### 11.4 What GitHub's terms say about automated, agentic use

- **Which terms apply depends on the plan.** Section J of the GitHub Terms of
  Service covers individual plans ([Additional Products terms][gh-addl]).
  Other plans can fall under the [Generative AI Services
  Terms](https://github.com/customer-terms/github-generative-ai-services-terms),
  the [Microsoft Product
  Terms](https://www.microsoft.com/licensing/terms/product/ForOnlineServices/all)
  or another agreement (read 23 Dec). Check which one applies before relying
  on any of them.
- Non-interactive `-p` mode, `--allow-all-tools` and the SDK are GitHub's
  own documented agent features (CLI help; [SDK README][sdk]). The
  [billing page][gh-billing] lists the CLI and agentic features as billed
  uses. Running agents with them is the intended use.
- Limits: the Acceptable Use Policies forbid "excessive automated bulk
  activity" and "undue burden on our servers through automated means"
  (§4). They also say "You will not reproduce, duplicate, copy, sell,
  resell or exploit any portion of the Service, use of the Service, or
  access to the Service without our express written permission" (§6)
  ([AUP][gh-aup]). Re-exposing Copilot as an API for another program is
  the risky case. Driving the SDK inside our own program is not.
- **Training must be off, and how depends on the plan.** On individual
  plans, GitHub may train on Copilot inputs and outputs unless the user opts
  out in account settings ([ToS §J][gh-tos]). Business-type terms carry a
  no-training promise instead. Under any plan, also check the storage and
  telemetry flags (`cloud_session_storage_enabled`,
  `enterprise_usage_telemetry`) before task data is sent. The organizers ask
  entrants to turn training and sharing toggles off ([757453][f757453]), and
  the dataset pledge forbids training on task data (§8).

### 11.5 Ways Copilot could fit, ranked

| # | Route | Works? | Terms | Notes |
|---|---|---|---|---|
| A | Copilot as our **coding agent** (write, debug and review harness code; read run logs) | Yes, today | Fine | Most of it needs no task data |
| B | A **Copilot-runtime harness**: `serve.py` drives the Copilot SDK; PLE `exec`, `read_file` and `write_file` become SDK custom tools; dev runs sign in with a GitHub token from `--env-file` | **Untested** | Fine if run inside our own program | Likely blocker: the evaluator's egress proxy allows one host, and Copilot needs GitHub's service hosts. Bypassing the proxy is forbidden ([older `docs/rules.md`][ple-rules-old]; §6). Stage 2 would switch the SDK to BYOK on the gateway's `MODEL_BASE_URL`; unverified |
| C | A bridge on our PC that answers Chat Completions by calling the [SDK][sdk] | Yes, built as our [local adapter](../tools/copilot_adapter/README.md); [tested on invented tasks only](../tools/copilot_adapter/README.md#live-proof) (23 Dec) | Unclear for published entries (AUP §6, "access to the Service"; §11.4). The repo owner approved it for our sample answers | Tool calls and costs map cleanly. The SDK keeps the conversation history itself and continues by itself after a reply is cut for length; the adapter checks the history and blocks that extra call. Neon is refused today, so the adapter supports Claude Opus 5.5 and 5.6 only. Not used for exam tasks yet; see the [gates](readiness.md#model-access-budget) |
| D | An unofficial proxy on Copilot's internal endpoint | Undocumented | Risky for the captain's account (AUP §6) | Rejected |

### 11.6 Cost and feasibility of practice under Copilot

For the organizers' per-task dev costs, see [§10](#10-state-of-the-art).
Copilot's prices for Neon, Hydrogen and Opus 5.5 equal the list prices;
Flash, Argon and Carbon are half (§11.3). A Copilot-runtime harness would
add its own prompt and tool overhead, so treat these as rough.

The evaluator's rubric judge needs its own endpoint (§9) and also costs tokens.
The adapter can act as the judge, within these [limits](../tools/copilot_adapter/README.md#using-it-as-the-local-judge).

**Verdict (updated 23 Dec):** Our practice runs used GitHub Copilot CLI,
not the submitted harness. They did not produce committed `artifacts/`.
The SDK bridge, now our local adapter, has only been tested on invented tasks
(§11.5, route C).
A lawful compatible endpoint is the `model-access-budget` gate in
[`readiness.md`](readiness.md#model-access-budget).

### 11.7 Alternatives and their costs

| Option | Cost to us | Notes |
|---|---|---|
| Gemini API, paid key (`gemini/<m>`) | List price: Flash about $2.4-3.2 a task, Hydrogen about $3.8-7.7 | Needs captain approval. See the current [dev route decision](plan.md#7-budget-and-resources) |
| Google Cloud free trial ($300 for 90 days) | Not usable for our model calls | For trial signups or paid upgrades on or after 16 Nov 2026, the credit excludes Vertex AI/Gemini services. Managed partner models and Gemini API costs are also excluded. It cannot fund our Vertex AI-backed `kit/model_proxy`; paid billing needs captain approval ([GCP free trial][gcp-free], "During the Free Trial"; [proxy backend][ple-models]) |
| Gemini API free tier | $0 | Google uses unpaid-tier prompts and outputs to improve products, with human review ([Gemini API terms][gemini-terms]). That clashes with the organizers' toggle request and the dataset pledge. **Not for task data** |
| Open-weight model on the 8 GB RTX 5060 laptop GPU | $0 | Plumbing tests only. Gemma 4 26B is one sponsored option; it scores about 0.05 on dev ([models][ple-models]; [Leaderboard][lb-dev]). Whether it fits in 8 GB is untested |
| Paid Anthropic or OpenAI keys | List price | Needs captain approval; provider settings are in §9 |

## 12. Lessons from our Gemma competition that transfer

From our earlier agent-harness entry,
[Vikas18597/gemma-dev-agent](https://github.com/Vikas18597/gemma-dev-agent).
These are lessons for how we work, not PLE evidence; their numbers do not
set PLE thresholds:

- **Run-to-run noise is large.** Our own runs spread by ±11 solved bugs
  out of 280. So we compared the means of at least two runs, and only
  switched when a gain beat that spread (`docs/final-week-plan.md` §6
  "Decision rules"; `docs/plan.md`). PLE scores each pair over 3 runs for
  the same reason (§10).
- **Agents edit late.** Agents often found the right file early but made
  their first edit around tool call 12-13, and some never edited. Our
  prompts set a tool-call budget and a "first edit by call 12" rule
  (`docs/competition-notes.md`, budget and late-edit notes).
- **Sub-agents can overflow their context.** A sub-agent that never
  compacted overflowed in 32 of 36 uses, and we removed it
  (`docs/competition-notes.md`, "A sub-agent never compacts";
  `docs/plan.md` Decision 5).
- **Never commit competition files.** Keep them in a gitignored folder
  (`AGENTS.md`, Non-negotiables).

## 13. Starting facts checked

The task brief listed facts from an earlier, unverified skim. Results:

| Skim claim | Verdict | Source |
|---|---|---|
| Writeup plus GitHub-commit competition; deadline 5 Jan 2027; teams up to 5 | Correct | [Timeline][k-timeline], [Rules][k-rules] |
| Stage 1 writeup at most 2,000 words; top 100 advance | Correct | [Evaluation][k-overview] |
| Stage 2: 3 runs over 56 hidden tasks; prizes to top 3 on the performance-cost Pareto frontier; minimum 0.138 | Correct. Precisely: prizes go to the top 3 **by mean score** among frontier entries | [Evaluation][k-overview] |
| Finals use one of 11 sponsored models (Gemini, Claude, Gemma), paid by Google | Outdated count: 12 models since 22 Dec 2026 (11 before that), and the families also include gpt-oss, GLM and Llama | §5 |
| No internet at runtime; 2 CPUs, 4 GB RAM, 6 hours per task | Correct (plus read-only `/opt/harness` and 1 GB writable `/tmp` and `$HOME`) | [Evaluation][k-overview] |
| Dev set 29 tasks; 956 MB dataset on Hugging Face | Correct (955,890,108 bytes; gated) | §8 |
| Dev leader about 0.599 at about $13 per task | Correct: Gemini 4 Neon with hermes, 0.599 at $13.01 on dev. On the hidden set the same pair scores 0.525 at $18.13 | [Leaderboard][lb-dev] |
| Development needs Docker and 6 CPUs / 16 GB RAM per slot | Correct (16.25 GB). Upstream adds WSL 2 on Windows; we plan a Linux toolbox container instead, §9 | §9 |
| Open forum question on practice with a self-hosted or cheaper model | Now answered: allowed, if the writeup says so | [757726][f757726], [761330][f761330] |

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
[ple-samples]: https://github.com/google-research/ple/tree/main/sample_submissions
[ple-pin]: https://github.com/google-research/ple/tree/40357c967e22240509792623c54ffd4a61e044d3
[ple-pin-old]: https://github.com/google-research/ple/tree/5cf736f8b6e6f28eea71cae52de0c3bedaa88fa2
[ple-kit-pin]: https://github.com/google-research/ple/blob/40357c967e22240509792623c54ffd4a61e044d3/kit/README.md
[ple-artifacts-pin]: https://github.com/google-research/ple/blob/40357c967e22240509792623c54ffd4a61e044d3/docs/artifacts.md
[ple-rules-pin]: https://github.com/google-research/ple/blob/40357c967e22240509792623c54ffd4a61e044d3/docs/rules.md
[ple-rules-old]: https://github.com/google-research/ple/blob/5cf736f8b6e6f28eea71cae52de0c3bedaa88fa2/docs/rules.md
[ple-protocol-pin]: https://github.com/google-research/ple/blob/40357c967e22240509792623c54ffd4a61e044d3/docs/protocol.md
[template]: https://github.com/physical-engineerings-last-exam/submission-template
[hf]: https://huggingface.co/datasets/google/physical-engineerings-last-exam
[f757453]: https://www.kaggle.com/competitions/physical-engineerings-last-exam/discussion/757453
[f757726]: https://www.kaggle.com/competitions/physical-engineerings-last-exam/discussion/757726
[f758084]: https://www.kaggle.com/competitions/physical-engineerings-last-exam/discussion/758084
[f759266]: https://www.kaggle.com/competitions/physical-engineerings-last-exam/discussion/759266
[f761330]: https://www.kaggle.com/competitions/physical-engineerings-last-exam/discussion/761330
[f761530]: https://www.kaggle.com/competitions/physical-engineerings-last-exam/discussion/761530
[f762002]: https://www.kaggle.com/competitions/physical-engineerings-last-exam/discussion/762002
[f762225]: https://www.kaggle.com/competitions/physical-engineerings-last-exam/discussion/762225
[sdk]: https://github.com/github/copilot-sdk
[gh-models]: https://docs.github.com/en/github-models
[gh-billing]: https://docs.github.com/en/copilot/concepts/billing-and-usage/individuals/billing
[gh-limits]: https://docs.github.com/en/copilot/concepts/billing-and-usage/individuals/usage-limits
[gh-pricing]: https://docs.github.com/en/copilot/reference/copilot-billing/models-and-pricing
[gh-addl]: https://docs.github.com/en/site-policy/github-terms/github-terms-for-additional-products-and-features#github-copilot
[gh-tos]: https://docs.github.com/en/site-policy/github-terms/github-terms-of-service
[gh-aup]: https://docs.github.com/en/site-policy/acceptable-use-policies/github-acceptable-use-policies
[gcp-free]: https://cloud.google.com/free/docs/free-cloud-features
[gemini-terms]: https://ai.google.dev/gemini-api/terms
