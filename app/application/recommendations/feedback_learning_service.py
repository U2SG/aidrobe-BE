"""Fail-soft persistence of weak preferences derived from interaction events."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.preferences.memory import (
    SOURCE_FEEDBACK,
    PreferenceMemoryError,
    record_preference,
)
from app.application.recommendations.feedback_learning import (
    DEFAULT_SUPPRESSION_DAYS,
    LearningSignals,
    derive_learning_signals,
)
from app.config.settings import get_settings
from app.infrastructure.persistence.repositories.preference_memory_repo import (
    SqlAlchemyPreferenceMemoryRepository,
)
from app.infrastructure.persistence.repositories.recommendation_repo import (
    SqlAlchemyRecommendationRepository,
)

logger = structlog.get_logger(__name__)


async def apply_feedback_learning(
    session: AsyncSession, user_id: uuid.UUID, *, user_locked: bool = False,
) -> LearningSignals | None:
    """Recompute bounded signals from recent events and upsert weak memories.

    The caller has already written the triggering event in the same transaction.
    Learning is feature-gated and fail-soft: a memory write must never fail the
    feedback or Designer action the user just completed.
    """
    if not get_settings().ENABLE_FEEDBACK_LEARNING:
        return None
    try:
        preference_repo = SqlAlchemyPreferenceMemoryRepository(session)
        if not user_locked:
            await preference_repo.lock_user(user_id)
        await session.flush()
        now = datetime.now(UTC)
        events = await SqlAlchemyRecommendationRepository(session).list_recommendation_events(
            user_id, since=now - timedelta(days=DEFAULT_SUPPRESSION_DAYS),
        )
        reset_at, forgotten_before = await preference_repo.learning_cutoffs(user_id)
        signals = derive_learning_signals(
            events, now=now, reset_at=reset_at, forgotten_before=forgotten_before,
        )
    except Exception as exc:  # noqa: BLE001 — learning must never fail the user action
        logger.warning(
            "feedback_learning.derive_failed", user_id=str(user_id), error=str(exc),
        )
        return None

    for preference in signals.weak_preferences:
        try:
            # Savepoint per row: a DB error rolls back only this weak write, not
            # the append-only outcome event already flushed in the outer request.
            async with session.begin_nested():
                await record_preference(
                    preference_repo,
                    user_id=user_id,
                    preference_type=preference.preference_type,
                    preference_value=preference.preference_value,
                    polarity=preference.polarity,
                    confidence=preference.confidence,
                    source=SOURCE_FEEDBACK,
                    evidence_at=preference.evidence_at,
                    evidence_count=preference.evidence_count,
                    last_observed_at=preference.last_observed_at,
                )
        except PreferenceMemoryError as exc:
            logger.warning(
                "feedback_learning.preference_write_skipped",
                user_id=str(user_id), reason=str(exc),
            )
        except Exception as exc:  # noqa: BLE001 — fail-soft per preference
            logger.warning(
                "feedback_learning.preference_write_error",
                user_id=str(user_id), error=str(exc),
            )
    return signals
