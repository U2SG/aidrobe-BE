"""The public Ask route accepts only matching, currently wearable outfit references."""

import json
import uuid
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from app.application.ports.ask_process import observe_ask_process
from app.application.ports.llm import ToolAskAnswer, ToolExecutor, ToolSpec, ToolTrace, ToolUse
from app.application.ports.weather import WeatherInfo
from app.bootstrap.container import llm_service
from app.config.settings import Settings
from app.infrastructure.persistence.models.ask_conversation import AskConversation, AskConversationState
from app.infrastructure.persistence.models.user import User, UserSettings
from app.infrastructure.persistence.models.wardrobe import WardrobeItem
from app.infrastructure.persistence.session import get_db_session
from app.presentation.api.v1.routers import ask as ask_router


class _Weather:
    def __init__(self) -> None:
        self.forecast_calls: list[tuple[str, date]] = []

    async def get_forecast(self, location: str, target_date: date) -> WeatherInfo | None:
        self.forecast_calls.append((location, target_date))
        return WeatherInfo(6, 6, 0.8, "小雨")

    async def get_today(self, location: str) -> WeatherInfo:
        raise AssertionError("A future forecast must never read current conditions")


class _ButlerLlm:
    def __init__(self, scenario: str, coat: WardrobeItem) -> None:
        self.scenario = scenario
        self.coat = coat

    async def ask_with_tools(
        self,
        system_prompt: str,
        question: str,
        tools: Sequence[ToolSpec],
        execute: ToolExecutor,
        *,
        json_mode: bool,
        max_rounds: int,
    ) -> ToolAskAnswer:
        assert json_mode
        assert {tool.name for tool in tools} == {"get_weather", "search_wardrobe", "validate_outfit"}

        weather = await execute("get_weather", {"when": "tomorrow"})
        assert weather.content["kind"] == "daily_forecast"
        assert weather.content["condition"] == "小雨"

        search = await execute("search_wardrobe", {"category": "outerwear", "text": "coat", "season": "autumn"})
        assert len(search.content["items"]) == 1
        coat = search.content["items"][0]
        assert self.coat.title not in json.dumps(coat)
        assert str(self.coat.id) not in json.dumps(coat)
        assert "do not send this storage location" not in system_prompt

        # The initial list has a top, bottom, coat and shoes in that order.
        positions = [1, 2, 4]
        cold = await execute("validate_outfit", {"positions": positions, "when": "tomorrow"})
        assert cold.content == {"valid": False, "missing_categories": ["outerwear"]}
        positions.append(coat["position"])

        used = [ToolUse("get_weather", weather.summary), ToolUse("search_wardrobe", search.summary)]
        if self.scenario != "unchecked":
            checked = await execute("validate_outfit", {"positions": positions, "when": "tomorrow"})
            assert checked.content["valid"] is True
            used.append(ToolUse("validate_outfit", checked.summary))
        if self.scenario == "mismatch":
            positions.append(99)
        if self.scenario == "became_dirty":
            self.coat.status = "dirty"

        return ToolAskAnswer(
            text=json.dumps(
                {
                    "answer": "穿衬衫、长裤、夹克和靴子。",
                    "reply_kind": "outfit",
                    "referenced_items": positions,
                },
                ensure_ascii=False,
            ),
            used=used,
            tool_trace=[
                ToolTrace(
                    tool="get_weather",
                    arguments={"when": "tomorrow"},
                    result=weather.content,
                    status="success",
                    duration_ms=7,
                ),
            ],
            tokens_used=123,
            rounds=3,
        )


