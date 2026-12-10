"""BE#67 — repeated outfit feedback writes a controlled weak preference; a
one-off does not. Exercises the real endpoint + learning write path."""

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime
from decimal import Decimal

from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.preferences.memory import SOURCE_EXPLICIT, forget_preference, record_preference
from app.application.recommendations import feedback_learning_service as learning_service
from app.common.enums import ItemStatus, RecommendationStatus
from app.config.settings import Settings
from app.infrastructure.cache.client import get_redis_client
from app.infrastructure.persistence.models.preference_memory import UserPreferenceMemory
from app.infrastructure.persistence.models.recommendation import (
    DailyRecommendation,
    Outfit,
    OutfitFeedback,
    OutfitItem,
)
from app.infrastructure.persistence.models.user import User
from app.infrastructure.persistence.models.wardrobe import WardrobeItem
from app.infrastructure.persistence.repositories.preference_memory_repo import SqlAlchemyPreferenceMemoryRepository
from app.presentation.api.v1.routers import profile
from tests.api.test_outfit_actions import build_outfit_app


class _MemoryRedis:
    async def scan_iter(self, *, match: str) -> AsyncIterator[str]:
        if False:
            yield match

    async def delete(self, *keys: str) -> None:
        return None


async def _seed_outfit(session: AsyncSession, user_id: uuid.UUID) -> uuid.UUID:
    session.add(User(id=user_id))
    await session.flush()
    now = datetime.now(UTC)
    top = WardrobeItem(
        user_id=user_id, title="Blazer", category="top", color_main="navy",
        status=ItemStatus.WEARABLE.value,
    )
    session.add(top)
    await session.flush()
    daily = DailyRecommendation(
        user_id=user_id,
        recommendation_date=date(2026, 6, 26),
        status=RecommendationStatus.READY.value,
        generation_source="test",
        score_breakdown=None,
    )
    session.add(daily)
    await session.flush()
    outfit = Outfit(
        daily_recommendation_id=daily.id,
        user_id=user_id,
        outfit_type="safe",
        title="Test outfit",
        reason_text="seed",
        score_total=Decimal("1.0"),
        rank_order=1,
        created_at=now,
    )
    session.add(outfit)
    await session.flush()
    session.add(OutfitItem(outfit_id=outfit.id, item_id=top.id, role="top", display_order=1, created_at=now))
    await session.flush()
    return outfit.id


async def _formality_prefs(session: AsyncSession, user_id: uuid.UUID) -> list[UserPreferenceMemory]:
    rows = await session.scalars(
        select(UserPreferenceMemory).where(
            UserPreferenceMemory.user_id == user_id,
            UserPreferenceMemory.preference_type == "formality",
        )
    )
    return list(rows)


async def test_repeated_feedback_writes_weak_preference_but_one_off_does_not(
    db_session: AsyncSession, monkeypatch
) -> None:
    # Flag gates the WRITE; patch the consuming module's lru_cached get_settings.
    monkeypatch.setattr(
        learning_service,
        "get_settings",
        lambda: Settings(APP_ENV="dev", ENABLE_FEEDBACK_LEARNING=True),
    )
    user_id = uuid.uuid4()
    outfit_id = await _seed_outfit(db_session, user_id)
    app = build_outfit_app(db_session)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        async def dislike() -> None:
            resp = await client.post(
                f"/v1/recommendations/outfits/{outfit_id}/feedback",
                headers={"X-User-Id": str(user_id)},
                json={"feedback_type": "dislike", "reason_tags": ["too_formal"]},
            )
            assert resp.status_code == 200

        # One-off (and a second) stay below the durable threshold (3): no preference.
        await dislike()
        await dislike()
        assert await _formality_prefs(db_session, user_id) == []

        # The third repeat crosses the threshold → a single weak preference row.
        await dislike()
        prefs = await _formality_prefs(db_session, user_id)
        assert len(prefs) == 1
        pref = prefs[0]
        assert pref.preference_value == "too_formal"
        assert pref.polarity == "negative"
        assert pref.source == "feedback_signal"
        assert float(pref.confidence) <= 0.4  # weak-source cap honored


