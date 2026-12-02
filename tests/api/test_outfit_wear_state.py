import json
import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, date, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient
from redis.asyncio import Redis
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from testcontainers.redis import RedisContainer

from app.application.recommendations.generator import RecommendationGenerator
from app.config.settings import Settings
from app.infrastructure.cache.client import get_redis_client
from app.infrastructure.cache.keys import build_user_recommendation_cache_pattern
from app.infrastructure.persistence.models.recommendation import WearHistory
from app.infrastructure.persistence.models.user import UserSettings
from app.infrastructure.persistence.repositories.recommendation_repo import SqlAlchemyRecommendationRepository
from app.infrastructure.persistence.session import get_db_session
from app.presentation.api.v1.routers import recommendations as router
from tests.api.test_today_refresh import _build_app, _seed_user_with_wardrobe

NOW = datetime(2026, 6, 25, 17, tzinfo=UTC)
DAY = date(2026, 6, 26)  # Shanghai is already on Friday when UTC is still on Thursday.
BASE = "/v1/recommendations"


@pytest.fixture(scope="module")
def redis_endpoint() -> Iterator[tuple[str, int]]:
    with RedisContainer("redis:7-alpine") as container:
        yield container.get_container_host_ip(), int(container.get_exposed_port(6379))


async def get_data(client: AsyncClient, path: str) -> dict[str, Any]:
    response = await client.get(BASE + path)
    assert response.status_code == 200, response.text
    return response.json()["data"]


def state(outfit: dict[str, Any], day: date, worn: bool) -> None:
    assert outfit.get("wear_state") == {"worn_date": day.isoformat(), "is_worn": worn}


async def test_two_devices_observe_committed_wear_across_cache_days_and_versions(
    postgres_url: str, db_session: AsyncSession, redis_endpoint: tuple[str, int], monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = create_async_engine(postgres_url)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    settings = Settings(APP_ENV="dev", ENABLE_DATE_AWARE_TODAY=True, ENABLE_TODAY_REFRESH=True,
                        TODAY_REFRESH_DAILY_LIMIT=0)
    app = _build_app(db_session, settings, monkeypatch)
    monkeypatch.setattr(router, "utc_now", lambda: NOW)
    monkeypatch.setattr(router, "schedule_today_recompute", AsyncMock())

    async def request_session() -> AsyncIterator[AsyncSession]:
        async with sessions.begin() as session:
            yield session

    app.dependency_overrides[get_db_session] = request_session
    tomorrow = DAY + timedelta(days=1)
    try:
        async with sessions.begin() as session:
            owner = await _seed_user_with_wardrobe(session)
            other = await _seed_user_with_wardrobe(session)
            for user_id in (owner, other):
                session.add(UserSettings(user_id=user_id, timezone="Asia/Shanghai"))
            generator = RecommendationGenerator(SqlAlchemyRecommendationRepository(session))
            await generator.generate_for_user(owner, DAY, "nightly")
            await generator.generate_for_user(owner, tomorrow, "nightly")
            await generator.generate_for_user(other, DAY, "nightly")

        async with Redis(host=redis_endpoint[0], port=redis_endpoint[1], decode_responses=True) as cache:
            app.dependency_overrides[get_redis_client] = lambda: cache

            def device(user_id: uuid.UUID) -> AsyncClient:
                return AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver",
                                   headers={"X-User-Id": str(user_id)})

            async with device(owner) as first, device(owner) as second, device(other) as foreign:
                cold = await get_data(second, "/today")
                selected = cold["outfits"][0]["outfit_id"]
                path = f"/outfits/{selected}"
                state(cold["outfits"][0], DAY, False)
                (key,) = [key async for key in cache.scan_iter(match=build_user_recommendation_cache_pattern(owner))]
                snapshot = json.loads(await cache.get(key))
                # An old process may finish filling an outdated cache after the wear commits.
                for outfit in snapshot["data"]["outfits"]:
                    outfit.pop("wear_state", None)
                favorite = await first.post(BASE + path + "/favorite")
                assert favorite.status_code == 200
                for client, inserted in ((first, True), (second, False)):
                    marked = await client.post(BASE + path + "/wear", json={})
                    assert marked.status_code == 200, marked.text
                    assert marked.json()["data"] == {
                        "success": True, "worn_date": DAY.isoformat(), "recorded": inserted,
                    }
                async with sessions() as session:
                    assert await session.scalar(select(func.count()).select_from(WearHistory).where(
                        WearHistory.user_id == owner, WearHistory.outfit_id == uuid.UUID(selected),
                        WearHistory.worn_date == DAY,
                    )) == 1

                await cache.set(key, json.dumps(snapshot))
                hits_before = (await cache.info("stats"))["keyspace_hits"]
                hot = await get_data(second, "/today")
                assert (await cache.info("stats"))["keyspace_hits"] > hits_before
                assert [o["outfit_id"] for o in hot["outfits"]] == [o["outfit_id"] for o in cold["outfits"]]
                for outfit in hot["outfits"]:
                    state(outfit, DAY, outfit["outfit_id"] == selected)
                assert hot["outfits"][0]["is_favorited"] is True
                state(await get_data(second, path), DAY, True)
                state((await get_data(second, "/outfits/favorites"))["items"][0], DAY, True)
                await cache.delete(key)
                state((await get_data(second, "/today"))["outfits"][0], DAY, True)

                assert (await foreign.get(BASE + path)).status_code == 404
                assert (await foreign.post(BASE + path + "/wear", json={})).status_code == 404
                for outfit in (await get_data(foreign, "/today"))["outfits"]:
                    state(outfit, DAY, False)
                preview = await get_data(second, f"/today?target_date={tomorrow}")
                planned = preview["outfits"][0]
                state(planned, tomorrow, False)
                ack = await first.post(BASE + f"/outfits/{planned['outfit_id']}/wear",
                                       json={"worn_date": tomorrow.isoformat()})
                assert ack.status_code == 200 and ack.json()["data"]["worn_date"] == tomorrow.isoformat()
                state((await get_data(second, f"/today?target_date={tomorrow}"))["outfits"][0], tomorrow, True)
                state(await get_data(second, f"/outfits/{planned['outfit_id']}"), DAY, False)

                refreshed = await first.post(BASE + "/today/refresh", json={})
                assert refreshed.status_code == 200, refreshed.text
                current = refreshed.json()["data"]
                assert current["revision"] == cold["revision"] + 1
                assert current["outfits"] and selected not in {o["outfit_id"] for o in current["outfits"]}
                for outfit in current["outfits"]:
                    state(outfit, DAY, False)
                state(await get_data(second, path), DAY, True)

                # No daily exists after tomorrow. Reusing tomorrow's outfit must use the viewing day for wear.
                monkeypatch.setattr(router, "utc_now", lambda: NOW + timedelta(days=2))
                fallback = await get_data(second, "/today")
                assert fallback["recommendation_date"] == tomorrow.isoformat()
                assert fallback["outfits"][0]["outfit_id"] == planned["outfit_id"]
                state(fallback["outfits"][0], DAY + timedelta(days=2), False)
    finally:
        await engine.dispose()
