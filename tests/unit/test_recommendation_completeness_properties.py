from itertools import product

import pytest

from app.application.recommendations.context_override import EXCLUDE_DRESS
from app.application.recommendations.engine import EngineItem, RecommendationEngine


@pytest.mark.asyncio
async def test_ready_exactly_when_available_items_can_cover_a_core_outfit() -> None:
    # The oracle describes what the wearer needs, independently of the production gate.
    categories = ("top", "bottom", "dress", "shoes")
    engine = RecommendationEngine()
    for counts in product((0, 1, 3), repeat=len(categories)):
        items = [
            EngineItem(f"{category}-{n}", category, category, "black")
            for category, count in zip(categories, counts, strict=True)
            for n in range(count)
        ]
        items.append(EngineItem("coat", "Coat", "outerwear", "black"))
        by_id = {item.item_id: item.category for item in items}
        tops, bottoms, dresses, shoes = counts
        complete = dresses > 0 or (tops > 0 and bottoms > 0)

        result = await engine.generate(items)
        assert result.status == ("ready" if complete else "insufficient_items"), counts
        assert bool(result.outfits) == complete, counts
        assert bool(result.candidates) == complete, counts
        for outfit in (*result.candidates, *result.outfits):
            roles = {by_id[item_id] for item_id in outfit.item_ids}
            assert ("shoes" in roles) == (shoes > 0), (counts, roles)
            assert "dress" in roles or {"top", "bottom"} <= roles, (counts, roles)


@pytest.mark.asyncio
async def test_unavailable_shoes_are_optional_but_an_excluded_skirt_cannot_cover_the_bottom_slot() -> None:
    top = EngineItem("top", "Shirt", "top", "white")
    skirt = EngineItem("skirt", "Skirt", "bottom", "black", sub_category="skirt")
    coat = EngineItem("coat", "Coat", "outerwear", "black")
    shoes = EngineItem("shoes", "Shoes", "shoes", "black")
    unwearable_shoes = EngineItem("old-shoes", "Shoes", "shoes", "black", fit_status="no_longer_fits")

    without_shoes = await RecommendationEngine().generate([top, skirt, coat, unwearable_shoes])
    without_bottom = await RecommendationEngine().generate(
        [top, skirt, coat, shoes], context_constraints=[EXCLUDE_DRESS]
    )

    assert without_shoes.status == "ready" and without_shoes.outfits
    assert all("old-shoes" not in outfit.item_ids for outfit in without_shoes.candidates)
    assert without_shoes.guidance_text and "鞋" in without_shoes.guidance_text
    assert without_bottom.status == "insufficient_items"
    assert not without_bottom.outfits
    assert not without_bottom.candidates
    assert without_bottom.guidance_text and "下装" in without_bottom.guidance_text
