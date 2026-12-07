# Durable Ask P1: request-scoped tools and cost observability

Baseline: backend PR #234, 4d434dc. This is a stacked validation branch, not a
replacement for the previously CI-green baseline.

## Observed problem

The isolated live iOS acceptance requested exactly one wardrobe top, with real
weather and no complete outfit. The worker returned get_weather and
search_wardrobe once each, but attempted validate_outfit twice and received
policy errors. Five provider rounds were observed. A single item cannot satisfy
the full-outfit input schema; the general what-to-wear instruction also conflicted
with the explicit item-only request.

## Implementation

- A narrow deterministic gate recognizes explicit one-piece limits in Chinese
  and English. Ambiguous, conditional, negated or mixed requests retain the
  standard tool set. Existing design sessions retain setup and outfit verification.
- The one-piece lane advertises only weather and wardrobe search, selects a
  matching response contract and accepts exactly one currently wearable,
  owner-scoped reference or a general answer with no references.
- Full-outfit releases still require matching verification. No permission,
  weather, quota, cost accounting or domain-commit checks are removed.
- The provider loop rejects calls to tools not advertised for the current round,
  and repeated unavailable-only rounds in a read-only lane shorten the remaining
  loop. Existing setup/verification and bounded repair remain intact.
- Policy errors return stable safe codes. Logs include provider-reported total
  tokens and unavailable-tool counts without query text or provider payload.

## Acceptance

- New request-scope unit tests, tool-loop regressions, service-level weather /
  ownership / design checks and public Ask route regression tests.
- Scripted provider fixture compares five rounds with three rounds for the
  identical final answer and evidence. Mock usage (580 vs 360) is **not**
  measured model spend; it only checks summing and removed mock rounds.
- Run lint, mypy and all backend tests through GitHub CI per AGENTS.md.
- Real same-fixture A/B must report actual provider tokens, number of provider
  rounds, tool calls/errors, evidence quality and the iOS milestone metrics.
  The existing isolated account exhausted its 50,000-token daily guard in the
  previous stage. Do not reset the guard or change its allowance for this test.
- No migration, protocol change, production deployment, Web or MCP work.
