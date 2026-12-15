"""One conversation, several capabilities, with design versions changing only on demand."""

import json
from datetime import UTC, datetime
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from temporalio.testing import ActivityEnvironment

from app.application.durable.plugin import AidrobePlugin
from app.application.durable.runtime import RunRef
from app.application.ports.llm import ToolAskAnswer
from app.application.ports.llm_context import (
    AGENT_ROUTING_POLICY_VERSION,
    ProviderRequestLedgerError,
    current_ask_execution_policy,
)
from app.config.settings import get_settings
from app.infrastructure.durable.control import admit
from app.infrastructure.durable.provider_request_ledger import DurableProviderRequestRecorder
from app.infrastructure.durable.runtime_activities import RuntimeActivities
from app.infrastructure.llm.qwen_llm import QwenLlm
from app.infrastructure.persistence.models.ask_conversation import AskConversation
from app.infrastructure.persistence.models.user import User, UserSettings
from app.infrastructure.persistence.models.wardrobe import WardrobeItem

DESIGN = "室内通勤，帮我搭一套白色上衣、黑色裤子和黑鞋，不要灰色上衣。"
CHAT = "今天有点累，不想聊穿搭，陪我聊两句。"
LOOKUP = "衣橱里有灰色棉质上衣吗？只告诉我有没有，不用改刚才的搭配。"
LOOKUP_MIXED = "衣橱里有灰色棉质上衣吗？不用改刚才的搭配。"
LOOKUP_MISS = "我衣橱里有红色羊毛上衣吗？"
PREFERENCE = "我以后更喜欢蓝色，记住就好，先不改这套衣服。"
TRIP = "我打算下周去苏州玩一圈，去5天吧，帮我打包一份衣物，这趟不要灰色"
RECALL = "我之前告诉过你我更喜欢什么颜色？"
EDIT = "只把上衣换成蓝色上衣，其他衣物全部保持不变。"
ADD = "在刚才那套上加一件棕色棉质外套，其他都不动。"
REMOVE = "外套不用了，原来的上衣、裤子和鞋子保持不变。"
MIX_ADD = "把鞋换成白鞋，再加一件棕色棉质外套，上衣和裤子保持不变。"
MIX_REMOVE = "去掉外套，把鞋换成黑鞋，上衣和裤子保持不变。"
DESIGN_TURNS = (DESIGN, EDIT, ADD, REMOVE, MIX_ADD, MIX_REMOVE)


