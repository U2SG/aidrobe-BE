"""Bounded, deterministic wardrobe sampling and plan-feasible combinations.

This is a candidate generator, not a recommender or an outfit approval. The
existing task plan and live validator are the only authority for a committed
outfit. No raw text, item identifiers or scores from this search become public.
"""

import hashlib
import re
from collections.abc import Callable, Sequence
from datetime import date
from itertools import product
from typing import Any
from uuid import UUID

from app.application.llm_prompts.self_critique import negative_preference_violations
from app.common.enums import FitStatus, WardrobeItemStatus
from app.common.season import current_season, in_season, season_tags_of
from app.common.style_tags import normalize_style_tags
from app.infrastructure.persistence.models.wardrobe import WardrobeItem

DESIGNER_SAMPLE_LIMIT = 18
MAX_PROBE_SETS = 4
MAX_PROBE_COMBINATIONS = 2048
SLOTS = ("top", "bottom", "shoes", "dress", "outerwear")

_COLOR_ALIASES = {
    "black": ("黑色", "黑裤", "black"), "white": ("白色", "白衬衫", "白鞋", "white"),
    "blue": ("蓝色", "蓝裤", "蓝牛仔", "blue"), "navy": ("藏蓝", "藏青", "深蓝", "navy"),
    "beige": ("米色", "beige"), "gray": ("灰色", "gray", "grey"), "brown": ("棕色", "brown"),
    "green": ("绿色", "green"), "red": ("红色", "red"), "pink": ("粉色", "pink"),
    "yellow": ("黄色", "yellow"), "purple": ("紫色", "purple"),
    "khaki": ("卡其", "khaki"), "cream": ("奶油色", "cream"),
}


def color_cues(question: str) -> set[str]:
    """Literal color mentions are soft retrieval cues, never hard constraints."""
    text = question.casefold()
    return {
        color for color, aliases in _COLOR_ALIASES.items()
        if any(
            alias in text if not alias.isascii()
            else re.search(r"\b" + re.escape(alias) + r"\b", text) is not None
            for alias in aliases
        )
    }


def style_cues(value: str | None) -> set[str]:
    return set(normalize_style_tags(re.split(r"[,，、;/；]+", value or "")))


def _eligible(item: WardrobeItem, target: date, excluded: set[UUID]) -> bool:
    return (
        item.id not in excluded and item.deleted_at is None
        and item.status == WardrobeItemStatus.WEARABLE.value
        and item.fit_status != FitStatus.NO_LONGER_FITS.value
        and item.category in SLOTS and in_season(season_tags_of(item.season_tags), current_season(target))
    )


def sample_designer_candidates(
    pool: Sequence[WardrobeItem], pinned: Sequence[WardrobeItem], *, question: str, target: date,
    target_style: str | None, excluded: set[UUID],
) -> list[WardrobeItem]:
    """Take a category-balanced, season-eligible sample from the bounded DB pool.

    Preserve the original priority-ordered SQL input as a stable tie-break.
    Explicitly selected/preserved/locked rows remain visible even if a later
    validation will reject them. Other items are never treated as exhaustive.
    """
    pins = list({item.id: item for item in pinned}.values())
    if len(pins) > DESIGNER_SAMPLE_LIMIT:
        raise ValueError("pinned designer items exceed candidate budget")
    used = {item.id for item in pins}
    desired_colors, desired_styles = color_cues(question), style_cues(target_style)
    buckets: dict[str, list[WardrobeItem]] = {slot: [] for slot in SLOTS}
    for item in pool:
        if item.id not in used and _eligible(item, target, excluded):
            buckets[item.category].append(item)
    for slot, choices in buckets.items():
        choices.sort(key=lambda item: (
            -int(item.color_main.casefold() in desired_colors),
            -len(desired_styles & set(normalize_style_tags(item.style_tags))),
            -int(item.fit_status in (FitStatus.FITS_WELL.value, FitStatus.OVERSIZED_OK.value)),
        ))
        # Give different colors a turn before adding another same-color piece.
        distinct: list[WardrobeItem] = []
        repeated: list[WardrobeItem] = []
        colors: set[str] = set()
        for item in choices:
            key = item.color_main.casefold()
            (repeated if key in colors else distinct).append(item)
            colors.add(key)
        buckets[slot] = distinct + repeated
    selected = list(pins)
    for index in range(DESIGNER_SAMPLE_LIMIT):
        for slot in SLOTS:
            if len(selected) >= DESIGNER_SAMPLE_LIMIT:
                return selected
            if index < len(buckets[slot]):
                selected.append(buckets[slot][index])
    return selected


def position_fingerprint(items: Sequence[UUID]) -> str:
    return hashlib.sha256(",".join(str(item) for item in items).encode()).hexdigest()


def plan_feasible_sets(
    items: Sequence[WardrobeItem], positions: dict[UUID, int], *, target: date, excluded: set[UUID],
    question: str, target_style: str | None, preferences: dict[str, list[dict[str, Any]]],
    feasible: Callable[[list[WardrobeItem]], bool],
) -> list[list[int]]:
    """Enumerate bounded legal slot shapes and retain diverse feasible examples.

    No combinatorial walk over the full closet. At most 18 sampled pieces and
    2048 shapes, with a hard guard even if the caller's limit changes.
    """
    if len(items) > DESIGNER_SAMPLE_LIMIT:
        return []
    buckets: dict[str, list[WardrobeItem]] = {slot: [] for slot in SLOTS}
    for item in items:
        if _eligible(item, target, excluded):
            buckets[item.category].append(item)
    colors, styles = color_cues(question), style_cues(target_style)
    negatives = preferences.get("negative", [])
    layers: list[WardrobeItem | None] = [None, *buckets["outerwear"]]
    ranked: list[tuple[tuple[int, int, int, int, tuple[int, ...]], tuple[tuple[str, str], ...], list[int]]] = []
    attempts = 0
    for core in (("top", "bottom", "shoes"), ("dress", "shoes")):
        choices: list[Sequence[WardrobeItem | None]] = [buckets[slot] for slot in core]
        for combo in product(*choices, layers):
            attempts += 1
            if attempts > MAX_PROBE_COMBINATIONS:
                return []
            look = [item for item in combo if item is not None]
            if not feasible(look):
                continue
            refs = sorted(positions[item.id] for item in look)
            signature = tuple(sorted((item.category, item.color_main.casefold()) for item in look))
            violations = negative_preference_violations([
                {"id": str(item.id), "color_main": item.color_main, "material": item.material,
                 "fit_status": item.fit_status, "sub_category": item.sub_category}
                for item in look
            ], negatives)
            rank = (
                len(violations), -len({item.color_main.casefold() for item in look} & colors),
                -sum(bool(styles & set(normalize_style_tags(item.style_tags))) for item in look),
                len(look), tuple(refs),
            )
            ranked.append((rank, signature, refs))
    ranked.sort(key=lambda entry: entry[0])
    selected: list[list[int]] = []
    seen: set[tuple[tuple[str, str], ...]] = set()
    for _, signature, refs in ranked:
        if signature in seen:
            continue
        selected.append(refs)
        seen.add(signature)
        if len(selected) == MAX_PROBE_SETS:
            return selected
    for _, _, refs in ranked:
        if refs not in selected:
            selected.append(refs)
            if len(selected) == MAX_PROBE_SETS:
                break
    return selected
