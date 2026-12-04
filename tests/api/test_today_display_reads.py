import json
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, inspect, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.recommendations.generator import RecommendationGenerator
from app.config.settings import Settings
from app.infrastructure.cache.client import get_redis_client
from app.infrastructure.persistence.models.async_job import AsyncJob
from app.infrastructure.persistence.models.operation_log import OperationLog
from app.infrastructure.persistence.models.user import UserSettings
from app.infrastructure.persistence.repositories.recommendation_repo import SqlAlchemyRecommendationRepository
from evals.recommendations.replay import replay_exact
from tests.api.test_designer_sessions import _Redis
from tests.api.test_today_refresh import _build_app, _seed_user_with_wardrobe


@pytest.fixture
async def display_wardrobe(db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> tuple[UUID, date]:
    now = datetime(2026, 7, 14, 20, tzinfo=UTC)
    zone = ZoneInfo("Asia/Shanghai")
    monkeypatch.setattr("app.presentation.api.v1.routers.recommendations.utc_now", lambda: now)
    monkeypatch.setattr("app.application.recommendations.background.utc_now", lambda: now)
    monkeypatch.setattr("app.application.recommendations.generator.utc_now", lambda: now)
    user_id = await _seed_user_with_wardrobe(db_session)
    db_session.add(UserSettings(user_id=user_id, timezone=zone.key))
    await db_session.flush()
    return user_id, now.astimezone(zone).date()


@asynccontextmanager
async def _selects(session: AsyncSession) -> AsyncIterator[list[str]]:
    statements: list[str] = []
    connection = (await session.connection()).sync_connection

    def record(conn: Any, cursor: Any, statement: str, *args: Any) -> None:
        sql = " ".join(statement.lower().split())
        if sql.startswith("select"):
            statements.append(sql)

    event.listen(connection, "before_cursor_execute", record)
    try:
        yield statements
    finally:
        event.remove(connection, "before_cursor_execute", record)


def _assert_no_trace_payload(statements: list[str]) -> None:
    assert not any(re.search(r"\brecommendation_traces(?:_\d+)?\.payload\b", sql) for sql in statements)


def _assert_display_reads(statements: list[str], *, daily_graphs: int) -> None:
    _assert_no_trace_payload(statements)
    # Exclude the small revision-ID probe and the per-outfit action query.
    assert sum("daily_recommendations.generation_source" in sql.partition(" from ")[0]
               for sql in statements) <= daily_graphs
    assert sum("where outfits.daily_recommendation_id in (" in sql for sql in statements) <= 1
    assert sum("where outfit_items.outfit_id in (" in sql for sql in statements) <= 1


@pytest.mark.parametrize("scenario", ["current", "legacy_without_trace", "historical_fallback", "tomorrow"])
async def test_cold_display_preserves_identity_queue_and_full_trace(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, display_wardrobe: tuple[UUID, date], scenario: str,
) -> None:
    user_id, today = display_wardrobe
    fallback = scenario == "historical_fallback"
    tomorrow = scenario == "tomorrow"
    day = today + timedelta(days={"historical_fallback": -1, "tomorrow": 1}.get(scenario, 0))
    repo = SqlAlchemyRecommendationRepository(db_session)
    daily = await RecommendationGenerator(repo).generate_for_user(
        user_id, day, "tomorrow_preview" if tomorrow else "nightly_fallback",
    )
    if fallback:
        daily.is_current = False
    if scenario == "legacy_without_trace":
        daily.trace = None
    await db_session.flush()
    expected_id = str(daily.id)
    trace_id = str(daily.trace.id) if daily.trace else None
    db_session.expunge_all()

    app = _build_app(db_session, Settings(APP_ENV="dev", ENABLE_DATE_AWARE_TODAY=True), monkeypatch)
    cache = _Redis()
    app.dependency_overrides[get_redis_client] = lambda: cache
    params = {"target_date": day.isoformat()} if tomorrow else {}
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver", headers={"X-User-Id": str(user_id)},
    ) as client:
        async with _selects(db_session) as statements:
            response = await client.get("/v1/recommendations/today", params=params)
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["recommendation_id"] == expected_id and data["trace_id"] == trace_id
    assert data["recommendation_date"] == day.isoformat() and data["outfits"]
    _assert_display_reads(statements, daily_graphs=2 if fallback else 1)
    opened = await db_session.scalar(select(OperationLog.properties).where(
        OperationLog.user_id == user_id, OperationLog.event == "app_open",
    ))
    assert opened and opened["had_cache"] == (not fallback)
    queued = await db_session.scalar(select(AsyncJob.id).where(
        AsyncJob.user_id == user_id, AsyncJob.job_type == "recommendation_recompute", AsyncJob.status == "queued",
    ))
    assert (queued is not None) == fallback and bool(cache.values) == (not fallback)

    read = repo.get_latest_before if fallback else repo.get_daily
    read_day = today if fallback else day
    display = await read(user_id, read_day, for_display=True)
    assert display is not None
    if trace_id:
        assert display.trace and "payload" in inspect(display.trace).unloaded
    full = await read(user_id, read_day)
    assert full is display
    if trace_id:
        assert full.trace is not None and str(full.trace.id) == trace_id
        assert (await replay_exact(full.trace)).status == data["status"]
    else:
        assert full.trace is None


