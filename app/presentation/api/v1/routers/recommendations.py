import dataclasses
import uuid
from datetime import UTC, date, datetime, time, timedelta
from typing import Annotated, Any

import structlog
from fastapi import APIRouter, Depends, Query
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import ColumnElement, and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.ask.design_types import StylingConstraints
from app.application.ask.styling import StylingService
from app.application.outfits.feedback import FeedbackOutfit
from app.application.outfits.obstacles import (
    attach_replacement_candidates,
    detect_obstacles,
    detect_weather_mismatch,
    has_dirty,
)
from app.application.outfits.prep import compute_prep
from app.application.outfits.replacements import find_replacement_candidates
from app.application.outfits.scoring.dynamic import compute_dynamic_scores
from app.application.outfits.wear import WearOutfit
from app.application.outfits.wear_feedback import WearFeedback, WearFeedbackDetails
from app.application.recommendations.background import schedule_today_recompute
from app.application.recommendations.context_override import EXCLUDE_DRESS, AppliedOverride, resolve_override
from app.application.recommendations.feasibility import (
    OPTIONAL_SHOES_GUIDANCE,
    complete_stored_outfits,
    missing_outfit_guidance,
    missing_outfit_slots,
)
from app.application.recommendations.feedback_tags import get_tags_for_scene
from app.application.recommendations.generator import RecommendationGenerator
from app.application.recommendations.get_today import GetTodayRecommendation
from app.application.recommendations.ingest_event import IngestRecommendationEvent
from app.application.recommendations.resurface_insight import build_resurface_insight
from app.application.recommendations.style_context import build_style_context
from app.application.wardrobe.submit_fit_feedback import SubmitFitFeedback
from app.bootstrap.container import llm_service, weather_service
from app.common import error_codes
from app.common.category_to_role import map_category_to_role
from app.common.enums import (
    FitStatus,
    RecommendationEventType,
    RecommendationGenerationSource,
    RecommendationStatus,
    TimeSensitivity,
    WardrobeItemStatus,
)
from app.common.exceptions import FriendlyException
from app.common.i18n import I18nMessage
from app.common.local_time import local_datetime, seconds_until_local_day_end, utc_now
from app.common.season import current_season
from app.config.settings import get_settings
from app.infrastructure.cache.client import (
    get_redis_client,
    invalidate_daily_recommendation_cache,
)
from app.infrastructure.cache.keys import build_daily_recommendation_cache_key
from app.infrastructure.persistence.models.ask_conversation import AskStylingRevision
from app.infrastructure.persistence.models.recommendation import DailyRecommendation, Outfit
from app.infrastructure.persistence.models.user import User, UserSettings
from app.infrastructure.persistence.models.wardrobe import WardrobeItem
from app.infrastructure.persistence.repositories.operation_log_repo import (
    SqlAlchemyOperationLogRepository,
)
from app.infrastructure.persistence.repositories.recommendation_repo import (
    SqlAlchemyRecommendationRepository,
)
from app.infrastructure.persistence.repositories.style_repo import SqlAlchemyStyleRepository
from app.infrastructure.persistence.repositories.user_repo import SqlAlchemyUserRepository
from app.infrastructure.persistence.repositories.wardrobe_repo import SqlAlchemyWardrobeRepository
from app.infrastructure.persistence.session import get_db_session
from app.presentation.api.v1.deps import get_current_user
from app.presentation.api.v1.render_url import wardrobe_image_urls
from app.presentation.api.v1.schemas.ask import ReviseOutfitRequest, StylingResponse
from app.presentation.api.v1.schemas.common import ResponseModel
from app.presentation.api.v1.schemas.recommendations import (
    AppliedContextResponse,
    FavoriteOutfitResponse,
    FavoriteOutfitsResponse,
    FeedbackBundleRequest,
    FeedbackBundleResponse,
    FeedbackRequest,
    FeedbackResponse,
    FeedbackTagResponse,
    FeedbackTagsResponse,
    FirstOutfitGateResponse,
    ObstacleResponse,
    OutfitHistoryItemResponse,
    OutfitHistoryResponse,
    OutfitResponse,
    OutfitScoresResponse,
    OutfitWearStateResponse,
    ReasoningItem,
    RecommendationEventRequest,
    RecommendationEventResponse,
    RecommendationIdentityResponse,
    RecommendationItemResponse,
    RefreshTodayRequest,
    ReplacementCandidateResponse,
    ReplacementCandidatesResponse,
    ResurfaceInsightResponse,
    StyleContextResponse,
    TodayContextResponse,
    TodayRecommendationResponse,
    UndoWearOutfitResponse,
    WearFeedbackRecord,
    WearFeedbackSnapshot,
    WearOutfitRequest,
    WearOutfitResponse,
    WeatherContextResponse,
)

router = APIRouter(prefix="/v1/recommendations", tags=["recommendations"])
logger = structlog.get_logger(__name__)

_GENERATION_SOURCE_ALIASES: dict[str, RecommendationGenerationSource] = {
    source.value: source for source in RecommendationGenerationSource
} | {
    "nightly_fallback": RecommendationGenerationSource.NIGHTLY,
    "departure_pre_generate": RecommendationGenerationSource.DEPARTURE,
    "first_outfit_gate": RecommendationGenerationSource.READ_TIME,
    "fallback": RecommendationGenerationSource.READ_TIME,
    "mutation": RecommendationGenerationSource.READ_TIME,
}


def _recommendation_identity(
    daily: DailyRecommendation | None,
) -> RecommendationIdentityResponse:
    if daily is None or daily.id is None:
        return RecommendationIdentityResponse()
    generation_source = _GENERATION_SOURCE_ALIASES.get(daily.generation_source)
    if (
        daily.generation_source == RecommendationGenerationSource.REFRESH.value
        and isinstance(daily.context_json, dict)
        and daily.context_json.get("constraints")
    ):
        generation_source = RecommendationGenerationSource.CONTEXT_OVERRIDE
    return RecommendationIdentityResponse(
        recommendation_id=daily.id,
        revision=daily.revision,
        generated_at=daily.updated_at,
        generation_source=generation_source,
        trace_id=daily.trace.id if daily.trace is not None else None,
    )


