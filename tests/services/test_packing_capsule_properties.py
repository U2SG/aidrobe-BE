"""Properties of a luggage limit counted across the whole trip, using the real engine."""

from itertools import combinations
from uuid import UUID

import pytest

from app.application.packing.planner import build_trip_plan, parse_weather_hint
from app.application.recommendations.engine import RecommendationEngine
from app.infrastructure.persistence.models.wardrobe import WardrobeItem


def _item(number: int, role: str, formality: int | None = None) -> WardrobeItem:
    return WardrobeItem(
        id=UUID(int=number), user_id=UUID(int=100), title=role, category=role, color_main="black",
        status="wearable", fit_status="fits_well", formality_score=formality,
    )


@pytest.mark.parametrize("meeting_day", [1, 2, 3])
@pytest.mark.parametrize("limit", [3, 6])
async def test_client_day_uses_the_formal_top_even_when_it_is_the_only_top_that_fits_the_trip(
    meeting_day: int, limit: int,
) -> None:
    formal = _item(1, "top", 90)
    casual = [_item(i, "top", 10) for i in range(2, 5)]
    bottoms = [_item(i, "bottom") for i in (5, 6)]
    shoes = [_item(i, "shoes") for i in (7, 8)]
    scenes = ["business" if d == meeting_day else "casual" for d in range(1, 4)]
    wardrobe = [*casual, *bottoms, *shoes, formal]
    roles = {str(item.id): item.category for item in wardrobe}
    for candidates in (wardrobe, list(reversed(wardrobe))):
        plan = await build_trip_plan(
            candidate_items=candidates, scenes=scenes, days=3, weather=None,
            engine=RecommendationEngine(), max_items=limit,
        )
        assert [(day.day, day.occasion) for day in plan.daily_outfits] == list(enumerate(scenes, start=1))
        assert str(formal.id) in plan.daily_outfits[meeting_day - 1].item_ids
        for day in plan.daily_outfits:
            assert len(day.item_ids) == len(set(day.item_ids))
            assert {roles[item_id] for item_id in day.item_ids} >= {"top", "bottom", "shoes"}
        union = {item_id for day in plan.daily_outfits for item_id in day.item_ids}
        assert len(union) <= limit < sum(len(day.item_ids) for day in plan.daily_outfits)
        assert sorted(piece.item_id for piece in plan.packing_items) == sorted(union)


@pytest.mark.parametrize("limit", [1, 2, 3, 4])
async def test_every_inventory_subset_is_complete_or_has_a_concrete_gap_on_each_unscheduled_day(limit: int) -> None:
    roles = ("top", "bottom", "dress", "shoes")
    for count in range(len(roles) + 1):
        for subset in combinations(roles, count):
            wardrobe = [_item(i, role) for i, role in enumerate(subset, start=1)]
            by_id = {str(item.id): item.category for item in wardrobe}
            # Independent oracle: any complete two- or three-piece look can be reused all three days.
            feasible = "shoes" in subset and (
                ("dress" in subset and limit >= 2) or ({"top", "bottom"} <= set(subset) and limit >= 3)
            )
            plan = await build_trip_plan(
                candidate_items=wardrobe, scenes=["casual"], days=3, weather=None,
                engine=RecommendationEngine(), max_items=limit,
            )
            usage = {item_id for day in plan.daily_outfits for item_id in day.item_ids}
            assert len(usage) <= limit and usage <= set(by_id), (subset, limit)
            assert sorted(piece.item_id for piece in plan.packing_items) == sorted(usage)
            scheduled = {d.day for d in plan.daily_outfits if d.item_ids}
            assert scheduled == ({1, 2, 3} if feasible else set()), (subset, limit)
            for day in plan.daily_outfits:
                if day.item_ids:
                    selected = {by_id[item_id] for item_id in day.item_ids}
                    assert "shoes" in selected and ("dress" in selected or {"top", "bottom"} <= selected)
            if not feasible:
                gaps = [gap for gap in plan.missing_items if gap.day is not None]
                assert {gap.day for gap in gaps} == {1, 2, 3}, (subset, limit)
                assert all(gap.category and gap.reason.strip() for gap in gaps)
                has_full_look = "shoes" in subset and ("dress" in subset or {"top", "bottom"} <= set(subset))
                if has_full_look:
                    assert {gap.day for gap in gaps if gap.category == "capacity"} == {1, 2, 3}
                elif "shoes" not in subset:
                    assert {gap.day for gap in gaps if gap.category == "shoes"} == {1, 2, 3}


