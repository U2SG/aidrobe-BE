# Canonical Ask Live Acceptance — 2026-12-07

## Environment boundary

- Compose project: `aidrobe-durable-v21`
- Database: `aidrobe_durable_v21`
- Alembic revision: `0068_durable_tool_calls`
- API: `127.0.0.1:18081`
- Provider path: Qwen + QWeather
- `DURABLE_CANONICAL_ANSWER_STREAM_ENABLED=true` was injected only into the isolated API and Durable Worker through a temporary Compose override.
- API and Worker bind-mounted the current backend `app/` and `contracts/` directories read-only.
- No production database, production service, production credential, or production deployment was used.

The reader capability was first checked with the writer flag off, then the writer flag was enabled only in this isolated project. Both `aidrobe.canonical_answer_reader/1` and `aidrobe.canonical_answer_stream/1` were advertised.

## Live Ask result

A new synthetic user was created with one synthetic wardrobe item. One real Ask was submitted; no additional Ask was made during the subsequent iOS UI restoration test.

| Check | Result |
|---|---|
| Create Thread | HTTP 201 |
| Accept Run | HTTP 202 |
| SSE endpoint | HTTP 200 |
| GET Ask Conversation | HTTP 200 |
| Run | `completed / committed` |
| `aidrobe.ask` effect | `completed / confirmed` |
| Qwen usage | 13,380 tokens; one succeeded `llm_ask` job |
| Additional Ask after iOS restore | 0 |

Redacted identifiers:

- User: `231f0d19…`
- Thread: `01a24fda…`
- Run: `569e9f95…`
- Conversation: `53cf4da7…`
- Garment: `908e0990…`

## Event delivery and answer integrity

SSE returned HTTP 200 and the complete 11-event sequence:

| Seq | Event |
|---:|---|
| 1 | `RUN_STARTED` |
| 2 | `ACTIVITY_SNAPSHOT` |
| 3 | `SUBAGENT_STARTED` |
| 4 | `ACTIVITY_SNAPSHOT` |
| 5 | `STATE_SNAPSHOT` |
| 6 | `TEXT_MESSAGE_START` |
| 7 | `TEXT_MESSAGE_CONTENT` |
| 8 | `TEXT_MESSAGE_END` |
| 9 | `SUBAGENT_FINISHED` |
| 10 | `ACTIVITY_SNAPSHOT` |
| 11 | `RUN_FINISHED` |

The canonical text was 93 characters. The streamed body and the subsequent Ask Conversation GET were byte-for-byte identical after UTF-8 encoding.

SHA-256 (both values):

`9b936a0799e6a10b892c093f10c2dc31df8af5897d192ca9fbb22a695926d1ad`

## Structured hydration

The Ask Conversation GET returned:

- One weather context: 2026-12-07, 深圳, `daily_forecast`, 28°C, 小雨, rain probability 0.8.
- One item reference: the synthetic white cotton shirt, category `top`.
- One item-reference snapshot, with no image URL (expected for this synthetic garment).
- No trip intent.

The persisted tool trace records `get_weather:success` and `search_wardrobe:success` three times. One intermediate wardrobe search returned zero results before a later search found the single item; this is a prompt/tool-efficiency opportunity, not a correctness failure.

## Recovery observation

A previously running isolated Run had committed its Ask decision and started the narrative, but the old Worker process still had the pre-fix module loaded and retried a `NameError: SPAN_CHARS is not defined`. Restarting only the isolated API and Durable Worker loaded the already-committed source and allowed Temporal to recover the saved Run. The final acceptance Run above completed cleanly. No database reset, volume deletion, or repeated provider call was performed during recovery.

The first attempt using the earlier synthetic account was rejected by the daily token guard before the provider call because that account had already exceeded its 50,000-token daily limit. The final test used a fresh synthetic account.

## CI and PR status — latest verified commit

Backend branch head: 3b724df84f303b297def3e9449eadea5b61ad8e8.

- Backend CI: passed — https://github.com/U2SG/aidrobe-BE/actions/runs/47817797511.
  - Testcontainers suite: **2,465 passed, 11 skipped**, 37 warnings, 6m16s.
  - Import pipeline regressions: **393 passed**, 19 warnings, 1m03s.
  - Ruff + Mypy, OpenAPI contract, Alembic round-trip, Recommendation Eval: all passed.
- Durable Recovery: passed — https://github.com/U2SG/aidrobe-BE/actions/runs/47817797280.
- Durable native wire contracts: passed — https://github.com/U2SG/aidrobe-BE/actions/runs/47817797204. TypeScript, Swift, Kotlin and Python all decoded and round-tripped the same 98 frozen binary fixtures.
- iOS CI at commit 5c91c53e56f33cb6ae3a43ee75e865236cb817a5: passed — https://github.com/U2SG/aidrobe-iOS/actions/runs/47805140015.
- iOS live Simulator acceptance: passed; see the iOS repository's docs/integration/ios-canonical-live-20261207/README.md.

- Backend PR: https://github.com/U2SG/aidrobe-BE/pull/234 (Draft; mergeable).
- iOS PR: https://github.com/U2SG/aidrobe-iOS/pull/48 (Draft; mergeable).

Both PRs remain Draft. No merge to main and no production deployment were performed.

## Explicit production boundary

The live Ask acceptance proves the isolated Qwen + QWeather path and native iOS restoration for one synthetic conversation. It does not enable production deployment. The production try-on provider remains unselected and deliberately returns unavailable in APP_ENV=prod; no real try-on supplier, callback signature or production billing receipt has been accepted or tested.