def _build_base_outfit_response(outfit: Outfit) -> OutfitResponse:
    # BE#37/#38 — reasoning is persisted on the row; surface it only when the
    # flag is on (no extra query — it's a column).
    reasoning: list[ReasoningItem] | None = None
    raw_reasoning = outfit.reasoning_json
    if get_settings().ENABLE_TODAY_REASONING and isinstance(raw_reasoning, list):
        reasoning = [ReasoningItem(**r) for r in raw_reasoning if isinstance(r, dict)]
    return OutfitResponse(
        outfit_id=outfit.id,
        type=outfit.outfit_type,
        title=outfit.title,
        reason=outfit.reason_text,
        time_sensitivity=outfit.time_sensitivity,
        items=[
            RecommendationItemResponse(
                item_id=item.item_id,
                category=item.role,
                display_role=map_category_to_role(item.role),
            )
            for item in sorted(outfit.items, key=lambda i: i.display_order)
        ],
        reasoning=reasoning,
    )


# Backwards-compatible alias for callers that don't need explainability.
def outfit_response(outfit: Outfit) -> OutfitResponse:
    return _build_base_outfit_response(outfit)


async def _load_outfit_items(
    session: AsyncSession, outfits: list[Outfit], *filters: ColumnElement[bool],
) -> dict[uuid.UUID, WardrobeItem]:
    item_ids = {piece.item_id for outfit in outfits for piece in outfit.items}
    if not item_ids:
        return {}
    rows = await session.scalars(
        select(WardrobeItem).where(WardrobeItem.id.in_(item_ids), *filters).execution_options(populate_existing=True)
    )
    return {item.id: item for item in rows}


async def _enrich_outfits(
    session: AsyncSession,
    outfits: list[Outfit],
    today: date,
    *,
    user_id: uuid.UUID,
    action_date: date | None = None,
    context_json: dict[str, Any] | None = None,
    items_by_id: dict[uuid.UUID, WardrobeItem] | None = None,
) -> list[OutfitResponse]:
    """Attach current user actions, then enrich garments when their feature is enabled."""
    settings = get_settings()
    base = [_build_base_outfit_response(outfit) for outfit in outfits]
    await _refresh_outfit_actions(session, user_id, base, action_date or today)
    if not (settings.ENABLE_OUTFIT_SCORES or settings.ENABLE_OBSTACLES or settings.ENABLE_PREP_STEPS):
        return base

    if not outfits:
        return base
    if items_by_id is None:
        items_by_id = await _load_outfit_items(session, outfits)
    season = current_season(today)

    enriched: list[OutfitResponse] = []
    for outfit, base_resp in zip(outfits, base, strict=True):
        ordered_outfit_items = sorted(outfit.items, key=lambda i: i.display_order)
        missing_ids = [oi.item_id for oi in ordered_outfit_items if oi.item_id not in items_by_id]
        if missing_ids:
            # Silent drops mask data integrity issues — log but don't fail.
            logger.warning(
                "enrich_outfits.missing_items",
                outfit_id=str(outfit.id),
                missing_ids=[str(mid) for mid in missing_ids],
            )
        ordered_items = [
            items_by_id[oi.item_id]
            for oi in ordered_outfit_items
            if oi.item_id in items_by_id
        ]
        if not ordered_items:
            # All items gone (deleted / orphaned). Return base response without
            # enrichment rather than running helpers on empty input.
            logger.warning("enrich_outfits.empty_after_lookup", outfit_id=str(outfit.id))
            enriched.append(base_resp)
            continue

        # Per-outfit error boundary: one bad outfit must NOT 5xx the whole
        # /today response. On failure we keep the base outfit, drop only the
        # explainability bits.
        try:
            obstacles_payload: list[dict[str, Any]] = []
            if settings.ENABLE_OBSTACLES:
                obstacles_payload = detect_obstacles(
                    ordered_items, today=today, current_season=season
                )
                # Phase D — weather_mismatch + per-obstacle replacement IDs.
                # Both are flag-gated through ENABLE_OBSTACLES; Phase D
                # treats them as "obstacle quality" rather than independent
                # toggles to avoid flag combinatorics.
                obstacles_payload.extend(
                    detect_weather_mismatch(ordered_items, context_json)
                )
                obstacles_payload = await attach_replacement_candidates(
                    session, obstacles_payload, ordered_items
                )
                base_resp.obstacles = [ObstacleResponse(**o) for o in obstacles_payload]
            if settings.ENABLE_OUTFIT_SCORES:
                scores = compute_dynamic_scores(
                    ordered_items,
                    outfit.score_breakdown_json,
                    has_dirty_obstacle=has_dirty(obstacles_payload),
                )
                base_resp.scores = OutfitScoresResponse(**scores.model_dump())
            if settings.ENABLE_PREP_STEPS:
                prep = compute_prep(ordered_items)
                base_resp.prep_steps = [I18nMessage(**m) for m in prep["steps"]]
                base_resp.prep_notes = [I18nMessage(**m) for m in prep["notes"]]
        except Exception:
            logger.exception(
                "enrich_outfits.failed",
                outfit_id=str(outfit.id),
                items_count=len(ordered_items),
            )
            # Reset partial enrichment so client sees a consistent base shape.
            base_resp.obstacles = None
            base_resp.scores = None
            base_resp.prep_steps = None
            base_resp.prep_notes = None
        enriched.append(base_resp)
    return enriched


async def render_styling(
    session: AsyncSession, user_id: uuid.UUID, revision: AskStylingRevision | None, *, action_date: date | None = None,
) -> StylingResponse | None:
    if revision is None:
        return None
    repository = SqlAlchemyRecommendationRepository(session)
    outfit = await repository.get_outfit_for_user(revision.outfit_id, user_id)
    if outfit is None or revision.user_id != user_id:
        raise FriendlyException(error_codes.NOT_FOUND, "Outfit not found", 404)
    if action_date is None:
        timezone = await session.scalar(select(UserSettings.timezone).where(UserSettings.user_id == user_id))
        action_date = local_datetime(utc_now(), timezone, get_settings().DEFAULT_TIMEZONE).date()
    outfits = await _enrich_outfits(
        session, [outfit], revision.recommendation_date or action_date, user_id=user_id, action_date=action_date,
    )
    return StylingResponse(
        conversation_id=revision.conversation_id, revision=revision.revision,
        status="adopted" if revision.status == "adopted" else "draft", outfit=outfits[0],
        constraints=StylingConstraints.model_validate(revision.constraints),
        recommendation_id=revision.recommendation_id, recommendation_revision=revision.recommendation_revision,
        recommendation_date=revision.recommendation_date,
    )


