"""Opt-in ASGI profile: TODAY_PROFILE_DIR=... uv run pytest -q -s tests/performance/profile_today.py."""

import hashlib
import json
import math
import os
import platform
import re
import uuid
from collections.abc import Iterator
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from statistics import median
from time import perf_counter_ns
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from redis.asyncio import Redis
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from testcontainers.redis import RedisContainer

from app import main
from app.application.ports.weather import WeatherInfo
from app.application.recommendations import generator, refresh_today, style_context
from app.application.recommendations.engine import RecommendationEngine
from app.config.settings import Settings, get_settings
from app.infrastructure.cache.client import get_redis_client
from app.infrastructure.cache.keys import build_user_recommendation_cache_pattern
from app.infrastructure.llm.openai_llm import NoOpLlm
from app.infrastructure.persistence import session as persistence
from app.infrastructure.persistence.models.recommendation import DailyRecommendation
from app.infrastructure.persistence.models.user import User, UserSettings
from app.infrastructure.persistence.models.wardrobe import WardrobeItem
from app.presentation.api.v1.routers import recommendations

NOW = datetime(2026, 6, 26, 4, 0, tzinfo=UTC)  # noon in Shanghai
DAY = NOW.date()
URL = "/v1/recommendations/today"
WARMUPS = 2
SAMPLES = 20
SIZES = {
    30: {"top": 10, "bottom": 5, "dress": 4, "outerwear": 6, "shoes": 5},
    201: {"top": 40, "bottom": 24, "dress": 45, "outerwear": 44, "shoes": 48},
}
TRACE_PAYLOAD = re.compile(r"\brecommendation_traces(?:_\d+)?\.payload\b")


@pytest.fixture(scope="module")
def dedicated_redis() -> Iterator[tuple[str, int]]:
    with RedisContainer("redis:7-alpine") as container:
        yield container.get_container_host_ip(), int(container.get_exposed_port(6379))


class FixedWeather:
    async def get_weather(self, location: str) -> WeatherInfo:
        return await self.get_forecast(location, DAY)

    async def get_forecast(self, location: str, target_date: date) -> WeatherInfo:
        assert location == "Shanghai" and target_date == DAY
        return WeatherInfo(temperature_c=20, feels_like_c=20, rain_probability=0, condition="clear")


@dataclass
class Sample:
    latency_ms: float = 0
    sql_count: int = 0
    sql_ms: float = 0
    trace_payload_selects: int = 0
    candidate_build_ms: float = 0
    candidate_count: int = 0
    candidate_builds: int = 0
    commits: int = 0
    redis_hits: int = 0
    redis_misses: int = 0
    response_bytes: int = 0
    revision: int = 0


class Probe:
    """Serial requests on this isolated engine. Setup and verification run outside active samples."""

    def __init__(self, engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch) -> None:
        self.active: Sample | None = None
        start = 0

        @event.listens_for(engine.sync_engine, "before_cursor_execute")
        def before(conn: Any, cursor: Any, statement: str, params: Any, context: Any, many: bool) -> None:
            nonlocal start
            if self.active is not None:
                self.active.sql_count += 1
                if statement.lstrip().startswith("SELECT") and TRACE_PAYLOAD.search(statement.partition("FROM")[0]):
                    self.active.trace_payload_selects += 1
                start = perf_counter_ns()

        @event.listens_for(engine.sync_engine, "after_cursor_execute")
        def after(*args: Any) -> None:
            if self.active is not None:
                self.active.sql_ms += (perf_counter_ns() - start) / 1e6

        @event.listens_for(engine.sync_engine, "commit")
        def commit(conn: Any) -> None:
            if self.active is not None:
                self.active.commits += 1

        build = RecommendationEngine._build_candidates

        async def observe_candidates(*args: Any, **kwargs: Any) -> Any:
            started = perf_counter_ns()
            result = await build(*args, **kwargs)
            if self.active is not None:
                self.active.candidate_build_ms += (perf_counter_ns() - started) / 1e6
                self.active.candidate_builds += 1
                self.active.candidate_count += len(result[0])
            return result

        monkeypatch.setattr(RecommendationEngine, "_build_candidates", observe_candidates)


def identifiers(size: int, label: str) -> uuid.UUID:
    return uuid.uuid5(uuid.NAMESPACE_URL, f"aidrobe-ci/today-profile/{size}/{label}")


async def seed(sessions: async_sessionmaker[AsyncSession], size: int) -> uuid.UUID:
    user_id = identifiers(size, "owner")
    colors = ("black", "white", "blue", "gray")
    async with sessions.begin() as db:
        db.add(User(id=user_id))
        await db.flush()
        db.add(UserSettings(user_id=user_id, timezone="Asia/Shanghai", location="Shanghai"))
        for category, count in SIZES[size].items():
            for i in range(count):
                label = f"{category}-{i}"
                db.add(WardrobeItem(
                    id=identifiers(size, label), user_id=user_id, title=label, category=category,
                    color_main=colors[i % len(colors)], formality_score=30 + (i % 4) * 10,
                    created_at=NOW - timedelta(days=i + 1),
                ))
    return user_id


