import uuid
from datetime import UTC, date, datetime

from sqlalchemy import Date, case, delete, func, select, update

from app.common import error_codes
from app.common.enums import RecommendationEventType
from app.common.exceptions import FriendlyException
from app.infrastructure.persistence.models.operation_log import OperationLog
from app.infrastructure.persistence.models.recommendation import Outfit, OutfitItem, RecommendationEvent, WearHistory
from app.infrastructure.persistence.models.wardrobe import WardrobeItem
from app.infrastructure.persistence.repositories.recommendation_repo import (
    SqlAlchemyRecommendationRepository,
)


class WearOutfit:
    def __init__(self, repository: SqlAlchemyRecommendationRepository) -> None:
        self.repository = repository

    async def _lock_outfit(self, outfit_id: uuid.UUID, user_id: uuid.UUID) -> Outfit:
        outfit = await self.repository.get_outfit_for_user(outfit_id, user_id, for_update=True)
        if outfit is None:
            raise FriendlyException(error_codes.NOT_FOUND, "Outfit not found", status_code=404)
        return outfit

    async def _lock_items(self, outfit: Outfit) -> list[uuid.UUID]:
        # Different outfits can share several pieces. Lock them in the same order
        # before changing counters or reading the remaining wear dates.
        return list(await self.repository.session.scalars(
            select(WardrobeItem.id).where(
                WardrobeItem.user_id == outfit.user_id,
                WardrobeItem.id.in_(piece.item_id for piece in outfit.items),
            ).order_by(WardrobeItem.id).with_for_update(key_share=True)
        ))

    async def execute(
        self, outfit_id: uuid.UUID, user_id: uuid.UUID, worn_date: date
    ) -> tuple[WearHistory, bool]:
        outfit = await self._lock_outfit(outfit_id, user_id)

        now = datetime.now(UTC)
        wear_history, inserted = await self.repository.insert_wear_history_idempotent(
            WearHistory(
                user_id=user_id,
                outfit_id=outfit_id,
                selected_at=now,
                worn_date=worn_date,
                created_at=now,
            )
        )

        if not inserted:
            return wear_history, False

        # BE#40 — a real (non-duplicate) wear is a learning signal. Gated on
        # `inserted` so duplicate wear posts (same user/outfit/day) don't
        # double-count. Attributed to the outfit's daily recommendation.
        await self.repository.add_recommendation_event(
            RecommendationEvent(
                user_id=user_id,
                recommendation_id=outfit.daily_recommendation_id,
                outfit_id=outfit_id,
                event_type=RecommendationEventType.WORN.value,
                source="wear",
                event_metadata={"worn_date": worn_date.isoformat()},
                created_at=now,
            )
        )

        item_ids = await self._lock_items(outfit)
        if item_ids:
            # Single round-trip: bump wear_count and forward-only update last_worn_at.
            await self.repository.session.execute(
                update(WardrobeItem)
                .where(WardrobeItem.id.in_(item_ids))
                .values(
                    wear_count=WardrobeItem.wear_count + 1,
                    last_worn_at=func.greatest(
                        func.coalesce(WardrobeItem.last_worn_at, worn_date),
                        worn_date,
                    ),
                )
            )

        return wear_history, True

    async def undo(self, outfit_id: uuid.UUID, user_id: uuid.UUID, worn_date: date) -> bool:
        outfit = await self._lock_outfit(outfit_id, user_id)
        session = self.repository.session
        selected_at = await session.scalar(delete(WearHistory).where(
            WearHistory.user_id == user_id, WearHistory.outfit_id == outfit_id, WearHistory.worn_date == worn_date,
        ).returning(WearHistory.selected_at))
        if selected_at is None:
            return False

        # Legacy outfit signals predate worn_date metadata. The writer stored
        # the same timestamp on the history row and its learning event.
        event_date = RecommendationEvent.event_metadata["worn_date"].astext
        await session.execute(delete(RecommendationEvent).where(
            RecommendationEvent.user_id == user_id, RecommendationEvent.outfit_id == outfit_id,
            RecommendationEvent.event_type == RecommendationEventType.WORN.value,
            RecommendationEvent.source == "wear", RecommendationEvent.created_at == selected_at,
            event_date.is_(None) | (event_date == worn_date.isoformat()),
        ))
        await session.execute(delete(OperationLog).where(
            OperationLog.user_id == user_id, OperationLog.event == "outfit_worn",
            OperationLog.properties["outfit_id"].astext == str(outfit_id),
            OperationLog.properties["worn_date"].astext == worn_date.isoformat(),
        ))
        item_ids = await self._lock_items(outfit)
        outfit_wear = select(func.max(WearHistory.worn_date)).join(
            OutfitItem, OutfitItem.outfit_id == WearHistory.outfit_id,
        ).where(WearHistory.user_id == user_id, OutfitItem.item_id == WardrobeItem.id).correlate(WardrobeItem)
        manual_wear = select(func.max(RecommendationEvent.event_metadata["worn_date"].astext.cast(Date))).where(
            RecommendationEvent.user_id == user_id, RecommendationEvent.item_id == WardrobeItem.id,
            RecommendationEvent.event_type == RecommendationEventType.WORN.value,
            RecommendationEvent.source == "manual",
        ).correlate(WardrobeItem)
        await session.execute(update(WardrobeItem).where(WardrobeItem.id.in_(item_ids)).values(
            wear_count=func.greatest(0, WardrobeItem.wear_count - 1),
            last_worn_at=case(
                (WardrobeItem.last_worn_at == worn_date,
                 func.greatest(outfit_wear.scalar_subquery(), manual_wear.scalar_subquery())),
                else_=WardrobeItem.last_worn_at,
            ),
        ))
        return True
