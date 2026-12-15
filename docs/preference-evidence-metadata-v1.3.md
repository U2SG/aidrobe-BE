# Preference Evidence Metadata 1.3

**Scope:** make behavioral memory evidence, confidence, and decay observable and replay-safe. This increment builds on Designer Outcome Learning 1.2 and adds migration `0073_preference_evidence_metadata`.

## Evidence contract

- `evidence_at`: earliest supporting observation. It remains the correction/forget fence; an old event cannot revive a deleted or cleared memory.
- `evidence_count`: number of supporting observations. For Designer trait learning this is the number of distinct conversations, not the number of retries or tool calls.
- `last_observed_at`: newest supporting event timestamp.
- `confidence`: 0.30 at the three-conversation threshold, then +0.02 per additional independent Designer conversation, capped at 0.40. The existing weak-source cap remains authoritative.
- `expires_at`: `last_observed_at + 14 days`, not `evidence_at + 14 days`. Repeated fresh evidence can extend the memory; replaying an old batch cannot.

## Ordering and correction safety

- Weak-memory writes remain serialized by the per-user preference lock.
- Upserts must not replace a row with older first evidence or older last-observed evidence.
- Forget and memory-reset fences continue to compare the earliest supporting evidence.
- An explicit user statement continues to outrank behavioral evidence.
- Legacy rows receive `null` evidence count and last-observed values because the old row does not contain enough information to reconstruct them truthfully. New evidence fills these fields on the next qualifying write.

## User-visible data

`GET /v1/profile/memory` retains its existing `confidence` bucket and adds:

- `confidence_score`: numeric value used by the learner;
- `evidence_count`: supporting observation count, nullable for legacy rows;
- `last_observed_at`: newest supporting observation, nullable for legacy rows;
- `expires_at`: the current expiry timestamp.

The prompt-facing memory shape stays compact; evidence metadata is not added to the LLM prompt.

## Verification

- Unit tests cover first/last observation ordering, distinct-conversation count, and confidence ramp.
- Database tests verify that repeated fresh evidence extends expiry from the newest observation, while an older replay cannot roll evidence metadata backward.
- Profile API tests verify the new evidence fields.
- A PostgreSQL integration case feeds three Designer rejections into preference memory, then runs Today generation and verifies the learned negative color changes the top-ranked outfit when a non-matching alternative exists.
- CI must run the full pytest suite, Ruff, Mypy, OpenAPI contract, Alembic round-trip, Recommendation Eval, Designer Eval, Import Pipeline, and Durable Recovery.

## Rollout

Keep `ENABLE_FEEDBACK_LEARNING` and `ENABLE_PREFERENCE_MEMORY` as the existing gates. Do not enable new behavior in production until the stacked PR chain is reviewed and the full CI matrix passes.