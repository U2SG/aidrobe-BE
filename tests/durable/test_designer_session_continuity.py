"""Durable Ask must continue an existing Designer Session without losing its gates."""

import json
from collections.abc import Sequence
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from temporalio.testing import ActivityEnvironment

from app.application.ask.design_types import StylingConstraints
from app.application.durable.plugin import AidrobePlugin
from app.application.durable.runtime import RunRef
from app.application.ports.llm import LlmAnswer, ToolAskAnswer, ToolExecutor, ToolSpec, ToolTrace, ToolUse
from app.config.settings import get_settings
from app.infrastructure.durable.control import admit
from app.infrastructure.durable.runtime_activities import RuntimeActivities
from app.infrastructure.persistence.models.ask_conversation import AskConversation
from app.infrastructure.persistence.models.user import User, UserSettings
from app.infrastructure.persistence.models.wardrobe import WardrobeItem


class DesignerContinuationLlm:
    """Deterministic tool-calling provider for one already-open design session."""

    def __init__(self) -> None:
        self.offered_tools: set[str] = set()
        self.executed_tools: list[str] = []

    async def ask(self, system_prompt: str, question: str, *, json_mode: bool = False) -> LlmAnswer:
        raise AssertionError("An existing Designer Session must use the tool-capable path")

    async def polish_reason(self, prompt: str) -> str:
        return ""

    async def ask_with_tools(
        self, system_prompt: str, question: str, tools: Sequence[ToolSpec], execute: ToolExecutor, *,
        json_mode: bool = False, max_rounds: int = 5,
    ) -> ToolAskAnswer:
        self.offered_tools = {tool.name for tool in tools}
        assert json_mode
        assert {"update_design_brief", "search_wardrobe", "validate_outfit"}.issubset(self.offered_tools)
        assert "Design session:" in system_prompt

        brief_args = {"evidence_text": question, "goal": question}
        brief = await execute("update_design_brief", brief_args)
        assert brief.content["updated"] is True
        self.executed_tools.append("update_design_brief")

        search_args: dict[str, Any] = {}
        search = await execute("search_wardrobe", search_args)
        items = search.content["items"]
        positions = {item["category"]: item["position"] for item in items}
        selected = [positions["top"], positions["bottom"], positions["shoes"]]
        self.executed_tools.append("search_wardrobe")

        validation_args = {"positions": selected}
        validation = await execute("validate_outfit", validation_args)
        assert validation.content["valid"] is True
        self.executed_tools.append("validate_outfit")

        final = json.dumps({
            "answer": "保留原有简洁方向，白色上衣、黑色长裤和黑色鞋子组成一套完整通勤搭配。",
            "reply_kind": "outfit",
            "referenced_items": selected,
        }, ensure_ascii=False)
        return ToolAskAnswer(
            text=final,
            tokens_used=31,
            rounds=3,
            used=[
                ToolUse("update_design_brief", brief.summary),
                ToolUse("search_wardrobe", search.summary),
                ToolUse("validate_outfit", validation.summary),
            ],
            tool_trace=[
                ToolTrace("update_design_brief", brief_args, brief.content, "success", 1),
                ToolTrace("search_wardrobe", search_args, search.content, "success", 1),
                ToolTrace("validate_outfit", validation_args, validation.content, "success", 1),
            ],
        )


