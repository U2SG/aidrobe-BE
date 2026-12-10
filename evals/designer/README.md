# Designer task-plan evaluation

This evaluation gates the deterministic scope planner and its verification contract. It uses synthetic wardrobe data, a fixed execution-policy snapshot and no database, network, or LLM calls.

## Offline regression gate

Run:

```bash
make designer-eval
```

The versioned corpus is scenarios.v1.json; schema.v1.json is generated from strict Pydantic models and checked for drift on every run. The runner writes:

- evals/reports/designer-task-plan-eval.json — machine-readable scenario results and invariant checks.
- evals/reports/designer-task-plan-eval.md — reviewable coverage and pass/fail summary.

Exit code 0 means all declared expectations and safety invariants pass. Exit code 1 means a regression; exit code 2 means the corpus, schema or report input is malformed.

The current matrix covers local and multi-slot edits, positive/negative preservation, additive refinement, duplicate-slot rejection, full redesign, locked and excluded items, broad style refinement, next-outfit language, accessories, dress/separates transitions, clarification/no-op turns, weather/occasion context, English and Chinese phrasing, model scope escalation and provider-budget snapshot pinning.

The matrix tests the planner contract, not model prose quality. Weather and wearability enforcement remain separately covered by API/service tests. Tool-budget exhaustion and interruption/recovery are gated by the existing budget unit tests and PostgreSQL Durable recovery/continuity tests.

## Opt-in live provider comparison

Normal CI never calls paid providers. The real-provider acceptance suite is explicitly opt-in:

```bash
AIDROBE_LIVE_PROVIDER_ACCEPTANCE=1 AIDROBE_DESIGNER_LIVE_EVAL_JSONL=/tmp/designer-live.jsonl .venv/bin/pytest -q -s tests/durable/test_live_provider_acceptance.py
```

The test requires the explicitly provisioned provider keys and uses a fresh synthetic wardrobe. It emits JSONL records for verified Designer continuity, stored-response recovery and `designer-tool-round-crash-recovery`, including provider/model, latency, request count, input/output/total tokens, unwanted slot changes and recovery correctness.

The tool-round recovery scenario injects a worker interruption after the first tool receipt has been durably checkpointed. It verifies recovery of the same Run for both Qwen and OpenAI, replay of the declared replay-safe setup tool, preservation of the pinned provider/model and task plan, completion of the tool-round journal, and exactly one committed AskSession. This remains opt-in; normal CI never calls a paid provider.

Aggregate the records:

```bash
.venv/bin/python -m evals.designer.provider_report --input /tmp/designer-live.jsonl --qwen-model "$QWEN_MODEL" --qwen-input-usd-per-million "$QWEN_INPUT_USD_PER_MILLION" --qwen-output-usd-per-million "$QWEN_OUTPUT_USD_PER_MILLION" --openai-model "$OPENAI_MODEL" --openai-input-usd-per-million "$OPENAI_INPUT_USD_PER_MILLION" --openai-output-usd-per-million "$OPENAI_OUTPUT_USD_PER_MILLION"
```

Supply the exact model ID and current, independently verified per-million-token prices for each provider. The model ID must exactly match every record being priced; mixed-model pricing is rejected rather than averaged. If prices are omitted, or any round has incomplete input/output usage, estimated cost remains null rather than being guessed. Unmeasured quality fields remain null and slot-change/missing-item metrics include measured-record denominators. The resulting JSON and Markdown reports include verified completion, unwanted changes, missing expected items, recovery correctness, measured budget-exhaustion observations, scenario-separated median/p95 latency, request count, token totals and estimated cost.

The report's cost is an estimate from the supplied rates, not a provider invoice. Never commit API keys or live user wardrobe data into the corpus or report artifacts.
