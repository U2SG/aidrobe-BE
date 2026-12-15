from datetime import date
from uuid import UUID

import pytest

from app.application.packing.planner import build_trip_plan, parse_weather_hint
from app.application.recommendations.context_override import FORMAL
from app.application.recommendations.engine import EngineItem, RecommendationEngine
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
        assert outfit.reasoning[0] == f"ranked higher for {scene}"


async def test_unknown_occasion_and_unrated_clothes_do_not_claim_a_dress_code_match() -> None:
    wardrobe = [_garment(1, "top"), _garment(2, "top"), _garment(3, "bottom"), _garment(4, "shoes")]
    neutral = await build_trip_plan(
        candidate_items=wardrobe, scenes=["unrecognised-event"], days=1, weather=None, engine=RecommendationEngine(),
    )
    expected = neutral.daily_outfits[0].item_ids
    other = next(top for top in wardrobe[:2] if str(top.id) not in expected)
    other.style_tags = ["unrecognised-event", "sporty", "beachwear"]
    for scene in ("unrecognised-event", "business", "casual", "sport", "beach", "dinner", "date"):
        plan = await build_trip_plan(
            candidate_items=wardrobe, scenes=[scene], days=1, weather=None, engine=RecommendationEngine(),
        )
        outfit, = plan.daily_outfits
        assert outfit.item_ids == expected
        assert outfit.reasoning == [f"planned for {scene}"]


@pytest.mark.parametrize("wrapped", [False, True])
@pytest.mark.parametrize("reverse", [False, True])
async def test_explicit_occasion_evidence_selects_the_matching_top(wrapped: bool, reverse: bool) -> None:
    tops = [_garment(i, "top") for i in (1, 2, 3)]
    for item, tag in zip(tops, (" DATE ", "Sport", "beach"), strict=True):
        item.style_tags = {"tags": [tag]} if wrapped else [tag]
    wardrobe = list(reversed(tops)) if reverse else list(tops)
    wardrobe.extend([_garment(4, "bottom"), _garment(5, "shoes")])
    for scene, expected in (("dinner", tops[0]), ("date", tops[0]), ("sport", tops[1]), ("beach", tops[2])):
        plan = await build_trip_plan(
            candidate_items=wardrobe, scenes=[scene], days=1, weather=None, engine=RecommendationEngine(),
        )
        outfit, = plan.daily_outfits
        assert set(outfit.item_ids) & {str(top.id) for top in tops} == {str(expected.id)}
        assert outfit.reasoning[0] == f"includes an item tagged for {scene}"


@pytest.mark.parametrize("category", ["shoes", "outerwear"])
@pytest.mark.parametrize("reverse", [False, True])
async def test_trip_can_choose_a_different_shoe_or_outer_layer_for_the_scene(category: str, reverse: bool) -> None:
    sport, beach = _garment(3, category), _garment(4, category)
    sport.style_tags = ["sport"]
    beach.style_tags = {"tags": ["beach"]}
    pool = [beach, sport] if reverse else [sport, beach]
    wardrobe = [_garment(1, "top"), _garment(2, "bottom"), *pool]
    if category == "outerwear":
        wardrobe.append(_garment(5, "shoes"))
    for scene, expected in (("sport", sport), ("beach", beach)):
        plan = await build_trip_plan(
            candidate_items=wardrobe, scenes=[scene], days=1, weather=parse_weather_hint("cold"),
            engine=RecommendationEngine(),
        )
        outfit, = plan.daily_outfits
        assert set(outfit.item_ids) & {str(item.id) for item in pool} == {str(expected.id)}


async def test_weather_beats_a_matching_shoe_tag_and_unmatched_safe_shoes_keep_their_order() -> None:
    sandals, first_boot, second_boot = (_garment(i, "shoes") for i in (1, 2, 3))
    sandals.title = "sandals"
    sandals.style_tags = ["beach"]
    wardrobe = [_garment(4, "top"), _garment(5, "bottom"), sandals, first_boot, second_boot]
    plan = await build_trip_plan(
        candidate_items=wardrobe, scenes=["beach"], days=1, weather=parse_weather_hint("cold"),
        engine=RecommendationEngine(),
    )
    outfit, = plan.daily_outfits
    assert str(first_boot.id) in outfit.item_ids
    assert str(sandals.id) not in outfit.item_ids and str(second_boot.id) not in outfit.item_ids
    assert outfit.reasoning[0] == "planned for beach"


async def test_today_meeting_prefers_the_most_formal_shoe_and_packing_keeps_first_match() -> None:
    unknown = _garment(3, "shoes")
    business = _garment(4, "shoes", formality=70)
    formal = _garment(5, "shoes", formality=90)
    tied = _garment(6, "shoes", formality=90)
    wardrobe = [_garment(1, "top"), _garment(2, "bottom"), unknown, business, formal, tied]
    plan = await build_trip_plan(
        candidate_items=wardrobe, scenes=["business"], days=1, weather=None, engine=RecommendationEngine(),
    )
    assert str(business.id) in plan.daily_outfits[0].item_ids
    today = await RecommendationEngine().generate(
        [
            EngineItem(str(item.id), item.title, item.category, item.color_main, formality_score=item.formality_score)
            for item in wardrobe
        ],
        context_constraints=[FORMAL],
    )
    assert str(formal.id) in today.outfits[0].item_ids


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
    assert any("rain" in reason.casefold() for reason in second.reasoning)