async def test_preference_write_db_error_does_not_fail_feedback(
    db_session: AsyncSession, monkeypatch
) -> None:
    """BE#69 review: a non-PreferenceMemoryError during the weak-pref write (e.g. a
    DBAPI error) must be swallowed via the per-row savepoint — the user's feedback
    still persists and the request stays 200, not 500."""
    monkeypatch.setattr(
        learning_service,
        "get_settings",
        lambda: Settings(APP_ENV="dev", ENABLE_FEEDBACK_LEARNING=True),
    )

    async def _boom(*args, **kwargs):  # noqa: ANN002, ANN003
        raise RuntimeError("simulated DBAPI failure")

    monkeypatch.setattr(learning_service, "record_preference", _boom)

    user_id = uuid.uuid4()
    outfit_id = await _seed_outfit(db_session, user_id)
    app = build_outfit_app(db_session)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        for _ in range(3):  # cross the durable threshold so the write path runs
            resp = await client.post(
                f"/v1/recommendations/outfits/{outfit_id}/feedback",
                headers={"X-User-Id": str(user_id)},
                json={"feedback_type": "dislike", "reason_tags": ["too_formal"]},
            )
            assert resp.status_code == 200  # learning error never surfaces as 500

    # No preference was written (every attempt failed), but feedback persisted.
    assert await _formality_prefs(db_session, user_id) == []
    persisted = await db_session.scalar(
        select(OutfitFeedback).where(OutfitFeedback.outfit_id == outfit_id)
    )
    assert persisted is not None and persisted.feedback_type == "dislike"


async def test_deleting_learned_preference_requires_fresh_feedback_to_learn_again(
    db_session: AsyncSession, monkeypatch,
) -> None:
    monkeypatch.setattr(
        learning_service, "get_settings",
        lambda: Settings(APP_ENV="dev", ENABLE_FEEDBACK_LEARNING=True),
    )
    user_id = uuid.uuid4()
    outfit_id = await _seed_outfit(db_session, user_id)
    app = build_outfit_app(db_session)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        async def dislike() -> None:
            response = await client.post(
                f"/v1/recommendations/outfits/{outfit_id}/feedback",
                headers={"X-User-Id": str(user_id)},
                json={"feedback_type": "dislike", "reason_tags": ["too_formal"]},
            )
            assert response.status_code == 200

        for _ in range(3):
            await dislike()
        learned = (await _formality_prefs(db_session, user_id))[0]
        repo = SqlAlchemyPreferenceMemoryRepository(db_session)
        assert await repo.soft_delete(user_id, learned.id)
        await dislike()
        assert await repo.list_live(user_id) == []  # three old events cannot count again
        await dislike()
        assert await repo.list_live(user_id) == []
        await dislike()
        fresh = await repo.list_live(user_id)
    assert len(fresh) == 1 and fresh[0].id != learned.id
    assert fresh[0].evidence_at is not None and learned.deleted_at is not None
    assert fresh[0].evidence_at > learned.deleted_at