async def _refresh_outfit_actions(
    session: AsyncSession, user_id: uuid.UUID, outfits: list[OutfitResponse], action_date: date,
) -> None:
    states = await SqlAlchemyRecommendationRepository(session).get_outfit_action_states(
        user_id, [outfit.outfit_id for outfit in outfits], action_date,
    )
    for outfit in outfits:
        state = states.get(outfit.outfit_id)
        outfit.is_favorited = state[0] if state else False
        outfit.wear_state = OutfitWearStateResponse(worn_date=action_date, is_worn=state[1]) if state else None


def _today_item_filter(
    user_id: uuid.UUID, *, allow_dress: bool, include_obstacles: bool = False,
) -> ColumnElement[bool]:
    statuses: list[str] = [WardrobeItemStatus.WEARABLE.value]
    if include_obstacles:
        statuses.extend([WardrobeItemStatus.DIRTY.value, WardrobeItemStatus.LOST.value])
    eligible = and_(
        WardrobeItem.user_id == user_id,
        WardrobeItem.status.in_(statuses),
        WardrobeItem.fit_status != FitStatus.NO_LONGER_FITS.value,
        WardrobeItem.deleted_at.is_(None),
    )
    if not allow_dress:
        eligible = and_(
            eligible, WardrobeItem.category != "dress", WardrobeItem.sub_category.is_distinct_from("skirt"),
        )
    return eligible


async def _coverage_gap_hint(
    session: AsyncSession, user_id: uuid.UUID, status: str, *, allow_dress: bool,
) -> str | None:
    if status not in (RecommendationStatus.INSUFFICIENT_ITEMS.value, RecommendationStatus.READY.value):
        return None
    counts_query = select(WardrobeItem.category, func.count()).where(
        _today_item_filter(user_id, allow_dress=allow_dress)
    )
    rows = (await session.execute(counts_query.group_by(WardrobeItem.category))).all()
    counts = {category: count for category, count in rows}
    if status == RecommendationStatus.INSUFFICIENT_ITEMS.value:
        missing = missing_outfit_slots(counts, allow_dress=allow_dress)
        return missing_outfit_guidance(missing) if missing else "当前推荐中还没有完整的搭配"
    if not counts.get("shoes"):
        return OPTIONAL_SHOES_GUIDANCE
    tops = counts.get("top", 0)
    bottoms = counts.get("bottom", 0)
    dresses = counts.get("dress", 0)
    # A lone dress can still produce one look, so only nudge when the unpaired
    # side has real depth (>=2) and dresses can't already cover the gap.
    if dresses < 2:
        if tops >= 2 and bottoms == 0:
            return f"再加一件下装，你的 {tops} 件上装就能搭出更多套"
        if bottoms >= 2 and tops == 0:
            return f"再加一件上装，你的 {bottoms} 件下装就能搭出更多套"
    return None


async def today_response(
    daily: DailyRecommendation,
    session: AsyncSession,
    today: date,
    departure_time: time | None = None,
    scene: str | None = None,
    current_time: time | None = None,
) -> TodayRecommendationResponse:
    identity = _recommendation_identity(daily)
    status = daily.status
    context = daily.context_json if isinstance(daily.context_json, dict) else {}
    applied = (
        AppliedOverride.from_snapshot(context)
        if daily.recommendation_date == today and get_settings().ENABLE_CONTEXT_OVERRIDES
        else None
    )
    constraints = context.get("constraints")
    allow_dress = not (isinstance(constraints, list) and EXCLUDE_DRESS in constraints)
    outfits = sorted(daily.outfits, key=lambda o: o.rank_order)
    items_by_id = None
    if status == RecommendationStatus.READY.value:
        # Keep the saved outfit and its actions in history. Today only offers
        # it when the same clothes still fill their original roles.
        eligible = _today_item_filter(
            daily.user_id, allow_dress=allow_dress, include_obstacles=get_settings().ENABLE_OBSTACLES,
        )
        items_by_id = await _load_outfit_items(session, outfits, eligible)
        current_roles = {item.id: item.category for item in items_by_id.values()}
        outfits = complete_stored_outfits(outfits, current_roles)
        if not outfits:
            status = RecommendationStatus.INSUFFICIENT_ITEMS.value
    guidance = await _coverage_gap_hint(session, daily.user_id, status, allow_dress=allow_dress)
    selected_outfits = _select_outfits_for_remaining_time(
        outfits, departure_time, current_time=current_time
    )
    selected_outfits = _select_outfits_for_scene(selected_outfits, scene)
    enriched = (
        await _enrich_outfits(
            session,
            selected_outfits,
            today,
            user_id=daily.user_id,
            context_json=context,
            items_by_id=items_by_id,
        )
        if daily.id is not None
        else []
    )
    return TodayRecommendationResponse(
        recommendation_id=identity.recommendation_id,
        revision=identity.revision,
        generated_at=identity.generated_at,
        generation_source=identity.generation_source,
        trace_id=identity.trace_id,
        recommendation_date=daily.recommendation_date,
        status=status,
        guidance_text=guidance,
        outfits=enriched,
        context=_build_context_response(daily.context_json),
        applied_context=(
            AppliedContextResponse(constraints=applied.constraints, source=applied.source, chip_id=applied.chip_id)
            if applied is not None else None
        ),
    )


