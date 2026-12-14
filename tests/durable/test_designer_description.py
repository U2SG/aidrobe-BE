"""Weather-sensitive descriptions are constrained at the final commit boundary."""

import json
from collections.abc import Sequence
from datetime import date, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from temporalio.testing import ActivityEnvironment

from app.application.ask.design_types import StylingConstraints
from app.application.durable.plugin import AidrobePlugin
from app.application.durable.runtime import RunRef
from app.application.ports.llm import ToolAskAnswer, ToolExecutor, ToolSpec
from app.application.ports.llm_context import CONVERSATIONAL_TRIP_POLICY_VERSION, current_ask_execution_policy
from app.application.ports.weather import WeatherInfo
from app.config.settings import get_settings
from app.infrastructure.durable.control import admit
from app.infrastructure.durable.ledger import read_page
from app.infrastructure.durable.runtime_activities import RuntimeActivities
from app.infrastructure.persistence.models.ask_conversation import AskConversation
from app.infrastructure.persistence.models.user import User, UserSettings
from app.infrastructure.persistence.models.wardrobe import WardrobeItem

UNSUPPORTED = "这套全为羊毛，保证4度舒适、防雨防风。也可换上不存在的红色羽绒服。"


class ColdWeather:
    async def get_weather(self, city: str) -> WeatherInfo:
        return await self.get_today(city)

    async def get_today(self, location: str) -> WeatherInfo:
        return WeatherInfo(4, 4, 0.1, "Cloudy", location_name=location)

    async def get_forecast(self, location: str, target_date: date) -> WeatherInfo:
        return await self.get_today(location)


