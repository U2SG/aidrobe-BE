"""Today learns a swap's reason only once its final version was worn."""

import uuid
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.recommendations import generator, refresh_today
from app.common.enums import RecommendationEventType
from app.config.settings import Settings
from app.infrastructure.cache.client import get_redis_client
from app.infrastructure.persistence.models.ask_conversation import AskStylingRevision
from app.infrastructure.persistence.models.recommendation import RecommendationEvent
from app.infrastructure.persistence.models.wardrobe import WardrobeItem
from app.infrastructure.persistence.repositories.preference_memory_repo import SqlAlchemyPreferenceMemoryRepository
from app.infrastructure.persistence.repositories.recommendation_repo import SqlAlchemyRecommendationRepository
from app.presentation.api.v1.routers import recommendations as router
from evals.recommendations.replay import load_replay_input, replay_exact, run_replay_input
from tests.api.test_designer_sessions import _Redis
from tests.api.test_today_refresh import _build_app, _seed_user_with_wardrobe

EVENT_TYPE = RecommendationEventType.OUTFIT_SWAP_COMMITTED.value
Scenario = tuple[AsyncClient, uuid.UUID, Settings, datetime, Callable[[datetime], None]]


@pytest.fixture
async def scenario(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> Scenario:
    settings = Settings(
        APP_ENV="dev", DEFAULT_TIMEZONE="UTC", ENABLE_TODAY_REFRESH=True,
        ENABLE_CONTEXT_OVERRIDES=True, ENABLE_DESIGNER_SESSIONS=True, ENABLE_FEEDBACK_LEARNING=True,
        ENABLE_TODAY_REASONING=True, TODAY_REFRESH_DAILY_LIMIT=0,
    )
    app = _build_app(db_session, settings, monkeypatch)
    cache = _Redis()
    app.dependency_overrides[get_redis_client] = lambda: cache
    monkeypatch.setattr(generator, "get_settings", lambda: settings)
    monkeypatch.setattr(router, "llm_service", lambda: None)
    monkeypatch.setattr(refresh_today, "llm_service", lambda: None)
    monkeypatch.setattr(refresh_today, "weather_service", lambda: None)
    first_day = datetime.now(UTC)

    def set_clock(now: datetime) -> None:
        monkeypatch.setattr(router, "utc_now", lambda: now)

    set_clock(first_day)
    user_id = await _seed_user_with_wardrobe(db_session)
    return (
        AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver",
            headers={"X-User-Id": str(user_id)},
        ),
        user_id, settings, first_day, set_clock,
    )


async def _feedback_swaps(session: AsyncSession, user_id: uuid.UUID) -> list[RecommendationEvent]:
    return list(await session.scalars(select(RecommendationEvent).where(
        RecommendationEvent.user_id == user_id, RecommendationEvent.event_type == EVENT_TYPE,
    )))


async def _refresh(client: AsyncClient, chip: str | None = "meeting", *, scene: str | None = None) -> dict:
    response = await client.post(
        "/v1/recommendations/today/refresh",
        params={"scene": scene} if scene else None,
        json={"context_override": {"chip_id": chip}} if chip else {},
    )
    assert response.status_code == 200, response.text
    return response.json()["data"]


def _item(outfit: dict, category: str) -> str:
    return next(item["item_id"] for item in outfit["items"] if item["category"] == category)


async def _replacement_request(
    session: AsyncSession, user_id: uuid.UUID, old_id: str, category: str = "top",
) -> dict:
    new_id = await session.scalar(select(WardrobeItem.id).where(
        WardrobeItem.user_id == user_id, WardrobeItem.category == category,
        WardrobeItem.id != uuid.UUID(old_id),
    ))
    assert new_id is not None
    return {"request_id": str(uuid.uuid4()), "item_id": old_id, "replacement_item_id": str(new_id)}


async def _post_swap(client: AsyncClient, outfit_id: str, payload: dict) -> dict:
    response = await client.post(f"/v1/recommendations/outfits/{outfit_id}/revisions", json=payload)
    assert response.status_code == 200, response.text
    return response.json()["outfit"]


