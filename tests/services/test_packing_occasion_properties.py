from datetime import date
from uuid import UUID

import pytest

from app.application.packing.planner import build_trip_plan, parse_weather_hint
from app.application.recommendations.engine import RecommendationEngine
from app.infrastructure.persistence.models.wardrobe import WardrobeItem


def _garment(key: int, category: str, *, formality: int | None = None) -> WardrobeItem:
    return WardrobeItem(
        id=UUID(int=key), user_id=UUID(int=100), title=category, category=category, color_main="black",
        status="wearable", fit_status="fits_well", formality_score=formality,
    )


@pytest.mark.parametrize("formal_scene", ["business", "formal", "commute"])
@pytest.mark.parametrize("casual_scene", ["casual", "leisure", "travel"])
@pytest.mark.parametrize("formal_first", [False, True])
async def test_occasion_changes_the_selected_garment_in_the_same_wardrobe(
    formal_scene: str, casual_scene: str, formal_first: bool,
) -> None:
    formal = _garment(1, "top", formality=85)
    casual = _garment(2, "top", formality=15)
    tops = [formal, casual] if formal_first else [casual, formal]
    wardrobe = tops + [_garment(3, "bottom"), _garment(4, "shoes")]
    for scene, expected, other in ((formal_scene, formal, casual), (casual_scene, casual, formal)):
        plan = await build_trip_plan(
            candidate_items=wardrobe, scenes=[scene], days=1, weather=None, engine=RecommendationEngine(),
        )
        outfit, = plan.daily_outfits
        assert outfit.occasion == scene
        assert str(expected.id) in outfit.item_ids
        assert str(other.id) not in outfit.item_ids


async def test_day_after_season_boundary_uses_its_own_date_and_preserves_saved_outfit() -> None:
    saved = _garment(1, "top")
    spring = _garment(2, "top")
    summer = _garment(3, "top")
    spring.season_tags = {"tags": ["spring"]}
    summer.season_tags = {"tags": ["summer"]}
    bottom, shoes = _garment(4, "bottom"), _garment(5, "shoes")
    saved_ids = [str(item.id) for item in (saved, bottom, shoes)]
    plan = await build_trip_plan(
        candidate_items=[spring, summer, saved, bottom, shoes], scenes=["formal", "casual"],
        departure_date=date(2026, 5, 31), days=2, weather=None,
        daily_weather=[None, parse_weather_hint("rainy")], engine=RecommendationEngine(),
        saved_outfit=(1, saved_ids),
    )
    first, second = plan.daily_outfits
    assert first.item_ids == saved_ids
    assert str(summer.id) in second.item_ids
    assert any("rain" in reason for reason in second.reasoning)
