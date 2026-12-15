# Durable Ask — scoped evidence budget and prompt accounting (2026-12-08)

## Scope

Continuation on backend PR #236, stacked on the existing Ask P1 changes.
No protocol/schema changes, migrations, production deployment or changes to
the development-only uncapped Ask override.

## Changes

1. ToolSpec now supports an optional positive max_successful_calls per Ask turn.
   Single-piece Ask sets both get_weather and search_wardrobe to one successful
   read each. After success the tool is removed from subsequent provider tool
   definitions. Failed reads remain retryable. Duplicate calls in the same
   provider batch are rejected after the first successful call. Standard Ask
   and active designer sessions retain their previous tool budgets and mandatory
   complete-outfit verification.
   Durable Run's `expected_revision` is only an optimistic-concurrency token;
   it does not opt a normal Ask into Designer Session. Existing persisted briefs
   still continue as designs. With Designer Sessions disabled, a bare
   `design_mode` request without a revision still degrades to ordinary Ask as
   before; a design continuation and explicit constraints/base/inspiration are
   rejected. A normal Durable conversation revision is accepted.
2. Single-piece Ask uses a compact JSON contract while preserving all fields
   consumed by the existing parser and persistence path:
   answer, reply_kind, referenced_items, stated_preferences, conversation_deltas,
   rejected_focused_item, trip_intent and duration_days. Durable preference
   evidence remains an exact quote from the current user message; scope values
   remain allowlisted. Full outfit and design contracts are unchanged.
3. Provider usage is logged per model round: prompt, completion and total tokens,
   tools offered and final/tool round. The turn summary aggregates prompt and
   completion tokens, missing usage reports, bounded-call rejections and JSON
   repair attempts. When total_tokens is absent but prompt/completion are present,
   their sum is used rather than recording zero.
4. Prompt-shape telemetry logs only character counts, wardrobe candidate count,
   recent-message count, presence of summary/constraints and scope. It does not
   log user text, preference values, wardrobe details or provider payloads.

## Tests

- Expanded backend regression suite: 180 passed, covering Designer Session
  lifecycle, styling replacements, purchase/design continuity, reference
  revocation, Ask API/Butler, weather, tool budgets and prompt contracts.
- Two-turn fake-provider Ask Butler integration test persists an explicit
  negative fit preference on turn one, reads it into turn two's compact prompt,
  then honors an explicit forget request and confirms the live preference row
  is removed. The same conversation retains both turns' active constraints and
  exactly four user/assistant messages.
- Real Qwen /v1/ask multi-turn run also passed on the isolated dev account:
  turn one stored a negative preference; turn two read and forgot it, returned
  one verified item, and kept the same conversation ID. The preference row is
  soft-deleted, not hard-deleted. Turn two used 5,278 tokens and one wardrobe
  search plus one weather read. The earlier same-question follow-up used 6,072
  tokens and two wardrobe searches; the new successful-search cap removed the
  duplicate search (13.1% lower observed tokens, not a population average).
- Real Durable Run iOS UI acceptance: 1 passed on iPhone 17 Simulator. Two
  distinct Run IDs committed into the same Thread and Ask Conversation; both
  assistant messages referenced the real wardrobe item, and the explicit
  preference remember/forget lifecycle was visible through the profile API.
  The ordinary follow-up did not create a Designer Session. Screenshots and
  the full acceptance report are in the iOS repository under
  docs/integration/ios-p1-durable-multiturn-20261208/.
- Real Durable Run interruption/relaunch acceptance: 1 passed. The app was
  terminated before Domain Commit, then relaunched and recovered the original
  question under the same Run ID. It committed one Ask Session and restored the
  canonical answer/weather/garment. The separate receipt Run only acknowledged
  the frontend garment-focus tool; it did not repeat aidrobe.ask or create a
  second business Ask Session. Report and screenshot are in the iOS repository
  under docs/integration/ios-p1-durable-relaunch-20261208/.
- Real Qwen Designer Session acceptance also passed with a separate synthetic
  three-piece wardrobe. The first design turn created revision 1, retrieved the
  exact Shenzhen daily forecast, and validated top/bottom/shoes as one complete
  casual outfit. A second turn with expected_revision=1 kept the same three
  item IDs, added only the user's rain-day notes, and produced revision 2 with
  needs_outfit_update=false. The continuation did not create a new conversation
  or replace the outfit. Provider usage: 13,780 tokens for the first design
  turn and 10,385 for the continuation.
- Ruff: passed.
- Mypy on six changed source modules: passed.
- Real Provider UI acceptance: passed, with L01/L02/L03 screenshots, exact
  canonical weather comparison and one real wardrobe reference.
- Complete outfit/design weather behavior remains explicitly covered by service
  regression tests; max_successful_calls remains None for those flows.

## Real same-fixture observations

Same isolated dev account, synthetic wardrobe, question and forecast. Actual
provider totals from persisted Ask rows:

| Sample | Provider tokens | Prompt tokens | Completion tokens | Rounds | Weather calls | JSON repair |
|---|---:|---:|---:|---:|---:|---|
| Previous optimized baseline | 4,721 | 4,521 | 200 | 2 | 1 | No |
| Compact structured contract, latest stable | 4,296 | 4,109 | 187 | 2 | 1 | No |

The latest sample is 9.0% lower in total tokens and 9.1% lower in prompt tokens
than the previous same-fixture optimized sample. The compact structured contract
is shorter than the general Ask contract while preserving the parser/persistence
envelope. This is a small real sample, not a fleet-wide average.

The earlier pre-optimization baseline was 13,403 tokens and five provider rounds,
including two rejected validate_outfit attempts. The latest sample is 67.9%
below that baseline, with one weather call and no outfit-validation attempt.
That larger difference includes the earlier P1 tool-scope change, not just this
commit.

Latest UI milestones for Run 081B4855-38B3-4BC0-B2A5-39D3CAC40A75:
- first Activity: 518 ms
- first native component: 4,217 ms
- first stream text: 4,397 ms
- terminal: 4,757 ms
- canonical hydration: 4,792 ms
- canonical components presented: 4,805 ms

A previous same-fixture sample observed first stream text at 5,015 ms and
canonical components at 5,458 ms. The latest weather tool execution was 8 ms
versus 269 ms in that sample (provider-side cache effects may contribute);
do not attribute the full wall-clock difference to prompt compression.

## Safety and compatibility

- Only single-piece Ask has one-successful-read caps for weather and wardrobe
  search. Failed reads and invalid tool arguments remain retryable and do not
  consume the successful-call budget.
- Standard Ask and Designer Session tool budgets remain unchanged.
- No outfit verification, ownership/wearability checks, preference-memory
  validation, trip intent extraction or cost accounting was removed.
- The isolated development Ask limit remains uncapped only via
  LLM_ASK_UNLIMITED_DEV=true under APP_ENV=dev; production/test caps remain.

## Next acceptance

- GitHub CI for the updated PR #236 and iOS PR #49.
- Collect a broader same-fixture sample before making any average token/latency claim.
- Continue Durable Run recovery tests for interruption after dispatch but before
  provider acknowledgement, including the delivery_unknown reconciliation path.
