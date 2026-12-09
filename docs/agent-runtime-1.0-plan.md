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

### Remaining slices

- Slice 2: durable per-round assistant/tool-result journal and replay of incomplete tool calls.
- Slice 3: explicit Designer task plan and stronger plan-to-slot/verification contracts.
- Slice 4: scenario evaluation matrix, regression gates and provider-quality/cost reporting.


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

### Remaining slices

- Slice 3: explicit Designer task plan and stronger plan-to-slot/verification contract.
- Slice 4: scenario evaluation matrix, regression gates and provider-quality/cost reporting.