async def test_mark_wrong_blocks_behavioral_relearning_until_clear_or_explicit_statement(
    db_session: AsyncSession, monkeypatch,
) -> None:
    monkeypatch.setattr(
        learning_service, "get_settings",
        lambda: Settings(APP_ENV="dev", ENABLE_FEEDBACK_LEARNING=True),
    )
    monkeypatch.setattr(
        profile, "get_settings",
        lambda: Settings(APP_ENV="dev", ENABLE_DATA_TRUST=True),
    )
    user_id = uuid.uuid4()
    outfit_id = await _seed_outfit(db_session, user_id)
    app = build_outfit_app(db_session)
    app.include_router(profile.router)
    app.dependency_overrides[get_redis_client] = lambda: _MemoryRedis()
    repo = SqlAlchemyPreferenceMemoryRepository(db_session)

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver",
    ) as client:
        async def dislike() -> None:
            response = await client.post(
                f"/v1/recommendations/outfits/{outfit_id}/feedback",
                headers={"X-User-Id": str(user_id)},
                json={"feedback_type": "dislike", "reason_tags": ["too_formal"]},
            )
            assert response.status_code == 200, response.text

        async def wrong(memory_id: uuid.UUID) -> None:
            response = await client.post(
                f"/v1/profile/memory/{memory_id}/mark-wrong",
                headers={"X-User-Id": str(user_id)},
            )
            assert response.status_code == 200, response.text

        # The normal threshold creates a weak memory.
        for _ in range(3):
            await dislike()
        learned = next(
            row for row in await repo.list_live(user_id)
            if row.preference_type == "formality" and row.preference_value == "too_formal"
        )
        await wrong(learned.id)
        await db_session.refresh(learned)
        assert learned.deletion_reason == "marked_wrong"

        # Even three genuinely new behavioral events cannot recreate a
        # preference the user explicitly marked as inaccurate.
        for _ in range(3):
            await dislike()
        assert not any(
            row.preference_type == "formality" and row.preference_value == "too_formal"
            for row in await repo.list_live(user_id)
        )

        # An explicit user statement may intentionally restore a key while
        # the correction fence is still active (before any clear-all reset).
        explicit = await record_preference(
            repo,
            user_id=user_id,
            preference_type="formality",
            preference_value="too_formal",
            polarity="negative",
            confidence=0.95,
            source=SOURCE_EXPLICIT,
        )
        assert explicit.deleted_at is None
        assert explicit.deletion_reason is None
        assert explicit.source == SOURCE_EXPLICIT
        reset_at, cutoffs = await repo.learning_cutoffs(user_id)
        assert reset_at is None
        assert cutoffs[("formality", "too_formal")] != datetime.max.replace(tzinfo=UTC)

        # Deleting the explicitly restored memory is an ordinary delete. The
        # explicit override remains durable, while its deletion timestamp
        # fences all earlier feedback and allows only fresh events to relearn.
        deleted_explicit = await client.delete(
            f"/v1/profile/memory/{explicit.id}",
            headers={"X-User-Id": str(user_id)},
        )
        assert deleted_explicit.status_code == 200, deleted_explicit.text
        await db_session.refresh(explicit)
        assert explicit.deletion_reason == "deleted"
        for _ in range(3):
            await dislike()
        relearned = next(
            row for row in await repo.list_live(user_id)
            if row.preference_type == "formality" and row.preference_value == "too_formal"
        )
        assert relearned.id != explicit.id
        assert relearned.id != learned.id
        assert relearned.evidence_count == 3

        # Clearing memory resets correction blocks as well as current rows.
        await wrong(relearned.id)
        cleared = await client.delete(
            "/v1/profile/memory", headers={"X-User-Id": str(user_id)},
        )
        assert cleared.status_code == 200, cleared.text
        reset_at, cutoffs = await repo.learning_cutoffs(user_id)
        assert reset_at is not None
        assert cutoffs[("formality", "too_formal")] != datetime.max.replace(tzinfo=UTC)
        for _ in range(3):
            await dislike()
        after_clear = next(
            row for row in await repo.list_live(user_id)
            if row.preference_type == "formality" and row.preference_value == "too_formal"
        )
        assert after_clear.id != relearned.id
        assert after_clear.evidence_count == 3


async def test_forgetting_before_learning_threshold_requires_only_new_feedback(
    db_session: AsyncSession, monkeypatch,
) -> None:
    monkeypatch.setattr(
        learning_service, "get_settings",
        lambda: Settings(APP_ENV="dev", ENABLE_FEEDBACK_LEARNING=True),
    )
    user_id = uuid.uuid4()
    outfit_id = await _seed_outfit(db_session, user_id)
    repo = SqlAlchemyPreferenceMemoryRepository(db_session)
    app = build_outfit_app(db_session)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        async def dislike() -> None:
            response = await client.post(
                f"/v1/recommendations/outfits/{outfit_id}/feedback",
                headers={"X-User-Id": str(user_id)},
                json={"feedback_type": "dislike", "reason_tags": ["too_formal"]},
            )
            assert response.status_code == 200

        await dislike()
        await dislike()
        assert await repo.list_live(user_id) == []
        forgotten_at = datetime.now(UTC)
        assert await forget_preference(
            repo, user_id=user_id, preference_type="formality", preference_value="too_formal",
            evidence_at=forgotten_at,
        ) == 0
        reset_at, cutoffs = await repo.learning_cutoffs(user_id)
        assert reset_at is None
        assert cutoffs == {("formality", "too_formal"): forgotten_at}
        for _ in range(2):
            await dislike()
            assert await repo.list_live(user_id) == []  # pre-forget observations cannot complete the threshold
        await dislike()
        fresh = await repo.list_live(user_id)
    assert len(fresh) == 1
    assert fresh[0].evidence_at is not None and fresh[0].evidence_at > forgotten_at
