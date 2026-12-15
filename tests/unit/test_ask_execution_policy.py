"""Deterministic provider routing and execution-policy snapshots."""

from app.application.durable.execution_policy import (
    ask_complexity_score,
    choose_ask_execution_policy,
    execution_policy_from_payload,
)
from app.application.ports.llm_context import (
    NARRATIVE_EXECUTION_POLICY_VERSION,
    AskExecutionPolicy,
    ask_execution_policy,
)
from app.config.settings import Settings


def test_static_routing_preserves_configured_provider() -> None:
    settings = Settings(
        LLM_PROVIDER="qwen", LLM_ROUTING_MODE="static",
        QWEN_API_KEY="qwen-test", OPENAI_API_KEY="openai-test",
    )
    question = "明天去婚礼旅行，保留这件外套，同时兼顾正式和舒适。"
    policy = choose_ask_execution_policy(question, [], settings)
    assert policy is not None
    assert policy.provider == "qwen"
    assert policy.route_reason == "static_provider"


def test_quality_first_routes_only_complex_work_to_openai() -> None:
    settings = Settings(
        LLM_PROVIDER="qwen", LLM_ROUTING_MODE="quality_first",
        LLM_ROUTING_COMPLEXITY_THRESHOLD=3,
        QWEN_API_KEY="qwen-test", OPENAI_API_KEY="openai-test",
    )
    simple = choose_ask_execution_policy("只换鞋，其他保持。", [], settings)
    complex_question = "明天去婚礼旅行，保留锁定上衣，兼顾天气、正式程度和舒适度，并根据上次穿着反馈调整整套搭配。"
    complex_policy = choose_ask_execution_policy(complex_question, [
        {"aggregate_type": "ask_conversation", "aggregate_id": "conversation-1", "expected_revision": 1},
    ], settings)
    assert simple is not None and simple.provider == "qwen"
    assert complex_policy is not None and complex_policy.provider == "openai"
    assert complex_policy.complexity_score >= settings.LLM_ROUTING_COMPLEXITY_THRESHOLD
    assert complex_policy.route_reason == "complex_task_quality_route"


def test_cost_first_prefers_qwen_even_for_complex_work() -> None:
    settings = Settings(
        LLM_PROVIDER="openai", LLM_ROUTING_MODE="cost_first",
        QWEN_API_KEY="qwen-test", OPENAI_API_KEY="openai-test",
    )
    policy = choose_ask_execution_policy("明天旅行，正式场合，保留单品并兼顾天气。", [], settings)
    assert policy is not None and policy.provider == "qwen"
    assert policy.route_reason == "lowest_cost_available"


def test_dynamic_mode_uses_available_alternate_but_static_fails_closed() -> None:
    dynamic = Settings(
        LLM_PROVIDER="qwen", LLM_ROUTING_MODE="quality_first",
        QWEN_API_KEY=None, OPENAI_API_KEY="openai-test",
    )
    static = Settings(
        LLM_PROVIDER="qwen", LLM_ROUTING_MODE="static",
        QWEN_API_KEY=None, OPENAI_API_KEY="openai-test",
    )
    question = "明天旅行参加婚礼，需要保留锁定单品并同时兼顾天气和正式程度。"
    selected = choose_ask_execution_policy(question, [], dynamic)
    assert selected is not None and selected.provider == "openai"
    assert choose_ask_execution_policy(question, [], static) is None


def test_policy_snapshot_round_trips_without_changing_route_or_budget() -> None:
    settings = Settings(
        LLM_PROVIDER="qwen", LLM_ROUTING_MODE="quality_first",
        QWEN_API_KEY="qwen-test", OPENAI_API_KEY="openai-test",
    )
    policy = choose_ask_execution_policy(
        "明天旅行参加婚礼，保留单品并兼顾天气、正式程度和舒适度。", [], settings,
    )
    assert policy is not None
    restored = execution_policy_from_payload(policy.to_payload())
    assert restored == policy
    assert restored is not None
    assert restored.max_total_tokens == 16_000
    assert restored.max_rounds == 5


