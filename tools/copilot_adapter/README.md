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
[open items](../../docs/competition-notes.md#11-open-items) are cleared.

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
([notes §9](../../docs/competition-notes.md#using-a-model-of-our-own-local-runs-only)).

Give the kit the key with `--env-file`. To count credits per task, add a label
after the key: `MODEL_API_KEY=<key>.<task-label>`. Calls with the same label
share one task limit, judge calls included. Without a label, each conversation
counts as its own task. While the adapter is running, a failed first turn keeps
its task limit on retry, even if the caller adds notes.

`node server.mjs --help` lists every option. The main defaults:

| Setting | Default |
|---|---|
| Model | `claude-opus-5.5`, or `claude-sonnet-5.6` (`claude-opus-5.6` also needs `--accept-provider-retention`) |
| Credits per task | 2,500 |
| Credits per campaign, across restarts | 25,000 |
| Refuse to run when the included allowance is below | 250,000 |
| Address | `127.0.0.1:8765` |

### Keep it in a separate folder

The kit excludes `artifacts/` when it copies the tracked harness files into its
image and records their hash. **The adapter files change that hash and are copied
into the image**, although nothing there installs or runs them.

The adapter works from any folder. For real runs, copy it out of the entry
checkout and run `npm ci` in the copy. Then nothing changes in the checkout.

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

## Limits and safety rules

- **Leave `HARNESS_OVERFLOW_ELISION` off** (the default). It rewrites earlier
  messages, and the adapter refuses changed history with 400.
- Copilot's own prompt, tools, memory and MCP servers are off. The adapter
  checks each outgoing request and refuses a mismatch.
- The largest reply limit is 48,000 tokens. SDK 1.0.34 lowers a higher number,
  so the adapter refuses that call, although Copilot lists 128,000.
- If the reported model, effort or output limit differs from the request, or
  usage is not reported, the adapter stops until it is restarted.
- When a limit is reached, the allowance is too low or extra usage is reported,
  it answers 402 before another model call.
- **A limit can be passed by one call per running conversation**, because a
  call's cost is only known when it ends.
- **A lost or dropped call without reported usage is charged at its worst
  case**, marked `estimated` in the log. The agent often drops one call when
  wrap-up starts.
- Model errors are returned, not retried. The one exception is a single sign-in
  renewal after a 401. A call longer than 45 minutes gets 504.
- If the SDK dies, running conversations are lost and get 400.
- After a crash, confirm the old adapter has stopped before removing its
  campaign `.jsonl.lock` file. Leave the call log in place.
- The call log holds times, model, token counts and credits, never message text.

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

## Find flaws in a prompt

`node find_flaws.mjs --prompt FILE --out NEW_FILE RUN_FOLDER ...` makes one call
to `gpt-6.3-astra` (`--model` changes it) and writes the flaws to `NEW_FILE`. A
run folder is the kit's `jobs/dev/<task>__<id>/`. **Real logs need the repo
owner's approval first.** Keep the output out of git: it may still name task details.
With `--stdin` instead of run folders it reads a JSON list of `{name, text}` from
standard input, so logs piped from a VM are not saved as files on this PC.

## Is anything stored?

We checked on 23 December 2026 with invented sessions
([method and results](https://github.com/Vikas18597/pe-last-exam-agent/blob/72a5083ffa587b326e962f7713298672d68ae4b9/tools/copilot_adapter/README.md#is-anything-stored)).

- **GitHub's cloud session store:** the adapter's sessions were not found there.
  A plain `copilot -p` session was, with its text. A clean repeat after 24 hours
  is still [open](../../docs/competition-notes.md#11-open-items).
- **Copilot Memory:** not used.
- **Telemetry:** the adapter's session sent no events that we could
  see. We cannot see or switch off what GitHub's servers record.
- **The model provider:** GitHub says Opus 5.5 and Sonnet 5.6 run with zero data
  retention, but Anthropic keeps prompts and answers for Opus 5.6 by default
  ([model hosting][hosting]). That is why Opus 5.6 needs
  `--accept-provider-retention` and the other two do not.
- **This PC:** the SDK keeps each conversation's text in a temporary folder named
  `copilot-adapter-<pid>-...`. It is deleted on a normal stop. After a crash it
  stays until the adapter next starts.

## Tests

From the repo root on Node 22 or newer:

```sh
npm test --prefix tools/copilot_adapter
```

The tests use a fake SDK, need no install and make no model call. For the cases
that also support the real SDK with scripted replies, run `npm ci` in the adapter
directory and set `ADAPTER_TEST_REAL_SDK=1`.

[hosting]: https://docs.github.com/en/copilot/reference/ai-models/model-hosting
