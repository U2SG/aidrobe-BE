"""Travel packing PLANNER (BE#68).

Upgrades the rule-based packing picker into a trip planner: a per-day outfit
plan (via the recommendation engine), a deduped packing list with reuse reasons,
weather/occasion reasoning, and missing-item warnings.

`build_trip_plan` is pure (it awaits the engine but touches no DB) so the
acceptance scenarios — insufficient wardrobe, cold/rainy, multi-occasion,
missing-item — are unit-testable without a database. The use case
(`packing/generate.py`) does the DB loading and hands real wardrobe rows in.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from datetime import date, timedelta
from typing import Any

from app.application.packing.generate import _categories_for_scene, canonical_packing_scene
from app.application.ports.weather import WeatherInfo
from app.application.recommendations.context_override import PACKING_SCENE_PREFIX
from app.application.recommendations.engine import (
    COLD_FEELS_LIKE_C,
    EngineItem,
    RecommendationEngine,
    RelationshipEdge,
)
from app.application.recommendations.feasibility import missing_first_outfit_slots
from app.common.enums import Category
from app.common.season import current_season, in_season, season_tags_of
from app.common.style_tags import normalize_style_tags
from app.infrastructure.persistence.models.wardrobe import WardrobeItem

_RAIN_THRESHOLD = 0.5
_TAGGED_SCENES = frozenset({"dinner", "sport", "beach"})
_OCCASION_CONSTRAINTS = {
    "business": PACKING_SCENE_PREFIX + "formal",
    **{scene: PACKING_SCENE_PREFIX + scene for scene in _TAGGED_SCENES | {"formal", "casual"}},
}

# Plan copy is rendered in the user's locale at generation time and frozen into
# `plan_json` (same approach as purchase_decision_rules).
_TEXTS: dict[str, dict[str, str]] = {
    "en-US": {
        "cold": "cold",
        "warm": "warm",
        "rain_likely": "rain likely",
        "list_sep": ", ",
        "trip": "trip",
        "summary": "{days}-day {destination} packing plan ({scenes})",
        "planned_for": "planned for {occasion}",
        "occasion_bonus": "ranked higher for {occasion}",
        "tagged_for": "includes an item tagged for {occasion}",
        "saved_design": "uses the saved outfit from your design",
        "layered_cold": "Consider layers for the cold; actual insulation is not verified",
        "light_heat": "Consider lighter layers for the heat; breathability is not verified",
        "holds_rain": "Rain may be relevant; water resistance is not verified",
        "reuses": "reuses pieces already in the packing plan",
        "no_wearable": "No wearable {category} for {scene}",
        "rain_shoes": "Rain is possible; check footwear water resistance, regardless of color",
        "day_gap": "Day {day}: no outfit could be planned for this occasion",
        "day_missing": "Day {day}: check {category}; the selected outfit is missing this piece",
        "forecast_coverage": "Destination forecast available for {count}/{days} days",
        "hint_only": "Based on your weather hint, not a verified forecast",
        "unknown_weather": "Weather not verified; choices use available wardrobe and occasion information",
        "forecast": "Destination forecast used",
        "hint": "User-supplied weather hint used; not a verified forecast",
        "unknown_day_weather": "No weather reading for this day",
        "worn_day": "worn across {count} day",
        "worn_days": "worn across {count} days",
        "handles_rain": "; check water resistance before packing",
    },
    "zh-CN": {
        "cold": "偏冷",
        "warm": "偏热",
        "rain_likely": "可能有雨",
        "list_sep": "，",
        "trip": "出行",
        "summary": "{days}天{destination}行李清单（{scenes}）",
        "planned_for": "当天安排：{occasion}",
        "occasion_bonus": "按{occasion}场合优先选择了这套搭配",
        "tagged_for": "有单品明确标记适用场合为{occasion}",
        "saved_design": "沿用设计对话里保存的搭配",
        "layered_cold": "按偏冷条件考虑叠穿，实际保暖性能未验证",
        "light_heat": "按偏热条件考虑轻薄搭配，实际透气性未验证",
        "holds_rain": "可能有雨，实际防水性能未验证",
        "reuses": "复用清单中已有的单品",
        "no_wearable": "{scene}缺少可穿的{category}",
        "rain_shoes": "可能有雨，请确认鞋子的防水性能，颜色不能作为依据",
        "day_gap": "第{day}天：暂未排出适合该场合的搭配",
        "day_missing": "第{day}天：已选搭配缺少{category}，请补充确认",
        "forecast_coverage": "目的地天气预报覆盖 {count}/{days} 天",
        "hint_only": "依据你提供的天气条件，非已核实预报",
        "unknown_weather": "未核实天气，按现有衣橱与场合安排",
        "forecast": "已参考目的地当日预报",
        "hint": "参考你提供的天气条件，非已核实预报",
        "unknown_day_weather": "当天未取得天气数据",
        "worn_day": "{count}天都会穿到",
        "worn_days": "{count}天都会穿到",
        "handles_rain": "；出发前确认防水性能",
    },
}
_SCENE_LABELS_ZH = {
    "business": "商务",
    "dinner": "聚餐",
    "casual": "休闲",
    "sport": "运动",
    "beach": "海滩",
    "formal": "正式场合",
    "commute": "通勤",
    "travel": "旅行",
    "date": "约会",
    "leisure": "休闲",
}
_CATEGORY_LABELS_ZH = {
    "top": "上装",
    "bottom": "下装",
    "outerwear": "外套",
    "dress": "连衣裙",
    "shoes": "鞋子",
}


def _scene_label(scene: str, locale: str) -> str:
    return _SCENE_LABELS_ZH.get(scene.lower(), scene) if locale == "zh-CN" else scene


def _category_label(category: str, locale: str) -> str:
    return _CATEGORY_LABELS_ZH.get(category, category) if locale == "zh-CN" else category


@dataclass(frozen=True)
class PackingPlanItem:
    item_id: str
    role: str  # the item's category
    reason: str


@dataclass(frozen=True)
class DailyOutfit:
    day: int
    occasion: str
    item_ids: list[str]
    reasoning: list[str]


@dataclass(frozen=True)
class MissingItem:
    category: str
    reason: str


@dataclass(frozen=True)
class TripPlan:
    summary: str
    weather_summary: str | None
    packing_items: list[PackingPlanItem] = field(default_factory=list)
    daily_outfits: list[DailyOutfit] = field(default_factory=list)
    missing_items: list[MissingItem] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# Hints are deliberately coarse internal scoring inputs, never real readings.
# Prefer one explicit temperature (C or F); do not guess across a range.
_TEMPERATURE = re.compile(
    r"(?<![\d.])(零下\s*)?([+−-]?\d{1,3}(?:\.\d+)?)\s*(?:摄氏度|华氏度|℃|℉|°\s*[cf]|度)", re.I,
)
_DRY = re.compile(
    r"无雨|没有雨|不下雨|不会下雨|不会有雨|\b(?:no\s+rain|not\s+rainy|without\s+rain|rain.free|dry)\b", re.I,
)
_RAIN = re.compile(r"雨|\b(?:rain(?:y|ing)?|wet|storms?)\b", re.I)
_COLD = re.compile(r"冷|雪|\b(?:cold|snow(?:y)?|freez\w*|chilly)\b", re.I)
_HOT = re.compile(r"热|暖|\b(?:hot|warm|heat)\b", re.I)
_NEGATED_THERMAL = re.compile(
    r"(?:不太|并不|不|没有那么)(?:冷|热|暖)|\b(?:not|no)\s+(?:very\s+)?(?:cold|hot|warm|chilly)\b", re.I,
)


def parse_weather_hint(hint: str | None) -> WeatherInfo | None:
    """Translate explicit user hints into scoring inputs, not forecast facts."""
    if not hint:
        return None
    low = hint.lower().strip()
    temperatures: set[float] = set()
    for match in _TEMPERATURE.finditer(low):
        value = float(match.group(2).replace("−", "-"))
        if match.group(1):
            value = -abs(value)
        unit = match.group().lower()
        if unit.endswith(("华氏度", "℉", "f")):
            value = (value - 32) * 5 / 9
        if not -70 <= value <= 60:
            return None
        temperatures.add(value)
    # Avoid a fabricated midpoint or interpreting a range's last number alone.
    if len(temperatures) > 1 or re.search(r"\d\s*(?:到|至|~|～|–|-)\s*\d+\s*(?:度|℃|℉|°)", low):
        return None
    thermal_text = _NEGATED_THERMAL.sub("", low).replace("保暖", "")
    cold, hot = bool(_COLD.search(thermal_text)), bool(_HOT.search(thermal_text))
    dry = bool(_DRY.search(low))
    rainy = bool(_RAIN.search(_DRY.sub("", low)))
    if rainy and dry:
        # Conflicting trip-wide rain statements require day-specific evidence.
        return None
    if not temperatures and cold and hot:
        return None
    if not temperatures and not (cold or hot or rainy or dry):
        return None
    temperature = next(iter(temperatures), 5.0 if cold else 30.0 if hot else 18.0)
    return WeatherInfo(
        temperature_c=temperature, feels_like_c=temperature,
        rain_probability=0.8 if rainy else 0.1,
        condition="user_hint",
    )


def _to_engine_item(item: WardrobeItem) -> EngineItem:
    tagged = (canonical_packing_scene(tag) for tag in normalize_style_tags(item.style_tags))
    return EngineItem(
        item_id=str(item.id),
        title=item.title,
        category=item.category,
        color_main=item.color_main,
        location=item.location,
        fit_status=item.fit_status,
        fit_intent=item.fit_intent,
        sub_category=item.sub_category,
        formality_score=item.formality_score,
        season_tags=season_tags_of(item.season_tags),
        canonical_name=item.canonical_name,
        material=item.material,
        packing_occasions=_TAGGED_SCENES.intersection(tagged),
    )


def _daily_reasoning(
    occasion: str, weather: WeatherInfo | None, *, occasion_bonus: bool, reuses: bool, locale: str
) -> list[str]:
    t = _TEXTS[locale]
    reason_key = "planned_for"
    if occasion_bonus:
        reason_key = "tagged_for" if canonical_packing_scene(occasion) in _TAGGED_SCENES else "occasion_bonus"
    reasoning = [t[reason_key].format(occasion=_scene_label(occasion, locale))]
    if weather is not None:
        if weather.temperature_c <= 10:
            reasoning.append(t["layered_cold"])
        elif weather.temperature_c >= 27:
            reasoning.append(t["light_heat"])
        if weather.rain_probability > _RAIN_THRESHOLD:
            reasoning.append(t["holds_rain"])
    if reuses:
        reasoning.append(t["reuses"])
    return reasoning


def _missing_items(
    candidate_items: list[WardrobeItem],
    scenes: list[str],
    weather: WeatherInfo | None,
    locale: str,
) -> list[MissingItem]:
    """Category-coverage gaps per scene + a rain/light-shoe heuristic."""
    t = _TEXTS[locale]
    owned_categories = {item.category.lower() for item in candidate_items}
    missing: list[MissingItem] = []
    seen: set[str] = set()
    for scene in scenes:
        for category in _categories_for_scene(scene):
            if category in ("top", "bottom") and "dress" in owned_categories:
                continue
            if category not in owned_categories and category not in seen:
                seen.add(category)
                missing.append(
                    MissingItem(
                        category=category,
                        reason=t["no_wearable"].format(
                            category=_category_label(category, locale),
                            scene=_scene_label(scene, locale),
                        ),
                    )
                )
    # Color does not prove a shoe is waterproof. This is a check to perform,
    # not a claim that the user must buy a missing shoe.
    if weather is not None and weather.rain_probability > _RAIN_THRESHOLD:
        missing.append(MissingItem(category="waterproof shoes", reason=t["rain_shoes"]))
    return missing


async def build_trip_plan(
    *,
    candidate_items: list[WardrobeItem],
    scenes: list[str],
    days: int,
    weather: WeatherInfo | None,
    engine: RecommendationEngine,
    disliked_colors: set[str] | None = None,
    relationship_edges: list[RelationshipEdge] | None = None,
    style_profile: dict[str, Any] | None = None,
    fit_profile: dict[str, Any] | None = None,
    destination: str | None = None,
    daily_weather: list[WeatherInfo | None] | None = None,
    departure_date: date | None = None,
    locale: str = "en-US",
    saved_outfit: tuple[int, list[str]] | None = None,
    single_outfit: bool = False,
) -> TripPlan:
    """Build a per-day outfit plan + packing list + missing-item warnings.

    Each day cycles through `scenes` and asks the engine for the top outfit,
    feeding prior days' signatures so day-to-day looks vary while individual
    pieces still get reused (packing minimalism). Engine `insufficient_items`
    yields an empty plan (the wardrobe can't dress the trip).

    `daily_weather` (BE#118) carries real per-day destination forecasts, one
    entry per trip day (None where the provider had no data). Each day falls
    back to the trip-wide `weather` (the parsed hint); the rain/summary
    heuristics use the wettest forecast day so a mid-trip storm still surfaces.
    A saved design supplies the exact items for its matching trip day."""

    def weather_for(day: int) -> WeatherInfo | None:
        if daily_weather and 0 <= day - 1 < len(daily_weather) and daily_weather[day - 1] is not None:
            return daily_weather[day - 1]
        return weather

    # Summarize the actual coverage and include hints only for missing days.
    # The wettest effective day drives rain warnings, including a hint on
    # a day for which the destination forecast was unavailable.
    effective = [weather_for(day) for day in range(1, days + 1)]
    observed = [w for w in effective if w is not None]
    forecast_count = sum(
        1 for day in range(min(days, len(daily_weather or [])))
        if daily_weather is not None and daily_weather[day] is not None
    )
    trip_weather = max(observed, key=lambda w: w.rain_probability, default=None)

    occasions = scenes or ["casual"]
    if single_outfit and departure_date is not None:
        # One set must be wearable throughout, even on a season boundary.
        seasons = {current_season(departure_date + timedelta(days=i)) for i in range(days)}
        candidate_items = [
            item for item in candidate_items
            if all(in_season(season_tags_of(item.season_tags), season) for season in seasons)
        ]
    engine_items = [_to_engine_item(i) for i in candidate_items]
    t = _TEXTS[locale]
    summaries = []
    if forecast_count:
        summaries.append(t["forecast_coverage"].format(count=forecast_count, days=days))
    if forecast_count < days:
        summaries.append(t["hint_only"] if weather is not None else t["unknown_weather"])
    if any(w.temperature_c <= 10 for w in observed):
        summaries.append(t["cold"])
    if any(w.temperature_c >= 27 for w in observed):
        summaries.append(t["warm"])
    if any(w.rain_probability > _RAIN_THRESHOLD for w in observed):
        summaries.append(t["rain_likely"])
    weather_summary = t["list_sep"].join(summaries)
    summary = t["summary"].format(
        days=days,
        destination=destination or t["trip"],
        scenes=t["list_sep"].join(_scene_label(o, locale) for o in occasions),
    )
    missing = _missing_items(candidate_items, occasions, trip_weather, locale)
    globally_missing = {entry.category for entry in missing}

    daily_outfits: list[DailyOutfit] = []
    prior_signatures: list[set[str]] = []
    item_use_count: dict[str, int] = {}
    seen_items: set[str] = set()

    by_id = {str(item.id): item for item in candidate_items}
    for day in range(1, days + 1):
        occasion = occasions[(day - 1) % len(occasions)]
        day_weather = weather_for(day)
        if saved_outfit is not None and day == saved_outfit[0]:
            selected = list(saved_outfit[1])
            reasoning = [t["saved_design"]]
            # Keep the saved selection exact, and state the condition instead
            # of implying the new trip's weather was part of its original check.
            reasoning.extend(_daily_reasoning(
                occasion, day_weather, occasion_bonus=False, reuses=False, locale=locale,
            )[1:])
        else:
            constraint = _OCCASION_CONSTRAINTS.get(canonical_packing_scene(occasion))
            target_date = departure_date + timedelta(days=day - 1) if departure_date is not None else None
            # Do not recommend out-of-season pieces just to keep the day nonempty.
            day_items = [
                item for item in engine_items
                if target_date is None or in_season(item.season_tags, current_season(target_date))
            ]
            if single_outfit and seen_items:
                day_items = [item for item in day_items if item.item_id in seen_items]
            result = await engine.generate(
                day_items,
                weather=day_weather,
                target_date=target_date,
                context_constraints=[constraint] if constraint else [],
                disliked_colors=disliked_colors or set(),
                relationship_edges=relationship_edges or [],
                style_profile=style_profile or {},
                fit_profile=fit_profile or {},
                recent_worn_outfit_item_ids=[] if single_outfit else [set(sig) for sig in prior_signatures],
                avoid_exact_repeats=not single_outfit,
            )
            best = next((
                outfit for outfit in result.outfits
                if not single_outfit or not seen_items or set(outfit.item_ids) == seen_items
            ), None)
            if result.status != "ready" or best is None:
                # A failed day must not erase all later days. Persist a dated
                # gap and continue checking the rest of the itinerary.
                missing.append(MissingItem(category="daily_outfit", reason=t["day_gap"].format(day=day)))
                continue
            selected = list(best.item_ids)
            reuses = any(item_id in seen_items for item_id in selected)
            reasoning = _daily_reasoning(
                occasion, day_weather, occasion_bonus=best.score_breakdown.get("context_bonus", 0) > 0,
                reuses=reuses, locale=locale,
            )
        # A day may be partial even when the engine has a ready combination.
        # Preserve that selection, but surface concrete gaps using actual rows.
        if any(item_id not in by_id for item_id in selected) or len(set(selected)) != len(selected):
            missing.append(MissingItem(category="daily_outfit", reason=t["day_gap"].format(day=day)))
            continue
        categories = {by_id[item_id].category for item_id in selected}
        gaps = list(missing_first_outfit_slots(categories))
        if (day_weather is not None and day_weather.feels_like_c < COLD_FEELS_LIKE_C
                and "outerwear" not in categories):
            gaps.append("outerwear")
        for category in dict.fromkeys(gaps):
            # Existing category-wide gaps already explain the missing item.
            if category not in globally_missing:
                missing.append(MissingItem(
                    category=category, reason=t["day_missing"].format(
                        day=day, category=_category_label(category, locale),
                    ),
                ))
        if daily_weather is not None and day <= len(daily_weather) and daily_weather[day - 1] is not None:
            reasoning.append(t["forecast"])
        elif day_weather is not None:
            reasoning.append(t["hint"])
        elif daily_weather is not None or weather is not None:
            reasoning.append(t["unknown_day_weather"])
        daily_outfits.append(
            DailyOutfit(
                day=day,
                occasion=occasion,
                item_ids=selected,
                reasoning=reasoning,
            )
        )
        prior_signatures.append(set(selected))
        for item_id in selected:
            item_use_count[item_id] = item_use_count.get(item_id, 0) + 1
            seen_items.add(item_id)

    packing_items = _packing_items(item_use_count, candidate_items, trip_weather, locale)
    return TripPlan(
        summary=summary,
        weather_summary=weather_summary,
        packing_items=packing_items,
        daily_outfits=daily_outfits,
        missing_items=missing,
    )


def _packing_items(
    item_use_count: dict[str, int],
    candidate_items: list[WardrobeItem],
    weather: WeatherInfo | None,
    locale: str,
) -> list[PackingPlanItem]:
    t = _TEXTS[locale]
    by_id = {str(i.id): i for i in candidate_items}
    rainy = weather is not None and weather.rain_probability > _RAIN_THRESHOLD
    packing: list[PackingPlanItem] = []
    # Most-reused pieces first — they earn their luggage space.
    for item_id, count in sorted(item_use_count.items(), key=lambda kv: (-kv[1], kv[0])):
        item = by_id.get(item_id)
        if item is None:
            continue
        reason = t["worn_day" if count == 1 else "worn_days"].format(count=count)
        if rainy and item.category.lower() == Category.OUTERWEAR.value:
            reason += t["handles_rain"]
        packing.append(PackingPlanItem(item_id=item_id, role=item.category, reason=reason))
    return packing
