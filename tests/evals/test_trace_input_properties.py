"""A recorded wardrobe must reproduce live scores, not merely agree with a second replay."""

import json
from datetime import UTC, date, datetime
from uuid import UUID

import pytest

from app.application.ports.weather import WeatherInfo
from app.application.recommendations.decision_trace import build_decision_trace_payload
from app.application.recommendations.engine import EngineItem, EngineResult, RecommendationEngine
from app.common.season import season_tags_of
from app.infrastructure.persistence.models.wardrobe import WardrobeItem
from evals.recommendations.replay import ReplayError, load_replay_input, replay_exact


def _wardrobe() -> list[WardrobeItem]:
    return [
        WardrobeItem(
            id=UUID(int=position), title="private wardrobe note", category=category,
            color_main="white", season_tags={"tags": tags}, formality_score=formality,
            status="wearable", fit_status="unknown",
        )
        for position, (category, formality, tags) in enumerate(
            [("top", 90, ["winter"]), ("top", 20, ["summer"]), ("bottom", 50, []),
             ("shoes", None, []), ("outerwear", 80, ["all_season"])], start=1,
        )
    ]


async def _record(day: date, thermal: float, formality: int):
    rows = _wardrobe()
    items = [
        EngineItem(
            item_id=str(row.id), title=row.title, category=row.category, color_main=row.color_main,
            fit_status=row.fit_status, formality_score=row.formality_score, season_tags=season_tags_of(row.season_tags),
        )
        for row in rows
    ]
    weather = WeatherInfo(temperature_c=17, feels_like_c=17, rain_probability=0, condition="clear")
    live = await RecommendationEngine().generate(
        items, target_date=day, weather=weather, context_constraints=["formal"],
        thermal_offset_c=thermal, formality_bias=formality,
    )
    feedback = {"thermal_offset_c": thermal, "formality_bias": formality} if thermal or formality else {}
    trace = build_decision_trace_payload(
        target_date=day, captured_at=datetime(2026, 1, 1, tzinfo=UTC), timezone_bucket="UTC",
        weather=weather, weather_resolved_at=None, commute_exposure=None, indoor_climate=None,
        normalized_constraints=["formal"], wardrobe_items=rows, memory_items=[], engine_result=live,
        recent_worn_main_item_ids=set(), recent_outfit_item_ids=[], style_profile={}, fit_profile={},
        disliked_colors=set(), relationship_edges=[], suppressed_outfit_item_ids=[], avoid_exact_repeats=False,
        persisted_rules_version=None, llm_provider=None, llm_model=None, deterministic_seed=None, **feedback,
    )
    return live, trace


def _observations(result: EngineResult):
    return (
        [(outfit.outfit_type, outfit.item_ids, outfit.reasoning) for outfit in result.outfits],
        [(entry.item_ids, entry.score_total, entry.score_breakdown) for entry in result.candidates],
        result.feels_like_c,
    )


@pytest.mark.parametrize("month", [1, 7])
@pytest.mark.parametrize(("thermal", "formality"), [(0.0, 0), (-3.0, -1), (3.0, 1)])
async def test_recorded_inputs_reproduce_live_candidates_and_reasons(month, thermal, formality) -> None:
    live, trace = await _record(date(2026, month, 15), thermal, formality)
    assert live.candidates
    assert "private wardrobe note" not in json.dumps(trace)
    assert _observations(await replay_exact(trace)) == _observations(live)


async def test_old_trace_remains_inspectable_but_cannot_claim_exact_replay() -> None:
    _, trace = await _record(date(2026, 7, 15), 0.0, 0)
    trace["schema_version"] = 1
    for item in trace["wardrobe"]["items"]:
        item.pop("formality_score", None)
    for key in ("thermal_offset_c", "formality_bias"):
        trace["provenance"]["replay_parameters"].pop(key, None)
    with pytest.raises(ReplayError, match="partial"):
        await replay_exact(trace)
    assert load_replay_input(trace).items