async def _wear(client: AsyncClient, outfit: dict, when: datetime) -> bool:
    response = await client.post(
        f"/v1/recommendations/outfits/{outfit['outfit_id']}/wear", json={"worn_date": when.date().isoformat()},
    )
    assert response.status_code == 200, response.text
    return response.json()["data"]["recorded"]


async def test_formal_swap_wear_changes_next_pick_and_replays(db_session: AsyncSession, scenario: Scenario) -> None:
    client, user_id, settings, day_one, set_clock = scenario
    day_two = day_one + timedelta(days=1)
    repo = SqlAlchemyRecommendationRepository(db_session)
    async with client:
        day_one_result = await _refresh(client)
        base = day_one_result["outfits"][0]
        old_id = _item(base, "top")
        payload = await _replacement_request(db_session, user_id, old_id)
        payload["swap_reason"] = "too_casual"
        path = f"/v1/recommendations/outfits/{base['outfit_id']}/revisions"
        assert (await client.post(path, json={**payload, "replacement_item_id": old_id})).status_code == 422
        assert (await client.post(path, json={**payload, "swap_reason": "too_warm"})).status_code == 422
        forged = await client.post("/v1/recommendations/events", json={
            "event_type": EVENT_TYPE, "signal_strength": "strong", "source_surface": "today",
        })
        assert forged.status_code == 422
        assert not await _feedback_swaps(db_session, user_id)

        swapped = await _post_swap(client, base["outfit_id"], payload)
        assert await _post_swap(client, base["outfit_id"], payload) == swapped
        assert (await client.post(path, json={**payload, "swap_reason": None})).status_code == 409
        assert (await client.post(path, json={**payload, "request_id": str(uuid.uuid4())})).status_code == 409
        (event,) = await _feedback_swaps(db_session, user_id)
        assert str(event.recommendation_id) == day_one_result["recommendation_id"]
        assert str(event.outfit_id) == swapped["outfit_id"]
        assert str(event.item_id) == old_id
        revision = await db_session.scalar(select(AskStylingRevision).where(
            AskStylingRevision.request_id == uuid.UUID(payload["request_id"]),
        ))
        assert revision is not None
        assert event.event_metadata == {
            "revision_id": str(revision.id), "before_outfit_id": base["outfit_id"],
            "replacement_item_id": payload["replacement_item_id"], "role": "top",
            "target_date": day_one.date().isoformat(), "formal_constraint": "formal", "swap_reason": "too_casual",
        }

        # Another edit can omit the field and retain the top's evidence.
        db_session.add(WardrobeItem(user_id=user_id, title="Spare", category="shoes", color_main="brown"))
        await db_session.flush()
        shoes = await _replacement_request(db_session, user_id, _item(swapped, "shoes"), "shoes")
        final = await _post_swap(client, swapped["outfit_id"], shoes)
        assert await _post_swap(client, swapped["outfit_id"], {**shoes, "swap_reason": None}) == final
        assert await _wear(client, final, day_one)
        assert not await _wear(client, final, day_one)
        today = (await client.get("/v1/recommendations/today")).json()["data"]
        assert today["applied_context"]["constraints"] == ["formal"]

        set_clock(day_two)
        learned = await _refresh(client)
        assert _item(learned["outfits"][0], "top") == payload["replacement_item_id"]
        assert learned["outfits"][0]["reasoning"][0]["type"] == "feedback"
        daily = await repo.get_daily(user_id, day_two.date())
        assert daily is not None and daily.trace is not None
        trace = daily.trace
        replay = await replay_exact(trace)
        replay_input = load_replay_input(trace)
        (penalty,) = replay_input.parameters.formal_swap_penalties
        assert (penalty.item_id, penalty.event_ids, penalty.penalty) == (old_id, (str(event.id),), 0.5)
        assert replay.outfits[0].item_ids[0] == payload["replacement_item_id"]
        no_swap = await run_replay_input(
            replay_input, parameters=replace(replay_input.parameters, formal_swap_penalties=()),
        )
        assert no_swap.outfits[0].item_ids[0] == old_id

        for chip, scene in ((None, "casual"), (None, None)):
            result = await _refresh(client, chip, scene=scene)
            contextual = await repo.get_daily(user_id, day_two.date())
            assert contextual is not None and contextual.trace is not None
            assert not load_replay_input(contextual.trace).parameters.formal_swap_penalties
            settings.ENABLE_FEEDBACK_LEARNING = False
            control = await _refresh(client, chip, scene=scene)
            settings.ENABLE_FEEDBACK_LEARNING = True
            assert _item(result["outfits"][0], "top") == _item(control["outfits"][0], "top")
            assert all(reason["type"] != "feedback" for reason in result["outfits"][0]["reasoning"])

        settings.ENABLE_FEEDBACK_LEARNING = False
        assert _item((await _refresh(client))["outfits"][0], "top") == old_id
        settings.ENABLE_FEEDBACK_LEARNING = True

        other_user = await _seed_user_with_wardrobe(db_session)
        client.headers["X-User-Id"] = str(other_user)
        await _refresh(client)
        other = await repo.get_daily(other_user, day_two.date())
        assert other is not None and other.trace is not None
        assert not load_replay_input(other.trace).parameters.formal_swap_penalties
        client.headers["X-User-Id"] = str(user_id)

        set_clock(day_one)
        undo = await client.delete(f"/v1/recommendations/outfits/{final['outfit_id']}/wear")
        assert undo.status_code == 200 and undo.json()["data"]["removed"]
        set_clock(day_two)
        undone = await _refresh(client)
        assert _item(undone["outfits"][0], "top") == old_id
        assert all(reason["type"] != "feedback" for reason in undone["outfits"][0]["reasoning"])