def _build_context_response(raw: object) -> TodayContextResponse | None:
    """Read context_json from the daily row and surface it only when
    ENABLE_TODAY_CONTEXT is on. The row itself may be persisted regardless
    of the flag — this is a presentation-layer gate so we can roll the
    feature back without losing the data the engine saw.

    Tests patch `app.presentation.api.v1.routers.recommendations.get_settings`
    via monkeypatch (matches the codebase pattern for flag-gated paths)."""
    if not get_settings().ENABLE_TODAY_CONTEXT:
        return None
    if not isinstance(raw, dict) or not raw:
        return None
    weather_raw = raw.get("weather")
    weather: WeatherContextResponse | None = None
    if isinstance(weather_raw, dict):
        try:
            weather = WeatherContextResponse(**weather_raw)
        except Exception:
            # Persisted snapshot pre-dates the current schema. Don't 500 the
            # request — drop the malformed weather chunk and keep the rest.
            logger.warning("today_context.weather_decode_failed")
            weather = None
    scene_raw = raw.get("scene")
    fetched_at_raw = raw.get("fetched_at")
    constraints_raw = raw.get("constraints")
    constraints = (
        [token for token in constraints_raw if isinstance(token, str)]
        if isinstance(constraints_raw, list)
        else []
    )
    return TodayContextResponse(
        weather=weather,
        scene=scene_raw if isinstance(scene_raw, str) else None,
        fetched_at=fetched_at_raw if isinstance(fetched_at_raw, str) else None,
        constraints=constraints,
    )


async def _backfill_weather_if_missing(
    data: TodayRecommendationResponse, location: str | None
) -> None:
    """When today's context has no weather but the user has set a location,
    fetch it live (Redis-cached ~1h, so cheap) and backfill the RESPONSE only.

    The persisted snapshot stays as 'what the engine saw' — this just lets a
    freshly-set location surface weather immediately, instead of waiting for
    tomorrow's cron or burning a /today/refresh quota slot."""
    if not get_settings().ENABLE_TODAY_CONTEXT or not location:
        return
    if data.context is not None and data.context.weather is not None:
        return
    service = weather_service()
    if service is None:
        return
    try:
        info = await service.get_weather(location)
    except Exception as exc:
        logger.warning("today_weather_backfill_failed", error=str(exc))
        return
    weather = WeatherContextResponse(**dataclasses.asdict(info))
    if data.context is None:
        data.context = TodayContextResponse(
            weather=weather, fetched_at=datetime.now(UTC).isoformat()
        )
    else:
        data.context.weather = weather


def _select_outfits_for_remaining_time(
    outfits: list[Outfit],
    departure_time: time | None,
    *,
    current_time: time | None = None,
) -> list[Outfit]:
    if departure_time is None:
        return outfits[:3]
    now = current_time or utc_now().time()
    remaining_minutes = (departure_time.hour * 60 + departure_time.minute) - (
        now.hour * 60 + now.minute
    )
    if remaining_minutes < 0:
        remaining_minutes += 24 * 60
    if remaining_minutes < 15:
        instant = [outfit for outfit in outfits if outfit.time_sensitivity == TimeSensitivity.RUSHED.value]
        return (instant or outfits)[:1]
    if remaining_minutes < 30:
        preferred = [
            outfit
            for outfit in outfits
            if outfit.time_sensitivity
            in {TimeSensitivity.RUSHED.value, TimeSensitivity.STANDARD.value}
        ]
        return (preferred or outfits)[:3]
    if remaining_minutes <= 90:
        preferred = [
            outfit for outfit in outfits if outfit.time_sensitivity != TimeSensitivity.RELAXED.value
        ]
        return (preferred or outfits)[:3]
    return outfits[:3]


def _select_outfits_for_scene(outfits: list[Outfit], scene: str | None) -> list[Outfit]:
    if scene == "formal":
        preferred = [outfit for outfit in outfits if outfit.outfit_type != "fast"]
        return preferred or outfits
    if scene == "casual":
        preferred = [outfit for outfit in outfits if outfit.outfit_type != "safe"]
        return preferred or outfits
    return outfits


@router.get("/first-outfit", response_model=ResponseModel[FirstOutfitGateResponse])
async def get_first_outfit_gate(
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    redis_client: Annotated[Redis, Depends(get_redis_client)],
) -> ResponseModel[FirstOutfitGateResponse]:
    """Cold-start feasibility gate.

    Returns a structured verdict that tells the FE whether the user has enough
    wardrobe to show an outfit. The gate result itself is not cached (called
    once on FE V2 activation, cheap DB hit).
    """
    from app.application.recommendations.first_outfit_gate import FirstOutfitGate

    user_settings = await SqlAlchemyUserRepository(session).get_or_create_settings(
        current_user.id
    )
    app_settings = get_settings()
    today = local_datetime(
        utc_now(), user_settings.timezone, app_settings.DEFAULT_TIMEZONE
    ).date()

    repository = SqlAlchemyRecommendationRepository(session)
    result = await FirstOutfitGate(repository).execute(current_user.id, today)

    if result.generated:
        # The gate just wrote today's daily. Any /today payload cached earlier
        # (e.g. insufficient_items) would contradict the gate until end of day —
        # drop every date/scene/flag variant for this user.
        await invalidate_daily_recommendation_cache(redis_client, current_user.id)

    first_outfit_response: OutfitResponse | None = None
    if result.first_outfit is not None:
        first_outfit_response = outfit_response(result.first_outfit)
        await _refresh_outfit_actions(session, current_user.id, [first_outfit_response], today)
    identity = _recommendation_identity(result.daily)

    return ResponseModel(
        data=FirstOutfitGateResponse(
            recommendation_id=identity.recommendation_id,
            revision=identity.revision,
            generated_at=identity.generated_at,
            generation_source=identity.generation_source,
            trace_id=identity.trace_id,
            state=result.state,
            feasible_outfit_count=result.feasible_outfit_count,
            missing_slots=result.missing_slots,
            first_outfit=first_outfit_response,
            gate_failures=result.gate_failures,
        )
    )