@pytest.mark.parametrize("scenario", ["approved", "unchecked", "mismatch", "became_dirty"])
async def test_ask_butler_releases_only_the_checked_outfit(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, scenario: str
) -> None:
    owner = User(id=uuid.uuid4())
    other = User(id=uuid.uuid4())
    db_session.add_all([owner, other])
    await db_session.flush()
    db_session.add(UserSettings(user_id=owner.id, timezone="UTC", location="Shanghai"))
    # Only the coat with matching title, ownership, availability and season should be returned.
    items = [
        WardrobeItem(user_id=owner.id, title=category, category=category, color_main="black")
        for category in ("top", "bottom", "shoes")
    ]
    coat = WardrobeItem(
        user_id=owner.id,
        title="Private Coat Title",
        category="outerwear",
        color_main="blue",
        location="do not send this storage location",
    )
    items.append(coat)
    db_session.add_all(items)
    for user, status, seasons, deleted in (
        (other, "wearable", None, None),
        (owner, "dirty", None, None),
        (owner, "wearable", {"tags": ["summer"]}, None),
        (owner, "wearable", None, datetime.now(UTC)),
    ):
        db_session.add(
            WardrobeItem(
                user_id=user.id,
                title="Other coat",
                category="outerwear",
                color_main="brown",
                status=status,
                season_tags=seasons,
                deleted_at=deleted,
            )
        )
    await db_session.flush()

    settings = Settings(
        APP_ENV="dev", ENABLE_ASK_AIDROBE=True, ENABLE_ASK_TOOLS=True,
        ENABLE_ASK_STRUCTURED_OUTPUT=True, ENABLE_ASK_CONVERSATIONS=True,
    )
    monkeypatch.setattr(ask_router, "get_settings", lambda: settings)
    monkeypatch.setattr(ask_router.ask_uc, "get_settings", lambda: settings)
    weather = _Weather()
    await db_session.commit()
    assert isinstance(db_session.bind, AsyncConnection)
    await db_session.bind.commit()

    app = FastAPI()
    app.dependency_overrides[get_db_session] = lambda: db_session
    app.dependency_overrides[llm_service] = lambda: _ButlerLlm(scenario, coat)
    app.dependency_overrides[ask_router._ask_weather_service] = lambda: weather
    app.include_router(ask_router.router)

    observations = []

    async def observe(kind, content):
        observations.append((kind, content))

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        with observe_ask_process(observe):
            resp = await client.post(
                "/v1/ask", headers={"X-User-Id": str(owner.id)}, json={"question": "明天下雨怎么穿？"}
            )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        history = await client.get("/v1/ask/history", headers={"X-User-Id": str(owner.id)})
        conversation = await client.get(
            f"/v1/ask/conversations/{data['conversation_id']}", headers={"X-User-Id": str(owner.id)}
        )

    facts = [content for kind, content in observations if kind == "aidrobe.ask_evidence"]
    prepared = facts[0]
    assert prepared["stage"] == "context_prepared"
    assert prepared["count"] == 5
    assert prepared["preference_count"] == 0
    assert prepared["has_history"] is False
    assert {"stage": "weather_read", "kind": "forecast"} in facts
    search = next(fact for fact in facts if fact["stage"] == "wardrobe_search")
    assert search["count"] == 1
    assert search["category"] == "outerwear"
    assert set(search["filters"]) == {"category", "season", "fit", "name"}
    assert {"stage": "candidate_rejected", "reason": "weather"} in facts
    if scenario != "unchecked":
        check = next(fact for fact in facts if fact["stage"] == "candidate_validated")
        assert check["count"] == 4
        assert set(check["criteria"]) == {"wearable", "completeness", "season", "weather"}
    if scenario == "approved":
        assert any(fact["stage"] == "reply_checked" for fact in facts)
    else:
        assert not any(fact["stage"] == "reply_checked" for fact in facts)
    assert "Private Coat Title" not in json.dumps(facts)
    assert "Shanghai" not in json.dumps(facts)

    [(location, forecast_date)] = weather.forecast_calls
    assert location == "Shanghai"
    assert forecast_date == datetime.now(UTC).date() + timedelta(days=1)
    assert data["tokens_used"] == 123
    assert data["used"][0]["tool"] == "get_weather"
    assert data["answer"].startswith(data["used"][0]["summary"])
    assert data["weather_contexts"] == [{
        "date": forecast_date.isoformat(),
        "location_name": "Shanghai",
        "kind": "daily_forecast",
        "temperature_c": 6.0,
        "condition": "小雨",
        "rain_probability": 0.8,
        "feels_like_c": None,
        "summary": data["used"][0]["summary"],
    }]
    assert "place" not in data["weather_contexts"][0], "Never expose the provider lookup key"
    assert history.status_code == conversation.status_code == 200
    assert history.json()[0]["weather_contexts"] == data["weather_contexts"]
    assistant = next(message for message in conversation.json()["messages"] if message["role"] == "assistant")
    assert assistant["weather_contexts"] == data["weather_contexts"]
    if scenario == "approved":
        assert set(data["item_refs"]) == {str(item.id) for item in items}
        assert {snap["item_id"] for snap in data["item_ref_snapshots"]} == set(data["item_refs"])
        assert data["answer"].endswith("穿衬衫、长裤、夹克和靴子。")
    else:
        assert data["item_refs"] == data["item_ref_snapshots"] == []
        assert "没能核实" in data["answer"]


