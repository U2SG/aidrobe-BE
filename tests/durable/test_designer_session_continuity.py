"""Durable Ask must preserve one Designer Session across multiple Runs."""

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
    """Deterministic tool-calling provider for repeated turns in one design session."""

    def __init__(self) -> None:
        self.offered_tools: set[str] = set()
        self.turns: list[list[str]] = []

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

        turn_tools: list[str] = []
        brief_args: dict[str, Any]
        if not self.turns:
            brief_args = {"evidence_text": question, "goal": question}
        else:
            brief_args = {
                "evidence_text": question,
                "notes": ["雨天出门时优先考虑防滑和易打理。"],
            }
        brief = await execute("update_design_brief", brief_args)
        assert brief.content["updated"] is True
        turn_tools.append("update_design_brief")

        search_args: dict[str, Any] = {}
        search = await execute("search_wardrobe", search_args)
        items = search.content["items"]
        positions = {item["category"]: item["position"] for item in items}
        selected = [positions["top"], positions["bottom"], positions["shoes"]]
        turn_tools.append("search_wardrobe")

        validation_args = {"positions": selected}
        validation = await execute("validate_outfit", validation_args)
        assert validation.content["valid"] is True
        turn_tools.append("validate_outfit")
        self.turns.append(turn_tools)

        final = json.dumps({
            "answer": (
                "保留原有简洁方向，白色上衣、黑色长裤和黑色鞋子"
                "组成一套完整通勤搭配。"
            ),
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


async def test_two_durable_runs_preserve_one_designer_session_and_verified_outfit(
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
    second_question = "保留现在这三件衣物，再补充雨天出门的注意事项。"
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
                "tools": [],
            }
            await admit(
                session, owner, thread, run_input, preconditions,
                "designer-continuation-test", register_thread=True,
            )
            workflow_id = await session.scalar(text("""
                SELECT workflow_id FROM agent_runs
                WHERE tenant_id=:tenant AND thread_id=:thread AND run_id=:run
            """), {"tenant": owner, "thread": thread, "run": run_id})
        ref = RunRef(str(owner), thread, run_id, workflow_id, 0)

        assert await activity_env.run(runtime.prepare, ref) == "ready"
        assert await activity_env.run(runtime.decide, ref) == "committed"
        assert llm.turns == [["update_design_brief", "search_wardrobe", "validate_outfit"]]

        assert await activity_env.run(runtime.narrate, ref) == "committed"
        assert await activity_env.run(runtime.settle, ref, "committed") == "completed"

        second_run_id = str(uuid4())
        second_preconditions = [{
            "aggregate_type": "ask_conversation",
            "aggregate_id": str(conversation_id),
            "expected_revision": 2,
        }]
        async with factory.begin() as session:
            second_run_input = {
                "threadId": thread,
                "runId": second_run_id,
                "messages": [{"id": str(uuid4()), "role": "user", "content": second_question}],
                "tools": [],
            }
            await admit(
                session, owner, thread, second_run_input, second_preconditions,
                "designer-continuation-test-second", register_thread=True,
            )
            second_workflow_id = await session.scalar(text("""
                SELECT workflow_id FROM agent_runs
                WHERE tenant_id=:tenant AND thread_id=:thread AND run_id=:run
            """), {"tenant": owner, "thread": thread, "run": second_run_id})
        second_ref = RunRef(str(owner), thread, second_run_id, second_workflow_id, 0)

        assert await activity_env.run(runtime.prepare, second_ref) == "ready"
        assert await activity_env.run(runtime.decide, second_ref) == "committed"
        assert llm.turns == [
            ["update_design_brief", "search_wardrobe", "validate_outfit"],
            ["update_design_brief", "search_wardrobe", "validate_outfit"],
        ]
        assert await activity_env.run(runtime.narrate, second_ref) == "committed"
        assert await activity_env.run(runtime.settle, second_ref, "committed") == "completed"

        async with runtime.transaction(second_ref) as session:
            conversation = (await session.execute(text("""
                SELECT styling_revision,design_constraints FROM ask_conversations
                WHERE user_id=:owner AND id=:conversation
            """), {"owner": owner, "conversation": conversation_id})).mappings().one()
            revisions = list((await session.execute(text("""
                SELECT revision,status,constraints FROM ask_styling_revisions
                WHERE user_id=:owner AND conversation_id=:conversation ORDER BY revision
            """), {"owner": owner, "conversation": conversation_id})).mappings())
            answers = list((await session.execute(text("""
                SELECT s.item_refs,s.context,m.conversation_id
                FROM ask_sessions s
                JOIN ask_messages m ON m.ask_session_id=s.id AND m.role='assistant'
                WHERE s.user_id=:owner ORDER BY s.created_at
            """), {"owner": owner})).mappings())
            message_count = await session.scalar(text("""
                SELECT count(*) FROM ask_messages
                WHERE user_id=:owner AND conversation_id=:conversation
            """), {"owner": owner, "conversation": conversation_id})
            effects = list((await session.execute(text("""
                SELECT run_id,status,reconciliation_status FROM agent_tool_executions
                WHERE tenant_id=:owner AND run_id IN (:first,:second) AND tool_name='aidrobe.ask'
            """), {"owner": owner, "first": run_id, "second": second_run_id})).mappings())
            commits = list((await session.execute(text("""
                SELECT run_id,product_code,status FROM agent_domain_commits
                WHERE tenant_id=:owner AND run_id IN (:first,:second)
            """), {"owner": owner, "first": run_id, "second": second_run_id})).mappings())
            conversation_count = await session.scalar(text("""
                SELECT count(*) FROM ask_conversations WHERE user_id=:owner
            """), {"owner": owner})
            thread_binding = await session.scalar(text("""
                SELECT conversation_id FROM agent_thread_domains
                WHERE tenant_id=:owner AND thread_id=:thread
            """), {"owner": owner, "thread": thread})

        assert thread_binding == conversation_id
        assert conversation["styling_revision"] == 3
        assert conversation["design_constraints"]["goal"] == question
        assert conversation["design_constraints"]["notes"] == ["雨天出门时优先考虑防滑和易打理。"]
        assert [(row["revision"], row["status"]) for row in revisions] == [(2, "draft"), (3, "draft")]
        assert revisions[1]["constraints"]["notes"] == ["雨天出门时优先考虑防滑和易打理。"]
        assert len(answers) == 2
        assert all(row["conversation_id"] == conversation_id for row in answers)
        assert len(answers[0]["item_refs"]) == 3
        assert answers[0]["item_refs"] == answers[1]["item_refs"]
        assert all(row["context"]["design_brief"]["needs_outfit_update"] is False for row in answers)
        assert answers[1]["context"]["design_brief"]["constraints"]["notes"] == [
            "雨天出门时优先考虑防滑和易打理。"
        ]
        expected_tools = ["update_design_brief", "search_wardrobe", "validate_outfit"]
        assert [
            [entry["tool"] for entry in row["context"]["tool_trace"]] for row in answers
        ] == [expected_tools, expected_tools]
        assert message_count == 4
        assert conversation_count == 1
        assert len(effects) == 2
        assert {row["run_id"] for row in effects} == {run_id, second_run_id}
        assert all(
            row["status"] == "completed" and row["reconciliation_status"] == "confirmed"
            for row in effects
        )
        assert {row["run_id"] for row in commits} == {run_id, second_run_id}
        assert all(row["product_code"] == "aidrobe" and row["status"] == "confirmed" for row in commits)

        # A different Thread cannot adopt the same conversation even when it
        # supplies the current, correct revision. Refuse before the model call.
        other_thread, other_run = str(uuid4()), str(uuid4())
        async with factory.begin() as session:
            await admit(session, owner, other_thread, {
                "threadId": other_thread,
                "runId": other_run,
                "messages": [{"id": str(uuid4()), "role": "user", "content": question}],
                "tools": [],
            }, [{
                "aggregate_type": "ask_conversation",
                "aggregate_id": str(conversation_id),
                "expected_revision": 3,
            }], "designer-continuation-test-other-thread", register_thread=True)
            other_workflow_id = await session.scalar(text("""
                SELECT workflow_id FROM agent_runs
                WHERE tenant_id=:tenant AND thread_id=:thread AND run_id=:run
            """), {"tenant": owner, "thread": other_thread, "run": other_run})
        other_ref = RunRef(str(owner), other_thread, other_run, other_workflow_id, 0)
        assert await activity_env.run(runtime.prepare, other_ref) == "ready"
        assert await activity_env.run(runtime.decide, other_ref) == "unsupported_domain_precondition"
        assert await activity_env.run(runtime.settle, other_ref, "unsupported_domain_precondition") == "failed"
        assert llm.turns == [expected_tools, expected_tools]
        async with runtime.transaction(other_ref) as session:
            assert await session.scalar(text("""
                SELECT count(*) FROM agent_thread_domains WHERE conversation_id=:conversation
            """), {"conversation": conversation_id}) == 1
            assert await session.scalar(text("""
                SELECT styling_revision FROM ask_conversations WHERE id=:conversation
            """), {"conversation": conversation_id}) == 3
            assert await session.scalar(text("""
                SELECT count(*) FROM ask_messages WHERE conversation_id=:conversation
            """), {"conversation": conversation_id}) == 4
    finally:
        await engine.dispose()
