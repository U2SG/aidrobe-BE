"""Shared allowlists for bounded Designer outcome features."""

from __future__ import annotations

LEARNABLE_CATEGORIES = frozenset({"top", "bottom", "outerwear", "dress", "shoes"})
LEARNABLE_COLORS = frozenset({
    "black", "white", "gray", "grey", "navy", "blue", "light_blue", "dark_blue",
    "sky_blue", "red", "burgundy", "maroon", "pink", "rose", "beige", "camel",
    "brown", "tan", "khaki", "olive", "green", "dark_green", "mint", "purple",
    "lavender", "yellow", "mustard", "orange", "cream", "ivory", "silver", "gold",
    "multicolor",
})
LEARNABLE_STYLE_TAGS = frozenset({
    "minimal", "clean", "monochrome", "formal", "professional", "office", "suit",
    "tailored", "casual", "street", "sporty", "denim", "feminine", "soft", "floral",
    "pastel", "classic", "elegant", "edgy", "vintage", "bohemian", "oversized",
})


def normalize_learning_token(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = value.strip().lower().replace("-", "_").replace(" ", "_")
    return normalized or None
