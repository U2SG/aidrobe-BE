import hashlib
import uuid
from datetime import UTC, date, datetime, time, timedelta
from typing import cast

from sqlalchemy import ColumnElement, Select, and_, delete, func, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload, selectinload

from app.common.enums import ItemStatus, RecommendationEventType, RecommendationGenerationSource
from app.common.local_time import local_datetime, utc_now
from app.infrastructure.persistence.models.ask_conversation import AskStylingRevision
from app.infrastructure.persistence.models.operation_log import OperationLog
from app.infrastructure.persistence.models.recommendation import (
    DailyRecommendation,
    Outfit,
    OutfitFavorite,
    OutfitFeedback,
    OutfitItem,
    OutfitPlan,
    RecommendationEvent,
    RecommendationTrace,
    WearHistory,
)
from app.infrastructure.persistence.models.user import User, UserSettings
from app.infrastructure.persistence.models.wardrobe import WardrobeItem

FIRST_OUTFIT_GENERATION_SOURCE = "first_outfit_gate"
WEAR_FEEDBACK_TYPE = "wear_feedback"
_DESIGN_WEAR_FEEDBACK_LIMIT = 8


class SqlAlchemyRecommendationRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    @staticmethod
    def _wearable_filter(user_id: uuid.UUID) -> ColumnElement[bool]:
        return and_(
            WardrobeItem.user_id == user_id,
            WardrobeItem.status == ItemStatus.WEARABLE.value,
            WardrobeItem.fit_status != "no_longer_fits",
            WardrobeItem.deleted_at.is_(None),
        )

    async def get_wearable_items(self, user_id: uuid.UUID) -> list[WardrobeItem]:
        result = await self.session.scalars(
            select(WardrobeItem)
            .where(self._wearable_filter(user_id))
            .execution_options(populate_existing=True)
        )
        return list(result)

    async def get_wearable_snapshot(self, user_id: uuid.UUID) -> tuple[datetime, list[WardrobeItem]]:
        # Use the statement's database timestamp to order snapshots across
        # workers. The left join returns the timestamp even for an empty wardrobe.
        clock = select(func.statement_timestamp().label("read_at")).subquery()
        rows = (
            await self.session.execute(
                select(clock.c.read_at, WardrobeItem)
                .select_from(clock)
                .outerjoin(WardrobeItem, self._wearable_filter(user_id))
                .execution_options(populate_existing=True)
            )
        ).all()
        read_at: datetime = rows[0][0]
        return read_at, [item for _, item in rows if item is not None]

    async def list_forgotten_wearable_items(
        self, user_id: uuid.UUID, cutoff: date, limit: int = 20
    ) -> list[WardrobeItem]:
        """BE#80 — wearable items never worn or not worn since `cutoff`, most
        forgotten first (nulls = never worn, surfaced first)."""
        result = await self.session.scalars(
            select(WardrobeItem)
            .where(
                WardrobeItem.user_id == user_id,
                WardrobeItem.status == ItemStatus.WEARABLE.value,
                WardrobeItem.fit_status != "no_longer_fits",
                WardrobeItem.deleted_at.is_(None),
                or_(
                    WardrobeItem.last_worn_at.is_(None),
                    WardrobeItem.last_worn_at < cutoff,
                ),
            )
            .order_by(WardrobeItem.last_worn_at.asc().nulls_first())
            .limit(limit)
        )
        return list(result)

    async def recently_resurfaced_item_ids(
        self, user_id: uuid.UUID, since: datetime
    ) -> set[uuid.UUID]:
        """BE#80 — item ids already surfaced as a resurface insight since `since`
        (FE emits resurface_insight_viewed), so BE doesn't re-spam the same item."""
        result = await self.session.scalars(
            select(RecommendationEvent.item_id).where(
                RecommendationEvent.user_id == user_id,
                RecommendationEvent.event_type
                == RecommendationEventType.RESURFACE_INSIGHT_VIEWED.value,
                RecommendationEvent.created_at >= since,
                RecommendationEvent.item_id.is_not(None),
            )
        )
        return {item_id for item_id in result if item_id is not None}

    async def recent_worn_main_item_ids(self, user_id: uuid.UUID, target_date: date) -> set[str]:
        since = target_date - timedelta(days=3)
        result = await self.session.scalars(
            select(OutfitItem.item_id)
            .join(Outfit, Outfit.id == OutfitItem.outfit_id)
            .join(WearHistory, WearHistory.outfit_id == Outfit.id)
            .where(WearHistory.user_id == user_id, WearHistory.worn_date >= since)
        )
        return {str(item_id) for item_id in result}

    @staticmethod
    def _daily_query(*, for_display: bool) -> Select[tuple[DailyRecommendation]]:
        # Today exposes the trace ID. Generation and replay also need its JSONB payload.
        trace = (
            joinedload(DailyRecommendation.trace).load_only(RecommendationTrace.id)
            if for_display else selectinload(DailyRecommendation.trace)
        )
        return (
            select(DailyRecommendation)
            .options(selectinload(DailyRecommendation.outfits).selectinload(Outfit.items), trace)
            .execution_options(populate_existing=True)
        )

    async def get_daily(
        self, user_id: uuid.UUID, recommendation_date: date, *, for_display: bool = False,
    ) -> DailyRecommendation | None:
        # Filter to is_current=True so reads always see the latest revision.
        # Legacy single-row data already has is_current default=True so this
        # doesn't change behavior for pre-revision rows.
        return cast(
            DailyRecommendation | None,
            await self.session.scalar(
                self._daily_query(for_display=for_display)
                .where(
                    DailyRecommendation.user_id == user_id,
                    DailyRecommendation.recommendation_date == recommendation_date,
                    DailyRecommendation.is_current.is_(True),
                )
            ),
        )

    async def count_current_dailies(self, user_id: uuid.UUID, recommendation_date: date) -> int:
        """Issue #100 diagnostics — the is_current invariant is exactly one row
        per (user, date); any other count at read time indicates a revision
        write race."""
        return cast(
            int,
            await self.session.scalar(
                select(func.count())
                .select_from(DailyRecommendation)
                .where(
                    DailyRecommendation.user_id == user_id,
                    DailyRecommendation.recommendation_date == recommendation_date,
                    DailyRecommendation.is_current.is_(True),
                )
            ),
        )

    async def daily_recommendation_exists_for_user(
        self, daily_recommendation_id: uuid.UUID, user_id: uuid.UUID
    ) -> bool:
        """BE#81 — ownership guard for event attribution: a client-supplied
        recommendation_id must belong to this user before we store it (else an FK
        IntegrityError on a stale id, or cross-user attribution on a foreign one)."""
        return (
            await self.session.scalar(
                select(DailyRecommendation.id).where(
                    DailyRecommendation.id == daily_recommendation_id,
                    DailyRecommendation.user_id == user_id,
                )
            )
        ) is not None

    async def count_revisions_for_date(self, user_id: uuid.UUID, recommendation_date: date) -> int:
        """How many daily rows exist for this (user, date) regardless of
        is_current. Used by the refresh rate limit so 3 refreshes ⇒ 4 rows
        (rev 1 from background gen + 3 from refresh). System revisions written
        because an item became unwearable (read_time, revision > 1) are not the
        user's refreshes and don't count."""
        from sqlalchemy import and_, func, not_

        return cast(
            int,
            await self.session.scalar(
                select(func.count())
                .select_from(DailyRecommendation)
                .where(
                    DailyRecommendation.user_id == user_id,
                    DailyRecommendation.recommendation_date == recommendation_date,
                    not_(
                        and_(
                            DailyRecommendation.revision > 1,
                            DailyRecommendation.generation_source.in_(
                                (RecommendationGenerationSource.READ_TIME.value, FIRST_OUTFIT_GENERATION_SOURCE)
                            ),
                        )
                    ),
                )
            )
            or 0,
        )

    async def archive_current_and_revise(
        self,
        daily: DailyRecommendation,
        *,
        preserve_refresh_after: datetime | None = None,
        wardrobe_read_at: datetime | None = None,
    ) -> DailyRecommendation:
        """Phase D3 — refresh path. Flips the current row to is_current=False
        (engagement, wear_history, feedback all stay attached to the OLD
        outfit_ids — that's the whole point of versioning), then inserts a
        new row with revision = max+1, is_current=True. The caller still
        adds outfits to the returned new row.

        Distinct from `replace_daily` (which OVERWRITES in-place when there
        is no engagement). The two paths exist on purpose: background
        recompute ⇒ replace; user-initiated refresh ⇒ archive+revise.

        Concurrency: takes a Postgres advisory lock keyed by
        (user_id, recommendation_date). The lock holds for the outer
        transaction so the UPDATE → max-read → INSERT sequence is
        linearizable. Advisory locks (vs SELECT FOR UPDATE) cover the
        first-refresh case where no current row yet exists — there is
        nothing to lock at row level, but the advisory key is independent
        of row existence."""
        from sqlalchemy import func

        await self.lock_daily_write(daily.user_id, daily.recommendation_date)
        if preserve_refresh_after is not None or wardrobe_read_at is not None:
            existing = await self.get_daily(daily.user_id, daily.recommendation_date)
            if existing and self.daily_supersedes_generation(
                existing, preserve_refresh_after=preserve_refresh_after, wardrobe_read_at=wardrobe_read_at
            ):
                return existing

        # Under the lock now: serialize UPDATE → INSERT.
        await self.session.execute(
            update(DailyRecommendation)
            .where(
                DailyRecommendation.user_id == daily.user_id,
                DailyRecommendation.recommendation_date == daily.recommendation_date,
                DailyRecommendation.is_current.is_(True),
            )
            .values(is_current=False)
        )
        max_rev = (
            await self.session.scalar(
                select(func.coalesce(func.max(DailyRecommendation.revision), 0)).where(
                    DailyRecommendation.user_id == daily.user_id,
                    DailyRecommendation.recommendation_date == daily.recommendation_date,
                )
            )
            or 0
        )
        daily.revision = max_rev + 1
        daily.is_current = True
        daily.updated_at = utc_now()
        self.session.add(daily)
        await self.session.flush()
        return daily

    async def get_latest_before(
        self, user_id: uuid.UUID, target_date: date, *, for_display: bool = False,
    ) -> DailyRecommendation | None:
        return cast(
            DailyRecommendation | None,
            await self.session.scalar(
                self._daily_query(for_display=for_display)
                .where(
                    DailyRecommendation.user_id == user_id,
                    DailyRecommendation.recommendation_date < target_date,
                )
                .order_by(DailyRecommendation.recommendation_date.desc())
                .limit(1)
            ),
        )

    async def replace_daily(
        self,
        daily: DailyRecommendation,
        *,
        preserve_refresh_after: datetime | None = None,
        wardrobe_read_at: datetime | None = None,
    ) -> tuple[DailyRecommendation, bool]:
        """Replace an unengaged daily and report whether outfits should be written.

        The final guard runs under the shared daily advisory lock. This prevents
        an older background job from overwriting a user refresh that committed
        while the job was generating outside the lock.
        """
        await self.lock_daily_write(daily.user_id, daily.recommendation_date)
        existing = await self.get_daily(daily.user_id, daily.recommendation_date)
        if existing is not None:
            if self.daily_supersedes_generation(
                existing, preserve_refresh_after=preserve_refresh_after, wardrobe_read_at=wardrobe_read_at
            ):
                return existing, False
            if await self.daily_has_engagement(existing.id):
                return existing, False
            await self.session.execute(delete(Outfit).where(Outfit.daily_recommendation_id == existing.id))
            existing.status = daily.status
            existing.generation_source = daily.generation_source
            existing.score_breakdown = daily.score_breakdown
            existing.context_json = daily.context_json
            existing.updated_at = utc_now()
            await self.session.flush()
            return existing, True
        daily.updated_at = utc_now()
        self.session.add(daily)
        await self.session.flush()
        return daily, True

    @staticmethod
    def daily_supersedes_generation(
        existing: DailyRecommendation,
        *,
        preserve_refresh_after: datetime | None = None,
        wardrobe_read_at: datetime | None = None,
    ) -> bool:
        if existing.generation_source == RecommendationGenerationSource.DESIGNER.value:
            return True
        if existing.generation_source == RecommendationGenerationSource.REFRESH.value:
            updated_at = existing.updated_at
            if updated_at is not None and preserve_refresh_after is not None:
                return (updated_at if updated_at.tzinfo else updated_at.replace(tzinfo=UTC)) >= preserve_refresh_after
        if wardrobe_read_at is None or existing.trace is None:
            return False
        context = existing.trace.payload.get("context", {})
        value = context.get("wardrobe_read_at") if isinstance(context, dict) else None
        if not isinstance(value, str):
            return False
        try:
            existing_read_at = datetime.fromisoformat(value)
        except ValueError:
            return False
        return existing_read_at.tzinfo is not None and existing_read_at >= wardrobe_read_at

    async def lock_daily_write(
        self, user_id: uuid.UUID, recommendation_date: date
    ) -> None:
        # Refresh and background replacement share one lock namespace so their
        # update/insert paths cannot race each other or create split current rows.
        digest = hashlib.sha1(
            f"daily:{user_id}:{recommendation_date.isoformat()}".encode()
        ).digest()[:8]
        lock_key = int.from_bytes(digest, "big", signed=True)
        await self.session.execute(
            text("SELECT pg_advisory_xact_lock(:key)"), {"key": lock_key}
        )

    async def add_outfit(self, outfit: Outfit) -> Outfit:
        self.session.add(outfit)
        await self.session.flush()
        return outfit

    async def add_outfit_item(self, outfit_item: OutfitItem) -> OutfitItem:
        self.session.add(outfit_item)
        await self.session.flush()
        return outfit_item

    async def save_trace(self, trace: RecommendationTrace) -> RecommendationTrace:
        self.session.add(trace)
        await self.session.flush()
        return trace

    async def get_outfit_for_user(
        self, outfit_id: uuid.UUID, user_id: uuid.UUID, *, for_update: bool = False,
    ) -> Outfit | None:
        query = (
            select(Outfit).options(
                selectinload(Outfit.items),
                selectinload(Outfit.daily_recommendation),
            )
            .where(Outfit.id == outfit_id, Outfit.user_id == user_id)
        )
        if for_update:
            query = query.with_for_update(key_share=True)  # FOR NO KEY UPDATE
        return cast(Outfit | None, await self.session.scalar(query))

    async def list_favorited_outfits(
        self, user_id: uuid.UUID, *, limit: int, offset: int
    ) -> list[Outfit]:
        result = await self.session.scalars(
            select(Outfit)
            .join(OutfitFavorite, OutfitFavorite.outfit_id == Outfit.id)
            .options(selectinload(Outfit.items))
            .where(OutfitFavorite.user_id == user_id, Outfit.user_id == user_id)
            .order_by(OutfitFavorite.created_at.desc(), Outfit.id.desc())
            .limit(limit)
            .offset(offset)
        )
        return list(result)

    async def add_outfit_favorite(self, user_id: uuid.UUID, outfit_id: uuid.UUID) -> None:
        """Idempotently favorite an outfit for a user."""
        from sqlalchemy.dialects.postgresql import insert as pg_insert

        stmt = (
            pg_insert(OutfitFavorite)
            .values(user_id=user_id, outfit_id=outfit_id)
            .on_conflict_do_nothing(index_elements=["user_id", "outfit_id"])
        )
        await self.session.execute(stmt)
        await self.session.flush()

    async def remove_outfit_favorite(self, user_id: uuid.UUID, outfit_id: uuid.UUID) -> None:
        """Idempotently remove an outfit favorite."""
        await self.session.execute(
            delete(OutfitFavorite).where(
                OutfitFavorite.user_id == user_id,
                OutfitFavorite.outfit_id == outfit_id,
            )
        )
        await self.session.flush()

    async def list_favorited_outfit_ids(self, user_id: uuid.UUID, outfit_ids: list[uuid.UUID]) -> set[uuid.UUID]:
        if not outfit_ids:
            return set()
        result = await self.session.scalars(
            select(OutfitFavorite.outfit_id).where(
                OutfitFavorite.user_id == user_id,
                OutfitFavorite.outfit_id.in_(outfit_ids),
            )
        )
        return set(result.all())

    async def get_outfit_action_states(
        self, user_id: uuid.UUID, outfit_ids: list[uuid.UUID], worn_date: date,
    ) -> dict[uuid.UUID, tuple[bool, bool]]:
        """Read favorites and this day's wears for the visible owned outfits in one snapshot."""
        if not outfit_ids:
            return {}
        favorited = select(OutfitFavorite.outfit_id).where(
            OutfitFavorite.user_id == user_id, OutfitFavorite.outfit_id == Outfit.id,
        ).exists()
        worn = select(WearHistory.id).where(
            WearHistory.user_id == user_id, WearHistory.outfit_id == Outfit.id, WearHistory.worn_date == worn_date,
        ).exists()
        rows = await self.session.execute(
            select(Outfit.id, favorited, worn).where(Outfit.user_id == user_id, Outfit.id.in_(outfit_ids))
        )
        return {outfit_id: (is_favorited, is_worn) for outfit_id, is_favorited, is_worn in rows}

    async def get_wear_history(self, outfit_id: uuid.UUID, user_id: uuid.UUID, worn_date: date) -> WearHistory | None:
        return cast(
            WearHistory | None,
            await self.session.scalar(
                select(WearHistory).where(
                    WearHistory.outfit_id == outfit_id,
                    WearHistory.user_id == user_id,
                    WearHistory.worn_date == worn_date,
                )
            ),
        )

    async def add_wear_history(self, wear_history: WearHistory) -> WearHistory:
        self.session.add(wear_history)
        await self.session.flush()
        return wear_history

    async def insert_wear_history_idempotent(self, wear_history: WearHistory) -> tuple[WearHistory, bool]:
        """Insert wear_history with ON CONFLICT DO NOTHING on (user_id, outfit_id, worn_date).

        Returns (row, inserted) — when conflict, returns the existing row and inserted=False.
        """
        from sqlalchemy.dialects.postgresql import insert as pg_insert

        stmt = (
            pg_insert(WearHistory)
            .values(
                user_id=wear_history.user_id,
                outfit_id=wear_history.outfit_id,
                selected_at=wear_history.selected_at,
                worn_date=wear_history.worn_date,
                created_at=wear_history.created_at,
                ootd_image_url=wear_history.ootd_image_url,
            )
            .on_conflict_do_nothing(index_elements=["user_id", "outfit_id", "worn_date"])
            .returning(WearHistory.id)
        )
        result = await self.session.execute(stmt)
        new_id = result.scalar_one_or_none()
        if new_id is not None:
            await self.session.flush()
            row = await self.session.get(WearHistory, new_id)
            assert row is not None
            return row, True
        existing = await self.get_wear_history(wear_history.outfit_id, wear_history.user_id, wear_history.worn_date)
        assert existing is not None, "ON CONFLICT path but no existing row found"
        return existing, False

    async def daily_has_engagement(self, daily_recommendation_id: uuid.UUID) -> bool:
        designer_daily = await self.session.scalar(select(DailyRecommendation.id).where(
            DailyRecommendation.id == daily_recommendation_id,
            DailyRecommendation.generation_source == RecommendationGenerationSource.DESIGNER.value,
        ))
        if designer_daily is not None:
            return True
        feedback_id = await self.session.scalar(
            select(OutfitFeedback.id)
            .join(Outfit, Outfit.id == OutfitFeedback.outfit_id)
            .where(Outfit.daily_recommendation_id == daily_recommendation_id)
            .limit(1)
        )
        if feedback_id is not None:
            return True
        wear_history_id = await self.session.scalar(
            select(WearHistory.id)
            .join(Outfit, Outfit.id == WearHistory.outfit_id)
            .where(Outfit.daily_recommendation_id == daily_recommendation_id)
            .limit(1)
        )
        if wear_history_id is not None:
            return True
        # A favorited outfit is engagement too — otherwise a background recompute
        # could replace_daily() and cascade-delete the user's saved favorite.
        favorite_outfit_id = await self.session.scalar(
            select(OutfitFavorite.outfit_id)
            .join(Outfit, Outfit.id == OutfitFavorite.outfit_id)
            .where(Outfit.daily_recommendation_id == daily_recommendation_id)
            .limit(1)
        )
        return favorite_outfit_id is not None

    async def daily_has_wear(self, daily_recommendation_id: uuid.UUID) -> bool:
        """Whether the user already wore one of this daily's outfits."""
        worn = await self.session.scalar(
            select(WearHistory.id)
            .join(Outfit, Outfit.id == WearHistory.outfit_id)
            .where(Outfit.daily_recommendation_id == daily_recommendation_id)
            .limit(1)
        )
        return worn is not None

    async def daily_uses_unwearable_item(self, daily_recommendation_id: uuid.UUID) -> bool:
        """Whether any outfit of this daily includes an item that is deleted,
        not wearable, or no longer fits — the inverse of `get_wearable_items`."""
        found = await self.session.scalar(
            select(OutfitItem.item_id)
            .join(Outfit, Outfit.id == OutfitItem.outfit_id)
            .join(WardrobeItem, WardrobeItem.id == OutfitItem.item_id)
            .where(
                Outfit.daily_recommendation_id == daily_recommendation_id,
                or_(
                    WardrobeItem.deleted_at.is_not(None),
                    WardrobeItem.status != ItemStatus.WEARABLE.value,
                    WardrobeItem.fit_status == "no_longer_fits",
                ),
            )
            .limit(1)
        )
        return found is not None

    async def add_feedback(self, feedback: OutfitFeedback) -> OutfitFeedback:
        self.session.add(feedback)
        await self.session.flush()
        return feedback

    async def add_recommendation_event(self, event: RecommendationEvent) -> RecommendationEvent:
        """BE#40 — append one interaction event. Caller owns commit."""
        self.session.add(event)
        await self.session.flush()
        return event

    async def list_recommendation_events(
        self,
        user_id: uuid.UUID,
        *,
        since: datetime | None = None,
        until: datetime | None = None,
        event_type: str | None = None,
        event_types: tuple[str, ...] | None = None,
        source: str | None = None,
        exclude_event_type: str | None = None,
        limit: int = 200,
    ) -> list[RecommendationEvent]:
        """Query a user's events by time window and optional type/source filters,
        newest first — backed by the user/time and user/type/time indexes."""
        if event_type is not None and event_types is not None:
            raise ValueError("event_type and event_types are mutually exclusive")
        stmt = select(RecommendationEvent).where(RecommendationEvent.user_id == user_id)
        if since is not None:
            stmt = stmt.where(RecommendationEvent.created_at >= since)
        if until is not None:
            stmt = stmt.where(RecommendationEvent.created_at <= until)
        if event_type is not None:
            stmt = stmt.where(RecommendationEvent.event_type == event_type)
        if event_types is not None:
            stmt = stmt.where(RecommendationEvent.event_type.in_(event_types))
        if source is not None:
            stmt = stmt.where(RecommendationEvent.source == source)
        if exclude_event_type is not None:
            stmt = stmt.where(RecommendationEvent.event_type != exclude_event_type)
        stmt = stmt.order_by(RecommendationEvent.created_at.desc()).limit(limit)
        return list(await self.session.scalars(stmt))

    async def list_outfit_swaps(
        self, user_id: uuid.UUID, start: date, end: date,
    ) -> list[tuple[date, RecommendationEvent]]:
        rows = await self.session.execute(
            select(DailyRecommendation.recommendation_date, RecommendationEvent)
            .join(DailyRecommendation, DailyRecommendation.id == RecommendationEvent.recommendation_id)
            .where(
                RecommendationEvent.user_id == user_id,
                RecommendationEvent.event_type == RecommendationEventType.OUTFIT_SWAP_COMMITTED.value,
                RecommendationEvent.source == "revision",
                DailyRecommendation.user_id == user_id,
                DailyRecommendation.recommendation_date.between(start, end),
            )
        )
        return [(day, event) for day, event in rows]

    async def list_worn_tops(
        self, user_id: uuid.UUID, start: date, end: date, outfit_ids: set[uuid.UUID],
    ) -> list[tuple[date, uuid.UUID, uuid.UUID]]:
        rows = await self.session.execute(
            select(WearHistory.worn_date, WearHistory.outfit_id, OutfitItem.item_id)
            .join(OutfitItem, OutfitItem.outfit_id == WearHistory.outfit_id)
            .where(
                WearHistory.user_id == user_id,
                WearHistory.worn_date.between(start, end),
                WearHistory.outfit_id.in_(outfit_ids),
                OutfitItem.role == "top",
            )
        )
        return [(day, outfit_id, item_id) for day, outfit_id, item_id in rows]

    async def get_feedback_for_user(self, outfit_id: uuid.UUID, user_id: uuid.UUID) -> OutfitFeedback | None:
        return cast(
            OutfitFeedback | None,
            await self.session.scalar(
                select(OutfitFeedback).where(
                    OutfitFeedback.outfit_id == outfit_id,
                    OutfitFeedback.user_id == user_id,
                    OutfitFeedback.feedback_type != WEAR_FEEDBACK_TYPE,
                )
            ),
        )

    async def owns_feedback_outfit(
        self, outfit_id: uuid.UUID, user_id: uuid.UUID, *, lock: bool = False,
    ) -> bool:
        stmt = select(Outfit.id).where(Outfit.id == outfit_id, Outfit.user_id == user_id)
        if lock:
            # Serialize feedback writers without blocking FK reads of this
            # outfit (for example a concurrent ordinary feedback event).
            stmt = stmt.with_for_update(key_share=True)
        return await self.session.scalar(stmt) is not None

    async def get_wear_feedback_for_user(self, outfit_id: uuid.UUID, user_id: uuid.UUID) -> OutfitFeedback | None:
        result = await self.session.scalars(select(OutfitFeedback).where(
            OutfitFeedback.outfit_id == outfit_id,
            OutfitFeedback.user_id == user_id,
            OutfitFeedback.feedback_type == WEAR_FEEDBACK_TYPE,
        ))
        return result.first()

    async def list_design_wear_feedback(
        self, user_id: uuid.UUID, conversation_id: uuid.UUID,
    ) -> list[tuple[int, OutfitFeedback]]:
        # Adopting a draft reuses the immutable outfit, so keep its original
        # revision number and include the experience just once.
        revisions = (
            select(AskStylingRevision.outfit_id, func.min(AskStylingRevision.revision).label("revision"))
            .where(AskStylingRevision.user_id == user_id, AskStylingRevision.conversation_id == conversation_id)
            .group_by(AskStylingRevision.outfit_id)
            .subquery()
        )
        rows = await self.session.execute(
            select(revisions.c.revision, OutfitFeedback)
            .select_from(revisions)
            .join(OutfitFeedback, OutfitFeedback.outfit_id == revisions.c.outfit_id)
            .where(OutfitFeedback.user_id == user_id, OutfitFeedback.feedback_type == WEAR_FEEDBACK_TYPE)
            .order_by(
                OutfitFeedback.reason_tags["updated_at"].astext.desc().nulls_last(),
                revisions.c.revision.desc(),
            )
            .limit(_DESIGN_WEAR_FEEDBACK_LIMIT)
        )
        return [(revision, feedback) for revision, feedback in rows]

    async def get_outfit_history(
        self,
        user_id: uuid.UUID,
        start_date: date | None,
        end_date: date | None,
        limit: int,
        offset: int,
    ) -> list[tuple[WearHistory, Outfit, OutfitFeedback | None]]:
        statement = (
            select(WearHistory, Outfit, OutfitFeedback)
            .join(Outfit, Outfit.id == WearHistory.outfit_id)
            .outerjoin(
                OutfitFeedback,
                and_(
                    OutfitFeedback.outfit_id == Outfit.id,
                    OutfitFeedback.user_id == user_id,
                    OutfitFeedback.feedback_type != WEAR_FEEDBACK_TYPE,
                ),
            )
            .where(WearHistory.user_id == user_id)
            .order_by(WearHistory.worn_date.desc(), WearHistory.selected_at.desc())
            .limit(limit)
            .offset(offset)
        )
        if start_date is not None:
            statement = statement.where(WearHistory.worn_date >= start_date)
        if end_date is not None:
            statement = statement.where(WearHistory.worn_date <= end_date)
        rows = await self.session.execute(statement)
        return [(row[0], row[1], row[2]) for row in rows.all()]

    async def users_with_settings(self) -> list[User]:
        """All users with settings eagerly loaded — the midday checkpoint
        (BE#126) needs each user's timezone to bucket by local hour."""
        result = await self.session.scalars(select(User).options(selectinload(User.settings)))
        return list(result)

    async def has_app_open_since(self, user_id: uuid.UUID, since: datetime) -> bool:
        """BE#126 — whether the user opened the app after `since` (UTC). The
        /today handler logs an `app_open` operation on every read."""
        return (
            await self.session.scalar(
                select(OperationLog.id)
                .where(
                    OperationLog.user_id == user_id,
                    OperationLog.event == "app_open",
                    OperationLog.created_at >= since,
                )
                .limit(1)
            )
        ) is not None

    async def users_without_departure_time(self) -> list[User]:
        result = await self.session.scalars(
            select(User)
            .options(selectinload(User.settings))
            .outerjoin(UserSettings)
            .where(UserSettings.departure_time.is_(None))
        )
        return list(result)

    async def users_due_for_departure_generation(
        self, now: datetime, default_timezone: str
    ) -> list[User]:
        result = await self.session.scalars(
            select(User)
            .options(selectinload(User.settings))
            .join(UserSettings)
            .where(UserSettings.departure_time.is_not(None))
        )
        return [
            user
            for user in result
            if user.settings is not None
            and user.settings.departure_time is not None
            and _time_in_next_window(
                user.settings.departure_time,
                local_datetime(now, user.settings.timezone, default_timezone).time(),
                minutes=90,
            )
        ]

    async def get_recent_wear_history(
        self,
        user_id: uuid.UUID,
        target_date: date,
        days: int = 30,
    ) -> list[WearHistory]:
        since = target_date - timedelta(days=days)
        result = await self.session.scalars(
            select(WearHistory).where(
                WearHistory.user_id == user_id,
                WearHistory.worn_date >= since,
            )
        )
        return list(result)

    async def get_user_location(self, user_id: uuid.UUID) -> str | None:
        return await self.session.scalar(select(UserSettings.location).where(UserSettings.user_id == user_id))

    async def get_user_timezone(self, user_id: uuid.UUID) -> str | None:
        return await self.session.scalar(
            select(UserSettings.timezone).where(UserSettings.user_id == user_id)
        )

    async def get_recent_worn_outfit_item_ids(
        self, user_id: uuid.UUID, target_date: date, days: int = 7
    ) -> list[set[str]]:
        since = target_date - timedelta(days=days)
        rows = await self.session.execute(
            select(WearHistory.outfit_id, OutfitItem.item_id)
            .join(OutfitItem, OutfitItem.outfit_id == WearHistory.outfit_id)
            .where(
                WearHistory.user_id == user_id,
                WearHistory.worn_date >= since,
                WearHistory.worn_date < target_date,
            )
        )
        outfit_items: dict[uuid.UUID, set[str]] = {}
        for outfit_id, item_id in rows:
            outfit_items.setdefault(outfit_id, set()).add(str(item_id))
        return list(outfit_items.values())

    async def get_recent_recommended_outfit_item_ids(
        self, user_id: uuid.UUID, target_date: date, days: int = 7
    ) -> list[set[str]]:
        """BE#39 — item-sets of outfits RECOMMENDED (current revision) within the
        window, so diversity avoids repeating a look the user was recently shown,
        not only ones they wore. Excludes today (recommendation_date < target)."""
        since = target_date - timedelta(days=days)
        rows = await self.session.execute(
            select(Outfit.id, OutfitItem.item_id)
            .join(DailyRecommendation, DailyRecommendation.id == Outfit.daily_recommendation_id)
            .join(OutfitItem, OutfitItem.outfit_id == Outfit.id)
            .where(
                DailyRecommendation.user_id == user_id,
                DailyRecommendation.is_current.is_(True),
                DailyRecommendation.recommendation_date >= since,
                DailyRecommendation.recommendation_date < target_date,
            )
        )
        outfit_items: dict[uuid.UUID, set[str]] = {}
        for outfit_id, item_id in rows:
            outfit_items.setdefault(outfit_id, set()).add(str(item_id))
        return list(outfit_items.values())

    async def recent_recommended_main_item_ids(self, user_id: uuid.UUID, target_date: date, days: int = 7) -> set[str]:
        """BE#39 — hero (top/dress) item ids RECOMMENDED within the window, so
        the freshness signal also rotates recently-recommended hero pieces, not
        only worn ones."""
        since = target_date - timedelta(days=days)
        result = await self.session.scalars(
            select(OutfitItem.item_id)
            .join(Outfit, Outfit.id == OutfitItem.outfit_id)
            .join(DailyRecommendation, DailyRecommendation.id == Outfit.daily_recommendation_id)
            .where(
                DailyRecommendation.user_id == user_id,
                DailyRecommendation.is_current.is_(True),
                DailyRecommendation.recommendation_date >= since,
                DailyRecommendation.recommendation_date < target_date,
                OutfitItem.role.in_(["top", "dress"]),
            )
        )
        return {str(item_id) for item_id in result}

    async def get_recent_feedback(self, user_id: uuid.UUID, days: int = 30) -> list[OutfitFeedback]:
        since = datetime.now(UTC) - timedelta(days=days)
        result = await self.session.scalars(
            select(OutfitFeedback).where(
                OutfitFeedback.user_id == user_id,
                OutfitFeedback.created_at >= since,
                OutfitFeedback.feedback_type != WEAR_FEEDBACK_TYPE,
            )
        )
        return list(result)

    async def get_outfit_main_item_ids(self, outfit_ids: list[uuid.UUID]) -> dict[str, str]:
        """Return {outfit_id_str: main_wardrobe_item_id_str} for the given outfit ids.

        Main item is the first OutfitItem with role 'top' or 'dress', falling back to
        the lowest display_order item.
        """
        if not outfit_ids:
            return {}
        rows = await self.session.execute(
            select(OutfitItem.outfit_id, OutfitItem.item_id, OutfitItem.role)
            .where(OutfitItem.outfit_id.in_(outfit_ids))
            .order_by(OutfitItem.outfit_id, OutfitItem.display_order)
        )
        outfit_map: dict[str, str] = {}
        for outfit_id, item_id, role in rows:
            key = str(outfit_id)
            if key not in outfit_map:
                outfit_map[key] = str(item_id)
            if role in {"top", "dress"}:
                outfit_map[key] = str(item_id)
        return outfit_map

    # --- V4 Outfit Calendar ---------------------------------------------

    async def add_outfit_plan(self, plan: OutfitPlan) -> OutfitPlan:
        self.session.add(plan)
        await self.session.flush()
        return plan

    async def get_outfit_plan_for_user(self, plan_id: uuid.UUID, user_id: uuid.UUID) -> OutfitPlan | None:
        return cast(
            OutfitPlan | None,
            await self.session.scalar(
                select(OutfitPlan).where(OutfitPlan.id == plan_id, OutfitPlan.user_id == user_id)
            ),
        )

    async def list_plans_in_range(
        self,
        user_id: uuid.UUID,
        start: date,
        end: date,
        status: str = "planned",
    ) -> list[OutfitPlan]:
        result = await self.session.scalars(
            select(OutfitPlan)
            .where(
                OutfitPlan.user_id == user_id,
                OutfitPlan.status == status,
                OutfitPlan.planned_date >= start,
                OutfitPlan.planned_date <= end,
            )
            .order_by(OutfitPlan.planned_date)
        )
        return list(result)

    async def list_wear_history_in_range(self, user_id: uuid.UUID, start: date, end: date) -> list[WearHistory]:
        result = await self.session.scalars(
            select(WearHistory)
            .where(
                WearHistory.user_id == user_id,
                WearHistory.worn_date >= start,
                WearHistory.worn_date <= end,
            )
            .order_by(WearHistory.worn_date)
        )
        return list(result)

    async def update_outfit_plan(self, plan: OutfitPlan) -> OutfitPlan:
        self.session.add(plan)
        await self.session.flush()
        # `updated_at` is server-side `onupdate=func.now()`; an UPDATE doesn't
        # RETURN it, so it's expired after flush. Reload inside the async
        # context — otherwise the caller's from_model() reads an expired
        # attribute and trips MissingGreenlet on the implicit sync load.
        await self.session.refresh(plan)
        return plan

    async def get_outfit_summaries(self, outfit_ids: list[uuid.UUID]) -> dict[uuid.UUID, Outfit]:
        """Batch-load outfits for calendar cells, avoiding N+1."""
        if not outfit_ids:
            return {}
        result = await self.session.scalars(select(Outfit).where(Outfit.id.in_(outfit_ids)))
        return {o.id: o for o in result}


def _time_in_next_window(target: time, start: time, minutes: int) -> bool:
    target_minute = target.hour * 60 + target.minute
    start_minute = start.hour * 60 + start.minute
    delta = (target_minute - start_minute) % (24 * 60)
    return 0 <= delta <= minutes