@pytest.mark.parametrize("scenario", ["conditional", "forecast", "ordinary"])
async def test_saved_design_description_uses_verified_rows_not_free_form_performance_claims(
    postgres_url, monkeypatch, scenario,
):
    settings = get_settings()
    for key, value in {
        "ENABLE_ASK_AIDROBE": True, "ENABLE_ASK_TOOLS": True, "ENABLE_ASK_CONVERSATIONS": True,
        "ENABLE_DESIGNER_SESSIONS": True, "ENABLE_ASK_STRUCTURED_OUTPUT": True, "ENABLE_COST_GUARD": False,
        "ENABLE_PREFERENCE_MEMORY": False, "LLM_PROVIDER": "qwen", "QWEN_API_KEY": "fixture",
        "DURABLE_CANONICAL_ANSWER_STREAM_ENABLED": True,
    }.items():
        monkeypatch.setattr(settings, key, value)
    owner, conv, thread, run = uuid4(), uuid4(), str(uuid4()), str(uuid4())
    questions = {
        "conditional": "预计明天气温4度，这是我提供的条件，不需要查询天气。帮我搭配正式商务服装，包含外套。",
        "forecast": "请查询今天的实际天气，选一套正式商务搭配。",
        "ordinary": "室内正式商务搭配，白色上衣、黑色裤子和黑鞋。",
    }
    question = questions[scenario]
    ordinary = "白色上衣和黑裤保证室内不会太闷，搭配红色围巾更舒适。"
    item_ids: dict[tuple[str, str], str] = {}
    calls = 0
    target: date | None = None

    class Designer:
        async def ask(self, *args, **kwargs):
            raise AssertionError("Unexpected extra model request")

        async def ask_with_tools(
            self, system_prompt: str, question: str, tools: Sequence[ToolSpec], execute: ToolExecutor,
            *, json_mode: bool = False, max_rounds: int = 5,
        ) -> ToolAskAnswer:
            nonlocal calls
            calls += 1
            policy = current_ask_execution_policy()
            assert policy is not None and policy.policy_version == CONVERSATIONAL_TRIP_POLICY_VERSION
            if scenario == "conditional":
                assert target is not None
                assert f"resolved the user's explicit outfit date to {target.isoformat()}" in system_prompt
                wrong_date = target - timedelta(days=1)
                rejected = await execute("update_design_brief", {"when": wrong_date.isoformat()})
                assert rejected.content == {
                    "error": "use the resolved requested date", "target_date": target.isoformat(),
                }
                wrong_goal = await execute("update_design_brief", {"goal": f"Formal outfit {wrong_date.isoformat()}"})
                assert wrong_goal.content["error"] == "use the resolved requested date"
                wrong_echo = await execute("update_design_brief", {"target_date": wrong_date.isoformat()})
                assert wrong_echo.content["error"] == "use the resolved requested date"
            brief = await execute("update_design_brief", {"target_date": target.isoformat()} if target else {})
            assert brief.content["updated"] is True
            if target is not None:
                assert brief.content["target_date"] == target.isoformat()
            assert (brief.content.get("weather_required") is True) == (scenario == "forecast")
            if scenario == "forecast":
                reading = await execute("get_weather", {"when": "today", "place": "Test city"})
                assert reading.content["temperature_c"] == 4
            found = await execute("search_wardrobe", {})
            positions = {(i["category"], i["color_main"]): i["position"] for i in found.content["items"]}
            primary = [positions["top", "white"], positions["bottom", "black"], positions["shoes", "black"]]
            alternative = [positions["top", "white"], positions["bottom", "blue"], positions["shoes", "black"]]
            if scenario != "ordinary":
                primary.append(positions["outerwear", "navy"])
                alternative.append(positions["outerwear", "navy"])
            check = await execute("validate_outfit", {"positions": primary, "alternative_positions": alternative})
            assert check.content["valid"] and check.content["alternative"]["valid"]
            return ToolAskAnswer(json.dumps({
                "answer": ordinary if scenario == "ordinary" else UNSUPPORTED,
                "reply_kind": "outfit", "referenced_items": primary,
            }, ensure_ascii=False), 25, rounds=3)

    engine = create_async_engine(postgres_url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    runtime = RuntimeActivities(
        factory, AidrobePlugin(Designer, lambda: ColdWeather() if scenario == "forecast" else None),
    )
    env = ActivityEnvironment()
    try:
        async with factory.begin() as db:
            db.add(User(id=owner))
            await db.flush()
            db.add(UserSettings(user_id=owner, locale="zh-CN", timezone="UTC", location="Test city"))
            db.add(AskConversation(
                id=conv, user_id=owner, styling_revision=1,
                design_constraints=StylingConstraints(scene="formal").model_dump(mode="json"),
            ))
            for slot, color, material, formal in (
                ("top", "white", "cotton", 90), ("bottom", "black", "wool", 90),
                ("bottom", "blue", "denim", 75), ("outerwear", "navy", "wool", 90),
                ("shoes", "black", "leather", 90),
            ):
                ident = uuid4()
                item_ids[slot, color] = str(ident)
                db.add(WardrobeItem(
                    id=ident, user_id=owner, title="PRIVATE_FIXTURE_TITLE", category=slot, color_main=color,
                    material=material, status="wearable", fit_status="unknown",
                    formality_score=formal, season_tags={"tags": ["all_season"]},
                ))
            await db.flush()
            await admit(db, owner, thread, {
                "threadId": thread, "runId": run,
                "messages": [{"id": "q", "role": "user", "content": question}],
            }, [{"aggregate_type": "ask_conversation", "aggregate_id": str(conv), "expected_revision": 1}],
                run, register_thread=True)
            admission = (await db.execute(text("""
                SELECT workflow_id,created_at FROM agent_runs WHERE tenant_id=:owner AND run_id=:run
            """), {"owner": owner, "run": run})).one()
            workflow = admission.workflow_id
            if scenario in {"conditional", "forecast"}:
                target = admission.created_at.date() + timedelta(days=int(scenario == "conditional"))
        ref = RunRef(str(owner), thread, run, workflow, 0)
        assert await env.run(runtime.prepare, ref) == "ready"
        assert await env.run(runtime.decide, ref) == "committed"
        assert await env.run(runtime.decide, ref) == "committed"
        assert await env.run(runtime.narrate, ref) == "committed"
        assert await env.run(runtime.settle, ref, "committed") == "completed"
        assert calls == 1
        async with runtime.transaction(ref) as db:
            saved = (await db.execute(text("""
                SELECT answer,item_refs,context,tokens_used FROM ask_sessions WHERE user_id=:owner
            """), {"owner": owner})).mappings().one()
            expected = {item_ids["top", "white"], item_ids["bottom", "black"], item_ids["shoes", "black"]}
            if scenario != "ordinary":
                expected.add(item_ids["outerwear", "navy"])
            assert set(saved["item_refs"]) == expected and saved["tokens_used"] == 25
            assert not saved["context"]["failure_reason"]
            if target is not None:
                assert saved["context"]["design_brief"]["constraints"]["target_date"] == target.isoformat()
            answer = saved["answer"]
            if scenario == "ordinary":
                assert "白色棉质上衣" in answer and "黑色羊毛下装" in answer and "黑色皮质鞋子" in answer
                assert "黑白对比" in answer
                assert "红色围巾" not in answer and "不会太闷" not in answer and "保证" not in answer
            else:
                assert "白色棉质上衣" in answer and "藏蓝色羊毛外套" in answer
                assert "不足以确认实际保暖" in answer
                assert target is not None and f"{target.month}月{target.day}日" in answer
                assert "全为羊毛" not in answer and "保证4度" not in answer and "红色羽绒服" not in answer
                assert ("未核实实际天气" in answer) == (scenario == "conditional")
                assert ("搭配检查已参考天气读数" in answer) == (scenario == "forecast")
            messages = (await db.execute(text("""
                SELECT content FROM ask_messages WHERE user_id=:owner AND role='assistant'
            """), {"owner": owner})).scalars().all()
            assert messages == [answer]
            frames = await read_page(db, owner, thread, 0)
            limitations = [frame.payload["content"] for frame in frames
                           if isinstance(frame.payload.get("content"), dict)
                           and frame.payload["content"].get("stage") == "outfit_limits"]
            assert limitations == ([] if scenario == "ordinary" else [
                {"stage": "outfit_limits", "weather_checked": scenario == "forecast"},
            ])
    finally:
        await engine.dispose()