def semantic_projection(data: dict[str, Any]) -> dict[str, Any]:
    assert data["status"] == "ready" and data["recommendation_date"] == DAY.isoformat()
    assert len(data["outfits"]) == 3 and all(outfit["scores"] is not None for outfit in data["outfits"])
    assert data["context"]["weather"]["feels_like_c"] == 20
    return {
        "date": data["recommendation_date"], "status": data["status"],
        "outfits": [{
            "slot": outfit["type"], "items": [[item["category"], item["item_id"]] for item in outfit["items"]],
            "scores": outfit["scores"], "wear_state": outfit["wear_state"], "is_favorited": outfit["is_favorited"],
        } for outfit in data["outfits"]],
    }


def distribution(values: list[float]) -> dict[str, float]:
    ordered = sorted(values)
    return {"p50": round(median(ordered), 3), "p95": round(ordered[math.ceil(0.95 * len(ordered)) - 1], 3),
            "max": round(ordered[-1], 3)}


async def request_sample(
    client: AsyncClient, cache: Redis, probe: Probe, scenario: str, size: int, user_id: uuid.UUID,
    sessions: async_sessionmaker[AsyncSession], previous: dict[str, Any],
) -> tuple[Sample, dict[str, Any]]:
    pattern = build_user_recommendation_cache_pattern(user_id)
    if scenario == "get_cold_stored":
        keys = [key async for key in cache.scan_iter(match=pattern)]
        if keys:
            await cache.delete(*keys)
    else:
        # Prove the old version is cached, including before each refresh invalidates it.
        primed = await client.get(URL)
        assert primed.status_code == 200 and primed.json()["data"]["recommendation_id"] == previous["recommendation_id"]
        assert [key async for key in cache.scan_iter(match=pattern)]

    stats = await cache.info("stats")
    sample = Sample()
    probe.active = sample
    start = perf_counter_ns()
    try:
        if scenario == "post_refresh":
            response = await client.post(URL + "/refresh", json={})
        else:
            response = await client.get(URL)
    finally:
        sample.latency_ms = (perf_counter_ns() - start) / 1e6
        probe.active = None
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    now_stats = await cache.info("stats")
    sample.redis_hits = now_stats["keyspace_hits"] - stats["keyspace_hits"]
    sample.redis_misses = now_stats["keyspace_misses"] - stats["keyspace_misses"]
    sample.response_bytes = len(response.content)
    sample.revision = data["revision"]
    assert sample.commits == 1
    if scenario == "post_refresh":
        assert sample.revision == previous["revision"] + 1
        assert data["recommendation_id"] != previous["recommendation_id"]
        assert data["trace_id"] and data["trace_id"] != previous["trace_id"]
        assert sample.candidate_builds == 1
        mix = SIZES[size]
        assert sample.candidate_count == 6 * (mix["top"] * mix["bottom"] + mix["dress"])
        assert not [key async for key in cache.scan_iter(match=pattern)]
    else:
        assert data["recommendation_id"] == previous["recommendation_id"] and sample.revision == previous["revision"]
        assert sample.candidate_builds == 0
        assert (sample.redis_hits, sample.redis_misses) == ((1, 0) if scenario == "get_hot" else (0, 1))
        assert [key async for key in cache.scan_iter(match=pattern)]

    # A fresh transaction observes the revision after ASGI response serialization and dependency teardown.
    async with sessions() as observer:
        row = (await observer.execute(select(DailyRecommendation.id, DailyRecommendation.revision).where(
            DailyRecommendation.user_id == user_id, DailyRecommendation.recommendation_date == DAY,
            DailyRecommendation.is_current.is_(True),
        ))).one()
        assert str(row.id) == data["recommendation_id"] and row.revision == sample.revision
    return sample, data