async def test_refresh_returns_new_trace_id_without_reading_back_its_payload(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, display_wardrobe: tuple[UUID, date],
) -> None:
    user_id, today = display_wardrobe
    repo = SqlAlchemyRecommendationRepository(db_session)
    before = await RecommendationGenerator(repo).generate_for_user(user_id, today, "nightly_fallback")
    assert before.trace
    old_trace_id = before.trace.id
    db_session.expunge_all()
    app = _build_app(db_session, Settings(APP_ENV="dev", ENABLE_TODAY_REFRESH=True), monkeypatch)
    app.dependency_overrides[get_redis_client] = _Redis
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver", headers={"X-User-Id": str(user_id)},
    ) as client:
        async with _selects(db_session) as statements:
            response = await client.post("/v1/recommendations/today/refresh", json={})
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["revision"] == 2 and data["trace_id"] != str(old_trace_id)
    _assert_no_trace_payload(statements)
    full = await repo.get_daily(user_id, today)
    assert full and full.trace and data["trace_id"] == str(full.trace.id)
    assert (await replay_exact(full.trace)).status == data["status"]


async def test_revision_arriving_after_cache_probe_fills_its_own_key(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, display_wardrobe: tuple[UUID, date],
) -> None:
    user_id, today = display_wardrobe
    generator = RecommendationGenerator(SqlAlchemyRecommendationRepository(db_session))
    old = await generator.generate_for_user(user_id, today, "nightly_fallback")
    cache = _Redis()
    lookup = cache.get
    keys: list[str] = []

    async def advance_after_first_probe(key: str) -> str | None:
        keys.append(key)
        if len(keys) == 1:
            await generator.generate_for_user(user_id, today, "refresh", refresh=True)
        return await lookup(key)

    monkeypatch.setattr(cache, "get", advance_after_first_probe)
    app = _build_app(db_session, Settings(APP_ENV="dev"), monkeypatch)
    app.dependency_overrides[get_redis_client] = lambda: cache
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver", headers={"X-User-Id": str(user_id)},
    ) as client:
        cold = await client.get("/v1/recommendations/today")
        async with _selects(db_session) as warm_reads:
            warm = await client.get("/v1/recommendations/today")
        # Simulate a mismatched entry left by an older server during a revision change.
        legacy = cold.json()
        legacy["data"].update(recommendation_id=str(old.id), revision=1)
        cache.values[keys[1]] = json.dumps(legacy)
        repaired = await client.get("/v1/recommendations/today")
    assert cold.status_code == warm.status_code == 200
    data = cold.json()["data"]
    assert repaired.status_code == 200 and repaired.json()["data"] == warm.json()["data"] == data
    assert data["revision"] == 2 and data["recommendation_id"] != str(old.id)
    assert f":daily={old.id}:" in keys[0]
    assert f":daily={data['recommendation_id']}:" in keys[1]
    assert set(cache.values) == {keys[1]}
    assert json.loads(cache.values[keys[1]])["data"] == data
    _assert_display_reads(warm_reads, daily_graphs=0)
