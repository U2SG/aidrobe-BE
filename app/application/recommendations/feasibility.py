from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING
from uuid import UUID

from app.common.item_labels import CATEGORY_LABELS

if TYPE_CHECKING:
    from app.infrastructure.persistence.models.recommendation import Outfit


def missing_first_outfit_slots(categories: Iterable[str], *, allow_dress: bool = True) -> list[str]:
    """Return missing slots for the closest complete first-outfit path."""
    available = set(categories)
    separates_missing = [
        category for category in ("top", "bottom", "shoes") if category not in available
    ]
    if not allow_dress:
        return separates_missing
    dress_missing = [
        category for category in ("dress", "shoes") if category not in available
    ]

    if not separates_missing or not dress_missing:
        return []
    separates_started = bool(available.intersection({"top", "bottom", "shoes"}))
    dress_started = bool(available.intersection({"dress", "shoes"}))
    if separates_started and not dress_started:
        return separates_missing
    if dress_started and not separates_started:
        return dress_missing
    if not separates_started and not dress_started:
        return separates_missing
    if len(dress_missing) < len(separates_missing):
        return dress_missing
    return separates_missing


def has_first_outfit_core(categories: Iterable[str]) -> bool:
    return not missing_first_outfit_slots(categories)


def complete_stored_outfits(outfits: Iterable[Outfit], current_roles: Mapping[UUID, str]) -> list[Outfit]:
    return [
        outfit for outfit in outfits
        if all(current_roles.get(piece.item_id) == piece.role for piece in outfit.items)
        and has_first_outfit_core(piece.role for piece in outfit.items)
    ]


def missing_outfit_guidance(missing_slots: Iterable[str]) -> str:
    labels = "、".join(CATEGORY_LABELS["zh-CN"][slot] for slot in missing_slots)
    return f"补齐{labels}就能搭成一套"
