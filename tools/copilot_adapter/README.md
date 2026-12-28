# Copilot adapter

A small model server for this PC. Our packaged agent sends it non-streamed
OpenAI Chat Completions requests. It answers them through GitHub Copilot, using
the official Copilot SDK.

```text
agent in the kit's container  ->  adapter on this PC  ->  Copilot SDK  ->  model
```

The agent still runs the loop, the tools, the time limits and the wrap-up. The
adapter runs no tools: it hands every tool call back and waits for the result.
The SDK uses this PC's GitHub sign-in. The adapter does not read or copy those
credentials. The key passed to the kit is a separate local key.

**This is for local runs only.** The committed entry still names a
`google-cloud/<id>` model. Use invented tasks until the
[exam-use gates](../../docs/readiness.md#model-access-budget) are cleared.

## Run it

You need Node 22 or newer and a PC already signed in to GitHub Copilot. For real
runs, [use a separate copy](#keep-it-in-a-separate-folder). From the adapter
directory:

```sh
npm ci
node server.mjs --campaign my-campaign
```

It prints the address, the key file and the call log. Stop it with Ctrl+C, which
also deletes the key file and the SDK's temporary folder.

Point the kit at it with `--model-base-url http://localhost:8765/v1`, using an
entry copy whose `submission.yaml` says:

```yaml
model_api: openai-compatible/claude-opus-5.5
```

That copy must also hold a valid `model_base_url`, which the flag then replaces
([notes §9](../../docs/competition-notes.md#9-development-environment)).
The [prompt pipeline](../prompt_pipeline/README.md#choosing-a-model) makes such a
copy for you.

Give the kit the key with `--env-file`. To count credits per task, add a label
after the key: `MODEL_API_KEY=<key>.<task-label>`. Calls with the same label
share one task limit, judge calls included. Without a label, each conversation
counts as its own task. While the adapter is running, a failed first turn keeps
its task limit on retry, even if the caller adds notes.

`node server.mjs --help` lists every option. The main defaults:

| Setting | Default |
|---|---|
| Model | `claude-opus-5.5` (`claude-opus-5.6` also needs `--accept-provider-retention`) |
| Credits per task | 2,500 |
| Credits per campaign, across restarts | 25,000 |
| Refuse to run when the included allowance is below | 250,000 |
| Address | `127.0.0.1:8765` |

### Keep it in a separate folder

The kit excludes `artifacts/` when it copies the tracked harness files into its
image and records their hash. **The adapter files change that hash and are copied
into the image**, although nothing there installs or runs them.

The adapter works from any folder. For real runs, copy it out of the entry
checkout and run `npm ci` in the copy. Then nothing changes in the checkout. The
live proof below was run this way.

## Who can reach it

- It listens on this PC's loopback address only, so other machines on the
  network cannot connect. Docker Desktop containers still reach it through
  `host.docker.internal`; we tested this.
- On plain Linux Docker, containers cannot reach the host's loopback address.
  Changing `--port` does not change the loopback binding.
- Every request needs a random key, made new at each start. It is stored in a
  file outside the repo. Anyone who can read your files can read it.
- Any program or container on this PC that has the key can spend credits, up to
  the limits.
- Treat all key holders as one owner. A holder can get an undelivered reply by
  sending the same label, history, and tool mode.

## What it does

| Situation | Result |
|---|---|
| Several tool calls at once | Returned together, in order. The next request's results resume the same turn |
| `tool_calls` finish with no calls or with malformed call data | 502, not a successful reply. Reported usage still counts |
| Copilot's own prompt, tools, memory, MCP servers, instructions | Off. The adapter checks each outgoing request and refuses mismatches before dispatch |
| Reported model, effort or output limit differs from the request | 400. The adapter stops until it is restarted |
| The answer is cut at the output limit | Returned as `length` at the first cut. The SDK's own follow-up call is blocked |
| Wrap-up with tools off | Works, also when it replaces a call that is still running |
| Earlier messages were changed | Refused with 400 |
| Model error | Returned with its status and a safe message. No second attempt except the sign-in renewal below |
| Lost connection | 502 |
| Dead SDK | 503 on a first turn. Later 400, because the conversation is gone |
| Call longer than 45 minutes | 504 |
| Caller replays an undelivered turn | Joins the running call or gets the finished answer without another model call |
| Usage not reported | 402 for the current request. The adapter stops |
| Limit reached, allowance too low, or extra usage reported | 402 before another model call |
| Several conversations at once | Each has its own SDK session. Too many gives 429 |

Things to know:

- **Leave `HARNESS_OVERFLOW_ELISION` off** (the default). It rewrites earlier
  messages, and the adapter refuses that.
- The SDK may trim whitespace at the start or end of a message. Other changes
  to earlier messages are refused.
- **A lost or dropped call without reported usage is charged at its worst case.**
  The charge covers the full output limit and uses stream input counts when present.
  Otherwise it estimates input from the last measured input plus request growth,
  or the whole request on the first call. The listed context limit caps the
  estimate but cannot bring it below the last measured input. Images count
  separately from text bytes. The log marks the charge
  `estimated`. The agent often drops one call when wrap-up starts.
  HTTP 408 and 5xx are charged at the worst case, except 503 and 529; those and other 4xx are charged zero.
- **A limit can be passed by one call per running conversation.** The cost of a
  call is only known when it ends. For a new call, the adapter checks limits
  when it admits the request and again just before dispatch.
- A 401 before any reply is the one exception to no second attempt. The SDK may
  renew sign-in and resend once, subject to the same call checks. Both attempts
  are logged.
- Drop and crash estimates count against the allowance. Later quota snapshots
  cannot raise it during a run.
- After an adapter crash, an unfinished call is charged the estimate made before it was sent.
- After a crash, confirm the prior adapter has stopped before removing its
  campaign `.jsonl.lock` file. Leave the call ledger in place.
- The call log holds times, model, token counts and credits. It never holds
  message text.

## Using it as the local judge

The key file also has `JUDGE_BASE_URL` and `JUDGE_API_KEY`. Set `JUDGE_MODEL` to
the adapter's model. Submit a separate conversation for the judge, without the
solver's history. Use the same task label to share its credit limit.

The adapter accepts page images as base64 `data:` URLs and supports
`response_format.type: "json_schema"` without tools. We tested those request
shapes offline and through the real SDK with scripted replies. Two things are
**not** proven:

- We have not sent a live request with images. GitHub lists a limit of one image
  per request for this model, so documents with several pages may be refused.
- The kit's judge code is inside the gated tasks, so we have not seen its exact
  requests.

## Is anything stored?

GitHub can store CLI sessions and record usage facts, so we checked, on
23 December 2026, with invented sessions. No setting was changed on GitHub.

**GitHub's cloud session store: our sessions were not found there.** We looked
for three sessions, each with its own random marker:

| Session | Found in the cloud store? |
|---|---|
| SDK with the adapter's settings | No |
| SDK control without the adapter's privacy settings | No |
| Plain `copilot -p` | Yes, with its text |

The third result shows that the search works. The second means the test does not
show *which* setting keeps a session out. We searched the session store, not
GitHub's web pages.

The off switches for one session are `--sync-session=off` in the CLI,
and `--no-remote-export` or `remoteExport: false` for the SDK's runtime. The
adapter sets both runtime switches. GitHub says CLI sessions sync by default
([session data][session-data]).

**Copilot Memory: not used.** With the adapter's settings the model got no memory
tools and no memory text, and a marker from one session did not appear in the
next. A control with memory on did get both. We did not test writing a memory.

**Telemetry: usage facts, not text.** The original default session passed on 51
events: model, token counts, credits, timings, ids, text lengths, tool names, and
repository language and size. None held the marker. The adapter's session passed
on none.
GitHub says telemetry does "not include your prompts or code, but it does include
usage metadata" ([Copilot CLI][cli-telemetry], in the part on using your own
model provider). We cannot see or switch off what GitHub's servers record.

**The model provider.** GitHub says Opus 5.5 runs with zero data retention, but
Anthropic keeps prompts and answers for Opus 5.6 by default ([model
hosting][hosting]). That is why Opus 5.6 needs `--accept-provider-retention`.

**This PC.** While the adapter runs, the SDK keeps each conversation's text in a
temporary folder named `copilot-adapter-<pid>-...`. It is deleted on a normal
stop. After a crash it stays until the adapter next starts.

[`storage_probe.mjs`](storage_probe.mjs) and [`memory_probe.mjs`](memory_probe.mjs)
run the SDK checks and can spend credits. Both now start even their control
sessions in empty temporary working directories. The repository metadata above
came from the earlier default session, before that change. The storage script
does not search the cloud store; check it separately using the marker in the
result file. Keep result files out of the checkout. A storage probe that gets no
reply confirming its marker is inconclusive and does not count toward the repeat.

## Tests

From the repo root on Node 22 or newer:

```sh
npm test --prefix tools/copilot_adapter
```

The tests use a fake SDK, need no install and make no model call. For the cases
that also support the real SDK with scripted replies, run `npm ci` in the adapter
directory and set `ADAPTER_TEST_REAL_SDK=1`.

## Live proof

23 December 2026, `claude-opus-5.5`, effort `medium`, 32,000 output tokens per
call, kit `40357c9`. These are connection tests on invented material, **not
contest results**.

The packaged agent ran in the kit's container on an invented pump problem
([`live_proof.py`](live_proof.py)). The last run had 4 tool rounds, 2 with several
calls at once, then a wrap-up with tools off. The answer was right.

| Run | Tool rounds | Input tokens | From cache | Output tokens | Credits |
|---|---:|---:|---:|---:|---:|
| Kit's own `check` | - | 5,389 | 3,149 | 336 | 1.85 |
| Pump 1 | 6 | 17,509 | 14,448 | 1,859 | 5.53 |
| Pump 2 | 4 | 10,357 | 8,572 | 1,382 | 3.83 |
| Pump 3 | 4 | 9,018 | 7,183 | 1,290 | 3.64 |
| **Pump 4, with wrap-up** | 4 | 10,700 | 8,673 | 1,659 | 4.50, plus one dropped call |

Token counts include the kit's one short test call before each pump run. In runs
1 to 3 the model finished before the wrap-up time.

`kit check` passed `submission.yaml`, build, model, listen, smoke and mcp. It
warned only that the copy was not a git repository and had no `artifacts/`.

**Credits.** GitHub reported about 41 credits for all live work, privacy checks
included. In pump 4 the agent also dropped one call after 0.8 seconds. GitHub
reported no usage for it. The lost-call estimate was 66.7 credits, not a
measured charge. The live limit was 100, so we cannot prove the total stayed
below it.

**A bug that run found.** The wrap-up call went out although the dropped call had
already used up the limits set for the test. The limit is now checked again right
before every model call, with a test. That fix was made after the live runs and
has been tested offline and with scripted replies only.

To repeat the connection check, follow the notes at the top of `live_proof.py`.
A pass does not verify timed wrap-up. The wrap-up in pump 4 was observed separately.

[session-data]: https://docs.github.com/en/copilot/concepts/security-governance-and-network-settings/session-data
[cli-telemetry]: https://docs.github.com/en/copilot/responsible-use/copilot-cli
[hosting]: https://docs.github.com/en/copilot/reference/ai-models/model-hosting
