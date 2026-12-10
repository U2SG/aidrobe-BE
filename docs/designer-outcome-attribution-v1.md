# Designer outcome attribution v1

**Status:** Implementation increment on top of Designer Agent Runtime 1.0. No new table, migration, endpoint, or UI contract.

## Goal

Capture what the user actually does with a Designer result, attributed to the exact styling revision rather than only to a generic Ask session or outfit row. This creates a trustworthy input stream for a later confidence-gated learning phase.

## Outcome taxonomy

| User action | Existing event | Attribution |
|---|---|---|
| Adopts a Designer draft into Today | `liked`, source `designer` | `designer_outcome=accepted`, conversation/revision/outfit and item IDs |
| Changes the generated outfit in a Designer conversation | `edited`, source `designer` | `designer_outcome=modified`, source/result revision IDs and before/after item sets |
| Replaces one piece in an adopted Designer outfit | `outfit_swap_committed`, source `revision` | Existing swap fields plus Designer source/result revision and before/after item sets |
| Dislikes a Designer Ask result | `disliked`, source `ask_feedback` | Exact styling revision, outfit, conversation and `designer_outcome=rejected` |
| Likes or rates a Designer Ask result neutrally | Existing `liked` / `neutral` event | Exact styling revision and `designer_outcome=liked/neutral` |
| Rates an adopted Designer outfit in Today | Existing `liked` / `disliked` / `neutral` event, source `outfit_feedback` | Latest revision for that user-owned outfit and `designer_outcome` |

## Safety and learning boundaries

- Events remain append-only in the existing user-owned `recommendation_events` stream.
- Event attribution contains IDs, item-set snapshots and bounded categorical outcomes; it does not copy prompts, model prose, tool arguments or private notes.
- Existing `AskStylingRevision` and `AskMessage` ownership checks remain authoritative when resolving a feedback event to a revision. Today outfit feedback resolves the latest revision for the same user-owned outfit.
- Adoption replay with the same request ID does not append a duplicate acceptance event.
- Existing learning thresholds are unchanged. A single acceptance, rejection or edit does not create a durable preference. Repeated reason-tag learning continues to use the current confidence caps and expiry rules. A Designer adoption emits a positive item-set signal that can revoke an earlier suppression for that exact look; it does not create a new preference.
- No new inference is made from an unreasoned swap. A future learning phase must use explicit reasons or repeated, well-attributed patterns and preserve user-correctable explicit preferences.

## Verification

The integration coverage exercises one complete Designer lifecycle: generate, reject, revise, adopt, replay the adoption request, and manually swap an adopted piece. It asserts that each event points to the correct styling revision and item-set transition.
