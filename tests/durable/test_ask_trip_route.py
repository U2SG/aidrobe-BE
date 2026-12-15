"""Actual natural-language travel request and follow-up through Durable Ask."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from temporalio.testing import ActivityEnvironment

from app.application.durable.execution_policy import choose_ask_execution_policy
from app.application.durable.plugin import AidrobePlugin
from app.application.durable.runtime import RunRef
from app.application.ports.llm_context import SELF_CORRECTION_POLICY_VERSION
from app.common.season import current_season
from app.config.settings import get_settings
from app.infrastructure.durable.control import admit
from app.infrastructure.durable.runtime_activities import RuntimeActivities
from app.infrastructure.persistence.models.ask_conversation import AskConversation, AskMessage
from app.infrastructure.persistence.models.ask_session import AskSession
from app.infrastructure.persistence.models.user import User, UserSettings
from app.infrastructure.persistence.models.wardrobe import WardrobeItem

QUESTION = "我打算下周去苏州玩一圈，去5天吧，帮我打包一份衣物"


@pytest.fixture(autouse=True)
def legacy_pinned_trip_policy(monkeypatch):
    """Old runs must replay without a model charge. V20 is covered in test_unified_ask."""
    def pinned(*args, **kwargs):
        original = choose_ask_execution_policy(*args, **kwargs)
        assert original is not None
        return replace(original, policy_version=SELF_CORRECTION_POLICY_VERSION)

    monkeypatch.setattr("app.infrastructure.durable.runtime_effects.choose_ask_execution_policy", pinned)


class NoModel:
    async def ask(self, *args, **kwargs):
        raise AssertionError("Explicit trip must not pay a single-outfit provider")

    async def ask_with_tools(self, *args, **kwargs):
        raise AssertionError("Explicit trip must not enter the outfit tool loop")


@pytest.mark.parametrize("continue_failed_history", [False, True])
async def test_trip_draft_and_short_followup_never_enter_single_outfit_loop(
    postgres_url, monkeypatch, continue_failed_history,
):
    settings = get_settings()
    for key, value in {
        "ENABLE_ASK_AIDROBE": True, "ENABLE_ASK_TOOLS": True, "ENABLE_ASK_CONVERSATIONS": True,
        "ENABLE_DESIGNER_SESSIONS": True, "ENABLE_ASK_STRUCTURED_OUTPUT": True, "ENABLE_COST_GUARD": False,
        "ENABLE_PREFERENCE_MEMORY": False, "ENABLE_PACKING_LIST": True, "ENABLE_PACKING_PLANNER": True,
        "LLM_PROVIDER": "qwen", "QWEN_API_KEY": "fixture", "DURABLE_CANONICAL_ANSWER_STREAM_ENABLED": True,
    }.items():
        monkeypatch.setattr(settings, key, value)
    owner, conv, thread = uuid4(), uuid4(), str(uuid4())
    now = datetime.now(UTC)
    day = now.date()
    target = day + timedelta(days=7 - day.weekday())
    seasons = {current_season(target + timedelta(days=offset)) for offset in range(5)}
    wrong_season = next(s for s in ("spring", "summer", "autumn", "winter") if s not in seasons)
    engine = create_async_engine(postgres_url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    runtime = RuntimeActivities(factory, AidrobePlugin(NoModel, lambda: None))
    env = ActivityEnvironment()
    try:
        async with factory.begin() as db:
            db.add(User(id=owner))
            await db.flush()
            db.add(UserSettings(user_id=owner, locale="zh-CN", timezone="UTC"))
            db.add(AskConversation(id=conv, user_id=owner, styling_revision=0,
                                   message_count=4 if continue_failed_history else 0))
            for slot, color, season in (
                ("top", "white", "all_season"), ("top", "blue", "all_season"),
                ("bottom", "black", "all_season"), ("bottom", "gray", "all_season"),
                ("outerwear", "navy", "all_season"), ("shoes", "black", wrong_season),
            ):
                db.add(WardrobeItem(
                    id=uuid4(), user_id=owner, title=f"{color} {slot}", category=slot, color_main=color,
                    status="wearable", fit_status="unknown", season_tags={"tags": [season]},
                ))
            await db.flush()
            if continue_failed_history:
                for index, question in enumerate((QUESTION, "就是旅游啊")):
                    stamp = now - timedelta(minutes=2-index)
                    turn = AskSession(user_id=owner, question=question, answer="没能核实",
                                      context={"failure_reason": "budget_exhausted"}, item_refs=[], tokens_used=16000)
                    db.add(turn)
                    await db.flush()
                    for role, content in (("user", question), ("assistant", "没能核实")):
                        db.add(AskMessage(conversation_id=conv, user_id=owner, ask_session_id=turn.id,
                                          role=role, content=content, created_at=stamp))
        first_id = None
        for question in ("再试一次" if continue_failed_history else QUESTION, "就是旅游啊"):
            run = str(uuid4())
            async with factory.begin() as db:
                await admit(db, owner, thread, {
                    "threadId": thread, "runId": run,
                    "messages": [{"id": "q", "role": "user", "content": question}],
                }, [{"aggregate_type": "ask_conversation", "aggregate_id": str(conv), "expected_revision": 0}],
                    run, register_thread=True)
                workflow = await db.scalar(text("""
                    SELECT workflow_id FROM agent_runs WHERE tenant_id=:owner AND run_id=:run
                """), {"owner": owner, "run": run})
            ref = RunRef(str(owner), thread, run, workflow, 0)
            assert await env.run(runtime.prepare, ref) == "ready"
            assert await env.run(runtime.decide, ref) == "committed"
            assert await env.run(runtime.decide, ref) == "committed"
            assert await env.run(runtime.narrate, ref) == "committed"
            assert await env.run(runtime.settle, ref, "committed") == "completed"
            async with runtime.transaction(ref) as db:
                pack = (await db.execute(text("""
                    SELECT id,days,destination,departure_date,items,plan_json,styling_revision_id
                    FROM packing_lists WHERE user_id=:owner
                """), {"owner": owner})).mappings().one()
                assert (pack["destination"], pack["days"], pack["departure_date"]) == ("苏州", 5, target)
                assert pack["styling_revision_id"] is None
                assert len(pack["plan_json"]["daily_outfits"]) == 5
                assert any(gap["category"] == "shoes" for gap in pack["plan_json"]["missing_items"])
                assert all(row["day"] in range(1, 6) for row in pack["items"])
                assert "未核实天气" in pack["plan_json"]["weather_summary"]
                assert await db.scalar(text("""
                    SELECT count(*) FROM agent_provider_requests WHERE tenant_id=:owner
                """), {"owner": owner}) == 0
                answer = (await db.execute(text("""
                    SELECT answer,tokens_used,context FROM ask_sessions
                    WHERE user_id=:owner ORDER BY created_at DESC LIMIT 1
                """), {"owner": owner})).mappings().one()
                assert answer["tokens_used"] == 0
                assert answer["context"]["answer_feedback_scope"] == "response_quality"
                assert answer["context"]["failure_reason"] is None
                if first_id is None:
                    assert "鞋子" in answer["answer"] and "天气还没查到" in answer["answer"]
                    assert "暂按" in answer["answer"]
                    first_id = pack["id"]
                else:
                    assert pack["id"] == first_id
                assert await db.scalar(text("""
                    SELECT styling_revision FROM ask_conversations WHERE id=:conv
                """), {"conv": conv}) == 0
                assert await db.scalar(text("""
                    SELECT count(*) FROM ask_sessions WHERE user_id=:owner AND tokens_used=0
                """), {"owner": owner}) in (1, 2)
    finally:
        await engine.dispose()


@pytest.mark.parametrize("nearby", [False, True])
@pytest.mark.parametrize("recover_legacy_failure", [False, True])
async def test_conversational_trip_collects_followup_and_reuses_saved_list(
    postgres_url, monkeypatch, recover_legacy_failure, nearby,
):
    settings = get_settings()
    for key, value in {
        "ENABLE_ASK_AIDROBE": True, "ENABLE_ASK_TOOLS": True, "ENABLE_ASK_CONVERSATIONS": True,
        "ENABLE_DESIGNER_SESSIONS": True, "ENABLE_ASK_STRUCTURED_OUTPUT": True, "ENABLE_COST_GUARD": False,
        "ENABLE_PREFERENCE_MEMORY": False, "ENABLE_PACKING_LIST": True, "ENABLE_PACKING_PLANNER": True,
        "LLM_PROVIDER": "qwen", "QWEN_API_KEY": "fixture", "DURABLE_CANONICAL_ANSWER_STREAM_ENABLED": True,
    }.items():
        monkeypatch.setattr(settings, key, value)
    owner, conv, thread = uuid4(), uuid4(), str(uuid4())
    first = "我要出门旅游，帮我打个包吧"
    details = "我想在附近玩两天，打包一套衣服" if nearby else "我要去苏州，3天，后天出发，晚上到"
    now = datetime.now(UTC)
    engine = create_async_engine(postgres_url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    runtime = RuntimeActivities(factory, AidrobePlugin(NoModel, lambda: None))
    env = ActivityEnvironment()
    try:
        async with factory.begin() as db:
            db.add(User(id=owner))
            await db.flush()
            db.add(UserSettings(user_id=owner, locale="zh-CN", timezone="UTC"))
            db.add(AskConversation(id=conv, user_id=owner, styling_revision=0,
                                   message_count=4 if recover_legacy_failure else 0))
            for slot, color in (
                ("top", "white"), ("top", "blue"), ("bottom", "black"),
                ("bottom", "gray"), ("outerwear", "navy"), ("shoes", "black"),
            ):
                db.add(WardrobeItem(
                    id=uuid4(), user_id=owner, title=f"{color} {slot}", category=slot, color_main=color,
                    status="wearable", fit_status="unknown", season_tags={"tags": ["all_season"]},
                ))
            await db.flush()
            if recover_legacy_failure:
                for index, question in enumerate((first, details)):
                    stamp = now - timedelta(seconds=2-index)
                    turn = AskSession(user_id=owner, question=question, answer="没能核实",
                                      context={"failure_reason": "budget_exhausted"}, item_refs=[], tokens_used=1000)
                    db.add(turn)
                    await db.flush()
                    for role, content in (("user", question), ("assistant", "没能核实")):
                        db.add(AskMessage(conversation_id=conv, user_id=owner, ask_session_id=turn.id,
                                          role=role, content=content, created_at=stamp))
        target = (now - timedelta(seconds=1)).date() + timedelta(days=2) if recover_legacy_failure else None
        questions = ("再试一次", "继续") if recover_legacy_failure else (first, details, "再试一次")
        if nearby and not recover_legacy_failure:
            questions = (details, "再试一次")
        first_id = None
        for question in questions:
            run = str(uuid4())
            async with factory.begin() as db:
                await admit(db, owner, thread, {
                    "threadId": thread, "runId": run,
                    "messages": [{"id": "q", "role": "user", "content": question}],
                }, [{"aggregate_type": "ask_conversation", "aggregate_id": str(conv),
                     "expected_revision": 0}], run, register_thread=True)
                admission = (await db.execute(text("""
                    SELECT workflow_id,created_at FROM agent_runs WHERE tenant_id=:owner AND run_id=:run
                """), {"owner": owner, "run": run})).one()
                if question == details:
                    target = admission.created_at.date() + timedelta(days=2)
            ref = RunRef(str(owner), thread, run, admission.workflow_id, 0)
            assert await env.run(runtime.prepare, ref) == "ready"
            assert await env.run(runtime.decide, ref) == "committed"
            assert await env.run(runtime.decide, ref) == "committed"
            assert await env.run(runtime.narrate, ref) == "committed"
            assert await env.run(runtime.settle, ref, "committed") == "completed"
            async with runtime.transaction(ref) as db:
                answer = (await db.execute(text("""
                    SELECT answer,tokens_used,context FROM ask_sessions
                    WHERE user_id=:owner ORDER BY created_at DESC LIMIT 1
                """), {"owner": owner})).mappings().one()
                assert answer["tokens_used"] == 0 and answer["context"]["failure_reason"] is None
                assert answer["context"]["answer_kind"] == "packing"
                packs = (await db.execute(text("""
                    SELECT id,days,destination,departure_date,items,plan_json
                    FROM packing_lists WHERE user_id=:owner
                """), {"owner": owner})).mappings().all()
                if question == first:
                    assert not packs
                    assert all(
                        phrase in answer["answer"] for phrase in ("去哪儿", "去几天", "什么时候出发")
                    )
                    assert answer["context"]["pending_trip"]["destination"] is None
                else:
                    assert len(packs) == 1
                    pack = packs[0]
                    assert pack["items"]
                    if nearby:
                        assert (pack["destination"], pack["days"], pack["departure_date"]) == ("附近", 2, None)
                        a, b = pack["plan_json"]["daily_outfits"]
                        assert set(a["item_ids"]) == set(b["item_ids"])
                        assert answer["context"]["resolved_trip"]["single_outfit"] is True
                    else:
                        assert (pack["destination"], pack["days"], pack["departure_date"]) == ("苏州", 3, target)
                        assert len(pack["plan_json"]["daily_outfits"]) == 3
                        assert answer["context"]["resolved_trip"]["arrival_period"] == "晚上"
                    if first_id is None:
                        if not nearby:
                            assert "晚上到" in answer["answer"] and "第1天" in answer["answer"]
                        first_id = pack["id"]
                    else:
                        assert pack["id"] == first_id
                assert await db.scalar(text("""
                    SELECT count(*) FROM agent_provider_requests WHERE tenant_id=:owner
                """), {"owner": owner}) == 0
                assert await db.scalar(text("""
                    SELECT styling_revision FROM ask_conversations WHERE id=:conv
                """), {"conv": conv}) == 0
    finally:
        await engine.dispose()
