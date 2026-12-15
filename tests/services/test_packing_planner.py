"""Pure-function coverage for the travel packing planner (BE#68).

`build_trip_plan` awaits the real engine but touches no DB, so the acceptance
scenarios run without testcontainers fixtures beyond the autouse truncate.
"""

from __future__ import annotations

import uuid
from datetime import date
from typing import Any, cast

import pytest

from app.application.packing.generate import GeneratePackingList
from app.application.packing.planner import build_trip_plan, parse_weather_hint
from app.application.ports.weather import WeatherInfo
from app.application.recommendations.engine import RecommendationEngine
from app.common.enums import ItemStatus
from app.infrastructure.persistence.models.wardrobe import WardrobeItem


def _item(category: str, color: str) -> WardrobeItem:
    return WardrobeItem(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        title=f"{color} {category}",
        category=category,
        color_main=color,
        status=ItemStatus.WEARABLE.value,
        fit_status="fits_well",
    )


def _full_wardrobe() -> list[WardrobeItem]:
    return [
        _item("top", "white"),
        _item("top", "navy"),
        _item("bottom", "black"),
        _item("bottom", "beige"),
        _item("shoes", "brown"),
        _item("outerwear", "gray"),
    ]


# ── weather hint parsing ─────────────────────────────────────────────
def test_parse_weather_hint_keywords() -> None:
    assert parse_weather_hint(None) is None
    assert parse_weather_hint("pleasant") is None  # no signal
    cold_rain = parse_weather_hint("cold and rainy")
    assert cold_rain is not None
    assert cold_rain.temperature_c <= 10
    assert cold_rain.rain_probability > 0.5


# ── insufficient wardrobe ────────────────────────────────────────────
async def test_insufficient_wardrobe_yields_no_daily_outfits() -> None:
    plan = await build_trip_plan(
        candidate_items=[_item("top", "white")],
        scenes=["casual"],
        days=3,
        weather=None,
        engine=RecommendationEngine(),
    )
    assert plan.daily_outfits == []
    # The wardrobe gap is surfaced as missing items rather than silently empty.
    assert plan.missing_items


async def test_top_and_bottom_make_a_packing_plan_when_shoes_are_missing() -> None:
    items = [_item("top", "white"), _item("bottom", "black")]
    for item in items:
        item.id = uuid.uuid4()
    plan = await build_trip_plan(
        candidate_items=items, scenes=["casual"], days=2, weather=None, engine=RecommendationEngine(),
    )
    expected = {str(item.id) for item in items}
    assert [set(outfit.item_ids) for outfit in plan.daily_outfits] == [expected, expected]
    assert {piece.item_id for piece in plan.packing_items} == expected
    assert [gap.category for gap in plan.missing_items] == ["shoes"]


# ── cold / rainy trip ────────────────────────────────────────────────
async def test_cold_rainy_trip_flags_waterproof_shoes_and_reasons() -> None:
    items = [_item("top", "navy"), _item("bottom", "black"), _item("shoes", "white")]  # light shoes
    plan = await build_trip_plan(
        candidate_items=items,
        scenes=["casual"],
        days=2,
        weather=parse_weather_hint("cold rainy"),
        engine=RecommendationEngine(),
    )
    assert plan.weather_summary is not None and "rain" in plan.weather_summary
    assert any(m.category == "waterproof shoes" for m in plan.missing_items)
    assert plan.daily_outfits
    assert any("rain" in r.casefold() for r in plan.daily_outfits[0].reasoning)


# ── multi-occasion trip ──────────────────────────────────────────────
async def test_multi_occasion_cycles_scenes_per_day() -> None:
    plan = await build_trip_plan(
        candidate_items=_full_wardrobe(),
        scenes=["business", "casual"],
        days=4,
        weather=None,
        engine=RecommendationEngine(),
    )
    assert [d.occasion for d in plan.daily_outfits] == ["business", "casual", "business", "casual"]
    # Packing list is deduped (one row per item, however many days it's worn).
    assert len({p.item_id for p in plan.packing_items}) == len(plan.packing_items)


# ── missing-item detection ───────────────────────────────────────────
async def test_missing_item_when_scene_category_absent() -> None:
    # "business" expects outerwear; this wardrobe has none.
    items = [_item("top", "white"), _item("bottom", "black"), _item("shoes", "brown")]
    plan = await build_trip_plan(
        candidate_items=items,
        scenes=["business"],
        days=1,
        weather=None,
        engine=RecommendationEngine(),
    )
    assert any(m.category == "outerwear" for m in plan.missing_items)


async def test_no_hallucinated_items_in_plan() -> None:
    items = _full_wardrobe()
    owned = {str(i.id) for i in items}
    plan = await build_trip_plan(
        candidate_items=items, scenes=["casual"], days=2, weather=None, engine=RecommendationEngine()
    )
    referenced = {iid for d in plan.daily_outfits for iid in d.item_ids}
    assert referenced and referenced <= owned  # every referenced item is really owned


# ── per-day destination forecast (BE#118) ────────────────────────────
_HOT = WeatherInfo(temperature_c=30.0, feels_like_c=32.0, rain_probability=0.0, condition="sunny")
_STORM = WeatherInfo(temperature_c=18.0, feels_like_c=17.0, rain_probability=0.9, condition="storm")