def test_weather_context_projection_rejects_failed_and_malformed_tool_results() -> None:
    valid = {
        "date": "2026-12-08",
        "place": "31.2304,121.4737",
        "location_name": "上海",
        "kind": "daily_forecast",
        "temperature_c": 16,
        "condition": "小雨",
        "rain_probability": 0.7,
    }
    traces = [
        ToolTrace("get_weather", {}, valid, "error", 4),
        ToolTrace("get_weather", {}, {"error": "weather unavailable"}, "error", 4),
        ToolTrace("get_weather", {}, valid, "success", 4),
        ToolTrace("get_weather", {}, {**valid, "temperature_c": float("nan")}, "success", 4),
        ToolTrace("get_weather", {}, valid, "success", 4),
    ]
    used = [
        ToolUse("get_weather", "上海 · 12月8日预报 · 小雨 16°C"),
        ToolUse("get_weather", "非法温度摘要"),
        ToolUse("get_weather", "重复的天气摘要"),
    ]

    projected = ask_router._weather_contexts_from_trace(traces, used)
    assert len(projected) == 1
    assert projected[0].location_name == "上海"
    assert projected[0].temperature_c == 16
    assert projected[0].summary == "上海 · 12月8日预报 · 小雨 16°C"
    assert not hasattr(projected[0], "place"), "Provider lookup keys must not leave the server"