def test_complexity_score_is_bounded_and_local_edits_are_simple() -> None:
    simple = ask_complexity_score("只换鞋，其他保持。", [])
    complex_score = ask_complexity_score(
        "明天旅行参加婚礼，保留锁定上衣，同时兼顾天气和舒适度，根据之前穿着反馈重新设计整套搭配。",
        [{"aggregate_type": "ask_conversation"}],
    )
    assert 0 <= simple <= 8
    assert 0 <= complex_score <= 8
    assert complex_score > simple


def test_llm_factory_uses_the_pinned_provider_and_model(monkeypatch) -> None:
    from app.bootstrap import container
    from app.infrastructure.llm.openai_llm import OpenAiLlm

    settings = Settings(
        LLM_PROVIDER="qwen", QWEN_API_KEY="qwen-test", OPENAI_API_KEY="openai-test",
        OPENAI_LLM_MODEL="gpt-5.2", QWEN_LLM_MODEL="qwen3.8-flash",
    )
    monkeypatch.setattr(container, "get_settings", lambda: settings)
    policy = AskExecutionPolicy(
        provider="openai", model="gpt-5.2", route_mode="quality_first",
        route_reason="complex_task_quality_route", complexity_score=5,
        max_rounds=5, max_total_tokens=16_000,
        max_output_tokens_per_round=2_048, timeout_seconds=30,
    )
    with ask_execution_policy(policy):
        selected = container.llm_service()
    assert isinstance(selected, OpenAiLlm)
    assert selected.model == "gpt-5.2"
    assert settings.LLM_PROVIDER == "qwen"

def test_unlimited_dev_has_quality_headroom_and_preserves_pinned_budget() -> None:
    settings = Settings(
        APP_ENV="dev", LLM_ASK_UNLIMITED_DEV=True, LLM_PROVIDER="qwen",
        QWEN_API_KEY="fixture",
    )
    simple = choose_ask_execution_policy("你好", [], settings)
    complex_ = choose_ask_execution_policy(
        "明天旅行参加婚礼，保留锁定上衣，兼顾天气、正式程度和舒适度，根据穿着反馈重新设计整套搭配。",
        [{"aggregate_type": "ask_conversation"}], settings,
    )
    assert simple is not None and complex_ is not None
    assert simple.policy_version == NARRATIVE_EXECUTION_POLICY_VERSION
    assert simple.max_total_tokens == 32_000 < complex_.max_total_tokens <= 64_000
    assert simple.max_rounds == 8 and simple.max_output_tokens_per_round == 4096
    assert simple.timeout_seconds >= 90
    assert execution_policy_from_payload(complex_.to_payload()) == complex_


def test_guarded_budget_stays_configured_and_explicit_overrides_are_respected() -> None:
    settings = Settings(
        APP_ENV="test", LLM_ASK_UNLIMITED_DEV=True, LLM_PROVIDER="qwen",
        QWEN_API_KEY="fixture", ASK_TOOL_MAX_TOTAL_TOKENS=16000,
    )
    guarded = choose_ask_execution_policy("你好", [], settings)
    assert guarded is not None
    assert (guarded.max_total_tokens, guarded.max_rounds) == (16000, 5)
    settings.ASK_DURABLE_MAX_TOTAL_TOKENS = 24000
    settings.ASK_DURABLE_MAX_ROUNDS = 7
    settings.ASK_DURABLE_MAX_OUTPUT_TOKENS_PER_ROUND = 3072
    overridden = choose_ask_execution_policy("你好", [], settings)
    assert overridden is not None
    assert (overridden.max_total_tokens, overridden.max_rounds, overridden.max_output_tokens_per_round) == (
        24000, 7, 3072,
    )
