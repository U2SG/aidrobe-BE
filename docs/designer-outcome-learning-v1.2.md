# Designer Outcome Learning 1.2

**Scope:** bounded behavior-derived preferences and category flexibility cues.
Build on the existing `recommendation_events` and `UserPreferenceMemory` systems.
No new table, migration, endpoint, or provider call.

## Outcome semantics

| Outcome | Evidence | Learning effect |
|---|---|---|
| Adopted Designer draft | `accepted` + item traits | Positive color/style evidence |
| Explicit Ask/Today like | `liked` + item traits | Positive color/style evidence |
| Explicit Ask/Today dislike | `rejected` + item traits | Negative color/style evidence |
| Revision / swap | Trait delta + changed categories | Category cue only; no outfit rejection |
| Neutral rating | `neutral` | No trait evidence |
| Unreasoned ordinary swap | Changed category | No negative trait evidence |
| Explicit swap reason | Allowlisted reason token | Existing reason-learning path |

## Confidence and anti-overfit rules

- 14-day evidence window, matching the existing feedback learner.
- Require three distinct Designer conversations. Retries and repeated events
  within one conversation count once per trait/category.
- A generalized color/style preference also requires two distinct wardrobe
  item IDs and evidence spanning at least two categories.
- The latest outcome for a trait within a conversation supersedes earlier
  outcomes in that conversation.
- Designer reason tags and explicit swap reasons are counted once per conversation;
  the existing non-Designer feedback path keeps its current event-count semantics.
- If positive and negative evidence are both strong and differ by fewer than
  two sessions, the learner abstains.
- One-off outcomes never become long-term preferences. Derived writes reuse
  the existing weak `feedback_signal` source at confidence 0.3 and existing
  expiry/correction fences.
- Repeated category edits are surfaced only after three distinct conversations.
  They are flexibility cues, not negative preferences, and cannot override the
  current request, preserved items, or locked items.

## Privacy boundary

Outcome events retain only item ID, allowlisted category, allowlisted main color,
and allowlisted style tags. Titles, notes, location, size, image URLs, storage
keys, material free text, and prompt/tool content are excluded. Unknown taxonomy
values are ignored.

## Forget and correction behavior

- `memory_cleared_at` invalidates older behavioral evidence.
- Existing per-preference deletion timestamps prevent old Designer events from
  relearning a forgotten color/style preference.
- Explicit user preferences continue to outrank weak behavioral preferences
  through the existing preference-memory write rules.
- `ENABLE_FEEDBACK_LEARNING` gates both memory writes and Designer category-cue
  reads.

## Evaluation

- Unit tests cover distinct-session counting, cross-category coverage, explicit
  rejection vs casual swap, conflict abstention, reset/forget fences, and
  unallowlisted text.
- A separate nine-case synthetic holdout suite checks expected outputs. It is a
  deterministic contract holdout, not a statistically independent blind study;
  real-user labels are not available in this repository.
- Database integration tests verify that one and two acceptances/rejections do
  not write a preference, while the third independent session creates a weak
  positive/negative preference respectively. A subsequent Designer turn must
  receive each learned preference through the existing preference-memory tool
  result, proving the evidence is consumed rather than merely stored.

## Rollout

Keep this increment behind the existing `ENABLE_FEEDBACK_LEARNING` flag. Do not
enable it for production solely because CI passes. First review event quality
and the holdout report, then compare offline recommendations before/after on a
separate labeled sample.