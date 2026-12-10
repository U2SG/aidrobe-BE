"""P1-3 — PostgreSQL-backed temperature-mismatch → next recommendation path."""

import uuid
from datetime import date, timedelta

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.recommendations.generator import RecommendationGenerator
from app.common.enums import Category, ItemStatus
from app.config.settings import Settings
from app.infrastructure.persistence.models.recommendation import (
    Outfit,
    OutfitItem,
    RecommendationEvent,
)
from app.infrastructure.persistence.models.user import User, UserSettings
from app.infrastructure.persistence.models.wardrobe import WardrobeItem
from app.infrastructure.persistence.repositories.recommendation_repo import (
    SqlAlchemyRecommendationRepository,
)
from tests.api.test_recommendations_today import build_recommendations_app


async def _seed_user_and_wardrobe(
    session: AsyncSession, commute_exposure: str
) -> tuple[uuid.UUID, dict[str, uuid.UUID]]:
    user_id = uuid.uuid4()
    session.add(User(id=user_id))
    session.add(UserSettings(user_id=user_id, commute_exposure=commute_exposure))
    items = [
        WardrobeItem(
            user_id=user_id,
            title="White shirt",
            category=Category.TOP.value,
            color_main="white",
            status=ItemStatus.WEARABLE.value,
        ),
        WardrobeItem(
            user_id=user_id,
            title="Black pants",
            category=Category.BOTTOM.value,
            color_main="black",
            status=ItemStatus.WEARABLE.value,
        ),
        WardrobeItem(
            user_id=user_id,
            title="White sneakers",
            category=Category.SHOES.value,
            color_main="white",
            status=ItemStatus.WEARABLE.value,
        ),
        WardrobeItem(
            user_id=user_id,
            title="Gray cardigan",
            category=Category.OUTERWEAR.value,
            color_main="gray",
            status=ItemStatus.WEARABLE.value,
        ),
    ]
    session.add_all(items)
    await session.flush()
    return user_id, {item.category: item.id for item in items}


async def _post_temperature_mismatches(
    client: AsyncClient,
    user_id: uuid.UUID,
    strengths: tuple[str, ...],
    recommendation_ids: tuple[uuid.UUID, ...] | None = None,
) -> None:
    for index, strength in enumerate(strengths):
        payload = {
            "event_type": "temperature_mismatch_reported",
            "signal_strength": strength,
            "source_surface": "today",
            "metadata": {"reason": "too_cold"},
        }
        if recommendation_ids is not None:
            payload["recommendation_id"] = str(recommendation_ids[index])
        response = await client.post(
            "/v1/recommendations/events",
            headers={"X-User-Id": str(user_id)},
            json=payload,
        )
        assert response.status_code == 200, response.text


def _set_climate_flag(
    monkeypatch: pytest.MonkeyPatch, *, enabled: bool
) -> Settings:
    settings = Settings(
        APP_ENV="dev",
        ENABLE_INDOOR_CLIMATE_INFERENCE=enabled,
    )
    # The generator resolves settings directly rather than through FastAPI DI.
    monkeypatch.setattr(
        "app.application.recommendations.generator.get_settings",
        lambda: settings,
    )
    return settings


async def _seed_prior_recommendation_ids(
    session: AsyncSession,
    user_id: uuid.UUID,
    target_date: date,
    days_ago: tuple[int, ...],
) -> tuple[uuid.UUID, ...]:
    generator = RecommendationGenerator(SqlAlchemyRecommendationRepository(session))
    recommendation_ids = []
    for offset in days_ago:
        daily = await generator.generate_for_user(
            user_id, target_date - timedelta(days=offset), "manual"
        )
        recommendation_ids.append(daily.id)
    return tuple(recommendation_ids)