@router.get("/today", response_model=ResponseModel[TodayRecommendationResponse])
async def get_today_recommendation(
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    redis_client: Annotated[Redis, Depends(get_redis_client)],
    scene: str | None = Query(default=None, pattern="^(commute|formal|casual)$"),
    target_date: Annotated[date | None, Query()] = None,
) -> ResponseModel[TodayRecommendationResponse]:
    now = utc_now()
    settings = await SqlAlchemyUserRepository(session).get_or_create_settings(current_user.id)
    app_settings = get_settings()
    local_now = local_datetime(now, settings.timezone, app_settings.DEFAULT_TIMEZONE)
    today = local_now.date()
    # BE#77 — date-aware Today: evening mode may request tomorrow. Bounded to
    # [today, tomorrow] so this can't be abused to generate arbitrary future
    # dates. Flag off → target_date is ignored (legacy behavior).
    target = today
    mode: str | None = None
    if target_date is not None and app_settings.ENABLE_DATE_AWARE_TODAY:
        if target_date < today or target_date > today + timedelta(days=1):
            raise FriendlyException(
                error_codes.VALIDATION_ERROR,
                "target_date must be today or tomorrow",
                status_code=400,
            )
        target = target_date
        mode = "tomorrow" if target > today else "today"
    cache_prefix = build_daily_recommendation_cache_key(
        current_user.id,
        target,
        settings.departure_time,
        scene,
        timezone_name=settings.timezone or app_settings.DEFAULT_TIMEZONE,
        reasoning=get_settings().ENABLE_TODAY_REASONING,
        vision_style=get_settings().ENABLE_VISION_STYLE_LEARNING,
        context_overrides=app_settings.ENABLE_CONTEXT_OVERRIDES,
    )
    # A slow pre-adoption/deletion request may still fill its old cache key.
    # Namespace by durable state so subsequent reads cannot consume that fill.
    daily_identity = await session.scalar(select(DailyRecommendation.id).where(
        DailyRecommendation.user_id == current_user.id,
        DailyRecommendation.recommendation_date == target,
        DailyRecommendation.is_current.is_(True),
    ))
    memory_version = (
        current_user.memory_context_reset_at.isoformat() if current_user.memory_context_reset_at else "none"
    )

    def cache_key(recommendation_id: uuid.UUID | None) -> str:
        return f"{cache_prefix}:daily={recommendation_id or 'none'}:memory={memory_version}"

    try:
        cached = await redis_client.get(cache_key(daily_identity))
    except RedisError:
        logger.warning("daily_recommendation_cache_get_failed", user_id=str(current_user.id))
        cached = None
    if cached is not None:
        payload = cached.decode() if isinstance(cached, bytes) else cached
        response = ResponseModel[TodayRecommendationResponse].model_validate_json(payload)
        # Older writers could fill the probed key after a new revision was published.
        if (
            response.data is not None
            and daily_identity is not None
            and response.data.recommendation_id == daily_identity
        ):
            await _refresh_outfit_actions(session, current_user.id, response.data.outfits, target)
            await _backfill_weather_if_missing(response.data, settings.location)
            return response

    repository = SqlAlchemyRecommendationRepository(session)
    if mode == "tomorrow":
        # BE#77 — tomorrow must NOT fall back to today's recommendation (that's
        # exactly the stale copy the contract forbids). Read tomorrow's row;
        # when absent, generate on demand against tomorrow's context (forecast
        # weather when available, honest no-weather degrade otherwise).
        daily = await repository.get_daily(current_user.id, target, for_display=True)
        had_cache = daily is not None
        if daily is None:
            await RecommendationGenerator(
                repository,
                SqlAlchemyStyleRepository(session),
                llm=llm_service(),
                weather_service=weather_service(),
            ).generate_for_user(current_user.id, target, "tomorrow_preview")
            # Re-fetch eager-loaded (outfits + items) so today_response doesn't
            # trigger lazy loads — same reason as the refresh endpoint.
            daily = await repository.get_daily(current_user.id, target, for_display=True)
        if daily is None:  # pragma: no cover — generate_for_user persists a row
            raise FriendlyException(
                error_codes.INTERNAL_ERROR,
                "tomorrow generation succeeded but row vanished",
                status_code=500,
            )
    else:
        daily = await GetTodayRecommendation(repository).execute(current_user.id, target, for_display=True)
        had_cache = daily.id is not None and daily.recommendation_date == target
        if not had_cache:
            await schedule_today_recompute(current_user.id, repository)
    await SqlAlchemyOperationLogRepository(session).add(
        current_user.id,
        "app_open",
        {"hour_of_day": local_now.hour, "had_cache": had_cache, "scene": scene},
    )
    style_ctx_data = await build_style_context(current_user.id, session)
    style_ctx = StyleContextResponse(**style_ctx_data)
    today_data = await today_response(
        daily,
        session,
        target,
        settings.departure_time,
        scene,
        current_time=local_now.time(),
    )
    today_data.style_context = style_ctx
    today_data.mode = mode
    await _backfill_weather_if_missing(today_data, settings.location)
    # BE#80 — at most one resurface insight (forgotten + season-suitable item).
    # Flag-gated; absent when there's no genuine candidate. Attached before the
    # cache write so the cached Today payload carries it for the rest of the day.
    if get_settings().ENABLE_RESURFACE_INSIGHT:
        insight = await build_resurface_insight(
            repository,
            current_user.id,
            current_season(target),
            now=now,
            min_unworn_days=get_settings().RESURFACE_MIN_UNWORN_DAYS,
        )
        if insight is not None:
            today_data.resurface_insight = ResurfaceInsightResponse(
                id=f"resurface:{insight.item_id}",
                text=insight.text,
                item_id=insight.item_id,
                reason=insight.reason,
                cooldown_key=str(insight.item_id),
            )
    response = ResponseModel(data=today_data)
    # Do not cache a historical/empty fallback while its replacement is queued.
    # This removes the race where the worker invalidates first and the request
    # then writes the stale fallback back into Redis.
    if had_cache or mode == "tomorrow":
        try:
            # A revision may have landed since the identity probe, including a new tomorrow preview.
            await redis_client.set(
                cache_key(daily.id),
                response.model_dump_json(),
                ex=seconds_until_local_day_end(
                    now, settings.timezone, app_settings.DEFAULT_TIMEZONE
                ),
            )
        except RedisError:
            logger.warning(
                "daily_recommendation_cache_set_failed",
                user_id=str(current_user.id),
            )
    return response