async def test_durable_run_continues_existing_designer_session_and_validates_outfit(
    postgres_url: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = get_settings()
    for name, value in {
        "ENABLE_ASK_AIDROBE": True,
        "ENABLE_ASK_TOOLS": True,
        "ENABLE_ASK_STRUCTURED_OUTPUT": True,
        "ENABLE_ASK_CONVERSATIONS": True,
        "ENABLE_DESIGNER_SESSIONS": True,
        "ENABLE_PREFERENCE_MEMORY": False,
        "LLM_PROVIDER": "qwen",
    }.items():
        monkeypatch.setattr(settings, name, value)

    engine = create_async_engine(postgres_url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    owner, conversation_id = uuid4(), uuid4()
    thread, run_id = str(uuid4()), str(uuid4())
    question = "请沿用这段设计，把整套穿搭调整得更简洁。"
    constraints = StylingConstraints(
        goal="Initial simple outfit",
        target_style="minimal",
        scene="casual",
    )
    wardrobe = [
        WardrobeItem(
            user_id=owner, title="白色棉质上衣", category="top", color_main="white",
            status="wearable", fit_status="unknown", style_tags=["minimal"],
            season_tags={"tags": ["all_season"]}, formality_score=30,
        ),
        WardrobeItem(
            user_id=owner, title="黑色直筒长裤", category="bottom", color_main="black",
            status="wearable", fit_status="unknown", style_tags=["minimal"],
            season_tags={"tags": ["all_season"]}, formality_score=30,
        ),
        WardrobeItem(
            user_id=owner, title="黑色通勤鞋", category="shoes", color_main="black",
            status="wearable", fit_status="unknown", style_tags=["minimal"],
            season_tags={"tags": ["all_season"]}, formality_score=30,
        ),
    ]
    llm = DesignerContinuationLlm()
    plugin = AidrobePlugin(lambda: llm, lambda: None)
    runtime = RuntimeActivities(factory, plugin)
    activity_env = ActivityEnvironment()
    preconditions = [{
        "aggregate_type": "ask_conversation",
        "aggregate_id": str(conversation_id),
        "expected_revision": 1,
    }]

    try:
        async with factory.begin() as session:
            session.add(User(id=owner))
            await session.flush()
            session.add(UserSettings(user_id=owner, timezone="Asia/Shanghai", location="深圳", locale="zh-CN"))
            session.add(AskConversation(
                id=conversation_id,
                user_id=owner,
                title="Existing Designer Session",
                styling_revision=1,
                design_constraints=constraints.model_dump(mode="json"),
            ))
            session.add_all(wardrobe)
            await session.flush()
            run_input = {
                "threadId": thread,
                "runId": run_id,
                "messages": [{"id": str(uuid4()), "role": "user", "content": question}],
                "tools": [{
                    "name": "ui.focus_garment_slot",
                    "description": "Focus a verified garment",
                    "parameters": {"type": "object"},
                }],
            }
            await admit(
                session, owner, thread, run_input, preconditions,
                "designer-continuation-test", register_thread=True,
            )
            await session.execute(text("""
                INSERT INTO agent_thread_domains (tenant_id,thread_id,conversation_id)
                VALUES (:tenant,:thread,:conversation)
            """), {"tenant": owner, "thread": thread, "conversation": conversation_id})
            workflow_id = await session.scalar(text("""
                SELECT workflow_id FROM agent_runs
                WHERE tenant_id=:tenant AND thread_id=:thread AND run_id=:run
            """), {"tenant": owner, "thread": thread, "run": run_id})
        ref = RunRef(str(owner), thread, run_id, workflow_id, 0)

        assert await activity_env.run(runtime.prepare, ref) == "ready"
        assert await activity_env.run(runtime.decide, ref) == "committed"
        assert llm.executed_tools == ["update_design_brief", "search_wardrobe", "validate_outfit"]

        async with runtime.transaction(ref) as session:
            conversation = (await session.execute(text("""
                SELECT styling_revision,design_constraints FROM ask_conversations
                WHERE user_id=:owner AND id=:conversation
            """), {"owner": owner, "conversation": conversation_id})).mappings().one()
            revision = (await session.execute(text("""
                SELECT revision,status,constraints FROM ask_styling_revisions
                WHERE user_id=:owner AND conversation_id=:conversation
            """), {"owner": owner, "conversation": conversation_id})).mappings().one()
            answer = (await session.execute(text("""
                SELECT item_refs,context FROM ask_sessions WHERE user_id=:owner
            """), {"owner": owner})).mappings().one()
            effect = (await session.execute(text("""
                SELECT status,reconciliation_status FROM agent_tool_executions
                WHERE tenant_id=:owner AND run_id=:run AND tool_name='aidrobe.ask'
            """), {"owner": owner, "run": run_id})).mappings().one()

        assert conversation["styling_revision"] == 2
        assert conversation["design_constraints"]["goal"] == question
        assert revision["revision"] == 2 and revision["status"] == "draft"
        assert len(answer["item_refs"]) == 3
        assert answer["context"]["design_brief"]["needs_outfit_update"] is False
        assert [entry["tool"] for entry in answer["context"]["tool_trace"]] == llm.executed_tools
        assert effect["status"] == "completed" and effect["reconciliation_status"] == "confirmed"

        assert await activity_env.run(runtime.narrate, ref) == "committed"
        assert await activity_env.run(runtime.settle, ref, "committed") == "completed"
    finally:
        await engine.dispose()