async def test_refocusing_a_previously_rejected_piece_takes_effect_this_turn(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = User(id=uuid.uuid4())
    db_session.add(owner)
    await db_session.flush()
    items = [WardrobeItem(user_id=owner.id, title=category, category=category, color_main="black")
             for category in ("top", "bottom", "shoes")]
    db_session.add_all(items)
    conversation = AskConversation(user_id=owner.id)
    db_session.add(conversation)
    await db_session.flush()
    item_id, conversation_id = items[0].id, conversation.id
    db_session.add(AskConversationState(conversation_id=conversation_id, user_id=owner.id,
                                        rejected_item_ids=[str(item_id)]))
    await db_session.commit()
    assert isinstance(db_session.bind, AsyncConnection)
    await db_session.bind.commit()
    settings = Settings(APP_ENV="dev", ENABLE_ASK_AIDROBE=True, ENABLE_ASK_TOOLS=True,
                        ENABLE_ASK_STRUCTURED_OUTPUT=True, ENABLE_ASK_CONVERSATIONS=True)
    monkeypatch.setattr(ask_router, "get_settings", lambda: settings)
    monkeypatch.setattr(ask_router.ask_uc, "get_settings", lambda: settings)

    class Refocused:
        async def ask_with_tools(
            self, system_prompt: str, question: str, tools: Sequence[ToolSpec], execute: ToolExecutor,
            *, json_mode: bool, max_rounds: int,
        ) -> ToolAskAnswer:
            search = await execute("search_wardrobe", {"category": "top"})
            assert len(search.content["items"]) == 1
            assert search.content["items"][0]["position"] == 1
            checked = await execute("validate_outfit", {"positions": [1, 2, 3]})
            assert checked.content["valid"] is True
            return ToolAskAnswer(json.dumps({
                "answer": "这次围绕这件上衣搭配。", "reply_kind": "outfit", "referenced_items": [1, 2, 3],
            }), 4)

    app = FastAPI()
    app.dependency_overrides[get_db_session] = lambda: db_session
    app.dependency_overrides[llm_service] = lambda: Refocused()
    app.dependency_overrides[ask_router._ask_weather_service] = lambda: None
    app.include_router(ask_router.router)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        response = await client.post("/v1/ask", headers={"X-User-Id": str(owner.id)}, json={
            "question": "再试试这件上衣", "focused_item_id": str(item_id), "conversation_id": str(conversation_id),
        })
    assert response.status_code == 200, response.text
    assert str(item_id) in response.json()["item_refs"]
    state = await db_session.scalar(select(AskConversationState).where(
        AskConversationState.conversation_id == conversation_id,
    ))
    assert state is not None and str(item_id) not in (state.rejected_item_ids or [])


@pytest.mark.parametrize("reply_kind, count, expected_count", [
    ("item_advice", 1, 1),
    ("item_advice", 2, 0),
    ("outfit", 1, 0),
])
async def test_explicit_single_piece_ask_scopes_tools_and_references(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, reply_kind: str, count: int, expected_count: int,
) -> None:
    owner = User(id=uuid.uuid4())
    db_session.add(owner)
    await db_session.flush()
    db_session.add(UserSettings(user_id=owner.id, timezone="UTC", location="Shanghai"))
    items = [
        WardrobeItem(user_id=owner.id, title=category, category=category, color_main="black")
        for category in ("top", "bottom", "shoes")
    ]
    db_session.add_all(items)
    await db_session.commit()
    assert isinstance(db_session.bind, AsyncConnection)
    await db_session.bind.commit()
    # Durable Run always carries the conversation's optimistic-concurrency
    # revision, even when this is an ordinary Ask rather than a design session.
    from app.infrastructure.persistence.repositories.ask_conversation_repo import (
        SqlAlchemyAskConversationRepository,
    )
    conversation = await SqlAlchemyAskConversationRepository(db_session).create_conversation(
        user_id=owner.id, title="ordinary Ask with a durable revision",
    )
    await db_session.commit()
    await db_session.bind.commit()

    settings = Settings(
        APP_ENV="dev", ENABLE_ASK_AIDROBE=True, ENABLE_ASK_TOOLS=True,
        ENABLE_ASK_STRUCTURED_OUTPUT=True, ENABLE_ASK_CONVERSATIONS=True,
    )
    monkeypatch.setattr(ask_router, "get_settings", lambda: settings)
    monkeypatch.setattr(ask_router.ask_uc, "get_settings", lambda: settings)
    weather = _Weather()

    class SinglePiece:
        async def ask_with_tools(
            self, system_prompt: str, question: str, tools: Sequence[ToolSpec], execute: ToolExecutor,
            *, json_mode: bool, max_rounds: int,
        ) -> ToolAskAnswer:
            assert json_mode
            assert {tool.name for tool in tools} == {"get_weather", "search_wardrobe"}
            assert "本轮只推荐一件真实可穿的衣物" in system_prompt
            assert "validate_outfit" not in system_prompt
            forecast = await execute("get_weather", {"when": "tomorrow"})
            tops = await execute("search_wardrobe", {"category": "top"})
            assert len(tops.content["items"]) == 1
            position = tops.content["items"][0]["position"]
            other_position = 2 if position != 2 else 3
            refs = [position] if count == 1 else [position, other_position]
            return ToolAskAnswer(
                text=json.dumps({
                    "answer": "推荐黑色上衣。", "reply_kind": reply_kind, "referenced_items": refs,
                }, ensure_ascii=False),
                tokens_used=123, rounds=3,
                used=[ToolUse("get_weather", forecast.summary), ToolUse("search_wardrobe", tops.summary)],
                tool_trace=[ToolTrace(
                    tool="get_weather", arguments={"when": "tomorrow"}, result=forecast.content,
                    status="success", duration_ms=7,
                )],
            )

    app = FastAPI()
    app.dependency_overrides[get_db_session] = lambda: db_session
    app.dependency_overrides[llm_service] = lambda: SinglePiece()
    app.dependency_overrides[ask_router._ask_weather_service] = lambda: weather
    app.include_router(ask_router.router)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        response = await client.post("/v1/ask", headers={"X-User-Id": str(owner.id)}, json={
            "question": "结合明天天气，只推荐一件上衣，不要推荐整套搭配",
            "conversation_id": str(conversation.id),
            "expected_revision": 0,
        })
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["conversation_id"] == str(conversation.id)
    assert body.get("design_brief") is None and body.get("styling") is None
    assert len(body["item_refs"]) == expected_count
    if expected_count:
        assert body["item_refs"] == [str(items[0].id)]
    assert len(body["weather_contexts"]) == 1
    assert body["tokens_used"] == 123


async def test_single_piece_multi_turn_compact_contract_remembers_then_forgets_preference(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.infrastructure.persistence.repositories.preference_memory_repo import (
        SqlAlchemyPreferenceMemoryRepository,
    )

    owner = User(id=uuid.uuid4())
    db_session.add(owner)
    await db_session.flush()
    db_session.add(UserSettings(user_id=owner.id, timezone="UTC", location="Shanghai"))
    items = [
        WardrobeItem(user_id=owner.id, title=category, category=category, color_main="black")
        for category in ("top", "bottom", "shoes")
    ]
    db_session.add_all(items)
    await db_session.commit()
    assert isinstance(db_session.bind, AsyncConnection)
    await db_session.bind.commit()

    settings = Settings(
        APP_ENV="dev", ENABLE_ASK_AIDROBE=True, ENABLE_ASK_TOOLS=True,
        ENABLE_ASK_STRUCTURED_OUTPUT=True, ENABLE_ASK_CONVERSATIONS=True,
        ENABLE_PREFERENCE_MEMORY=True,
    )
    monkeypatch.setattr(ask_router, "get_settings", lambda: settings)
    monkeypatch.setattr(ask_router.ask_uc, "get_settings", lambda: settings)

    class MultiTurnSinglePiece:
        calls = 0
        second_prompt = ""

        async def ask_with_tools(
            self, system_prompt: str, question: str, tools: Sequence[ToolSpec], execute: ToolExecutor,
            *, json_mode: bool, max_rounds: int,
        ) -> ToolAskAnswer:
            assert json_mode
            assert {tool.name for tool in tools} == {"get_weather", "search_wardrobe"}
            assert next(tool for tool in tools if tool.name == "get_weather").max_successful_calls == 1
            assert next(tool for tool in tools if tool.name == "search_wardrobe").max_successful_calls == 1
            assert "reply_kind" in system_prompt and "trip_intent" in system_prompt
            assert "rejected_focused_item" in system_prompt
            self.calls += 1
            if self.calls == 1:
                assert "AVOID BY DEFAULT" not in system_prompt
                search = await execute("search_wardrobe", {"category": "top"})
                position = search.content["items"][0]["position"]
                payload = {
                    "answer": "我会避开宽松衬衫。",
                    "reply_kind": "item_advice",
                    "referenced_items": [position],
                    "stated_preferences": [{
                        "type": "fit", "value": "oversized shirts", "polarity": "negative",
                        "evidence_text": "我不喜欢宽松衬衫",
                    }],
                    "conversation_deltas": {
                        "reasoning": "遵循用户明确表达的单品偏好",
                        "applied_constraints": ["只推荐一件上衣"],
                        "rejected_focused_item": False,
                    },
                    "trip_intent": {"is_trip": False, "duration_days": None},
                }
            else:
                self.second_prompt = system_prompt
                assert "oversized shirts" in system_prompt
                assert "只推荐一件上衣" in system_prompt
                search = await execute("search_wardrobe", {"category": "top"})
                position = search.content["items"][0]["position"]
                payload = {
                    "answer": "已按你的新要求调整。",
                    "reply_kind": "item_advice",
                    "referenced_items": [position],
                    "stated_preferences": [{
                        "operation": "forget", "type": "fit", "value": "oversized shirts",
                        "polarity": "neutral", "evidence_text": "请忘记我不喜欢宽松衬衫",
                    }],
                    "conversation_deltas": {
                        "reasoning": "撤回之前的宽松版型厌恶",
                        "applied_constraints": ["休闲场合"],
                        "rejected_focused_item": False,
                    },
                    "trip_intent": {"is_trip": False, "duration_days": None},
                }
            return ToolAskAnswer(
                text=json.dumps(payload, ensure_ascii=False),
                tokens_used=180, rounds=2,
                used=[ToolUse("search_wardrobe", search.summary)],
            )

    llm = MultiTurnSinglePiece()
    app = FastAPI()
    app.dependency_overrides[get_db_session] = lambda: db_session
    app.dependency_overrides[llm_service] = lambda: llm
    app.dependency_overrides[ask_router._ask_weather_service] = lambda: None
    app.include_router(ask_router.router)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        first = await client.post("/v1/ask", headers={"X-User-Id": str(owner.id)}, json={
            "question": "我不喜欢宽松衬衫，只推荐一件上衣。",
        })
        assert first.status_code == 200, first.text
        conversation_id = first.json()["conversation_id"]
        second = await client.post("/v1/ask", headers={"X-User-Id": str(owner.id)}, json={
            "question": "请忘记我不喜欢宽松衬衫，再只推荐一件休闲上衣。",
            "conversation_id": conversation_id,
        })
    assert second.status_code == 200, second.text
    assert second.json()["conversation_id"] == conversation_id
    assert llm.calls == 2
    assert "oversized shirts" in llm.second_prompt

    preferences = SqlAlchemyPreferenceMemoryRepository(db_session)
    assert await preferences.list_live(owner.id) == []
    state = await db_session.scalar(select(AskConversationState).where(
        AskConversationState.conversation_id == uuid.UUID(conversation_id),
    ))
    assert state is not None
    assert "只推荐一件上衣" in (state.active_constraints or [])
    assert "休闲场合" in (state.active_constraints or [])
    conversation = await db_session.scalar(select(AskConversation).where(
        AskConversation.id == uuid.UUID(conversation_id),
    ))
    assert conversation is not None and conversation.message_count == 4