@router.post("/today/refresh", response_model=ResponseModel[TodayRecommendationResponse])
async def refresh_today(
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    redis_client: Annotated[Redis, Depends(get_redis_client)],
    payload: RefreshTodayRequest | None = None,
    scene: str | None = Query(default=None, pattern="^(commute|formal|casual)$"),
) -> ResponseModel[TodayRecommendationResponse]:
    """Phase D3 — user-initiated refresh. Writes a new revision; old revision
    rows + their wear/feedback references are preserved. Rate-limited per
    `TODAY_REFRESH_DAILY_LIMIT` (default 3/d incl. background rev-1)."""
    from app.application.recommendations.refresh_today import (
        assert_refresh_allowed,
        refresh_today_recommendation,
    )

    repository = SqlAlchemyRecommendationRepository(session)
    style_repo = SqlAlchemyStyleRepository(session)
    user_settings = await SqlAlchemyUserRepository(session).get_or_create_settings(
        current_user.id
    )
    local_now = local_datetime(
        utc_now(), user_settings.timezone, get_settings().DEFAULT_TIMEZONE
    )
    target_date = local_now.date()

    # Gate on refresh eligibility BEFORE any LLM override parse, so an over-quota
    # client can't burn LLM spend just to get a 429. refresh_today_recommendation
    # re-checks — the gate is a cheap, idempotent read.
    await assert_refresh_allowed(repository, current_user.id, target_date)

    # BE#78 — resolve a context override (chip / free text) into session-scoped
    # constraints; emit the signal and echo applied_context. Flag-gated and only
    # when an override is present, so legacy refresh stays unchanged.
    override = payload.context_override if payload else None
    applied: AppliedOverride | None = None
    if override is not None and get_settings().ENABLE_CONTEXT_OVERRIDES:
        applied = await resolve_override(
            override.chip_id, override.text, override.source, llm_service()
        )
        if applied is None:
            raise FriendlyException(
                error_codes.VALIDATION_ERROR,
                "context override could not be applied",
                status_code=422,
            )
    elif override is None and get_settings().ENABLE_CONTEXT_OVERRIDES:
        # A plain refresh after a designer swap repeats its applied brief.
        snapshot = await session.scalar(select(DailyRecommendation.context_json).where(
            DailyRecommendation.user_id == current_user.id, DailyRecommendation.recommendation_date == target_date,
            DailyRecommendation.is_current.is_(True),
            DailyRecommendation.generation_source == RecommendationGenerationSource.DESIGNER.value,
        ))
        applied = AppliedOverride.from_snapshot(snapshot or {})

    daily = await refresh_today_recommendation(
        current_user.id,
        repository,
        style_repo,
        target_date=target_date,
        scene=scene,
        applied_override=applied,
    )
    # Re-fetch with eager-loaded outfits + items so today_response can
    # build the response without triggering lazy loads when Pydantic
    # walks the relationship tree (those would raise MissingGreenlet
    # in async/sync mixed FastAPI serialization).
    refreshed = await repository.get_daily(current_user.id, daily.recommendation_date, for_display=True)
    if refreshed is None:  # pragma: no cover — refresh just wrote it
        raise FriendlyException(
            error_codes.INTERNAL_ERROR,
            "refresh succeeded but row vanished",
            status_code=500,
        )
    daily = refreshed
    if applied is not None and override is not None:
        await IngestRecommendationEvent(repository).execute(
            current_user.id,
            event_type=RecommendationEventType.CONTEXT_OVERRIDE_SUBMITTED.value,
            signal_strength="medium",
            source_surface="today",
            recommendation_id=daily.id,
            metadata={**applied.provenance(), "constraints": applied.constraints},
        )

    # Drop every cached date/scene/flag variant so all consumers see this revision.
    await invalidate_daily_recommendation_cache(redis_client, current_user.id)

    today_data = await today_response(
        daily,
        session,
        daily.recommendation_date,
        user_settings.departure_time,
        scene,
        current_time=local_now.time(),
    )
    if today_data.applied_context is not None and override is not None:
        # Preserve the submission echo. Only provenance is stored or returned on subsequent reads.
        today_data.applied_context.override_text = override.text
    return ResponseModel(data=today_data)


