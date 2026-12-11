# Real-world indoor-climate evaluation

This evaluator reuses the production `infer_indoor_climate` function. It does not
connect to PostgreSQL, call a provider, or access a live account. It accepts only
a pre-approved, de-identified JSONL export.

## Commands

Print the input contract:

```bash
uv run python -m evals.indoor_climate_real_world --schema
```

Evaluate a prepared dataset:

```bash
uv run python -m evals.indoor_climate_real_world \\
  --input /secure/path/indoor-climate-cases.jsonl \\
  --output /secure/path/indoor-climate-report.json
```

The command is descriptive: it never returns a pass/fail decision and never
changes a production feature flag. The report includes per-class precision,
recall, F1, Wilson 95% intervals, confusion matrices, and strata for commute
exposure and season. `medium` confidence is a category, not a probability.

## Input contract

One JSON object per line, one case per subject. The complete strict contract is
available through `--schema`.

- `case_id`: randomly generated, non-identifying case identifier.
- `subject_key`: cohort-scoped HMAC-SHA256 pseudonym; never a raw user ID or a
  plain hash.
- `commute_exposure`: the value captured in the recommendation's decision
  trace at the anchor, not the user's current settings.
- `events`: only the preceding 30 days, with HMAC recommendation keys,
  allow-listed event fields, and timestamps shifted to negative offsets from
  the anchor. The evaluator reconstructs a fixed synthetic UTC clock.
- `temperature_source`: either the recommendation-time weather snapshot or the
  already-recorded temperature-mismatch event payload.
- `reference_label`: `indoor_cold`, `indoor_warm`,
  `no_stable_indoor_bias`, or `unknown`.
- `reference_source`: only explicit user confirmation and longitudinal user
  confirmation count as gold labels. Annotator-only labels are reported but
  excluded from headline metrics. Missing confirmation is `unknown`, never
  inferred as "no stable bias".

A case must not contain free text, names, emails, location, exact calendar
timestamps, outfit/item IDs, image URLs, prompts, or signed URLs. Pydantic
validation rejects unknown fields and non-HMAC subject/recommendation keys.

## Secure preparation requirements

Prepare the file inside an access-controlled environment:

1. Use a read-only database role and an opt-in research cohort. Do not export
   production rows for users who have not consented to this evaluation.
2. Candidate evidence is the existing `outfit_feedback` event stream
   (`liked` / `disliked` / `neutral` with `too_cold` or `too_warm`) and
   the existing `temperature_mismatch_reported` events.
3. Join `recommendation_events.recommendation_id` to
   `daily_recommendations`. For older feedback events without a copied
   temperature, recover it only from that recommendation's stored
   `context_json.weather.temperature_c`. New feedback events copy the
   recommendation-time temperature into event metadata after Backend PR #246.
4. Read `commute_exposure` from the recommendation's decision trace
   (`recommendation_traces.payload.context.commute_exposure`). Do not substitute
   the current `user_settings.commute_exposure` for a historical value.
5. Apply `users.memory_cleared_at`: events before the reset watermark must not
   be exported. Exclude deleted/purged accounts and events whose
   `recommendation_id` is null; those events cannot prove independent
   recommendation attribution.
6. Use a cohort-specific secret key to create domain-separated HMACs, e.g.
   `HMAC(key, "subject:" + user_id)` and
   `HMAC(key, "recommendation:" + recommendation_id)`. Keep the key outside
   the repository and outside the exported file.
7. Convert timestamps to `occurred_at_offset_seconds` relative to one anchor
   recommendation per subject. Do not retain the original date, time, timezone,
   or location. If multiple events share an offset, set `event_order=0` for
   the newest and increment for older events.
8. Attach a reference label only from a separate, explicit user confirmation
   or longitudinal follow-up collected with research consent. Do not use the
   same temperature-mismatch events as their own ground truth.

The historical decision trace is important: the backend already stores
normalized context, weather, commute exposure, and replay inputs without raw
prompts or image URLs. The export should take only the few allow-listed fields
needed here, not copy the full trace or wardrobe snapshot.

## Sampling and interpretation

- Use one anchor case per subject to avoid counting repeated recommendations
  from the same person as independent samples.
- Include both inferred and non-inferred cases; sampling only positive cases
  would make precision and coverage uninterpretable.
- Report class counts and Wilson intervals. If a class is sparse, mark its
  result exploratory rather than claiming a stable accuracy estimate.
- Stratify by `less_outdoor`, `more_outdoor`, unset exposure, season, and
  cold/warm direction. Do not merge strata just to improve headline metrics.
- `no_stable_indoor_bias` requires explicit confirmation. No feedback is not
  evidence of no indoor tendency.
- Do not enable the production flag from this report alone. Product acceptance
  thresholds and minimum cohort coverage must be agreed before a rollout gate
  exists.

No real or synthetic user dataset is committed with this evaluator. Unit tests
use synthetic cases only to validate the evaluation code.
