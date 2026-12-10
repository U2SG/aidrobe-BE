"""Explicitly opt-in, paid-provider acceptance on a fresh testcontainer.

Normal CI never calls a real provider. An approved live CI job must inject its
own provider credentials and set AIDROBE_LIVE_PROVIDER_ACCEPTANCE=1.
"""

import os
from time import monotonic
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from temporalio.testing import ActivityEnvironment

from app.application.ask.design_types import StylingConstraints
from app.application.durable.plugin import AidrobePlugin
from app.application.durable.runtime import RunRef
from app.application.ports.llm import LlmAnswer
from app.bootstrap.container import llm_service
from app.config.settings import get_settings
from app.infrastructure.durable.control import admit
from app.infrastructure.durable.runtime_activities import RuntimeActivities
from app.infrastructure.llm import openai_llm, qwen_llm
from app.infrastructure.llm.openai_llm import OpenAiLlm
from app.infrastructure.persistence.models.ask_conversation import AskConversation
from app.infrastructure.persistence.models.user import User, UserSettings
from app.infrastructure.persistence.models.wardrobe import WardrobeItem
from evals.designer.live import emit_live_eval_record, token_breakdown

pytestmark = pytest.mark.skipif(
    os.getenv("AIDROBE_LIVE_PROVIDER_ACCEPTANCE") != "1",
    reason="paid provider acceptance is explicitly opt-in",
)


def _configure(monkeypatch: pytest.MonkeyPatch, provider: str, *, tools: bool) -> None:
    settings = get_settings()
    assert provider in {"openai", "qwen"}
    key_name = "OPENAI_API_KEY" if provider == "openai" else "QWEN_API_KEY"
    key = os.environ.get(key_name)
    if not key:
        pytest.fail(f"Live CI must explicitly provision {key_name}; no .env fallback")
    monkeypatch.setattr(settings, key_name, key)
    for name, value in {
        "LLM_PROVIDER": provider,
        "ENABLE_ASK_AIDROBE": True,
        "ENABLE_ASK_TOOLS": tools,
        "ENABLE_ASK_STRUCTURED_OUTPUT": True,
        "ENABLE_ASK_CONVERSATIONS": True,
        "ENABLE_DESIGNER_SESSIONS": True,
        "ENABLE_PREFERENCE_MEMORY": False,
        "DURABLE_CANONICAL_ANSWER_STREAM_ENABLED": True,
        "LLM_ASK_TIMEOUT_SECONDS": 60.0,
        "ASK_TOOL_TOTAL_TIMEOUT_SECONDS": 60.0,
        "ASK_TOOL_MAX_ROUNDS": 5,
    }.items():
        monkeypatch.setattr(settings, name, value)


async def _admit_live(
    factory: async_sessionmaker[AsyncSession], owner: UUID, thread: str,
    question: str, conditions: list[dict[str, Any]],
) -> RunRef:
    run = str(uuid4())
    async with factory.begin() as session:
        await admit(session, owner, thread, {
            "threadId": thread, "runId": run,
            "messages": [{"id": str(uuid4()), "role": "user", "content": question}],
            "tools": [],
        }, conditions, str(uuid4()), register_thread=True)
        workflow = await session.scalar(text("""
            SELECT workflow_id FROM agent_runs
            WHERE tenant_id=:tenant AND thread_id=:thread AND run_id=:run
        """), {"tenant": owner, "thread": thread, "run": run})
    assert isinstance(workflow, str)
    return RunRef(str(owner), thread, run, workflow, 0)