async def test_two_less_outdoor_reports_reach_saved_recommendation(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two reports attached to distinct daily recommendations flow through
    PostgreSQL into the next trace, candidate ranking, and grounded reason."""
    user_id, item_ids = await _seed_user_and_wardrobe(db_session, "less_outdoor")
    today = date.today()

    _set_climate_flag(monkeypatch, enabled=False)
    prior_ids = await _seed_prior_recommendation_ids(
        db_session, user_id, today, (2, 1)
    )
    settings = _set_climate_flag(monkeypatch, enabled=True)
    app = build_recommendations_app(db_session, settings, monkeypatch)

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        await _post_temperature_mismatches(
            client, user_id, ("medium", "strong"), prior_ids
        )

    stored_recommendation_ids = set(
        await db_session.scalars(
            select(RecommendationEvent.recommendation_id).where(
                RecommendationEvent.user_id == user_id
            )
        )
    )
    assert stored_recommendation_ids == set(prior_ids)

    daily = await RecommendationGenerator(
        SqlAlchemyRecommendationRepository(db_session)
    ).generate_for_user(user_id, today, "manual")

    assert daily.trace is not None
    trace = daily.trace.payload
    assert trace["context"]["commute_exposure"] == "less_outdoor"
    assert trace["context"]["indoor_climate"] == {
        "tendency": "indoor_cold",
        "confidence": "medium",
    }

    candidates = trace["candidate_trace"]["candidates"]
    climate_candidates = [
        candidate
        for candidate in candidates
        if candidate["score_breakdown"].get("indoor_climate_bonus", 0.0) > 0
    ]
    assert climate_candidates
    assert any(candidate["selected_rank"] is not None for candidate in climate_candidates)

    outfits = list(
        await db_session.scalars(
            select(Outfit).where(Outfit.daily_recommendation_id == daily.id)
        )
    )
    selected_outerwear_reason = None
    outerwear_id = item_ids[Category.OUTERWEAR.value]
    for outfit in outfits:
        outfit_item_ids = set(
            await db_session.scalars(
                select(OutfitItem.item_id).where(OutfitItem.outfit_id == outfit.id)
            )
        )
        if outerwear_id not in outfit_item_ids:
            continue
        selected_outerwear_reason = next(
            (
                reason
                for reason in (outfit.reasoning_json or [])
                if reason.get("source") == "indoor_climate_inference"
            ),
            None,
        )
        if selected_outerwear_reason is not None:
            break

    assert selected_outerwear_reason is not None
    assert str(outerwear_id) in selected_outerwear_reason["referenced_item_ids"]


async def test_more_outdoor_requires_three_independent_reports(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    user_id, _ = await _seed_user_and_wardrobe(db_session, "more_outdoor")
    today = date.today()

    _set_climate_flag(monkeypatch, enabled=False)
    prior_ids = await _seed_prior_recommendation_ids(
        db_session, user_id, today, (3, 2, 1)
    )
    settings = _set_climate_flag(monkeypatch, enabled=True)
    app = build_recommendations_app(db_session, settings, monkeypatch)

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        await _post_temperature_mismatches(
            client, user_id, ("medium", "strong"), prior_ids[:2]
        )

    stored_recommendation_ids = set(
        await db_session.scalars(
            select(RecommendationEvent.recommendation_id).where(
                RecommendationEvent.user_id == user_id
            )
        )
    )
    assert stored_recommendation_ids == set(prior_ids[:2])

    generator = RecommendationGenerator(SqlAlchemyRecommendationRepository(db_session))
    below_threshold = await generator.generate_for_user(user_id, today, "manual")
    assert below_threshold.trace is not None
    assert below_threshold.trace.payload["context"]["indoor_climate"] is None

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        await _post_temperature_mismatches(
            client, user_id, ("strong",), (prior_ids[2],)
        )

    at_threshold = await generator.generate_for_user(
        user_id, today + timedelta(days=1), "manual"
    )
    assert at_threshold.trace is not None
    assert at_threshold.trace.payload["context"]["indoor_climate"] == {
        "tendency": "indoor_cold",
        "confidence": "medium",
    }


async def test_flag_off_keeps_legacy_trace_and_ranking(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    user_id, _ = await _seed_user_and_wardrobe(db_session, "less_outdoor")
    settings = _set_climate_flag(monkeypatch, enabled=False)
    app = build_recommendations_app(db_session, settings, monkeypatch)

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        await _post_temperature_mismatches(client, user_id, ("medium", "strong"))

    daily = await RecommendationGenerator(
        SqlAlchemyRecommendationRepository(db_session)
    ).generate_for_user(user_id, date.today(), "manual")

    assert daily.trace is not None
    assert daily.trace.payload["context"]["indoor_climate"] is None
    candidates = daily.trace.payload["candidate_trace"]["candidates"]
    assert all(
        "indoor_climate_bonus" not in candidate["score_breakdown"]
        for candidate in candidates
    )

    outfits = list(
        await db_session.scalars(
            select(Outfit).where(Outfit.daily_recommendation_id == daily.id)
        )
    )
    assert all(
        reason.get("source") != "indoor_climate_inference"
        for outfit in outfits
        for reason in (outfit.reasoning_json or [])
    )
