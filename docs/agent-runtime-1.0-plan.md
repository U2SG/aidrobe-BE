# Designer Agent Runtime 1.0

**Execution branch:** `feat/designer-agent-runtime-v1`
**Base:** `feat/durable-ask-efficiency-p1` (stacked on Backend PR #236)
**Status:** In development; no production rollout.

## Product objective

Move Designer from a multi-turn tool-using chat into a goal-directed agent that can plan, execute under an explicit budget, recover its tool loop, verify the outfit and learn from grounded outcomes.

Existing local-slot edits, locked-item preservation, outfit validation and single-session continuity remain the baseline; this phase extends the runtime rather than reimplementing those features.

## Workstreams

1. **Execution policy and routing**
   - Deterministic complexity score from the current request and Durable preconditions.
   - Opt-in `static`, `cost_first` and `quality_first` routing.
   - Persist provider, model, route reason, policy version and limits on the reserved `agent_tool_executions` row before dispatch.
   - Retries must use the exact persisted provider/model. No silent mid-Run provider fallback.
2. **Resource budgets**
   - Bound model rounds, total tokens, output tokens per round and wall-clock time.
   - Do not execute a returned tool call if its response crosses the run token ceiling.
   - Use the run ceiling as the conservative daily-quota admission estimate for tool-enabled Designer turns.
3. **Tool-round recovery**
   - Journal normalized assistant function calls, round usage and bounded replay receipts under the tenant-scoped provider request ledger.
   - Re-execute only explicitly replay-safe reads and deterministic in-memory rebuilds to reconstruct the Designer session; side-effecting tools fail closed until they provide idempotent receipts.
   - Restore the OpenAI Responses chain from the last stored response ID; reconstruct Qwen chat transcripts from the normalized tool-call journal.
   - Do not persist provider prose or tool outputs. Persist only bounded function arguments, a span into the original user message for the exact brief quote, and result hashes.
   - Regenerate the final answer if a crash happens after its response is received but before the domain commit; never replay an uncheckpointed or ambiguous tool effect.
   - Preserve the existing `effect_unknown` safety boundary when provider receipt or tool outcome cannot be proven.
4. **Designer planning**
   - Make local adjustment / additive refinement / full redesign plans explicit and auditable.
   - Bind target slots, preserved items, locked items, verification requirements and budget to the Run.
   - Do not let the planner override ownership, wearability, lock or domain validation.
5. **Evaluation**
   - Offline scenario matrix: local replacement, full redesign, multi-constraint request, weather/occasion, clarification, interruption/recovery and budget exhaustion.
   - Live provider comparison remains opt-in; ordinary CI must not call paid APIs.
   - Measure verified completion, unwanted slot changes, recovery correctness, tokens, latency and estimated cost.

## Safety invariants

- One provider/model snapshot per Durable Run.
- No cross-provider retry after dispatch.
- No tool execution after the run budget is exhausted.
- A tool result is replayed only when its durable checkpoint is present; incomplete tool calls are reconciled individually.
- All checkpoints are tenant-scoped and cascade with the owning Durable Run.
- User wardrobe data is never used as instructions; provider output is never authority for ownership or permissions.
- Existing default routing remains static until rollout is explicitly enabled.

## Initial implementation

The first slice adds persisted provider/budget policy and opt-in deterministic routing. Defaults preserve the current static provider. Qwen remains the cost-first route; OpenAI is selected for complex tasks only under `LLM_ROUTING_MODE=quality_first`.


## Implementation status · Slice 1

**Implemented on the feature branch; GitHub CI is the verification gate.**

- Added `agent_tool_executions.execution_policy` (migration `0070_ask_execution_policy`) and pin the provider/model/resource snapshot before changing the Ask effect to `in_flight`.
- Added opt-in deterministic routing:
  - `static` (default): preserve `LLM_PROVIDER`.
  - `cost_first`: prefer Qwen; use OpenAI only if Qwen credentials are unavailable.
  - `quality_first`: route requests at or above the deterministic complexity threshold to OpenAI; simple requests prefer Qwen.
- Provider/model is resolved from the persisted context snapshot inside the Ask activity; global settings are not mutated. Provider request ledger still records the actual provider/model for every round.
- Added per-run max rounds, total token ceiling, per-round output cap and shared wall-clock deadline. OpenAI maps the cap to `max_output_tokens`; Qwen maps it to `max_tokens`. If a response crosses the ceiling while asking for tools, the tool is not executed and the safe local fallback is used. A final response already returned by the provider may still be accepted, with an explicit over-budget metric; prompt tokens cannot be pre-capped exactly without provider-side tokenization.
- Tool-enabled Ask daily admission now uses the run ceiling as a conservative estimate instead of the legacy single-call estimate.
- Added unit tests for routing, route pinning, model factory selection and budget stop; added a PostgreSQL-backed test proving a later settings change cannot alter a reserved Run's provider snapshot.

### Stacked delivery sequence

- PR #236: Durable Ask P1 scoped tools and cost observability.
- PR #237: pinned routing and per-run budgets; depends on #236.
- PR #238: Durable Designer tool-round recovery; depends on #237.
- This branch: explicit Designer task planning, verification scope and Slice 4 evaluation; it is stacked on #238.


## Implementation status · Slice 2

**Implemented on the stacked recovery branch; GitHub CI is the verification gate.**

- Added migration `0071_durable_tool_round_journal` with per-round response IDs, usage, normalized assistant calls, bounded tool receipts and round status.
- Provider responses are checkpointed before any tool is executed. Each completed tool receives an independent receipt; a round becomes `tools_completed` only after all receipts are durable.
- The journal deliberately stores no provider prose or tool outputs. Exact `update_design_brief.evidence_text` is represented as a character span into the already-persisted user question.
- Current Butler tools (wardrobe search, weather lookup, brief update and outfit verification) explicitly opt into re-execution because they are reads or deterministic in-memory state reconstruction. `ToolSpec` defaults to `fail_closed`.
- Recovery rebuilds tool transcripts and local Designer state, includes prior provider usage in the remaining token budget, and restores OpenAI's `previous_response_id` / pending function-call IDs.
- A final answer checkpoint stores no answer text; after a crash it regenerates one bounded final response. This recovery finalization may use one additional model round, still subject to the remaining token and time budgets.
- A side-effecting or unknown tool causes `effect_unknown` and manual review rather than a duplicate execution.
- Added unit coverage for Qwen recovery, evidence-span restoration, fail-closed side effects and Responses chain restoration, plus PostgreSQL coverage for the Durable activity's pinned-policy recovery path.

### Implementation status · Slice 3

**Implemented on the stacked planning branch; GitHub CI is the verification gate.**

- Added migration `0072_designer_task_plan` to pin a versioned plan and SHA-256 digest in a tenant-scoped `agent_designer_task_plans` table keyed by Run and tool-execution ID. It deliberately references the Run rather than the locked effect row, avoiding an independent-recorder/effect-lock deadlock; plan creation is covered inside the real Durable Activity recovery test.
- The plan binds the original request hash, execution ID, local/additive/full-redesign mode, allowed/required target slots, source and locked item IDs with category snapshots, change/preserved/flexible/excluded item IDs, minimum replacement count, verification requirement and the selected provider/budget snapshot.
- Slot scope is derived from the user message, current outfit and locked wardrobe items. A locked item outside the current outfit occupies its category; a locked source item still permits another unlocked source piece in that category to change. Model-supplied `change_positions` cannot override explicit preservation, a locked category, or escalate a local request into a full redesign.
- Positive preservation language, negated changes and locked pieces are treated as protected scope. A request such as “不要换鞋，只换上衣” preserves shoes; “保留上衣，只换鞋” preserves the top.
- Outfit verification now requires every preserved/locked item, rejects excluded and explicitly replaced source items, allows flexible source pieces to be retained or replaced during broad style refinements, and allows new items only in planned target slots. Every required target slot must contain an eligible item; broad style refinements require at least one new target-slot item; additive requests cannot pass by returning the unchanged base outfit. Accessories and unclassified pieces remain preserved unless explicitly excluded. Switching between a dress and separates is treated as a core-outfit transition rather than a partial slot edit. Existing wearability, ownership and weather checks remain authoritative.
- The plan is insert-only within a Durable Run. Recovery loads and checksum-verifies the previously pinned plan rather than allowing a new model response to silently broaden or alter the plan. Canonical hashing uses the Durable ledger's JSON normalization so JSONB numeric round-trips remain stable.
- Added focused unit scenarios for local edits, additive refinement, full redesign, lock/preserve behavior, explicit negation, escalation rejection, core-slot transitions, accessory preservation and slot targeting. Extended the PostgreSQL Durable recovery test to pin, reload and reject a conflicting plan from inside the real effect-locked Activity.

### Implementation status · Slice 4

**Implemented on the stacked planning branch; GitHub CI is the verification gate.**

- Added a versioned, strict offline Designer scenario corpus with 32 synthetic cases and a generated JSON Schema. The runner checks expected plan outcomes plus source-item partitioning, locked/excluded safety, required-slot scope, verification and provider-budget snapshot pinning.
- The matrix covers local and multi-slot edits, additive refinement, full redesign (including dress/separates alternatives and all-locked rejection), explicit and negated preservation, broad style and next-outfit language, clarification/no-op turns, English and Chinese phrasing, accessory preservation, weather/occasion context, model scope escalation and expected rejections.
- Added make designer-eval and a dedicated GitHub Actions regression gate. It performs zero provider calls and publishes deterministic JSON/Markdown artifacts. Tool-budget exhaustion and interruption/recovery remain gated by the existing budget unit tests and PostgreSQL Durable recovery/continuity tests.
- Extended the opt-in live provider acceptance tests to emit JSONL records for verified Designer continuity and stored-response recovery. The report tool aggregates verified completion, unwanted slot changes, recovery correctness, budget observations, latency, request counts and input/output/total tokens.
- Estimated cost is calculated only when the operator supplies explicit per-million-token prices for one exact model per provider and complete input/output usage is available for every round. Mixed-model prices, missing rates or incomplete usage never produce a guessed cost; unmeasured quality metrics remain null. Normal CI never calls paid providers.

### Post-1.0 increment · Designer outcome attribution v1

- Reuse the append-only RecommendationEvent stream; no new table or migration.
- Attribute Designer adoption, conversational revisions, explicit outfit swaps, and
  Ask like/dislike feedback to the exact styling revision and before/after item sets.
- Preserve the current learning thresholds and confidence caps. This slice captures
  evidence only; it does not turn one-off actions into durable preferences.
- See `docs/designer-outcome-attribution-v1.md` for the event contract and boundaries.

### Post-1.1 increment · Designer Outcome Learning 1.2

- Snapshot only allowlisted item traits on Designer acceptance/rejection and before/after modifications.
- Learn positive/negative color and style signals only after three distinct conversations,
  two distinct items, and two categories; respect reset/forget fences and abstain on
  conflicting evidence.
- Treat casual swaps as category flexibility cues only. Explicit allowlisted swap
  reasons reuse the existing reason-learning path.
- Surface repeatedly adjusted categories to Designer as non-binding flexibility cues,
  never as dislike or a standing constraint.
- Reuse `recommendation_events` and `UserPreferenceMemory`; no schema migration or new memory store.
- See `docs/designer-outcome-learning-v1.2.md` for thresholds, privacy boundary, and holdout evaluation.

### Post-1.2 increment · Preference Evidence Metadata 1.3

- Add `evidence_count` and `last_observed_at` to preference memory; keep `evidence_at` as the earliest supporting observation and correction fence.
- Derive Designer confidence from independent conversations: 0.30 at threshold, +0.02 per additional conversation, capped at 0.40.
- Expire weak memories 14 days after the latest supporting observation, not the oldest event. Serialize writes and reject stale evidence batches.
- Expose numeric confidence, evidence count, latest observation, and expiry through the existing profile memory API. Legacy unknown metadata remains null rather than fabricated.
- Add a database integration case proving repeated Designer color rejection changes subsequent Today ranking when alternatives exist.
- See `docs/preference-evidence-metadata-v1.3.md` for the contract and rollout boundaries.

### Post-1.0 validation · Live tool-round recovery

**Added as an opt-in acceptance increment on the stacked validation branch; it is not a fifth production feature slice.**

- Exercise both Qwen and OpenAI with a synthetic Designer wardrobe and the real provider tool loop.
- Inject a worker interruption immediately after the first tool receipt has been independently checkpointed. The Run must remain in flight, with no domain AskSession committed before recovery.
- On retry, rebuild the same tool round from its journal, re-execute only the declared replay-safe setup tool, restore the pinned provider/model and budget, and complete the same Run.
- Verify the first round becomes `tools_completed`, all tool calls have bounded hash-only receipts, the pinned task plan is unchanged, the final outfit satisfies locked-item and slot constraints, and exactly one AskSession / user-assistant message pair is committed.
- The test is gated by `AIDROBE_LIVE_PROVIDER_ACCEPTANCE=1`; ordinary CI performs no paid provider calls. It uses a fresh testcontainer and synthetic wardrobe, does not change cost guards, and emits measured token/latency data without guessing missing usage or prices.

### Consolidated development baseline

The four Runtime 1.0 slices, outcome attribution, outcome learning, preference evidence
metadata, memory correction lifecycle and semantics (0074), live tool-round recovery,
optional current-message evidence, and the verified Ask process UI are integrated in
the existing `feat/ask-thinking-process` line. Use
`docs/AGENT-DEVELOPMENT-CURRENT.md` as the current work entry point rather than
starting a new branch for an already-implemented slice.

GitHub CI and migration round-trip remain the merge gates. Historical branch
names above describe provenance, not instructions to resume those worktrees.
No production rollout is implied by this integration.
