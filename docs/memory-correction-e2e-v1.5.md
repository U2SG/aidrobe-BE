# Memory Correction E2E 1.5

**Goal:** prove that correcting or clearing a learned preference changes the next real Designer turn, and that old outcome events cannot restore the preference.

## End-to-end scenario

1. Three independent Designer conversations produce the same rejected, cross-category style trait.
2. The feedback learner persists a negative preference after the third independent outcome.
3. The next Designer turn reads the live preference through `update_design_brief`; the deterministic test model selects the alternative garment that avoids that trait.
4. The test invokes the same `/v1/profile/memory/{id}/mark-wrong` endpoint used by the iOS Memory page.
5. The next Designer turn no longer receives the corrected preference and returns to the unsteered garment choice.
6. Replaying old outcomes does not recreate the preference. One or two new independent outcomes remain below threshold; three genuinely fresh outcomes may relearn it with a new memory row.
7. `DELETE /v1/profile/memory` clears the remaining memory and advances the user-wide watermark. Old pre-clear outcomes cannot restore the preference.
8. Three new post-clear outcomes can legitimately teach the preference again; evidence must be later than `memory_cleared_at`.

## Contracts exercised

- The production feedback event path: `/v1/ask/{ask_session_id}/feedback`.
- The production memory correction path: `POST /v1/profile/memory/{preference_id}/mark-wrong`.
- The production clear path: `DELETE /v1/profile/memory`.
- Designer memory reads through `AskButler.update_design_brief` and `read_preference_memory`.
- `learning_cutoffs`, per-key revocation timestamps, and the user-wide clear watermark.

## Expected invariants

- A corrected row disappears from the live memory read immediately after the mutation commits.
- The next Designer turn cannot see or apply the corrected preference.
- Pre-correction outcomes cannot complete the learning threshold after correction.
- Fresh independent outcomes can relearn only after the normal threshold and evidence diversity rules are met.
- Clear-all invalidates all pre-clear evidence, including evidence that had not yet crossed the learning threshold.
- Fresh post-clear evidence may start a new learning cycle; its `evidence_at` must be later than the clear watermark.

## Verification

- Added to `tests/api/test_designer_sessions.py` as a PostgreSQL-backed API integration test.
- GitHub CI is the verification gate per `AGENTS.md`; do not substitute local pytest/Ruff/Mypy runs.
- Required CI includes the PostgreSQL/Testcontainers suite, Ruff, Mypy, OpenAPI contract, Alembic round-trip, Recommendation/Designer evals, Import Pipeline, and Durable Recovery.

## Scope boundary

No new endpoint, schema, migration, feature flag, or production behavior is introduced. This increment locks the existing correction and revocation contract with a single cross-layer regression test.