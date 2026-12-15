"""Ask Aidrobe schemas — M15."""

from __future__ import annotations

import uuid
from datetime import date as DateValue
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

from app.application.ask.design_types import DesignBrief, StylingConstraints
from app.presentation.api.v1.schemas.import_tasks import ImportTaskResponse
from app.presentation.api.v1.schemas.packing_list import PackingListResponse
from app.presentation.api.v1.schemas.purchase_decisions import WardrobeDecisionResponse
from app.presentation.api.v1.schemas.recommendations import OutfitResponse


class AskContext(BaseModel):
    date: str | None = None
    scene: str | None = None
    time_left_minutes: int | None = None


class AskRequest(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    context: AskContext | None = None
    # BCP-47-ish locale hint for the answer language (e.g. "zh-CN", "en").
    # Request-passed only — not persisted on the user. Defaults to Chinese.
    locale: str | None = Field(default=None, max_length=16)
    # Scope the Ask to one wardrobe item ("style an outfit around this").
    # The item is pinned first in the candidate set; 404 if not the caller's.
    focused_item_id: uuid.UUID | None = None
    # Optional thread id for multi-turn outfit refinement. Persisted even when
    # response exposure is feature-flagged off.
    conversation_id: uuid.UUID | None = None
    design_mode: bool = False
    request_id: uuid.UUID | None = None
    expected_revision: int | None = Field(default=None, ge=0)
    base_outfit_id: uuid.UUID | None = None
    inspiration_id: uuid.UUID | None = None
    inspiration_only: bool = Field(default=False, description="Start a draft directly from the saved image.")
    constraints: StylingConstraints | None = None


class StylingResponse(BaseModel):
    conversation_id: uuid.UUID
    revision: int
    status: Literal["draft", "adopted"]
    outfit: OutfitResponse
    constraints: StylingConstraints
    recommendation_id: uuid.UUID | None = None
    recommendation_revision: int | None = None
    recommendation_date: DateValue | None = None


class OutfitItemReplacementRequest(BaseModel):
    item_id: uuid.UUID
    replacement_item_id: uuid.UUID


class CreateOutfitRevisionRequest(BaseModel):
    request_id: uuid.UUID
    expected_revision: int = Field(ge=1)
    replace: OutfitItemReplacementRequest | None = None
    locked_item_ids: list[uuid.UUID] | None = Field(default=None, max_length=8)
    excluded_item_ids: list[uuid.UUID] | None = Field(default=None, max_length=100)


class ReviseOutfitRequest(OutfitItemReplacementRequest):
    request_id: uuid.UUID
    swap_reason: Literal["too_casual"] | None = Field(
        default=None, description="The item being replaced was too casual for this occasion.",
    )


class AdoptStylingRequest(BaseModel):
    request_id: uuid.UUID
    expected_revision: int = Field(ge=1)
    date: DateValue | None = None


class AskWeatherContext(BaseModel):
    """Structured weather evidence used by one Ask answer; never reconstructed from prose."""

    date: DateValue
    location_name: str = Field(min_length=1, max_length=120)
    kind: Literal["daily_forecast", "current"]
    temperature_c: float
    condition: str = Field(max_length=40)
    rain_probability: float = Field(ge=0, le=1)
    feels_like_c: float | None = None
    # Exact server-authored prefix already included in legacy answer text.
    # New clients may move it into a native weather card without duplicating it.
    summary: str | None = Field(default=None, max_length=240)


class AskConversationMessage(BaseModel):
    id: uuid.UUID
    ask_session_id: uuid.UUID | None = None
    role: str
    content: str
    created_at: datetime
    styling: StylingResponse | None = None
    design_brief: DesignBrief | None = None
    item_refs: list[str] = Field(default_factory=list)
    item_ref_snapshots: list[AskItemRefSnapshot] = Field(default_factory=list)
    trip_intent: AskTripIntent | None = None
    weather_contexts: list[AskWeatherContext] = Field(default_factory=list)
    failure_reason: str | None = Field(default=None, exclude_if=lambda value: value is None)


class AskConversationResponse(BaseModel):
    conversation_id: uuid.UUID
    title: str | None = None
    styling: StylingResponse | None = None
    design_brief: DesignBrief | None = None
    packing_list: PackingListResponse | None = None
    purchase_decisions: list[WardrobeDecisionResponse] = Field(default_factory=list)
    # Photos imported from this conversation, oldest first; same shape as
    # GET /v1/import-tasks/{task_id}.
    import_tasks: list[ImportTaskResponse] = Field(default_factory=list)
    messages: list[AskConversationMessage] = Field(default_factory=list)


class AskItemRefSnapshot(BaseModel):
    """BE#29 — denormalized card for a referenced wardrobe item so the client
    can render related items without a per-id detail fetch. Only the current
    user's accessible, non-deleted items appear; `thumbnail_url` is signed at
    request time (never a persisted TTL-bound URL)."""

    item_id: uuid.UUID
    # Localized display name (falls back to the user-visible title).
    name: str
    category: str
    color_main: str
    thumbnail_url: str | None = None


class AskConversationDeltas(BaseModel):
    reasoning: str | None = None
    applied_constraints: list[str] = Field(default_factory=list)


class AskTripIntent(BaseModel):
    """BE#115 — present only when the structured answer detected a multi-day
    trip question; the FE uses it to offer the packing-list handoff."""

    is_trip: bool
    duration_days: int | None = None
    destination: str | None = Field(default=None, exclude_if=lambda value: value is None)
    departure_date: DateValue | None = Field(default=None, exclude_if=lambda value: value is None)
    scene: str | None = Field(default=None, exclude_if=lambda value: value is None)
    single_outfit: bool | None = Field(default=None, exclude_if=lambda value: value is None)


class AskToolUse(BaseModel):
    """One tool the answer was based on, e.g. {"tool": "get_weather",
    "summary": "看了明天的天气：小雨 14°"}. `tool` is a plain string so older
    clients can ignore names they don't know."""

    tool: str
    summary: str


class AskToolTrace(BaseModel):
    tool: str
    arguments: dict[str, Any]
    result: dict[str, Any]
    status: str
    duration_ms: int


class AskResponse(BaseModel):
    ask_session_id: uuid.UUID
    styling: StylingResponse | None = None
    design_brief: DesignBrief | None = None
    conversation_id: uuid.UUID | None = None
    answer: str  # LLM prose, generated in the effective locale (prompt-driven)
    item_refs: list[str]
    item_ref_snapshots: list[AskItemRefSnapshot] = Field(default_factory=list)
    # BE#60 — true when the answer was grounded in wardrobe context provided to
    # the prompt. The prompt MUST NOT claim "无法查看衣橱" when this is true.
    has_wardrobe_context: bool = False
    locale: str = "zh-CN"  # effective resolved locale echoed back to the client
    tokens_used: int
    deltas: AskConversationDeltas | None = None
    # BE#86 — stable identifiers so the client can anchor feedback.
    # `recommendation_id` equals `ask_session_id` when the answer references
    # wardrobe items (item_refs non-empty); None for pure-text answers.
    # `source_surface` is a fixed literal so FE/analytics never guess the origin.
    recommendation_id: uuid.UUID | None = None
    source_surface: str = "ask"
    # BE#115 — set only when the model flagged trip intent (structured path).
    trip_intent: AskTripIntent | None = None
    weather_contexts: list[AskWeatherContext] = Field(default_factory=list)
    # What the answer looked at (butler tools). Empty when no tool was used.
    used: list[AskToolUse] = Field(default_factory=list)
    tool_trace: list[AskToolTrace] = Field(default_factory=list)
    failure_reason: str | None = None


class AskHistoryItem(BaseModel):
    ask_session_id: uuid.UUID
    styling: StylingResponse | None = None
    design_brief: DesignBrief | None = None
    # Conversation this turn belongs to (resolved via ask_messages) so the
    # client can resume it; None for legacy rows without message linking.
    conversation_id: uuid.UUID | None = None
    # BE#120 — persisted trip signal so history can re-offer the packing
    # handoff; None for non-trip turns and rows predating persistence.
    trip_intent: AskTripIntent | None = None
    weather_contexts: list[AskWeatherContext] = Field(default_factory=list)
    question: str
    answer: str | None = None
    item_refs: list[str] = Field(default_factory=list)
    item_ref_snapshots: list[AskItemRefSnapshot] = Field(default_factory=list)
    created_at: datetime
    failure_reason: str | None = Field(default=None, exclude_if=lambda value: value is None)