async def test_single_thread_switches_capabilities_without_changing_prior_design(postgres_url, monkeypatch):
    settings = get_settings()
    for key, value in {
        "ENABLE_ASK_AIDROBE": True, "ENABLE_ASK_TOOLS": True, "ENABLE_ASK_CONVERSATIONS": True,
        "ENABLE_DESIGNER_SESSIONS": True, "ENABLE_ASK_STRUCTURED_OUTPUT": True, "ENABLE_COST_GUARD": False,
        "ENABLE_PREFERENCE_MEMORY": True, "ENABLE_PACKING_LIST": True, "ENABLE_PACKING_PLANNER": True,
        "LLM_PROVIDER": "qwen", "QWEN_API_KEY": "fixture", "DURABLE_CANONICAL_ANSWER_STREAM_ENABLED": True,
    }.items():
        monkeypatch.setattr(settings, key, value)
    owner, conv, thread = uuid4(), uuid4(), str(uuid4())
    calls = []
    ids = {}

    def answer(message, kind="general", positions=None, **extra):
        return ToolAskAnswer(json.dumps({
            "answer": message, "reply_kind": kind, "referenced_items": positions or [], **extra,
        }, ensure_ascii=False), 21)

    class Companion:
        async def ask(self, *args, **kwargs):
            raise AssertionError("No secondary plain Ask")

        async def ask_with_tools(self, system_prompt, question, tools, execute, **kwargs):
            calls.append(question)
            policy = current_ask_execution_policy()
            assert policy is not None and policy.policy_version == AGENT_ROUTING_POLICY_VERSION
            names = {tool.name for tool in tools}
            if question in (LOOKUP, LOOKUP_MISS):
                assert "lookup_exact" in names
                assert (await execute("lookup_exact", {})).content["selected"] == "lookup"
                return ToolAskAnswer("", 21)
            if question == TRIP:
                assert {"plan_packing", "update_design_brief"}.issubset(names)
                result = await execute("plan_packing", {
                    "action": "draft", "destination": "苏州", "days": 5, "departure": "下周",
                    "excluded_colors": ["gray"],
                })
                assert result.content["selected"] == "draft"
                return ToolAskAnswer("", 21)
            if question == RECALL:
                assert "get_saved_packing" in names
                assert "用户亲口说过" in system_prompt and '"value":"blue","polarity":"positive"' in system_prompt
                evidence = await execute("get_saved_packing", {})
                assert "苏州" in evidence.content["saved_packing"]
                return answer("你说过喜欢蓝色。", turn_kind="question",
                              trip_intent={"is_trip": True, "duration_days": 5})
            if question in (CHAT, PREFERENCE):
                assert not names
                assert "Wardrobe evidence is intentionally omitted" in system_prompt
                assert '"items":[]' in system_prompt
                assert '"wardrobe_summary"' not in system_prompt
                denied = await execute("search_wardrobe", {})
                assert denied.content.get("error")
            elif question == LOOKUP_MIXED:
                assert names == {"search_wardrobe", "get_weather"}
                assert "explicitly forbids design mutations" in system_prompt
            else:
                brief_tool = next(t for t in tools if t.name == "update_design_brief")
                assert brief_tool.setup_optional
                properties = brief_tool.parameters["properties"]
                assert "No polarity" in properties["preference_overrides"]["description"]
                if question == DESIGN:
                    assert "change_positions" not in properties and "redesign_all" not in properties
                else:
                    assert question in DESIGN_TURNS
                    assert len(properties["change_positions"]["items"]["enum"]) == (
                        4 if question in (REMOVE, MIX_REMOVE) else 3
                    )
                assert "optional context, NOT a mode" in system_prompt
            if question == CHAT:
                return answer("今天辛苦了，衣服的事先放一放。")
            if question == PREFERENCE:
                return answer("记下了，以后选衣服会多考虑蓝色。", stated_preferences=[{
                    "operation": "remember", "type": "color", "value": "blue",
                    "polarity": "positive", "evidence_text": PREFERENCE, "scope": {},
                }])
            if question == LOOKUP_MIXED:
                result = await execute("search_wardrobe", {
                    "category": "top", "color": "gray", "material": "cotton",
                })
                positions = [item["position"] for item in result.content["items"]]
                assert len(positions) == 1
                return answer("有一件灰色上衣。", "item_advice", positions)
            assert question in DESIGN_TURNS, question
            found = await execute("search_wardrobe", {})
            positions = {(i["category"], i["color_main"]): i["position"] for i in found.content["items"]}
            if question == DESIGN:
                invalid = await execute("update_design_brief", {
                    "change_positions": [positions["top", "white"]],
                    "preference_overrides": [{"type": "occasion", "value": "commute", "polarity": "positive"}],
                })
                assert invalid.content.get("error")
                setup = await execute("update_design_brief", {
                    "goal": question, "scene": "commute",
                    "excluded_positions": [positions["top", "gray"]],
                })
                color = "white"
            elif question == EDIT:
                setup = await execute("update_design_brief", {
                    "goal": question, "change_positions": [positions["top", "white"]],
                })
                color = "blue"
            else:
                setup = await execute("update_design_brief", {"goal": question})
                color = "blue"
            assert setup.content["updated"] is True
            primary = [positions["top", color], positions["bottom", "black"], positions["shoes", "black"]]
            if question == ADD:
                primary.append(positions["outerwear", "brown"])
                assert setup.content["task_plan"]["target_slots"] == ["outerwear"]
                assert setup.content["task_plan"]["required_target_slots"] == ["outerwear"]
                denied = await execute("validate_outfit", {"positions": primary[:-1]})
                assert denied.content["valid"] is False
            if question == REMOVE:
                assert setup.content["task_plan"]["remove_without_replacement"] == ["outerwear"]
                denied = await execute("validate_outfit", {
                    "positions": [*primary, positions["outerwear", "navy"]],
                })
                assert denied.content["valid"] is False
            if question in (MIX_ADD, MIX_REMOVE):
                assert set(setup.content["task_plan"]["target_slots"]) == {"outerwear", "shoes"}
                assert set(setup.content["task_plan"]["required_target_slots"]) == (
                    {"outerwear", "shoes"} if question == MIX_ADD else {"shoes"}
                )
                if question == MIX_ADD:
                    primary = [*primary[:2], positions["shoes", "white"], positions["outerwear", "brown"]]
                    denied = await execute("validate_outfit", {"positions": primary[:-1]})
                    assert denied.content["valid"] is False
                    denied = await execute("validate_outfit", {
                        "positions": [*primary[:2], positions["shoes", "black"], primary[-1]],
                    })
                    assert denied.content["valid"] is False
                else:
                    assert setup.content["task_plan"]["remove_without_replacement"] == ["outerwear"]
                    denied = await execute("validate_outfit", {
                        "positions": [*primary, positions["outerwear", "navy"]],
                    })
                    assert denied.content["valid"] is False
                denied = await execute("validate_outfit", {
                    "positions": [positions["top", "white"], *primary[1:]],
                })
                assert denied.content["valid"] is False
            checked = await execute("validate_outfit", {"positions": primary})
            assert checked.content["valid"] is True
            facts = checked.content["style_evidence"]
            assert {piece["position"] for piece in facts["pieces"]} == set(primary)
            assert all(piece["fit_intent"] is None and piece["fit_status"] is None for piece in facts["pieces"])
            if question == MIX_ADD:
                return answer(
                    f"换成[[item:{primary[2]}]]，再加上[[item:{primary[3]}]]，原来的上衣和裤子照旧。",
                    "outfit", primary,
                )
            if question == MIX_REMOVE:
                return answer(
                    f"去掉外套，换成[[item:{primary[2]}]]，上衣和裤子保留。",
                    "outfit", primary,
                )
            if question == ADD:
                assert checked.content["actual_changes"]["added_positions"] == [positions["outerwear", "brown"]]
                assert not checked.content["actual_changes"]["removed_positions"]
                return answer(f"加上[[item:{primary[-1]}]]，其他保持不动。", "outfit", primary)
            if question == REMOVE:
                assert checked.content["actual_changes"]["removed_positions"] == [positions["outerwear", "brown"]]
                assert not checked.content["actual_changes"]["added_positions"]
                return answer(f"去掉外套，保留[[item:{primary[0]}]]和原来的下装、鞋子。", "outfit", primary)
            if question == EDIT:
                return answer(
                    f"这次就换成[[item:{primary[0]}]]吧，正好也是你喜欢的颜色。"
                    "原来的下装和鞋子不动，整体还是之前的感觉。",
                    "outfit", primary,
                )
            return answer("保证舒服，不会太闷，配红色腰带。", "outfit", primary)

    engine = create_async_engine(postgres_url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    runtime = RuntimeActivities(factory, AidrobePlugin(Companion, lambda: None))
    env = ActivityEnvironment()
    try:
        async with factory.begin() as db:
            db.add(User(id=owner))
            await db.flush()
            db.add(UserSettings(user_id=owner, locale="zh-CN", timezone="UTC"))
            db.add(AskConversation(id=conv, user_id=owner, styling_revision=0, message_count=0))
            for slot, color in (
                ("top", "white"), ("top", "blue"), ("top", "gray"),
                ("bottom", "black"), ("shoes", "black"), ("outerwear", "navy"), ("outerwear", "gray"),
                ("outerwear", "brown"), ("shoes", "white"),
            ):
                ident = uuid4()
                ids[slot, color] = str(ident)
                db.add(WardrobeItem(
                    id=ident, user_id=owner, title=f"{color} {slot}", category=slot, color_main=color,
                    status="wearable", fit_status="unknown", season_tags={"tags": ["all_season"]},
                    formality_score=60, material="cotton" if color in ("gray", "brown") else "wool",
                ))
            # A matching foreign item, a deleted owned item, and a wrong
            # material must not turn a missing recorded match into a positive.
            foreign = uuid4()
            db.add(User(id=foreign))
            await db.flush()
            for other_owner, material, deleted_at in (
                (foreign, "wool", None),
                (owner, "wool", datetime.now(UTC)),
                (owner, "cotton", None),
            ):
                db.add(WardrobeItem(
                    id=uuid4(), user_id=other_owner, title="red top", category="top",
                    color_main="red", material=material, status="wearable", fit_status="unknown",
                    deleted_at=deleted_at, season_tags={"tags": ["all_season"]}, formality_score=60,
                ))
        revision = 0
        first_state = None
        saved_trip = None
        for question in (
            DESIGN, CHAT, LOOKUP, LOOKUP_MISS, LOOKUP_MIXED, PREFERENCE, TRIP, RECALL, EDIT, ADD, REMOVE,
            MIX_ADD, MIX_REMOVE,
        ):
            run = str(uuid4())
            async with factory.begin() as db:
                await admit(db, owner, thread, {
                    "threadId": thread, "runId": run,
                    "messages": [{"id": "q", "role": "user", "content": question}],
                }, [{"aggregate_type": "ask_conversation", "aggregate_id": str(conv),
                     "expected_revision": revision}], run, register_thread=True)
                workflow = await db.scalar(text("""
                    SELECT workflow_id FROM agent_runs WHERE tenant_id=:owner AND run_id=:run
                """), {"owner": owner, "run": run})
            ref = RunRef(str(owner), thread, run, workflow, 0)
            assert await env.run(runtime.prepare, ref) == "ready"
            assert await env.run(runtime.decide, ref) == "committed"
            assert await env.run(runtime.decide, ref) == "committed"
            assert await env.run(runtime.narrate, ref) == "committed"
            assert await env.run(runtime.settle, ref, "committed") == "completed"
            revision += int(question in DESIGN_TURNS)
            async with runtime.transaction(ref) as db:
                actual = (await db.execute(text("""
                    SELECT styling_revision,design_constraints FROM ask_conversations WHERE id=:conv
                """), {"conv": conv})).mappings().one()
                assert actual["styling_revision"] == revision
                state = (await db.execute(text("""
                    SELECT last_outfit,active_constraints FROM ask_conversation_state WHERE conversation_id=:conv
                """), {"conv": conv})).mappings().one()
                saved = (await db.execute(text("""
                    SELECT answer,item_refs,context,tokens_used FROM ask_sessions
                    WHERE user_id=:owner ORDER BY created_at DESC LIMIT 1
                """), {"owner": owner})).mappings().one()
                if question == DESIGN:
                    first_state = (actual["design_constraints"], state["last_outfit"], state["active_constraints"])
                    assert "白色羊毛上衣" in saved["answer"] and "黑白对比" in saved["answer"]
                    assert "保证" not in saved["answer"] and "红色腰带" not in saved["answer"]
                    assert saved["context"]["narration_source"] == "verified_fallback"
                    assert set(saved["item_refs"]) == {ids["top", "white"], ids["bottom", "black"],
                                                        ids["shoes", "black"]}
                elif question not in DESIGN_TURNS:
                    assert (
                        actual["design_constraints"], state["last_outfit"], state["active_constraints"],
                    ) == first_state
                    assert "styling_revision_id" not in saved["context"]
                    if question == CHAT or question == PREFERENCE:
                        assert saved["item_refs"] == []
                        assert saved["context"]["answer_feedback_scope"] == "response_quality"
                    if question == LOOKUP:
                        assert saved["item_refs"] == [ids["top", "gray"]]
                        assert saved["tokens_used"] == 21
                        assert saved["context"]["answer_kind"] == "wardrobe_lookup"
                        assert "灰色棉质上衣" in saved["answer"]
                        assert saved["context"]["answer_feedback_scope"] == "response_quality"
                        assert await db.scalar(text("""
                            SELECT count(*) FROM agent_provider_requests WHERE run_id=:run
                        """), {"run": run}) == 0
                    if question == LOOKUP_MISS:
                        assert saved["item_refs"] == [] and saved["tokens_used"] == 21
                        assert saved["context"]["answer_kind"] == "wardrobe_lookup"
                        assert "没找到红色羊毛上衣" in saved["answer"]
                        assert await db.scalar(text("""
                            SELECT count(*) FROM agent_provider_requests WHERE run_id=:run
                        """), {"run": run}) == 0
                    if question == LOOKUP_MIXED:
                        assert saved["item_refs"] == [ids["top", "gray"]]
                    if question == PREFERENCE:
                        assert await db.scalar(text("""
                            SELECT count(*) FROM user_preference_memory WHERE user_id=:owner AND deleted_at IS NULL
                              AND preference_type='color' AND preference_value='blue' AND polarity='positive'
                        """), {"owner": owner}) == 1
                    if question == RECALL:
                        assert saved["answer"] == "你说过喜欢蓝色。"
                        assert saved["context"]["agent_intent"] == "question"
                        assert "agent_action" not in saved["context"] and "trip_intent" not in saved["context"]
                        assert (await db.execute(text("""
                            SELECT id,items,plan_json FROM packing_lists WHERE user_id=:owner AND conversation_id=:conv
                        """), {"owner": owner, "conv": conv})).mappings().one() == saved_trip
                    if question == TRIP:
                        assert saved["tokens_used"] == 21 and saved["context"]["agent_action"] == "packing_draft"
                        saved_trip = (await db.execute(text("""
                            SELECT id,items,plan_json FROM packing_lists
                            WHERE user_id=:owner AND conversation_id=:conv
                        """), {"owner": owner, "conv": conv})).mappings().one()
                        assert len(saved_trip["plan_json"]["daily_outfits"]) == 5
                        assert saved_trip["plan_json"]["_exclusions"] == {"colors": ["gray"]}
                        assert all(row["item_id"] != ids["top", "gray"] for row in saved_trip["items"])
                else:
                    if question == EDIT:
                        assert saved["context"]["narration_source"] == "provider_narration"
                        assert saved["answer"] == (
                            "这次就换成蓝色羊毛上衣吧，正好也是你喜欢的颜色。"
                            "原来的下装和鞋子不动，整体还是之前的感觉。"
                        )
                    elif question in (ADD, MIX_ADD):
                        assert "棕色棉质外套" in saved["answer"]
                    else:
                        assert "去掉外套" in saved["answer"]
                    assert "不会太闷" not in saved["answer"] and "红色腰带" not in saved["answer"]
                    shoe_color = "white" if question == MIX_ADD else "black"
                    expected = {ids["top", "blue"], ids["bottom", "black"], ids["shoes", shoe_color]}
                    if question in (ADD, MIX_ADD):
                        expected.add(ids["outerwear", "brown"])
                    assert set(saved["item_refs"]) == expected
                    assert (await db.execute(text("""
                        SELECT id,items,plan_json FROM packing_lists WHERE user_id=:owner AND conversation_id=:conv
                    """), {"owner": owner, "conv": conv})).mappings().one() == saved_trip
                assert await db.scalar(text("""
                    SELECT count(*) FROM ask_styling_revisions WHERE conversation_id=:conv
                """), {"conv": conv}) == revision
        assert calls == [
            DESIGN, CHAT, LOOKUP, LOOKUP_MISS, LOOKUP_MIXED, PREFERENCE, TRIP, RECALL, EDIT, ADD, REMOVE,
            MIX_ADD, MIX_REMOVE,
        ]
    finally:
        await engine.dispose()

@pytest.mark.parametrize("crash_after_skip", [False, True])
async def test_real_tool_loop_completes_unfinished_outfit_in_one_durable_run(
    postgres_url, monkeypatch, crash_after_skip,
):
    """Exercise the real adapter, provider ledger, live verifier and commit fence."""
    settings = get_settings()
    for key, value in {
        "ENABLE_ASK_AIDROBE": True, "ENABLE_ASK_TOOLS": True, "ENABLE_ASK_CONVERSATIONS": True,
        "ENABLE_DESIGNER_SESSIONS": True, "ENABLE_ASK_STRUCTURED_OUTPUT": True, "ENABLE_COST_GUARD": False,
        "LLM_PROVIDER": "qwen", "LLM_ROUTING_MODE": "static", "QWEN_API_KEY": "fixture",
        "ASK_DURABLE_MAX_TOTAL_TOKENS": 36000, "ASK_DURABLE_MAX_ROUNDS": 8,
        "ASK_DURABLE_MAX_OUTPUT_TOKENS_PER_ROUND": 4096, "DURABLE_CANONICAL_ANSWER_STREAM_ENABLED": True,
    }.items():
        monkeypatch.setattr(settings, key, value)

    owner, conv, thread, run = uuid4(), uuid4(), str(uuid4()), str(uuid4())
    item_ids = [uuid4() for _ in range(3)]
    question = "室内和朋友聚会，帮我搭一套白色上衣、黑色裤子和黑鞋。"
    rejected_prose = "这是一套尚未核验的搭配。"
    final_prose = "让[[item:1]]和其他单品形成黑白对比。"
    positions = [1, 2, 3]
    seen = []
    actual_httpx = httpx.AsyncClient

    def answer(content):
        return {"role": "assistant", "content": json.dumps({
            "answer": content, "reply_kind": "outfit", "referenced_items": positions,
        }, ensure_ascii=False)}

    def call(name, args, call_id):
        return {"role": "assistant", "content": "", "tool_calls": [{
            "id": call_id, "type": "function",
            "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)},
        }]}

    async def provider(request):
        body = json.loads(request.content)
        seen.append(body)
        index = len(seen)
        offered = {tool["function"]["name"] for tool in body.get("tools", [])}
        if index == 1:
            assert "update_design_brief" in offered
            message = answer(rejected_prose)
        elif index == 2:
            assert "UNVERIFIED" in body["messages"][0]["content"]
            assert "update_design_brief" in offered
            assert body["tool_choice"] == "auto"
            message = call("update_design_brief", {"goal": question, "scene": "casual"}, "setup")
        elif index == 3:
            assert "validate_outfit" in offered
            message = call("validate_outfit", {"positions": positions}, "verify")
        elif index == 4:
            assert not offered
            message = answer(final_prose)
        else:
            raise AssertionError("Unexpected repeated or unnecessary provider request")
        return httpx.Response(200, request=request, json={
            "choices": [{"message": message}],
            "usage": {"prompt_tokens": 1200, "completion_tokens": 100, "total_tokens": 1300},
        })

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: actual_httpx(transport=httpx.MockTransport(provider), **kw))
    if crash_after_skip:
        original_received = DurableProviderRequestRecorder.response_received
        interrupted = False

        async def receive_then_crash(self, request_attempt_id, **kwargs):
            nonlocal interrupted
            await original_received(self, request_attempt_id, **kwargs)
            if not interrupted and (kwargs.get("assistant_message") or {}).get("execution_continuation") == "setup":
                interrupted = True
                raise RuntimeError("simulated interruption after correction checkpoint")

        monkeypatch.setattr(DurableProviderRequestRecorder, "response_received", receive_then_crash)

    engine = create_async_engine(postgres_url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    runtime = RuntimeActivities(factory, AidrobePlugin(lambda: QwenLlm(settings), lambda: None))
    env = ActivityEnvironment()
    try:
        async with factory.begin() as db:
            db.add(User(id=owner))
            await db.flush()
            db.add(UserSettings(user_id=owner, locale="zh-CN", timezone="UTC"))
            db.add(AskConversation(id=conv, user_id=owner, styling_revision=0, message_count=0))
            for ident, (slot, color) in zip(item_ids, [
                ("top", "white"), ("bottom", "black"), ("shoes", "black"),
            ], strict=True):
                db.add(WardrobeItem(
                    id=ident, user_id=owner, title=f"{color} {slot}", category=slot, color_main=color,
                    status="wearable", fit_status="unknown", season_tags={"tags": ["all_season"]},
                    formality_score=30, material="cotton",
                ))
        async with factory.begin() as db:
            await admit(db, owner, thread, {
                "threadId": thread, "runId": run,
                "messages": [{"id": "q", "role": "user", "content": question}],
            }, [{"aggregate_type": "ask_conversation", "aggregate_id": str(conv),
                 "expected_revision": 0}], run, register_thread=True)
            workflow = await db.scalar(text("""
                SELECT workflow_id FROM agent_runs WHERE tenant_id=:owner AND run_id=:run
            """), {"owner": owner, "run": run})
        ref = RunRef(str(owner), thread, run, workflow, 0)
        assert await env.run(runtime.prepare, ref) == "ready"
        if crash_after_skip:
            with pytest.raises(ProviderRequestLedgerError):
                await env.run(runtime.decide, ref)
            assert len(seen) == 1
            async with runtime.transaction(ref) as db:
                assert await db.scalar(text("""
                    SELECT styling_revision FROM ask_conversations WHERE id=:conv
                """), {"conv": conv}) == 0
                assert await db.scalar(text("""
                    SELECT count(*) FROM ask_sessions WHERE user_id=:owner
                """), {"owner": owner}) == 0
                assert await db.scalar(text("""
                    SELECT assistant_message->>'execution_continuation' FROM agent_provider_requests WHERE run_id=:run
                """), {"run": run}) == "setup"
        assert await env.run(runtime.decide, ref) == "committed"
        assert await env.run(runtime.decide, ref) == "committed"
        assert await env.run(runtime.narrate, ref) == "committed"
        assert await env.run(runtime.settle, ref, "committed") == "completed"
        assert len(seen) == 4
        async with runtime.transaction(ref) as db:
            result = (await db.execute(text("""
                SELECT answer,item_refs,context,tokens_used FROM ask_sessions WHERE user_id=:owner
            """), {"owner": owner})).mappings().one()
            assert set(result["item_refs"]) == {str(ident) for ident in item_ids}
            assert result["context"]["failure_reason"] is None
            assert result["context"]["narration_source"] == "provider_narration"
            assert result["tokens_used"] == 5200
            assert rejected_prose not in result["answer"] and "[[item:" not in result["answer"]
            assert await db.scalar(text("""
                SELECT styling_revision FROM ask_conversations WHERE id=:conv
            """), {"conv": conv}) == 1
            assert await db.scalar(text("""
                SELECT count(*) FROM ask_styling_revisions WHERE conversation_id=:conv
            """), {"conv": conv}) == 1
            receipts = (await db.execute(text("""
                SELECT round_number,round_status,assistant_message,status,tokens_used
                FROM agent_provider_requests WHERE run_id=:run AND operation='tool_round'
                ORDER BY round_number
            """), {"run": run})).mappings().all()
            assert [row["round_number"] for row in receipts] == [1, 2, 3, 4]
            assert sum(row["tokens_used"] for row in receipts) == 5200
            assert all(row["status"] == "consumed" for row in receipts)
            assert receipts[0]["assistant_message"]["execution_continuation"] == "setup"
            assert all(row["assistant_message"]["content"] == "" for row in receipts)
            assert rejected_prose not in json.dumps([row["assistant_message"] for row in receipts], ensure_ascii=False)
    finally:
        await engine.dispose()