@pytest.mark.parametrize("case", [
    "no_reason", "favorite_only", "not_worn", "wrong_day", "swapped_back",
    "casual_source", "unknown_source", "expired", "memory_cleared", "deleted_item",
])
async def test_swap_without_current_worn_evidence_has_no_penalty(
    db_session: AsyncSession, scenario: Scenario, case: str,
) -> None:
    client, user_id, _, day_one, set_clock = scenario
    day_two = day_one + timedelta(days=1)
    async with client:
        source_chip = "comfy" if case == "casual_source" else None if case == "unknown_source" else "meeting"
        original = (await _refresh(client, source_chip))["outfits"][0]
        old_id = _item(original, "top")
        payload = await _replacement_request(db_session, user_id, old_id)
        if case != "no_reason":
            payload["swap_reason"] = "too_casual"
        swapped = await _post_swap(client, original["outfit_id"], payload)

        if case == "favorite_only":
            favorite = await client.post(f"/v1/recommendations/outfits/{swapped['outfit_id']}/favorite")
            assert favorite.status_code == 200
        elif case != "not_worn":
            assert await _wear(client, swapped, day_two if case == "wrong_day" else day_one)

        if case == "swapped_back":
            final = await _post_swap(client, swapped["outfit_id"], {
                "request_id": str(uuid.uuid4()), "item_id": payload["replacement_item_id"],
                "replacement_item_id": old_id, "swap_reason": "too_casual",
            })
            assert await _wear(client, final, day_one)
        elif case == "expired":
            (event,) = await _feedback_swaps(db_session, user_id)
            event.created_at -= timedelta(days=15)
        elif case == "memory_cleared":
            await SqlAlchemyPreferenceMemoryRepository(db_session).soft_delete_all_live(user_id)
        elif case == "deleted_item":
            old = await db_session.get(WardrobeItem, uuid.UUID(old_id))
            assert old is not None
            old.deleted_at = day_one
        await db_session.flush()

        set_clock(day_two)
        result = await _refresh(client)
        daily = await SqlAlchemyRecommendationRepository(db_session).get_daily(user_id, day_two.date())
        assert daily is not None and daily.trace is not None
        assert not load_replay_input(daily.trace).parameters.formal_swap_penalties
        assert all(reason["type"] != "feedback" for reason in result["outfits"][0]["reasoning"])
