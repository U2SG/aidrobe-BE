"""Equal ranking constraints do not imply equal user intentions."""

import json
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.ports.llm import LlmAnswer
from app.config.settings import Settings
from app.infrastructure.cache.client import get_redis_client
from app.infrastructure.persistence.models.preference_memory import UserPreferenceMemory
from app.infrastructure.persistence.models.recommendation import RecommendationEvent
from app.infrastructure.persistence.repositories.recommendation_repo import SqlAlchemyRecommendationRepository
from app.presentation.api.v1.routers import recommendations as router
from evals.recommendations.replay import replay_exact
from tests.api.test_designer_sessions import _Redis
from tests.api.test_today_refresh import _build_app, _local_today, _seed_user_with_wardrobe


@pytest.mark.parametrize("chip", ["walk", "comfy", None])
async def test_equal_constraints_retain_distinct_provenance(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, chip: str | None,
) -> None:
    user_id = await _seed_user_with_wardrobe(db_session)
    headers = {"X-User-Id": str(user_id)}
    settings = Settings(APP_ENV="dev", ENABLE_TODAY_REFRESH=True, ENABLE_CONTEXT_OVERRIDES=True,
                        ENABLE_TODAY_CONTEXT=True, TODAY_REFRESH_DAILY_LIMIT=0)
    app = _build_app(db_session, settings, monkeypatch)
    cache = _Redis()
    app.dependency_overrides[get_redis_client] = lambda: cache
    private = "private place and appointment"
    source = "chip" if chip else "free_text"
    provenance = {"source": source, **({"chip_id": chip} if chip else {})}
    llm = AsyncMock()
    llm.ask.return_value = LlmAnswer(text='{"constraints":["comfort"]}', tokens_used=1)
    monkeypatch.setattr(router, "llm_service", lambda: llm)
    # An unknown chip in a free-text request must not enter storage or analytics.
    request = {"source": source, "chip_id": chip or "private-unknown-chip", "text": private}
    repo = SqlAlchemyRecommendationRepository(db_session)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver", headers=headers) as client:
        post = await client.post("/v1/recommendations/today/refresh", json={"context_override": request})
        assert post.status_code == 200, post.text
        daily = await repo.get_daily(user_id, _local_today())
        assert daily is not None and daily.context_json is not None and daily.trace is not None
        assert daily.context_json["override"] == provenance
        assert daily.trace.payload["context"]["override"] == provenance
        assert daily.context_json["constraints"] == ["comfort"]
        assert daily.trace.payload["context"]["normalized_constraints"] == ["comfort"]
        event = await db_session.scalar(select(RecommendationEvent).where(
            RecommendationEvent.user_id == user_id, RecommendationEvent.event_type == "context_override_submitted",
        ))
        assert event is not None and event.recommendation_id == daily.id
        assert event.event_metadata == {**provenance, "constraints": ["comfort"]}
        stored = json.dumps([daily.context_json, daily.trace.payload, event.event_metadata])
        assert private not in stored and "private-unknown-chip" not in stored
        first = await client.get("/v1/recommendations/today")
        assert cache.values
        for result in (post, first, await client.get("/v1/recommendations/today")):
            assert result.status_code == 200, result.text
            applied = result.json()["data"]["applied_context"]
            assert (applied["source"], applied.get("chip_id"), applied["constraints"]) == (source, chip, ["comfort"])
            if result is not post:
                assert not applied.get("override_text")
        assert private not in json.dumps(cache.values)
        assert not await db_session.scalar(
            select(UserPreferenceMemory.id).where(UserPreferenceMemory.user_id == user_id)
        )
        settings.ENABLE_CONTEXT_OVERRIDES = False
        hidden = await client.get("/v1/recommendations/today")
        assert hidden.json()["data"]["applied_context"] is None
        settings.ENABLE_CONTEXT_OVERRIDES = True
        plain = await client.post("/v1/recommendations/today/refresh", json={})
        assert plain.status_code == 200, plain.text
        assert plain.json()["data"]["applied_context"] is None
        fresh = await repo.get_daily(user_id, _local_today())
        assert fresh is not None and fresh.trace is not None and fresh.id != daily.id
        assert "override" not in (fresh.context_json or {}) and "override" not in fresh.trace.payload["context"]


async def test_old_anonymous_constraints_are_not_backfilled_as_intent(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_id = await _seed_user_with_wardrobe(db_session)
    settings = Settings(
        APP_ENV="dev", ENABLE_TODAY_REFRESH=True, ENABLE_CONTEXT_OVERRIDES=False, ENABLE_TODAY_CONTEXT=True,
    )
    app = _build_app(db_session, settings, monkeypatch)
    cache = _Redis()
    app.dependency_overrides[get_redis_client] = lambda: cache
    repo = SqlAlchemyRecommendationRepository(db_session)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver", headers={"X-User-Id": str(user_id)}
    ) as client:
        post = await client.post("/v1/recommendations/today/refresh", json={"context_override": {"chip_id": "walk"}})
        assert post.status_code == 200 and post.json()["data"]["applied_context"] is None
        daily = await repo.get_daily(user_id, _local_today())
        assert daily is not None and daily.trace is not None
        assert "override" not in daily.trace.payload["context"] and "override" not in (daily.context_json or {})
        assert (await replay_exact(daily.trace)).status == daily.status
        daily.context_json = {"constraints": ["comfort"]}
        await db_session.flush()
        settings.ENABLE_CONTEXT_OVERRIDES = True
        old = await client.get("/v1/recommendations/today")
        assert old.status_code == 200, old.text
        assert old.json()["data"]["context"]["constraints"] == ["comfort"]
        assert old.json()["data"]["applied_context"] is None

        daily.context_json = {"constraints": ["comfort"], "override": {"source": "chip", "chip_id": "walk"}}
        daily.recommendation_date = _local_today() - timedelta(days=1)
        await db_session.flush()
        monkeypatch.setattr(router, "schedule_today_recompute", AsyncMock())
        fallback = await client.get("/v1/recommendations/today")
        assert fallback.status_code == 200, fallback.text
        assert fallback.json()["data"]["recommendation_date"] == daily.recommendation_date.isoformat()
        assert fallback.json()["data"]["applied_context"] is None