async def test_live_openai_plain_chinese_recovers_actual_stored_response(
    postgres_url: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure(monkeypatch, "openai", tools=False)

    class LoseAcknowledgement(OpenAiLlm):
        calls = 0

        async def ask(self, system_prompt: str, question: str, *, json_mode: bool = False) -> LlmAnswer:
            self.calls += 1
            answer = await super().ask(system_prompt, question, json_mode=json_mode)
            assert answer.text and answer.tokens_used > 0
            raise RuntimeError("live injected loss after provider receipt")

    provider = LoseAcknowledgement(get_settings())
    engine = create_async_engine(postgres_url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    runtime = RuntimeActivities(factory, AidrobePlugin(lambda: provider, lambda: None))
    env = ActivityEnvironment()
    owner = uuid4()
    try:
        async with factory.begin() as session:
            session.add(User(id=owner))
            await session.flush()
            session.add(UserSettings(user_id=owner, timezone="Asia/Shanghai", locale="zh-CN"))
        ref = await _admit_live(factory, owner, str(uuid4()), "衣橱换季整理的第一步是什么？", [])
        assert await env.run(runtime.prepare, ref) == "ready"
        with pytest.raises(RuntimeError, match="live injected loss"):
            await env.run(runtime.decide, ref)
        async with runtime.transaction(ref) as session:
            before = (await session.execute(text("""
                SELECT response_id,response_model,stored,status,tokens_used,prompt_tokens,completion_tokens
                FROM agent_provider_requests WHERE tenant_id=:owner AND run_id=:run
            """), {"owner": owner, "run": ref.run_id})).mappings().one()
            assert before["stored"] is True and before["status"] == "response_received"
            assert before["response_id"] and before["response_model"] and before["tokens_used"] > 0
            assert await session.scalar(text("""
                SELECT count(*) FROM ask_sessions WHERE user_id=:owner
            """), {"owner": owner}) == 0

        # No mocked retrieve_response: retry performs the actual provider GET.
        started = monotonic()
        assert await env.run(runtime.decide, ref) == "committed"
        retrieval_ms = round((monotonic() - started) * 1000)
        assert await env.run(runtime.decide, ref) == "committed"
        assert provider.calls == 1
        assert await env.run(runtime.narrate, ref) == "committed"
        assert await env.run(runtime.settle, ref, "committed") == "completed"
        async with runtime.transaction(ref) as session:
            after = (await session.execute(text("""
                SELECT response_id,response_model,stored,status,tokens_used,retrieved_at,
                       prompt_tokens,completion_tokens
                FROM agent_provider_requests WHERE tenant_id=:owner AND run_id=:run
            """), {"owner": owner, "run": ref.run_id})).mappings().one()
            assert after["response_id"] == before["response_id"]
            assert after["response_model"] == before["response_model"]
            assert after["status"] == "consumed" and after["retrieved_at"] is not None
            assert after["tokens_used"] == before["tokens_used"]
            assert await session.scalar(text("""
                SELECT count(*) FROM ask_sessions WHERE user_id=:owner
            """), {"owner": owner}) == 1
        emit_live_eval_record({
            "scenario": "stored-response-crash-recovery",
            "provider": "openai",
            "model": after["response_model"],
            "duration_ms": retrieval_ms,
            "provider_requests": 1,
            "total_tokens": int(after["tokens_used"]),
            "input_tokens": after["prompt_tokens"],
            "output_tokens": after["completion_tokens"],
            "recovery_correct": (
                after["status"] == "consumed"
                and after["response_id"] == before["response_id"]
                and provider.calls == 1
            ),
        })
    finally:
        await engine.dispose()


@pytest.mark.parametrize("provider", ["qwen", "openai"])
async def test_live_designer_provider_comparison(
    postgres_url: str, monkeypatch: pytest.MonkeyPatch, provider: str,
) -> None:
    _configure(monkeypatch, provider, tools=True)
    engine = create_async_engine(postgres_url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    runtime = RuntimeActivities(factory, AidrobePlugin(llm_service, lambda: None))
    env = ActivityEnvironment()
    owner, conversation, top, jeans, shoes = (uuid4() for _ in range(5))
    thread = str(uuid4())
    ids = [top, jeans, shoes]
    provider_logger = openai_llm.logger if provider == "openai" else qwen_llm.logger
    original_info = provider_logger.info
    rounds: list[dict[str, Any]] = []

    def collect_usage(event: str, **fields: Any) -> None:
        if event == "ask.tool_loop.round":
            rounds.append(fields)
        original_info(event, **fields)

    monkeypatch.setattr(provider_logger, "info", collect_usage)
    try:
        async with factory.begin() as session:
            session.add(User(id=owner))
            await session.flush()
            session.add(UserSettings(user_id=owner, timezone="Asia/Shanghai", locale="zh-CN"))
            for item_id, title, category, color, formality in [
                (top, "白色棉质上衣", "top", "white", 30),
                (jeans, "蓝色直筒牛仔裤", "bottom", "blue", 30),
                (shoes, "白色运动鞋", "shoes", "white", 10),
            ]:
                session.add(WardrobeItem(
                    id=item_id, user_id=owner, title=title, category=category, color_main=color,
                    status="wearable", fit_status="unknown", season_tags={"tags": ["all_season"]},
                    formality_score=formality,
                ))
            session.add(AskConversation(
                id=conversation, user_id=owner, title="Synthetic design acceptance", styling_revision=1,
                design_constraints=StylingConstraints(
                    locked_item_ids=[top], goal="简洁通勤", scene="commute",
                ).model_dump(mode="json"),
            ))

        prompts = [
            "保留已锁定的白色上衣，选蓝色牛仔裤和白色运动鞋搭配，设计一套日常通勤穿搭。",
            "三件衣物都保持不变，继续优化这套的舒适度，保留同一套完整搭配。",
        ]
        for revision, question in enumerate(prompts, 1):
            ref = await _admit_live(factory, owner, thread, question, [{
                "aggregate_type": "ask_conversation", "aggregate_id": str(conversation),
                "expected_revision": revision,
            }])
            rounds.clear()
            started = monotonic()
            assert await env.run(runtime.prepare, ref) == "ready"
            assert await env.run(runtime.decide, ref) == "committed"
            assert await env.run(runtime.narrate, ref) == "committed"
            assert await env.run(runtime.settle, ref, "committed") == "completed"
            duration_ms = round((monotonic() - started) * 1000)

            async with runtime.transaction(ref) as session:
                row = (await session.execute(text("""
                    SELECT s.item_refs,s.context FROM ask_sessions s
                    JOIN ask_messages m ON m.ask_session_id=s.id AND m.role='assistant'
                    WHERE m.conversation_id=:conversation ORDER BY s.created_at DESC LIMIT 1
                """), {"conversation": conversation})).mappings().one()
                usage = (await session.execute(text("""
                    SELECT count(*) AS rounds,coalesce(sum(tokens_used),0) AS tokens,
                           array_agg(DISTINCT coalesce(response_model,model)) AS models
                    FROM agent_provider_requests WHERE tenant_id=:owner AND run_id=:run
                """), {"owner": owner, "run": ref.run_id})).mappings().one()
                actual_revision = await session.scalar(text("""
                    SELECT styling_revision FROM ask_conversations WHERE id=:conversation
                """), {"conversation": conversation})
            expected_items = {str(item_id) for item_id in ids}
            actual_items = set(row["item_refs"])
            verified = actual_items == expected_items
            input_tokens, output_tokens = token_breakdown(rounds)
            model_ids = list(usage["models"] or [])
            assert len(model_ids) == 1, f"one live run unexpectedly used multiple provider models: {model_ids}"
            emit_live_eval_record({
                "scenario": "designer-locked-outfit-continuity",
                "provider": provider,
                "model": str(model_ids[0]),
                "duration_ms": duration_ms,
                "provider_requests": int(usage["rounds"]),
                "total_tokens": int(usage["tokens"]),
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "verified": verified,
                "unwanted_slot_changes": len(actual_items - expected_items),
                "missing_expected_items": len(expected_items - actual_items),
            })
            assert verified
            brief = row["context"]["design_brief"]
            assert str(top) in brief["constraints"]["locked_item_ids"]
            assert brief["needs_outfit_update"] is False and actual_revision == revision + 1
            assert usage["rounds"] > 0 and usage["tokens"] > 0
            assert sum(int(entry.get("total_tokens", 0)) for entry in rounds) == usage["tokens"]
        async with runtime.transaction(ref) as session:
            assert await session.scalar(text("""
                SELECT count(*) FROM agent_thread_domains WHERE conversation_id=:conversation
            """), {"conversation": conversation}) == 1
            assert await session.scalar(text("""
                SELECT count(*) FROM ask_messages WHERE conversation_id=:conversation
            """), {"conversation": conversation}) == 4
    finally:
        await engine.dispose()