@pytest.mark.parametrize("saved_day", [1, 2, 3])
async def test_the_exact_saved_design_is_reserved_before_allocating_any_day(saved_day: int) -> None:
    saved = [_item(1, "top", 95), _item(2, "bottom"), _item(3, "shoes")]
    # An ordinary day in isolation prefers other clothes, spending the entire allowance.
    alternatives = [_item(4, "top", 15), _item(5, "bottom"), _item(6, "shoes")]
    ids = [str(piece.id) for piece in saved]
    scenes = ["business" if day == saved_day else "casual" for day in range(1, 4)]
    plan = await build_trip_plan(
        candidate_items=[*alternatives, *saved], scenes=scenes, days=3, weather=None, engine=RecommendationEngine(),
        saved_outfit=(saved_day, ids), max_items=3,
    )
    assert [day.day for day in plan.daily_outfits] == [1, 2, 3]
    assert plan.daily_outfits[saved_day - 1].item_ids == ids
    assert all(set(day.item_ids) == set(ids) for day in plan.daily_outfits)
    assert {p.item_id for p in plan.packing_items} == set(ids)


@pytest.mark.parametrize("days", [1, 2, 7, 90])
async def test_extending_the_trip_never_multiplies_the_same_two_packed_pieces(days: int) -> None:
    wardrobe = [_item(1, "dress"), _item(2, "shoes")]
    ids = {str(piece.id) for piece in wardrobe}
    plan = await build_trip_plan(
        candidate_items=wardrobe, scenes=["casual"], days=days, weather=None,
        engine=RecommendationEngine(), max_items=2,
    )
    assert [outfit.day for outfit in plan.daily_outfits] == list(range(1, days + 1))
    assert all(set(outfit.item_ids) == ids for outfit in plan.daily_outfits)
    assert sorted(piece.item_id for piece in plan.packing_items) == sorted(ids)


@pytest.mark.parametrize("meeting_day", [1, 2, 3])
@pytest.mark.parametrize("limit", [2, 3])
async def test_warm_meeting_and_cold_casual_days_cover_every_date_one_bag_can_serve(
    meeting_day: int, limit: int,
) -> None:
    dress = _item(1, "dress")
    sandals, trainers, loafers = (_item(number, "shoes", score) for number, score in ((2, 95), (3, 10), (4, 85)))
    sandals.title = "Dress sandals"
    trainers.title = "Trainers"
    loafers.title = "Leather loafers"
    shoes = (sandals, trainers, loafers)
    dates = range(1, 4)
    allowed = {
        day: ({str(sandals.id), str(loafers.id)} if day == meeting_day else {str(trainers.id), str(loafers.id)})
        for day in dates
    }
    scenes = ["business" if day == meeting_day else "casual" for day in dates]
    weather = [parse_weather_hint("warm" if day == meeting_day else "cold") for day in dates]

    for count in range(1, len(shoes) + 1):
        for subset in combinations(shoes, count):
            # A dress takes one slot. Try every physical bag of remaining shoes independently of the planner.
            ids = [str(shoe.id) for shoe in subset]
            bags = combinations(ids, min(len(ids), limit - 1))
            max_days = max(sum(bool(set(bag) & allowed[day]) for day in dates) for bag in bags)
            plan = await build_trip_plan(
                candidate_items=[dress, *subset], scenes=scenes, days=3, weather=None, daily_weather=weather,
                engine=RecommendationEngine(), max_items=limit,
            )
            scheduled = {outfit.day for outfit in plan.daily_outfits if outfit.item_ids}
            assert len(scheduled) == max_days, (meeting_day, limit, ids)
            assert {gap.day for gap in plan.missing_items if gap.day is not None} == set(dates) - scheduled
            if subset == (sandals,):
                assert {
                    gap.day for gap in plan.missing_items
                    if gap.category == "shoes" and "weather" in gap.reason.lower()
                } == set(dates) - {meeting_day}
            used = set()
            for outfit in plan.daily_outfits:
                if outfit.item_ids:
                    worn = set(outfit.item_ids)
                    assert str(dress.id) in worn and len(worn) == 2
                    assert worn - {str(dress.id)} <= set(ids) & allowed[outfit.day]
                    used.update(worn)
            assert sorted(piece.item_id for piece in plan.packing_items) == sorted(used)
            assert len(used) <= limit


@pytest.mark.parametrize("meeting_day", [1, 3])
async def test_cold_meeting_prefers_a_formal_outfit_even_if_the_first_safe_shoe_falls_short(meeting_day: int) -> None:
    dress, sandals, plain_shoes, loafers = (
        _item(1, "dress", 45), _item(2, "shoes", 95), _item(3, "shoes", 60), _item(4, "shoes", 85),
    )
    sandals.title = "Sandals"
    dates = range(1, 4)
    scenes = ["business" if day == meeting_day else "casual" for day in dates]
    weather = [parse_weather_hint("cold" if day == meeting_day else "warm") for day in dates]
    for candidates in ([sandals, plain_shoes, loafers], [loafers, plain_shoes, sandals]):
        plan = await build_trip_plan(
            candidate_items=[dress, *candidates], scenes=scenes, days=3, weather=None, daily_weather=weather,
            engine=RecommendationEngine(), max_items=2,
        )
        # Sandals are unsafe in the cold. With the dress, the plain pair averages 52.5, the loafers 65.
        expected = {str(dress.id), str(loafers.id)}
        assert [outfit.day for outfit in plan.daily_outfits] == list(dates)
        assert all(set(outfit.item_ids) == expected for outfit in plan.daily_outfits)
