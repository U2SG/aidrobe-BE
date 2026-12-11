"""P1-3 — PostgreSQL-backed temperature-mismatch → next recommendation path."""

import uuid
from datetime import UTC, date, datetime, timedelta

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.recommendations.generator import RecommendationGenerator
from app.common.enums import Category, ItemStatus, RecommendationEventType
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


async def _post_temperature_feedback(
    client: AsyncClient,
    user_id: uuid.UUID,
    outfit_ids: tuple[uuid.UUID, ...],
    reason_tags: tuple[str, ...] = ("too_cold",),
) -> None:
    for outfit_id in outfit_ids:
        response = await client.post(
            f"/v1/recommendations/outfits/{outfit_id}/feedback",
            headers={"X-User-Id": str(user_id)},
            json={"feedback_type": "dislike", "reason_tags": list(reason_tags)},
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


async def _seed_prior_recommendations(
    session: AsyncSession,
    user_id: uuid.UUID,
    target_date: date,
    days_ago: tuple[int, ...],
    *,
    temperature_c: float = 25.0,
) -> tuple[tuple[uuid.UUID, uuid.UUID], ...]:
    generator = RecommendationGenerator(SqlAlchemyRecommendationRepository(session))
    recommendation_pairs = []
    for offset in days_ago:
        daily = await generator.generate_for_user(
            user_id, target_date - timedelta(days=offset), "manual"
        )
        daily.context_json = {"weather": {"temperature_c": temperature_c}}
        await session.flush()
        outfit = await session.scalar(
            select(Outfit)
            .where(Outfit.daily_recommendation_id == daily.id)
            .order_by(Outfit.rank_order)
        )
        assert outfit is not None
        recommendation_pairs.append((daily.id, outfit.id))
    return tuple(recommendation_pairs)


async def test_two_less_outdoor_reports_reach_saved_recommendation(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two reports attached to distinct daily recommendations flow through
    PostgreSQL into the next trace, candidate ranking, and grounded reason."""
    user_id, item_ids = await _seed_user_and_wardrobe(db_session, "less_outdoor")
    today = date.today()

    _set_climate_flag(monkeypatch, enabled=False)
    prior_pairs = await _seed_prior_recommendations(
        db_session, user_id, today, (2, 1)
    )
    prior_ids = tuple(recommendation_id for recommendation_id, _ in prior_pairs)
    prior_outfit_ids = tuple(outfit_id for _, outfit_id in prior_pairs)
    settings = _set_climate_flag(monkeypatch, enabled=True)
    app = build_recommendations_app(db_session, settings, monkeypatch)

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        await _post_temperature_feedback(client, user_id, prior_outfit_ids)

    stored_recommendation_ids = set(
        await db_session.scalars(
            select(RecommendationEvent.recommendation_id).where(
                RecommendationEvent.user_id == user_id,
                RecommendationEvent.source == "outfit_feedback",
            )
        )
    )
    assert stored_recommendation_ids == set(prior_ids)

    # A busy event stream must not evict relevant temperature feedback from
    # the inference window. These unrelated impressions are newer than both votes.
    db_session.add_all(
        [
            RecommendationEvent(
                user_id=user_id,
                event_type=RecommendationEventType.OUTFIT_IMPRESSION.value,
                source="today",
                created_at=datetime.now(UTC),
            )
            for _ in range(501)
        ]
    )
    await db_session.flush()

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


async def test_feedback_at_non_mismatch_outdoor_temperature_does_not_infer(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    user_id, _ = await _seed_user_and_wardrobe(db_session, "less_outdoor")
    today = date.today()
    _set_climate_flag(monkeypatch, enabled=False)
    prior_pairs = await _seed_prior_recommendations(
        db_session, user_id, today, (2, 1), temperature_c=18.0
    )
    settings = _set_climate_flag(monkeypatch, enabled=True)
    app = build_recommendations_app(db_session, settings, monkeypatch)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        await _post_temperature_feedback(
            client, user_id, tuple(outfit_id for _, outfit_id in prior_pairs), ("too_cold",)
        )
    daily = await RecommendationGenerator(
        SqlAlchemyRecommendationRepository(db_session)
    ).generate_for_user(user_id, today, "manual")
    assert daily.trace is not None
    assert daily.trace.payload["context"]["indoor_climate"] is None


async def test_feedback_too_warm_at_cold_outdoor_temperature_infers_indoor_warm(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    user_id, _ = await _seed_user_and_wardrobe(db_session, "less_outdoor")
    today = date.today()
    _set_climate_flag(monkeypatch, enabled=False)
    prior_pairs = await _seed_prior_recommendations(
        db_session, user_id, today, (2, 1), temperature_c=5.0
    )
    settings = _set_climate_flag(monkeypatch, enabled=True)
    app = build_recommendations_app(db_session, settings, monkeypatch)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        await _post_temperature_feedback(
            client, user_id, tuple(outfit_id for _, outfit_id in prior_pairs), ("too_warm",)
        )
    daily = await RecommendationGenerator(
        SqlAlchemyRecommendationRepository(db_session)
    ).generate_for_user(user_id, today, "manual")
    assert daily.trace is not None
    assert daily.trace.payload["context"]["indoor_climate"] == {
        "tendency": "indoor_warm",
        "confidence": "medium",
    }


async def test_direct_temperature_mismatch_events_reach_recommendation(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    user_id, _ = await _seed_user_and_wardrobe(db_session, "less_outdoor")
    today = date.today()
    _set_climate_flag(monkeypatch, enabled=False)
    prior_pairs = await _seed_prior_recommendations(
        db_session, user_id, today, (2, 1)
    )
    settings = _set_climate_flag(monkeypatch, enabled=True)
    app = build_recommendations_app(db_session, settings, monkeypatch)
    signal_payload = {
        "event_type": "temperature_mismatch_reported",
        "signal_strength": "medium",
        "source_surface": "today",
        "metadata": {
            "reason": "too_cold",
            "temperatureC": 25.0,
            "signal": "indoor_cold",
        },
    }
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        for recommendation_id, _ in prior_pairs:
            response = await client.post(
                "/v1/recommendations/events",
                headers={"X-User-Id": str(user_id)},
                json={**signal_payload, "recommendation_id": str(recommendation_id)},
            )
            assert response.status_code == 200, response.text
    daily = await RecommendationGenerator(
        SqlAlchemyRecommendationRepository(db_session)
    ).generate_for_user(user_id, today, "manual")
    assert daily.trace is not None
    assert daily.trace.payload["context"]["indoor_climate"] == {
        "tendency": "indoor_cold",
        "confidence": "medium",
    }


async def test_more_outdoor_requires_three_independent_reports(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    user_id, _ = await _seed_user_and_wardrobe(db_session, "more_outdoor")
    today = date.today()

    _set_climate_flag(monkeypatch, enabled=False)
    prior_pairs = await _seed_prior_recommendations(
        db_session, user_id, today, (3, 2, 1)
    )
    prior_ids = tuple(recommendation_id for recommendation_id, _ in prior_pairs)
    prior_outfit_ids = tuple(outfit_id for _, outfit_id in prior_pairs)
    settings = _set_climate_flag(monkeypatch, enabled=True)
    app = build_recommendations_app(db_session, settings, monkeypatch)

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        await _post_temperature_feedback(client, user_id, prior_outfit_ids[:2])

    stored_recommendation_ids = set(
        await db_session.scalars(
            select(RecommendationEvent.recommendation_id).where(
                RecommendationEvent.user_id == user_id,
                RecommendationEvent.source == "outfit_feedback",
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
        await _post_temperature_feedback(client, user_id, (prior_outfit_ids[2],))

    at_threshold = await generator.generate_for_user(
        user_id, today + timedelta(days=1), "manual"
    )
    assert at_threshold.trace is not None
    assert at_threshold.trace.payload["context"]["indoor_climate"] == {
        "tendency": "indoor_cold",
        "confidence": "medium",
    }


async def test_feedback_edit_clears_or_replaces_the_previous_temperature_vote(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    user_id, _ = await _seed_user_and_wardrobe(db_session, "less_outdoor")
    today = date.today()
    _set_climate_flag(monkeypatch, enabled=False)
    prior_pairs = await _seed_prior_recommendations(
        db_session, user_id, today, (2, 1)
    )
    settings = _set_climate_flag(monkeypatch, enabled=True)
    app = build_recommendations_app(db_session, settings, monkeypatch)
    outfit_ids = tuple(outfit_id for _, outfit_id in prior_pairs)

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        await _post_temperature_feedback(client, user_id, outfit_ids)

    generator = RecommendationGenerator(SqlAlchemyRecommendationRepository(db_session))
    initial = await generator.generate_for_user(user_id, today, "manual")
    assert initial.trace is not None
    assert initial.trace.payload["context"]["indoor_climate"]["tendency"] == "indoor_cold"

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        # Clearing the selected temperature tag retracts the earlier vote.
        await _post_temperature_feedback(client, user_id, (outfit_ids[1],), ())
    cleared = await generator.generate_for_user(
        user_id, today + timedelta(days=1), "manual"
    )
    assert cleared.trace is not None
    assert cleared.trace.payload["context"]["indoor_climate"] is None

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        # Replacing cold with warm leaves one vote in each direction, not two.
        await _post_temperature_feedback(
            client, user_id, (outfit_ids[1],), ("too_warm",)
        )
    replaced = await generator.generate_for_user(
        user_id, today + timedelta(days=2), "manual"
    )
    assert replaced.trace is not None
    assert replaced.trace.payload["context"]["indoor_climate"] is None


async def test_memory_clear_retracts_historical_climate_feedback(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    user_id, _ = await _seed_user_and_wardrobe(db_session, "less_outdoor")
    today = date.today()
    _set_climate_flag(monkeypatch, enabled=False)
    prior_pairs = await _seed_prior_recommendations(
        db_session, user_id, today, (2, 1)
    )
    settings = _set_climate_flag(monkeypatch, enabled=True)
    app = build_recommendations_app(db_session, settings, monkeypatch)
    outfit_ids = tuple(outfit_id for _, outfit_id in prior_pairs)

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        await _post_temperature_feedback(client, user_id, outfit_ids)

    user = await db_session.get(User, user_id)
    assert user is not None
    user.memory_cleared_at = datetime.now(UTC)
    await db_session.flush()

    daily = await RecommendationGenerator(
        SqlAlchemyRecommendationRepository(db_session)
    ).generate_for_user(user_id, today, "manual")
    assert daily.trace is not None
    assert daily.trace.payload["context"]["indoor_climate"] is None


async def test_flag_off_keeps_legacy_trace_and_ranking(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    user_id, _ = await _seed_user_and_wardrobe(db_session, "less_outdoor")
    today = date.today()
    _set_climate_flag(monkeypatch, enabled=False)
    prior_pairs = await _seed_prior_recommendations(
        db_session, user_id, today, (2, 1)
    )
    settings = _set_climate_flag(monkeypatch, enabled=False)
    app = build_recommendations_app(db_session, settings, monkeypatch)

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        await _post_temperature_feedback(
            client, user_id, tuple(outfit_id for _, outfit_id in prior_pairs)
        )

    daily = await RecommendationGenerator(
        SqlAlchemyRecommendationRepository(db_session)
    ).generate_for_user(user_id, today, "manual")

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
