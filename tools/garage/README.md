# Garage Intake Tools (v1)

Lean, single-machine, file-backed Python standard-library tools implementing the
Garage intake workflow (`v2.2.1`) for `pe-last-exam-agent`. Zero external
packages are required.

## Modules

1. `tools/garage/failure_miner.py` — Mines finalized `ACCEPTED` scored control
   runs (and verified Rule 6a solver-local OOM receipts) on allowed tuning cells
   into normalized, gated-text-free records in `failure_bank.jsonl`. Includes
   the shared raw-evidence OOM classifier (`LOCAL | GLOBAL | UNKNOWN`), R1
   pre-first-turn disconnect classification, R2 paired-retry evaluation, and
   `CHK-6` score reconstruction verification.
2. `tools/garage/idea_card_validator.py` — Bootstraps Epoch 0 with an explicit
   `CONTROL_COMMIT_MATERIALIZED` receipt, validates single-lever write-once Idea
   Cards (`prompt_text` enabled in v1; non-prompt levers gated behind registered
   runner bindings), assigns payload-independent `guard_cells` and
   `fresh_validation_cell` via a precommitted epoch nonce, enforces exact and
   near-duplicate retired-loser exclusion (`CHK-10`), and freezes canonical
   `card_sha256`.
3. `tools/garage/card_linter.py` — Builds a local irreversible salted-SHA-256
   n-gram/token index from local task files at runtime (never storing or
   committing raw gated text) and audits Idea Cards, prompt diffs, code
   surfaces, and council artifacts across `PROFILE_A_AUTHORING`,
   `PROFILE_B_COUNCIL_OPS`, and `PROFILE_C_PUBLIC_SPEC`.
4. `tools/garage/council_runner.py` — Runs the pinned, independent, tool-free
   3-Model Decision Council (`claude-opus-5.5`, `gemini-4-neon`,
   `gpt-6.2-astra`) via pluggable CLI or mock transport, verifies
   `served_models == [requested_model]` and `tool_free == True` fail-closed,
   logs canonical receipts to `idea_ledger.jsonl` with two-arm
   `anti_shopping_case_key`, and enforces the atomic `"no open convocation"`
   check before committing gated actions.
5. `tools/garage/idea_queue_promoter.py` — Deterministic card ranker
   (`Impact * Confidence / Cost`), admission queue enforcing hard caps
   (`6/epoch`, `4/cell/epoch`, `8/cell/cum`, `12/cum`) with strict zero-contrast
   refunds, clean `:res_g<gen>` successor slot IDs, `phase` + `cell_id` slot
   persistence, `R = 2` fresh validation gate (`delta_bar >= +0.25 * tau`),
   pre-promotion regression sweep gate, Holdout Finalization Readiness
   Predicate, and single-machine atomic CAS promotion (`controls/control_manifest_epoch_<N+1>.json`,
   failing closed to `HALTED_INTEGRITY_REVIEW` on destination hash mismatch)
   plus monotonic forward rollback.

## CLI Quickstart

All tools can be run directly as modules from the repository root:

```sh
# 1. Bootstrap Epoch 0 control manifest & CONTROL_COMMIT_MATERIALIZED receipt
python -m tools.garage.idea_card_validator bootstrap-epoch0 \
  --workspace ./garage_work \
  --prompt-file ./control_prompt.md \
  --default-model gemini-4-neon \
  --baseline-c2 ./baseline_c2.json

# 2. Build a local salted-SHA-256 leakage index (keep outside git)
python -m tools.garage.card_linter build-index \
  --sources ./local_task_sources.json \
  --out ./garage_work/private/leakage_index.json

# 3. Mine scored control runs into failure_bank.jsonl
python -m tools.garage.failure_miner mine \
  --runs ./runs_export.json \
  --control-manifest ./garage_work/controls/control_manifest_epoch_0.json \
  --bank ./garage_work/failure_bank.jsonl \
  --holdout-registry ./holdout_registry.json \
  --leakage-index ./garage_work/private/leakage_index.json

# 4. Validate and freeze a write-once Idea Card
python -m tools.garage.idea_card_validator freeze-card \
  --workspace ./garage_work \
  --proposal ./proposal.json \
  --payload-file ./candidate_prompt.md \
  --baseline ./baseline_c2.json \
  --leakage-index ./garage_work/private/leakage_index.json

# 5. Convene the 3-Model Decision Council (tool-free)
python -m tools.garage.council_runner convene \
  --workspace ./garage_work \
  --decision-type PROMOTION_APPROVAL \
  --subject-json ./garage_work/idea_cards/ic_e0_001_example.json \
  --case-identity-json ./case_id.json \
  --packet-file ./council_packet.md \
  --leakage-index ./garage_work/private/leakage_index.json

# 6. Rank, admit, promote (atomic CAS), or roll back
python -m tools.garage.idea_queue_promoter rank --workspace ./garage_work --baseline ./baseline_c2.json
python -m tools.garage.idea_queue_promoter admit --workspace ./garage_work --card-id ic_e0_001_example
python -m tools.garage.idea_queue_promoter promote --workspace ./garage_work --card-id ic_e0_001_example
python -m tools.garage.idea_queue_promoter rollback --workspace ./garage_work --target-epoch 0 --reason "holdout_regression"
```

## Running Tests

Run the offline, zero-spend standard-library test suite (uses only invented
synthetic fixtures):

```sh
python -m unittest discover -s tests/garage -v
```
