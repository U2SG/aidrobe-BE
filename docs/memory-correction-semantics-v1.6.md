# Memory Correction Semantics 1.6

**Goal:** make the two per-memory actions mean different things to the learner, not just to the audit log.

## User-visible semantics

| Action | Immediate effect | Future behavioral learning | Explicit user statement |
|---|---|---|---|
| This is wrong | Remove the live memory and preserve a correction tombstone | Block implicit relearning of the same global preference key | May intentionally recreate the preference |
| Delete | Remove the live memory and preserve an ordinary deletion fence | Fresh independent evidence may relearn after the normal threshold | May recreate the preference |
| Forget all | Remove live memories and advance the user-wide memory watermark | Clear all earlier per-key correction blocks; only post-clear evidence can relearn | May recreate the preference |

## Persistence contract

- `user_preference_memory.deletion_reason` records `deleted`, `marked_wrong`, `cleared`, or `forgotten`.
- Legacy tombstones remain `null`; no historic correction semantics are invented.
- The profile mark-wrong endpoint writes `marked_wrong`; the ordinary DELETE endpoint writes `deleted`.
- A global `marked_wrong` tombstone places a hard cutoff in `learning_cutoffs`, so feedback-derived reason tags and Designer trait evidence for that key cannot be learned again.
- The hard cutoff is active only when its correction timestamp is later than `users.memory_cleared_at`.
- A later explicit statement intentionally restores the key and lifts the previous behavioral block, including if that explicit memory is subsequently deleted normally.
- Ordinary delete and natural-language forget retain the existing timestamp fence: old evidence is rejected, but fresh evidence can meet the normal threshold unless an active `marked_wrong` correction still blocks that global key.

## Why the distinction matters

Removing a row from the list is not enough to correct an inference if the same old or future behavioral stream can immediately recreate it. A correction is a user assertion that the inference itself is inaccurate; ordinary deletion is a request to remove the current remembered item without declaring the inference permanently false.

## Verification

- PostgreSQL-backed API test creates a weak preference through three feedback events, marks it wrong through the profile API, and proves that three further behavioral events cannot recreate it.
- The same test proves clear-all resets the correction fence and permits three genuinely post-clear events to relearn.
- The same test proves an explicit user statement can intentionally restore a marked-wrong key.
- Profile API tests distinguish the persisted deletion reasons for Delete and This is wrong.
- Existing delete/forget tests continue to prove that ordinary removal allows relearning from fresh evidence.
- CI is the verification gate: full Testcontainers PostgreSQL suite, Ruff, Mypy, OpenAPI contract, Alembic round-trip, Designer Eval, Recommendation Eval, Import Pipeline, and Durable Recovery.

## Scope

One nullable persistence column and one Alembic migration; no new API endpoint or client-side memory store. The existing API response contract remains unchanged.