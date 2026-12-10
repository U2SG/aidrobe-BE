"""Privacy-bounded snapshots for Designer outcome learning.

Only stable wardrobe taxonomy values are retained in outcome events. Titles,
notes, locations, images, URLs, sizes and other user-authored text are excluded.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.recommendations.designer_outcome_vocabulary import (
    LEARNABLE_CATEGORIES,
    LEARNABLE_COLORS,
    LEARNABLE_STYLE_TAGS,
    normalize_learning_token,
)
from app.infrastructure.persistence.models.wardrobe import WardrobeItem


def _token(value: Any, allowed: frozenset[str]) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = normalize_learning_token(value)
    return normalized if normalized in allowed else None


def _style_tokens(value: Any) -> list[str]:
    if isinstance(value, dict):
        value = value.get("tags", [])
    if not isinstance(value, list | tuple | set):
        return []
    return sorted({token for raw in value if (token := _token(raw, LEARNABLE_STYLE_TAGS)) is not None})


def snapshot_item_traits(item: WardrobeItem) -> dict[str, Any]:
    """Project one wardrobe row to safe, stable learning attributes."""
    category = _token(item.category, LEARNABLE_CATEGORIES)
    return {
        "item_id": str(item.id),
        "category": category,
        "color": _token(item.color_main, LEARNABLE_COLORS),
        "style_tags": _style_tokens(item.style_tags),
    }


async def load_item_trait_snapshots(
    session: AsyncSession, user_id: uuid.UUID, item_ids: Sequence[uuid.UUID | str],
) -> list[dict[str, Any]]:
    """Load only owned items and preserve caller order; missing/deleted rows are skipped."""
    ids: list[uuid.UUID] = []
    for raw in item_ids:
        try:
            item_id = raw if isinstance(raw, uuid.UUID) else uuid.UUID(str(raw))
        except (TypeError, ValueError):
            continue
        if item_id not in ids:
            ids.append(item_id)
    if not ids:
        return []
    rows = list(await session.scalars(select(WardrobeItem).where(
        WardrobeItem.user_id == user_id,
        WardrobeItem.id.in_(ids),
        WardrobeItem.deleted_at.is_(None),
    )))
    by_id = {item.id: item for item in rows}
    return [snapshot_item_traits(by_id[item_id]) for item_id in ids if item_id in by_id]


def changed_categories(
    before: Sequence[dict[str, Any]], after: Sequence[dict[str, Any]],
) -> list[str]:
    """Categories whose item membership changed; unrelated slots are not inferred."""
    before_by_category: dict[str, set[str]] = {}
    after_by_category: dict[str, set[str]] = {}
    for snapshot, target in ((before, before_by_category), (after, after_by_category)):
        for row in snapshot:
            category, item_id = row.get("category"), row.get("item_id")
            if isinstance(category, str) and category in LEARNABLE_CATEGORIES and isinstance(item_id, str):
                target.setdefault(category, set()).add(item_id)
    return sorted(
        category for category in before_by_category.keys() | after_by_category.keys()
        if before_by_category.get(category, set()) != after_by_category.get(category, set())
    )

