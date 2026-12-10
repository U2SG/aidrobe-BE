import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select

from app.application.recommendations.designer_outcome_snapshots import load_item_trait_snapshots
from app.application.recommendations.feedback_learning_service import apply_feedback_learning
from app.common import error_codes
from app.common.enums import FeedbackType, RecommendationEventType
from app.common.exceptions import FriendlyException
from app.infrastructure.persistence.models.ask_conversation import AskStylingRevision
from app.infrastructure.persistence.models.recommendation import OutfitFeedback, RecommendationEvent
from app.infrastructure.persistence.repositories.recommendation_repo import (
    SqlAlchemyRecommendationRepository,
)

# BE#40 — outfit feedback is also an interaction signal. Every rating emits an
# event (love/like → liked, dislike → disliked, neutral → neutral) so the
# append-only learning stream never loses a neutral the user later overwrites;
# the raw rating is also preserved in event_metadata.
_FEEDBACK_EVENT_MAP = {
    FeedbackType.LOVE.value: RecommendationEventType.LIKED.value,
    FeedbackType.LIKE.value: RecommendationEventType.LIKED.value,
    FeedbackType.NEUTRAL.value: RecommendationEventType.NEUTRAL.value,
    FeedbackType.DISLIKE.value: RecommendationEventType.DISLIKED.value,
}


class FeedbackOutfit:
    def __init__(self, repository: SqlAlchemyRecommendationRepository) -> None:
        self.repository = repository

    async def execute(
        self,
        outfit_id: uuid.UUID,
        user_id: uuid.UUID,
        feedback_type: str,
        reason_tags: list[str] | None = None,
    ) -> OutfitFeedback:
        if feedback_type not in {feedback.value for feedback in FeedbackType}:
            raise FriendlyException(
                error_codes.VALIDATION_ERROR, "Invalid feedback type", status_code=422
            )
        outfit = await self.repository.get_outfit_for_user(outfit_id, user_id)
        if outfit is None:
            raise FriendlyException(error_codes.NOT_FOUND, "Outfit not found", status_code=404)

        # BE#40 — record the interaction as an attributed event (always, no flag:
        # the learning stream must accumulate even before any ranking consumes it).
        # BE#67 — also persist the outfit's item-set signature so the suppression
        # learner can match "the same look" across the new outfit row generated
        # each day (events carry only outfit_id, which is fresh per generation).
        event_type = _FEEDBACK_EVENT_MAP.get(feedback_type)
        if event_type is not None:
            styling_revision = await self.repository.session.scalar(select(AskStylingRevision).where(
                AskStylingRevision.user_id == user_id,
                AskStylingRevision.outfit_id == outfit_id,
            ).order_by(AskStylingRevision.created_at.desc(), AskStylingRevision.revision.desc()).limit(1))
            event_metadata: dict[str, Any] = {
                "feedback_type": feedback_type,
                "reason_tags": reason_tags or [],
                "item_ids": [str(oi.item_id) for oi in outfit.items],
            }
            if styling_revision is not None:
                item_ids = [oi.item_id for oi in outfit.items]
                event_metadata["item_traits"] = await load_item_trait_snapshots(
                    self.repository.session, user_id, item_ids,
                )
                designer_outcome = {
                    RecommendationEventType.DISLIKED.value: "rejected",
                    RecommendationEventType.LIKED.value: "liked",
                    RecommendationEventType.NEUTRAL.value: "neutral",
                }.get(event_type)
                event_metadata.update({
                    "conversation_id": str(styling_revision.conversation_id),
                    "styling_revision_id": str(styling_revision.id),
                    "styling_revision": styling_revision.revision,
                })
                if designer_outcome is not None:
                    event_metadata["designer_outcome"] = designer_outcome
            await self.repository.add_recommendation_event(
                RecommendationEvent(
                    user_id=user_id,
                    recommendation_id=outfit.daily_recommendation_id,
                    outfit_id=outfit_id,
                    event_type=event_type,
                    source="outfit_feedback",
                    event_metadata=event_metadata,
                    created_at=datetime.now(UTC),
                )
            )
            await apply_feedback_learning(self.repository.session, user_id)

        existing = await self.repository.get_feedback_for_user(outfit_id, user_id)
        if existing is not None:
            existing.feedback_type = feedback_type
            existing.reason_tags = {"tags": reason_tags or []}
            return existing
        return await self.repository.add_feedback(
            OutfitFeedback(
                user_id=user_id,
                outfit_id=outfit_id,
                feedback_type=feedback_type,
                reason_tags={"tags": reason_tags or []},
                created_at=datetime.now(UTC),
            )
        )
