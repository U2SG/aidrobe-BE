"""The real PostgreSQL shortlist must find a rare item beyond the old category cap."""

import json
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from temporalio.testing import ActivityEnvironment

from app.application.ask.design_types import StylingConstraints
from app.application.durable.plugin import AidrobePlugin
from app.application.durable.runtime import RunRef
from app.application.ports.llm import LlmAnswer, ToolAskAnswer, ToolExecutor, ToolSpec
from app.application.ports.llm_context import DESIGNER_CANDIDATE_POLICY_VERSION, current_ask_execution_policy
from app.common.season import current_season
from app.config.settings import get_settings
from app.infrastructure.durable.control import admit
from app.infrastructure.durable.runtime_activities import RuntimeActivities
from app.infrastructure.persistence.models.ask_conversation import AskConversation
from app.infrastructure.persistence.models.user import User, UserSettings
from app.infrastructure.persistence.models.wardrobe import WardrobeItem


async def test_large_wardrobe_rare_color_and_two_verified_candidates(postgres_url, monkeypatch: pytest.MonkeyPatch):
    settings = get_settings()
    for key, value in {
        "ENABLE_ASK_AIDROBE": True, "ENABLE_ASK_STRUCTURED_OUTPUT": True, "ENABLE_ASK_CONVERSATIONS": True,
        "ENABLE_ASK_TOOLS": True, "ENABLE_DESIGNER_SESSIONS": True, "ENABLE_PREFERENCE_MEMORY": False,
        "ENABLE_COST_GUARD": False, "LLM_PROVIDER": "qwen", "QWEN_API_KEY": "fixture",
    }.items():
        monkeypatch.setattr(settings, key, value)
    owner, conversation, thread, run = uuid4(), uuid4(), str(uuid4()), str(uuid4())
    question = "室内通勤，核实黑色裤子和蓝色裤子两套完整搭配，使用白色上衣与白鞋，不要外套。"
    rare = uuid4()

    def piece(category, color, wear, *, season="all_season", status="wearable", ident=None):
        return WardrobeItem(
            id=ident or uuid4(), user_id=owner, title=f"{color} {category}", category=category,
            color_main=color, status=status, fit_status="unknown", style_tags=["minimal"],
            season_tags={"tags": [season]}, wear_count=wear,
            formality_score=65 if color == "black" else 30,
        )

    wrong_season = next(season for season in ("winter", "summer", "spring", "autumn")
                        if season != current_season(datetime.now(UTC).date()))
    rows = (
        [piece("top", "white", i) for i in range(120)]
        + [piece("bottom", "black", i + 1) for i in range(100)]
        + [piece("shoes", "white", i) for i in range(60)]
        + [piece("bottom", "blue", 0, ident=rare)]
        + [piece("bottom", "blue", 1000, season=wrong_season) for _ in range(45)]
        + [piece("bottom", "blue", 1000, status="dirty") for _ in range(20)]
    )

    class Designer:
        async def ask(self, system_prompt, question, *, json_mode=False):
            raise AssertionError("Designer requires the verification path")

        async def polish_reason(self, prompt):
            return ""

        async def ask_with_tools(
            self, system_prompt: str, question: str, tools: Sequence[ToolSpec], execute: ToolExecutor,
            *, json_mode: bool = False, max_rounds: int = 5,
        ) -> ToolAskAnswer:
            policy = current_ask_execution_policy()
            assert policy is not None and policy.policy_version == DESIGNER_CANDIDATE_POLICY_VERSION
            assert "SAMPLE, not the whole wardrobe" in system_prompt
            brief = await execute("update_design_brief", {})
            assert brief.content["updated"] is True
            probe = brief.content["candidate_probe"]
            assert probe["sampled"] is True
            assert 2 <= len(probe["position_sets"]) <= 4
            first, second = probe["position_sets"][:2]
            checked = await execute("validate_outfit", {"positions": first, "alternative_positions": second})
            assert checked.content["valid"] is True and checked.content["alternative"]["valid"] is True
            changes = checked.content["comparison"]["changes"]
            change = next(change for change in changes if change["slot"] == "bottom")
            assert {change["first_color"], change["second_color"]} == {"black", "blue"}
            chosen = second if change["second_color"] == "blue" else first
            return ToolAskAnswer(
                text=json.dumps({"answer": "已核实两套搭配，选择蓝色裤子。", "reply_kind": "outfit",
                                 "referenced_items": chosen}), tokens_used=31, rounds=3,
            )

    engine = create_async_engine(postgres_url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    runtime = RuntimeActivities(factory, AidrobePlugin(Designer, lambda: None))
    env = ActivityEnvironment()
    try:
        async with factory.begin() as db:
            db.add(User(id=owner))
            await db.flush()
            db.add(UserSettings(user_id=owner, timezone="Asia/Shanghai", locale="zh-CN"))
            db.add(AskConversation(
                id=conversation, user_id=owner, styling_revision=1,
                design_constraints=StylingConstraints(scene="commute").model_dump(mode="json"),
            ))
            db.add_all(rows)
            await db.flush()
            await admit(db, owner, thread, {
                "threadId": thread, "runId": run,
                "messages": [{"id": "q", "role": "user", "content": question}],
            }, [{"aggregate_type": "ask_conversation", "aggregate_id": str(conversation), "expected_revision": 1}],
                run, register_thread=True)
            workflow = await db.scalar(text("""
                SELECT workflow_id FROM agent_runs WHERE tenant_id=:owner AND run_id=:run
            """), {"owner": owner, "run": run})
        ref = RunRef(str(owner), thread, run, workflow, 0)
        assert await env.run(runtime.prepare, ref) == "ready"
        assert await env.run(runtime.decide, ref) == "committed"
        assert await env.run(runtime.narrate, ref) == "committed"
        assert await env.run(runtime.settle, ref, "committed") == "completed"
        async with runtime.transaction(ref) as db:
            saved = (await db.execute(text("""
                SELECT item_refs,context FROM ask_sessions WHERE user_id=:owner
            """), {"owner": owner})).mappings().one()
            assert len(saved["item_refs"]) == 3 and str(rare) in saved["item_refs"]
            snapshot: dict[str, Any] = saved["context"]["snapshot"]
            assert len(snapshot["candidate_item_ids"]) <= 18
            assert snapshot["candidate_selection"]["strategy"] == "bounded_designer_season_color_style_sample"
            assert str(rare) in snapshot["candidate_item_ids"]
            facts = (await db.execute(text("""
                SELECT payload->'content' FROM agent_event_log
                WHERE tenant_id=:owner AND run_id=:run
                  AND payload->'content'->>'stage' IN ('candidate_shortlist','selected_comparison','reply_checked')
            """), {"owner": owner, "run": run})).scalars().all()
            assert any(fact["stage"] == "candidate_shortlist" and fact["count"] <= 18
                       and fact["feasible_count"] >= 2 for fact in facts)
            assert any(fact["stage"] == "selected_comparison" for fact in facts)
            assert any(fact["stage"] == "reply_checked" for fact in facts)
    finally:
        await engine.dispose()
