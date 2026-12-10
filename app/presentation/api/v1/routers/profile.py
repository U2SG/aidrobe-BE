"""Profile data-trust router (BE#83) — review / correct / clear learned memory,
and clear all app data while keeping the account.

Gated by `ENABLE_DATA_TRUST` (fails closed with 403) so the FE only shows these
controls when the behavior is real. Every destructive action is audited.

Privacy: user-facing labels never expose body-shape or body-correction framing —
items whose stored value trips the copy guard or a body-shape term are shown
with a functional fit label instead ("偏好宽松版型"-style), never skipped
silently (the user must be able to see AND delete everything learned).
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.application import audit
from app.application.preferences.memory import scope_text
from app.application.safety.copy_guard import find_forbidden_terms
from app.application.users.clear_data import clear_user_data
from app.application.users.storage_purge import collect_user_object_keys, enqueue_storage_purge
from app.common import error_codes
from app.common.exceptions import FriendlyException
from app.config.settings import get_settings
from app.infrastructure.cache.client import (
    get_redis_client,
    invalidate_daily_recommendation_cache,
)
from app.infrastructure.persistence.models.preference_memory import UserPreferenceMemory
from app.infrastructure.persistence.models.user import User
from app.infrastructure.persistence.repositories.preference_memory_repo import (
    SqlAlchemyPreferenceMemoryRepository,
)
from app.infrastructure.persistence.session import get_db_session
from app.presentation.api.v1.deps import get_current_user, resolve_user_locale
from app.presentation.api.v1.schemas.common import ResponseModel

router = APIRouter(prefix="/v1/profile", tags=["profile"])

# Body-shape labels must never reach the user (issue rule: functional wording
# like "偏好宽松版型", never "梨形 / 显瘦 / 遮肉"). Complements the shared
# FORBIDDEN_COPY_TERMS (which covers body-shaming framing) with shape taxonomy.
_BODY_SHAPE_TERMS = ("梨形", "苹果型", "沙漏", "h型", "倒三角", "pear", "hourglass", "apple-shaped")

_SOURCE_LABELS = {
    "explicit_user_statement": "explicit",
    "feedback_signal": "feedback",
    "inferred_from_history": "inferred",
}

# Functional replacement labels when a stored fit value is unsafe to display.
_SAFE_FIT_LABELS = {"positive": "偏好这类版型", "negative": "不偏好这类版型", "neutral": "版型偏好"}
_SAFE_FIT_TEXTS = {
    "zh-CN": _SAFE_FIT_LABELS,
    "en-US": {
        "positive": "Likes this kind of fit",
        "negative": "Dislikes this kind of fit",
        "neutral": "Fit preference",
    },
}

# `display_text` for the canonical tokens feedback learning stores as
# `preference_value` (feedback_learning._SIGNAL_TO_PREFERENCE), worded as a
# preference statement rather than the feedback-reason wording in
# feedback_tags.yaml ("偏正式" would read as "prefers formal" here).
_TOKEN_TEXTS = {
    "zh-CN": {
        "too_formal": "不喜欢太正式",
        "too_casual": "不喜欢太随意",
        "wrong_fit": "对版型挑剔",
        "not_my_style": "不喜欢某些风格",
    },
    "en-US": {
        "too_formal": "Prefers less formal looks",
        "too_casual": "Prefers less casual looks",
        "wrong_fit": "Particular about fit",
        "not_my_style": "Avoids certain styles",
    },
}
_FALLBACK_TEXTS = {"zh-CN": "已记录的偏好", "en-US": "Learned preference"}


class MemoryItemResponse(BaseModel):
    id: uuid.UUID
    type: str
    label: str
    display_text: str
    polarity: str
    source: str
    confidence: str
    confidence_score: float | None = None
    evidence_count: int | None
    last_observed_at: datetime | None
    created_at: str
    scope: dict[str, str] = Field(default_factory=dict)
    scope_text: str = ""
    expires_at: datetime | None = None


class MemoryListResponse(BaseModel):
    preferences: list[MemoryItemResponse]


class MemoryMutationResponse(BaseModel):
    deleted: int


class ClearDataResponse(BaseModel):
    cleared_rows: int


def _require_data_trust() -> None:
    if not get_settings().ENABLE_DATA_TRUST:
        raise FriendlyException(
            error_codes.FORBIDDEN,
            "data trust surface is not enabled",
            status_code=403,
        )


def _confidence_bucket(confidence: float) -> str:
    if confidence >= 0.7:
        return "high"
    if confidence >= 0.4:
        return "medium"
    return "low"


def _is_unsafe(value: str) -> bool:
    lowered = value.lower()
    return bool(find_forbidden_terms(value)) or any(term in lowered for term in _BODY_SHAPE_TERMS)


def _safe_label(row: UserPreferenceMemory) -> str:
    if _is_unsafe(row.preference_value):
        return _SAFE_FIT_LABELS.get(row.polarity, _SAFE_FIT_LABELS["neutral"])
    return row.preference_value


def _display_text(row: UserPreferenceMemory, locale: str) -> str:
    if (text := _TOKEN_TEXTS[locale].get(row.preference_value)) is not None:
        return text
    if row.source != "explicit_user_statement":
        return _FALLBACK_TEXTS[locale]
    # The user's own (sanitized) words are not a token; keep them readable as-is.
    if _is_unsafe(row.preference_value):
        fit_texts = _SAFE_FIT_TEXTS[locale]
        return fit_texts.get(row.polarity, fit_texts["neutral"])
    return row.preference_value


@router.get("/memory", response_model=ResponseModel[MemoryListResponse])
async def list_learned_memory(
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    locale: Annotated[str | None, Query(max_length=16)] = None,
) -> ResponseModel[MemoryListResponse]:
    _require_data_trust()
    resolved_locale = await resolve_user_locale(session, current_user.id, locale)
    rows = await SqlAlchemyPreferenceMemoryRepository(session).list_live(current_user.id)
    items = [
        MemoryItemResponse(
            id=row.id,
            type=row.preference_type,
            label=_safe_label(row),
            display_text=_display_text(row, resolved_locale),
            polarity=row.polarity,
            source=_SOURCE_LABELS.get(row.source, "inferred"),
            confidence=_confidence_bucket(float(row.confidence)),
            confidence_score=float(row.confidence),
            evidence_count=row.evidence_count,
            last_observed_at=row.last_observed_at,
            created_at=row.created_at.isoformat(),
            scope=row.scope or {},
            scope_text=scope_text(row.scope, resolved_locale),
            expires_at=row.expires_at,
        )
        for row in rows
    ]
    return ResponseModel(data=MemoryListResponse(preferences=items))


async def _delete_one(
    session: AsyncSession,
    user_id: uuid.UUID,
    preference_id: uuid.UUID,
    action: str,
    redis_client: Redis,
    *,
    deletion_reason: str = "deleted",
) -> ResponseModel[MemoryMutationResponse]:
    deleted = await SqlAlchemyPreferenceMemoryRepository(session).soft_delete(
        user_id, preference_id, deletion_reason=deletion_reason
    )
    if not deleted:
        # Not yours / unknown → 404, never reveal existence.
        raise FriendlyException(
            error_codes.NOT_FOUND, "Memory item not found", status_code=404
        )
    await audit.record(
        session,
        actor="user",
        action=action,
        user_id=user_id,
        target_type="preference_memory",
        target_id=preference_id,
    )
    await invalidate_daily_recommendation_cache(redis_client, user_id)
    return ResponseModel(data=MemoryMutationResponse(deleted=1))


@router.delete("/memory/{preference_id}", response_model=ResponseModel[MemoryMutationResponse])
async def delete_memory_item(
    preference_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    redis_client: Annotated[Redis, Depends(get_redis_client)],
) -> ResponseModel[MemoryMutationResponse]:
    _require_data_trust()
    return await _delete_one(
        session, current_user.id, preference_id, audit.ACTION_MEMORY_DELETED, redis_client
    )


@router.post(
    "/memory/{preference_id}/mark-wrong",
    response_model=ResponseModel[MemoryMutationResponse],
)
async def mark_memory_item_wrong(
    preference_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    redis_client: Annotated[Redis, Depends(get_redis_client)],
) -> ResponseModel[MemoryMutationResponse]:
    """Remove this memory and fence future behavioral inference for its global key.

    A later explicit user statement or a full memory reset can intentionally
    lift the correction; ordinary deletion retains its existing relearning path.
    """
    _require_data_trust()
    return await _delete_one(
        session,
        current_user.id,
        preference_id,
        audit.ACTION_MEMORY_MARKED_WRONG,
        redis_client,
        deletion_reason="marked_wrong",
    )


@router.delete("/memory", response_model=ResponseModel[MemoryMutationResponse])
async def clear_learned_memory(
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    redis_client: Annotated[Redis, Depends(get_redis_client)],
) -> ResponseModel[MemoryMutationResponse]:
    _require_data_trust()
    count = await SqlAlchemyPreferenceMemoryRepository(session).soft_delete_all_live(
        current_user.id
    )
    await audit.record(
        session,
        actor="user",
        action=audit.ACTION_MEMORY_CLEARED,
        user_id=current_user.id,
        payload={"cleared": count},
    )
    await invalidate_daily_recommendation_cache(redis_client, current_user.id)
    return ResponseModel(data=MemoryMutationResponse(deleted=count))


@router.delete("/data", response_model=ResponseModel[ClearDataResponse])
async def clear_all_app_data(
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    redis_client: Annotated[Redis, Depends(get_redis_client)],
) -> ResponseModel[ClearDataResponse]:
    """BE#83 — clear ALL app data (wardrobe, history, events, learned memory,
    style data, settings) while preserving the account. Real deletion, audited;
    the audit trail itself survives (audit_log has no users FK by design)."""
    _require_data_trust()
    settings = get_settings()
    # Collect storage keys BEFORE clearing rows — clear_user_data wipes the DB rows
    # that carry the object keys/URLs, and also deletes async_jobs, so the purge job
    # must be enqueued AFTER.
    object_keys = await collect_user_object_keys(session, current_user.id, settings)
    cleared = await clear_user_data(session, current_user.id)
    # The /today response is Redis-cached until UTC day end; without this the
    # next GET would replay the PRE-clear outfits after we told the user their
    # data was cleared.
    await invalidate_daily_recommendation_cache(redis_client, current_user.id)
    await audit.record(
        session,
        actor="user",
        action=audit.ACTION_DATA_CLEARED,
        user_id=current_user.id,
        payload={"cleared_rows": cleared},
    )
    # Enqueue AFTER clear_user_data so the async_jobs row lands in the same
    # transaction (clear_user_data deletes existing async_jobs rows first).
    await enqueue_storage_purge(session, current_user.id, object_keys)
    return ResponseModel(data=ClearDataResponse(cleared_rows=cleared))