def cell(size: int, scenario: str, rows: list[Sample], projection: dict[str, Any]) -> dict[str, Any]:
    canonical = json.dumps(projection, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    measures = ("latency_ms", "sql_count", "sql_ms", "trace_payload_selects", "candidate_build_ms",
                "candidate_count", "response_bytes")
    return {
        "wardrobe_size": size, "scenario": scenario, "wardrobe_mix": SIZES[size],
        "warmups": WARMUPS, "sample_count": len(rows),
        **{name: distribution([getattr(sample, name) for sample in rows]) for name in measures},
        "semantic_fingerprint": hashlib.sha256(canonical.encode("utf-8")).hexdigest(),
        "semantic_projection": projection,
        "samples": [asdict(sample) for sample in rows],
    }


def write_report(folder: Path, cells: list[dict[str, Any]]) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    report = {
        "schema_version": 1, "python": platform.python_version(), "platform": platform.platform(),
        "business_clock_utc": NOW.isoformat(), "account_timezone": "Asia/Shanghai",
        "postgresql": "16", "redis": "7", "warmups_per_cell": WARMUPS, "samples_per_cell": SAMPLES,
        "llm": "NoOpLlm (in-process)", "weather": "20C clear fixed forecast (in-process)",
        "enabled_features": ["today_refresh", "today_context", "today_reasoning", "outfit_scores"],
        "percentiles": "median and nearest-rank p95", "wardrobe_mixes": SIZES, "cells": cells,
    }
    (folder / "results.json").write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    lines = [
        "## Today ASGI request profile", "",
        f"Python {report['python']}, PostgreSQL 16 and Redis 7. Each cell has {WARMUPS} warm-ups and {SAMPLES} "
        "sequential measured requests. p95 is nearest rank.",
        "HTTPX times the in-process ASGI request through response serialization and database commit. "
        "Redis preparation, independent verification and client JSON decoding are outside that interval.",
        "PostgreSQL and its page cache stay warm. Stored-cold only evicts the user's Today Redis keys. Every refresh "
        "starts from a cached old revision. Weather is fixed at 20°C. The LLM port uses its template fallback.",
        "SQL time sums driver executions. Counts exclude pool health checks and COMMIT. Candidate time covers "
        "real candidate construction and scoring. Payload SELECTs count queries projecting the trace JSON column.",
        "", "| Wardrobe | Path | HTTP p50 ms | HTTP p95 ms | SQL max | SQL p50 ms | Trace payload SELECT max | "
        "Candidate build p50 ms | Candidates max |",
        "| ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for row in cells:
        lines.append(
            f"| {row['wardrobe_size']} | {row['scenario']} | {row['latency_ms']['p50']:.2f} | "
            f"{row['latency_ms']['p95']:.2f} | {row['sql_count']['max']} | {row['sql_ms']['p50']:.2f} | "
            f"{row['trace_payload_selects']['max']} | {row['candidate_build_ms']['p50']:.2f} | "
            f"{row['candidate_count']['max']} |"
        )
    lines += ["", "results.json contains each sample, the wardrobe composition and the SHA-256 of stable response "
              "fields for cross-revision comparisons. These measurements describe this single-client CI fixture."]
    (folder / "summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


async def test_today_http_profile(
    postgres_url: str, dedicated_redis: tuple[str, int], monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = Settings(
        APP_ENV="dev", ENABLE_TODAY_REFRESH=True, ENABLE_TODAY_CONTEXT=True, ENABLE_TODAY_REASONING=True,
        ENABLE_OUTFIT_SCORES=True, API_RATE_LIMIT_PER_USER_MINUTE=1000, TODAY_REFRESH_DAILY_LIMIT=0,
    )
    for module in (main, recommendations, refresh_today, generator, style_context):
        monkeypatch.setattr(module, "get_settings", lambda: settings)
    for module in (recommendations, generator):
        monkeypatch.setattr(module, "utc_now", lambda: NOW)
    for module in (recommendations, refresh_today):
        monkeypatch.setattr(module, "weather_service", FixedWeather)
        monkeypatch.setattr(module, "llm_service", NoOpLlm)

    engine = create_async_engine(postgres_url, pool_pre_ping=True)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    # Exercise get_db_session itself, including its real request-scoped commit and rollback.
    monkeypatch.setattr(persistence, "AsyncSessionLocal", sessions)
    app = main.create_app()
    app.dependency_overrides[get_settings] = lambda: settings
    probe = Probe(engine, monkeypatch)
    folder = Path(os.environ.get("TODAY_PROFILE_DIR", "ci-artifacts/today-profile"))
    cells: list[dict[str, Any]] = []
    try:
        async with Redis(host=dedicated_redis[0], port=dedicated_redis[1], decode_responses=True) as cache:
            app.dependency_overrides[get_redis_client] = lambda: cache
            for size in SIZES:
                user_id = await seed(sessions, size)
                async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver",
                                       headers={"X-User-Id": str(user_id)}) as client:
                    initial = await client.post(URL + "/refresh", json={})
                    assert initial.status_code == 200, initial.text
                    current = initial.json()["data"]
                    assert current["revision"] == 1
                    expected = semantic_projection(current)
                    for scenario in ("get_hot", "get_cold_stored", "post_refresh"):
                        rows: list[Sample] = []
                        for index in range(WARMUPS + SAMPLES):
                            sample, current = await request_sample(client, cache, probe, scenario, size, user_id,
                                                                   sessions, current)
                            projection = semantic_projection(current)
                            assert projection == expected
                            if index >= WARMUPS:
                                rows.append(sample)
                        cells.append(cell(size, scenario, rows, expected))
    finally:
        await engine.dispose()
        write_report(folder, cells)