async def test_daily_forecast_drives_per_day_reasoning_and_trip_heuristics() -> None:
    items = [_item("top", "navy"), _item("bottom", "black"), _item("shoes", "white")]  # light shoes
    plan = await build_trip_plan(
        candidate_items=items,
        scenes=["casual"],
        days=2,
        weather=None,  # no hint — forecast alone must carry the signal
        daily_weather=[_HOT, _STORM],
        engine=RecommendationEngine(),
    )
    assert len(plan.daily_outfits) == 2
    assert any("heat" in r for r in plan.daily_outfits[0].reasoning)
    assert any("rain" in r.casefold() for r in plan.daily_outfits[1].reasoning)
    # Trip-wide heuristics key off the wettest forecast day, not day 1.
    assert plan.weather_summary is not None and "rain" in plan.weather_summary
    assert any(m.category == "waterproof shoes" for m in plan.missing_items)


async def test_daily_forecast_gap_falls_back_to_hint() -> None:
    items = [_item("top", "navy"), _item("bottom", "black"), _item("shoes", "brown")]
    plan = await build_trip_plan(
        candidate_items=items,
        scenes=["casual"],
        days=2,
        weather=parse_weather_hint("very cold"),
        daily_weather=[None, _HOT],  # day 1: provider had no data
        engine=RecommendationEngine(),
    )
    assert any("cold" in r for r in plan.daily_outfits[0].reasoning)
    assert any("heat" in r for r in plan.daily_outfits[1].reasoning)


async def test_destination_forecast_is_fail_soft_per_day() -> None:
    class _FlakyWeather:
        async def get_weather(self, city: str) -> WeatherInfo:
            raise NotImplementedError

        async def get_today(self, location: str) -> WeatherInfo:
            raise NotImplementedError

        async def get_forecast(self, location: str, target_date: date) -> WeatherInfo | None:
            if target_date.toordinal() % 2 == 0:
                raise RuntimeError("provider down")
            return _HOT

    use_case = GeneratePackingList(cast(Any, None), weather=_FlakyWeather())
    forecast = await use_case._destination_forecast("Tokyo", date(2026, 8, 1), 3)
    assert forecast is not None and len(forecast) == 3
    assert forecast.count(None) >= 1 and any(w is not None for w in forecast)
    # No weather port / missing inputs → None (planner treats weather as hint-only).
    assert await GeneratePackingList(cast(Any, None))._destination_forecast("Tokyo", date(2026, 8, 1), 3) is None
    assert await use_case._destination_forecast(None, date(2026, 8, 1), 3) is None
    assert await use_case._destination_forecast("Tokyo", None, 3) is None

@pytest.mark.parametrize(("hint", "temperature", "rain"), [
    ("4度、无雨", 4.0, False), ("cold but no rain", 5.0, False),
    ("41°F, dry", 5.0, False), ("零下4度，不下雨", -4.0, False),
    ("100°F, rain", 37.7777777778, True), ("冷，有雨", 5.0, True),
])
def test_weather_hint_respects_explicit_units_and_negation(hint, temperature, rain):
    reading = parse_weather_hint(hint)
    assert reading is not None
    assert reading.temperature_c == pytest.approx(temperature)
    assert (reading.rain_probability > 0.5) is rain


@pytest.mark.parametrize("hint", ["4到10度", "4°C/20°C", "雨天或无雨", "不冷不热", "not hot", "保暖"])
def test_ambiguous_or_nonweather_hint_does_not_invent_reading(hint):
    assert parse_weather_hint(hint) is None


async def test_missing_first_day_does_not_erase_later_season_appropriate_day():
    items = [_item("top", "white"), _item("bottom", "black"), _item("shoes", "black")]
    for item in items:
        item.id = uuid.uuid4()
        item.season_tags = {"tags": ["summer"]} if item.category == "top" else {"tags": ["all_season"]}
    plan = await build_trip_plan(
        candidate_items=items, scenes=["casual", "formal"], days=2,
        departure_date=date(2026, 5, 31), weather=None, engine=RecommendationEngine(),
    )
    assert [day.day for day in plan.daily_outfits] == [2]
    assert any(gap.category == "daily_outfit" and "Day 1:" in gap.reason for gap in plan.missing_items)
    assert plan.weather_summary and "Weather not verified" in plan.weather_summary


async def test_partial_weather_coverage_and_dark_shoes_do_not_imply_waterproofness():
    items = _full_wardrobe()
    for item in items:
        item.id = uuid.uuid4()
    plan = await build_trip_plan(
        candidate_items=items, scenes=["casual"], days=3, daily_weather=[_HOT, None, None],
        weather=parse_weather_hint("4度，有雨"), engine=RecommendationEngine(),
    )
    assert plan.weather_summary and "1/3 days" in plan.weather_summary
    assert "not a verified forecast" in plan.weather_summary
    assert "cold" in plan.weather_summary and "warm" in plan.weather_summary and "rain" in plan.weather_summary
    assert any("regardless of color" in gap.reason for gap in plan.missing_items)
    assert len(plan.daily_outfits) == 3
    assert any("Destination forecast used" in reason for reason in plan.daily_outfits[0].reasoning)
    assert any("not a verified forecast" in reason for reason in plan.daily_outfits[1].reasoning)
    assert any("water resistance is not verified" in reason for reason in plan.daily_outfits[1].reasoning)
    assert all("handles rain" not in piece.reason for piece in plan.packing_items)


async def test_share_one_outfit_across_days_without_using_summer_shoes_in_winter() -> None:
    wardrobe = _full_wardrobe()
    shoes = next(item for item in wardrobe if item.category == "shoes")
    shoes.season_tags = {"tags": ["summer"]}
    plan = await build_trip_plan(
        candidate_items=wardrobe, scenes=["casual"], days=2, weather=None,
        engine=RecommendationEngine(), departure_date=date(2026, 12, 15), single_outfit=True,
    )
    shared = {item.item_id for item in plan.packing_items}
    assert shared and str(shoes.id) not in shared
    assert [set(day.item_ids) for day in plan.daily_outfits] == [shared, shared]
    assert [gap.category for gap in plan.missing_items] == ["shoes"]