@router.get("/outfits/favorites", response_model=ResponseModel[FavoriteOutfitsResponse])
async def list_favorite_outfits(
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> ResponseModel[FavoriteOutfitsResponse]:
    outfits = await SqlAlchemyRecommendationRepository(session).list_favorited_outfits(
        current_user.id, limit=limit + 1, offset=offset
    )
    user_settings = await SqlAlchemyUserRepository(session).get_or_create_settings(current_user.id)
    local_today = local_datetime(
        utc_now(), user_settings.timezone, get_settings().DEFAULT_TIMEZONE
    ).date()
    page = outfits[:limit]
    enriched = await _enrich_outfits(
        session, page, local_today, user_id=current_user.id
    )
    return ResponseModel(data=FavoriteOutfitsResponse(
        items=enriched, limit=limit, offset=offset, has_more=len(outfits) > limit
    ))


@router.get("/outfits/{outfit_id}", response_model=ResponseModel[OutfitResponse])
async def get_outfit_detail(
    outfit_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> ResponseModel[OutfitResponse]:
    repository = SqlAlchemyRecommendationRepository(session)
    outfit = await repository.get_outfit_for_user(outfit_id, current_user.id)
    if outfit is None:
        raise FriendlyException(error_codes.NOT_FOUND, "Outfit not found", status_code=404)
    await SqlAlchemyOperationLogRepository(session).add(
        current_user.id,
        "recommendation_viewed",
        {"outfit_type": outfit.outfit_type},
    )
    user_settings = await SqlAlchemyUserRepository(session).get_or_create_settings(
        current_user.id
    )
    local_today = local_datetime(
        utc_now(), user_settings.timezone, get_settings().DEFAULT_TIMEZONE
    ).date()
    enriched = await _enrich_outfits(
        session,
        [outfit],
        local_today,
        user_id=current_user.id,
    )
    return ResponseModel(data=enriched[0])


@router.post("/outfits/{outfit_id}/revisions", response_model=StylingResponse)
async def revise_outfit(
    outfit_id: uuid.UUID,
    payload: ReviseOutfitRequest,
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    redis_client: Annotated[Redis, Depends(get_redis_client)],
) -> StylingResponse:
    if not get_settings().ENABLE_DESIGNER_SESSIONS:
        raise FriendlyException(error_codes.FORBIDDEN, "Designer sessions are not enabled", 503)
    revision = await StylingService(session, current_user.id).revise_outfit(
        outfit_id=outfit_id, request_id=payload.request_id, item_id=payload.item_id,
        replacement_item_id=payload.replacement_item_id, swap_reason=payload.swap_reason,
    )
    await invalidate_daily_recommendation_cache(redis_client, current_user.id)
    result = await render_styling(session, current_user.id, revision)
    assert result is not None
    return result


@router.get(
    "/outfits/{outfit_id}/items/{item_id}/replacements",
    response_model=ResponseModel[ReplacementCandidatesResponse],
)
async def get_replacement_candidates(
    outfit_id: uuid.UUID,
    item_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> ResponseModel[ReplacementCandidatesResponse]:
    repository = SqlAlchemyRecommendationRepository(session)
    outfit = await repository.get_outfit_for_user(outfit_id, current_user.id)
    if outfit is None:
        raise FriendlyException(error_codes.NOT_FOUND, "Outfit not found", status_code=404)
    outfit_item_ids = {outfit_item.item_id for outfit_item in outfit.items}
    if item_id not in outfit_item_ids:
        raise FriendlyException(error_codes.NOT_FOUND, "Item not found in outfit", status_code=404)
    target = await session.scalar(
        select(WardrobeItem).where(
            WardrobeItem.id == item_id,
            WardrobeItem.user_id == current_user.id,
            WardrobeItem.deleted_at.is_(None),
        )
    )
    if target is None:
        raise FriendlyException(error_codes.NOT_FOUND, "Item not found", status_code=404)

    candidates = await find_replacement_candidates(
        session,
        target,
        exclude_ids=outfit_item_ids - {item_id},
        k=8,
    )
    images = await wardrobe_image_urls(session, [candidate.item for candidate in candidates])
    replacements = []
    for candidate in candidates:
        replacements.append(
            ReplacementCandidateResponse(
                item_id=candidate.item.id,
                title=candidate.item.title,
                category=candidate.item.category,
                color_main=candidate.item.color_main,
                thumbnail_url=images[candidate.item.id].cover,
                similarity=candidate.similarity,
            )
        )
    return ResponseModel(data=ReplacementCandidatesResponse(replacements=replacements))


@router.post("/outfits/{outfit_id}/favorite", response_model=ResponseModel[FavoriteOutfitResponse])
async def favorite_outfit(
    outfit_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> ResponseModel[FavoriteOutfitResponse]:
    repository = SqlAlchemyRecommendationRepository(session)
    outfit = await repository.get_outfit_for_user(outfit_id, current_user.id)
    if outfit is None:
        raise FriendlyException(error_codes.NOT_FOUND, "Outfit not found", status_code=404)
    await repository.add_outfit_favorite(current_user.id, outfit_id)
    return ResponseModel(data=FavoriteOutfitResponse(success=True))


@router.delete("/outfits/{outfit_id}/favorite", response_model=ResponseModel[FavoriteOutfitResponse])
async def unfavorite_outfit(
    outfit_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> ResponseModel[FavoriteOutfitResponse]:
    repository = SqlAlchemyRecommendationRepository(session)
    outfit = await repository.get_outfit_for_user(outfit_id, current_user.id)
    if outfit is None:
        raise FriendlyException(error_codes.NOT_FOUND, "Outfit not found", status_code=404)
    await repository.remove_outfit_favorite(current_user.id, outfit_id)
    return ResponseModel(data=FavoriteOutfitResponse(success=True))


@router.post("/outfits/{outfit_id}/wear", response_model=ResponseModel[WearOutfitResponse])
async def wear_outfit(
    outfit_id: uuid.UUID,
    payload: WearOutfitRequest,
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> ResponseModel[WearOutfitResponse]:
    user_settings = await SqlAlchemyUserRepository(session).get_or_create_settings(
        current_user.id
    )
    worn_date = payload.worn_date or local_datetime(
        utc_now(), user_settings.timezone, get_settings().DEFAULT_TIMEZONE
    ).date()
    use_case = WearOutfit(SqlAlchemyRecommendationRepository(session))
    wear, recorded = await use_case.execute(outfit_id, current_user.id, worn_date)
    if recorded:
        await SqlAlchemyOperationLogRepository(session).add(
            current_user.id,
            "outfit_worn",
            {"outfit_id": str(outfit_id), "worn_date": wear.worn_date.isoformat()},
        )
    return ResponseModel(data=WearOutfitResponse(success=True, worn_date=wear.worn_date, recorded=recorded))


@router.delete("/outfits/{outfit_id}/wear", response_model=ResponseModel[UndoWearOutfitResponse])
async def undo_wear_outfit(
    outfit_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    worn_date: Annotated[date | None, Query(description="Expected account-local day of the wear mark")] = None,
) -> ResponseModel[UndoWearOutfitResponse]:
    """Undo this account's wear mark for today. Repeated requests succeed."""
    settings = await SqlAlchemyUserRepository(session).get_or_create_settings(current_user.id)
    today = local_datetime(utc_now(), settings.timezone, get_settings().DEFAULT_TIMEZONE).date()
    if worn_date is not None and worn_date != today:
        raise FriendlyException(
            error_codes.VALIDATION_ERROR, "Only today's wear can be undone", status_code=422,
            data={"reason": "wear_date_mismatch", "today": today.isoformat()},
        )
    removed = await WearOutfit(SqlAlchemyRecommendationRepository(session)).undo(outfit_id, current_user.id, today)
    return ResponseModel(data=UndoWearOutfitResponse(success=True, worn_date=today, removed=removed))


@router.post("/outfits/{outfit_id}/feedback/bundle", response_model=ResponseModel[FeedbackBundleResponse])
async def feedback_outfit_bundle(
    outfit_id: uuid.UUID,
    payload: FeedbackBundleRequest,
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> ResponseModel[FeedbackBundleResponse]:
    # Validate ownership + item-to-outfit scope BEFORE any write so we never
    # contaminate fit_feedback with cross-outfit item_ids.
    rec_repo = SqlAlchemyRecommendationRepository(session)
    outfit = await rec_repo.get_outfit_for_user(outfit_id, current_user.id)
    if outfit is None:
        raise FriendlyException(error_codes.NOT_FOUND, "Outfit not found", status_code=404)
    outfit_item_ids = {oi.item_id for oi in outfit.items}
    for fit_item in payload.items:
        if fit_item.item_id not in outfit_item_ids:
            raise FriendlyException(
                error_codes.VALIDATION_ERROR,
                "Item does not belong to this outfit",
                status_code=422,
            )

    async with session.begin_nested():
        feedback_uc = FeedbackOutfit(rec_repo)
        await feedback_uc.execute(
            outfit_id, current_user.id, payload.overall.feedback_type, payload.overall.reason_tags
        )
        wardrobe_repo = SqlAlchemyWardrobeRepository(session)
        fit_uc = SubmitFitFeedback(wardrobe_repo, session)
        for fit_item in payload.items:
            scene_val = fit_item.scene.value if fit_item.scene is not None else "casual"
            await fit_uc.execute(current_user.id, fit_item.item_id, outfit_id, fit_item.feedback_type.value, scene_val)
    written = 1 + len(payload.items)
    await SqlAlchemyOperationLogRepository(session).add(
        current_user.id,
        "feedback_bundle_given",
        {"outfit_id": str(outfit_id), "feedback_type": payload.overall.feedback_type, "item_count": len(payload.items)},
    )
    return ResponseModel(data=FeedbackBundleResponse(written=written))


@router.post("/outfits/{outfit_id}/feedback", response_model=ResponseModel[FeedbackResponse])
async def feedback_outfit(
    outfit_id: uuid.UUID,
    payload: FeedbackRequest,
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> ResponseModel[FeedbackResponse]:
    use_case = FeedbackOutfit(SqlAlchemyRecommendationRepository(session))
    await use_case.execute(outfit_id, current_user.id, payload.feedback_type, payload.reason_tags)
    await SqlAlchemyOperationLogRepository(session).add(
        current_user.id,
        "feedback_given",
        {
            "outfit_id": str(outfit_id),
            "feedback_type": payload.feedback_type,
            "reason_tags": payload.reason_tags,
        },
    )
    return ResponseModel(data=FeedbackResponse(success=True))


@router.get("/outfits/{outfit_id}/wear-feedback", response_model=ResponseModel[WearFeedbackSnapshot])
async def get_wear_feedback(
    outfit_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> ResponseModel[WearFeedbackSnapshot]:
    details = await WearFeedback(SqlAlchemyRecommendationRepository(session)).read(outfit_id, current_user.id)
    record = WearFeedbackRecord.model_validate(details, from_attributes=True) if details is not None else None
    return ResponseModel(data=WearFeedbackSnapshot(feedback=record))


@router.put("/outfits/{outfit_id}/wear-feedback", response_model=ResponseModel[WearFeedbackSnapshot])
async def put_wear_feedback(
    outfit_id: uuid.UUID,
    payload: WearFeedbackRecord,
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> ResponseModel[WearFeedbackSnapshot]:
    details = await WearFeedback(SqlAlchemyRecommendationRepository(session)).save(
        outfit_id, current_user.id, WearFeedbackDetails(payload.feedback_type, payload.reason_tags, payload.note)
    )
    record = WearFeedbackRecord.model_validate(details, from_attributes=True)
    return ResponseModel(data=WearFeedbackSnapshot(feedback=record))


@router.post("/events", response_model=ResponseModel[RecommendationEventResponse])
async def ingest_recommendation_event(
    payload: RecommendationEventRequest,
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> ResponseModel[RecommendationEventResponse]:
    """BE#81 — general passive-learning event ingestion. Append-only; distinct
    from the explicit feedback endpoints above (which stay backward compatible)."""
    use_case = IngestRecommendationEvent(SqlAlchemyRecommendationRepository(session))
    event = await use_case.execute(
        current_user.id,
        event_type=payload.event_type,
        signal_strength=payload.signal_strength,
        source_surface=payload.source_surface,
        outfit_id=payload.outfit_id,
        recommendation_id=payload.recommendation_id,
        item_id=payload.item_id,
        metadata=payload.metadata,
    )
    return ResponseModel(data=RecommendationEventResponse(event_id=event.id))


@router.get("/feedback-tags", response_model=ResponseModel[FeedbackTagsResponse])
async def get_feedback_tags(
    current_user: Annotated[User, Depends(get_current_user)],
    scene: str | None = Query(default=None, max_length=32),
) -> ResponseModel[FeedbackTagsResponse]:
    tags = get_tags_for_scene(scene)
    return ResponseModel(
        data=FeedbackTagsResponse(
            scene=scene,
            tags=[
                FeedbackTagResponse(
                    key=t.key, label_zh_cn=t.label_zh_cn, applies_to=t.applies_to
                )
                for t in tags
            ],
        )
    )


@router.get("/outfit-history", response_model=ResponseModel[OutfitHistoryResponse])
async def get_outfit_history(
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    start_date: date | None = None,
    end_date: date | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> ResponseModel[OutfitHistoryResponse]:
    rows = await SqlAlchemyRecommendationRepository(session).get_outfit_history(
        current_user.id,
        start_date,
        end_date,
        limit,
        offset,
    )
    return ResponseModel(
        data=OutfitHistoryResponse(
            items=[
                OutfitHistoryItemResponse(
                    outfit_id=outfit.id,
                    worn_date=history.worn_date,
                    outfit_type=outfit.outfit_type,
                    title=outfit.title,
                    feedback_type=feedback.feedback_type if feedback else None,
                    reason_tags=(feedback.reason_tags or {}).get("tags", []) if feedback else [],
                )
                for history, outfit, feedback in rows
            ],
            limit=limit,
            offset=offset,
        )
    )
