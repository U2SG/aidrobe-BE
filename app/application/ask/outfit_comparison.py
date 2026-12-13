"""Compare verified outfit candidates using recorded wardrobe attributes.

No overall beauty score, inferred body proportions or invented model rationale.
The same bounded facts are available to the model and the owner-facing ledger.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from fractions import Fraction
from typing import Any, Literal

from app.application.recommendations.colors import color_score
from app.common.enums import Category, FitIntent, FitStatus
from app.common.style_tags import normalize_style_tags
from app.infrastructure.persistence.models.wardrobe import WardrobeItem

COMPARISON_AXES = (
    "color_rule", "target_style", "avoid_preferences", "preferred_attributes", "fit_confirmation", "formality",
)
COMPARISON_SLOTS = tuple(category.value for category in Category)
COMPARISON_COLORS = frozenset({
    "black", "white", "gray", "grey", "navy", "beige", "red", "green", "orange", "purple",
    "yellow", "blue", "brown", "pink", "khaki", "olive", "cream", "burgundy", "silver", "gold",
})
COMPARISON_FITS = frozenset(intent.value for intent in FitIntent)
_MISSING = "unknown"
_ABSENT = "absent"
_PREF_ATTRS = {"color": "color_main", "material": "material", "fit": "fit_status", "footwear": "sub_category"}


@dataclass(frozen=True)
class PieceEvidence:
    item_id: str
    color: str
    fit: str


@dataclass(frozen=True)
class OutfitEvidence:
    pieces: dict[str, PieceEvidence]
    metrics: dict[str, Fraction]


def _normalized(value: object) -> str:
    return value.strip().casefold() if isinstance(value, str) else ""


def _code(value: object, vocabulary: frozenset[str]) -> str:
    code = _normalized(value)
    return code if code in vocabulary else _MISSING


def _preference_hits(
    items: Sequence[WardrobeItem], preferences: Sequence[Mapping[str, Any]],
) -> int | None:
    # Compare only supported, actual matches. Unknown attributes are not evidence
    # of a preference match or avoidance. Count each unique item/rule once.
    rules = {
        (attr, value) for pref in preferences
        if (attr := _PREF_ATTRS.get(_normalized(pref.get("type")))) is not None
        and (value := _normalized(pref.get("value")))
    }
    if not rules or any(
        not _normalized(getattr(item, attr, None))
        or _normalized(getattr(item, attr, None)) == _MISSING
        for item in items for attr, _ in rules
    ):
        return None
    return sum(
        _normalized(getattr(item, attr, None)) == value
        for item in items for attr, value in rules
    )


def outfit_evidence(
    items: Sequence[WardrobeItem], *, desired_styles: set[str],
    preferences: Mapping[str, list[dict[str, Any]]],
) -> OutfitEvidence:
    pieces = {
        item.category: PieceEvidence(
            str(item.id), _code(item.color_main, COMPARISON_COLORS), _code(item.fit_intent, COMPARISON_FITS),
        )
        for item in items if item.category in COMPARISON_SLOTS
    }
    metrics: dict[str, Fraction] = {}
    if not items:
        return OutfitEvidence(pieces, metrics)
    if all(_code(item.color_main, COMPARISON_COLORS) != _MISSING for item in items):
        colors = [_normalized(item.color_main) for item in items]
        metrics["color_rule"] = Fraction(str(color_score(colors)))
    tags = [set(normalize_style_tags(item.style_tags)) for item in items]
    if desired_styles and all(tags):
        metrics["target_style"] = Fraction(sum(bool(t & desired_styles) for t in tags), len(items))
    negatives = _preference_hits(items, preferences.get("negative", []))
    positives = _preference_hits(items, preferences.get("positive", []))
    if negatives is not None:
        metrics["avoid_preferences"] = Fraction(-negatives)
    if positives is not None:
        metrics["preferred_attributes"] = Fraction(positives)
    known_fit = {status.value for status in FitStatus} - {FitStatus.UNKNOWN.value}
    if all(item.fit_status in known_fit for item in items):
        metrics["fit_confirmation"] = Fraction(sum(
            item.fit_status in {FitStatus.FITS_WELL.value, FitStatus.OVERSIZED_OK.value} for item in items
        ), len(items))
    formality = [item.formality_score for item in items if item.formality_score is not None]
    if len(formality) == len(items) and all(0 <= value <= 100 for value in formality):
        # Direction means MORE FORMAL, not more suitable or more beautiful.
        metrics["formality"] = Fraction(sum(formality), len(formality))
    return OutfitEvidence(pieces, metrics)


def compare_outfit_evidence(
    first: OutfitEvidence, second: OutfitEvidence, *,
    stage: Literal["candidate_comparison", "selected_comparison"],
) -> dict[str, Any] | None:
    changes = []
    for slot in COMPARISON_SLOTS:
        left, right = first.pieces.get(slot), second.pieces.get(slot)
        if (left is None and right is None) or (
            left is not None and right is not None and left.item_id == right.item_id
        ):
            continue
        changes.append({
            "slot": slot,
            "first_color": left.color if left else _ABSENT,
            "second_color": right.color if right else _ABSENT,
            "first_fit": left.fit if left else _ABSENT,
            "second_fit": right.fit if right else _ABSENT,
        })
    if not changes:
        return None
    dimensions = []
    for axis in COMPARISON_AXES:
        if axis not in first.metrics or axis not in second.metrics:
            continue
        left_value, right_value = first.metrics[axis], second.metrics[axis]
        dimensions.append({
            "axis": axis,
            "direction": "first" if left_value > right_value else "second" if left_value < right_value else "equal",
        })
    return {"stage": stage, "changes": changes, "dimensions": dimensions}
