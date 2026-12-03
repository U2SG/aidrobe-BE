from datetime import date
from unittest.mock import Mock

import pytest

from app.application.ports.weather import WeatherInfo
from app.application.recommendations import engine
from app.application.recommendations.engine import EngineItem, RecommendationEngine


@pytest.mark.parametrize("branch", ["cold", "fit", "style"])
async def test_each_kept_combination_scores_its_common_inputs_once(
    monkeypatch: pytest.MonkeyPatch, branch: str,
) -> None:
    items = [
        EngineItem("t1", "shirt", "top", "white"),
        EngineItem("t2", "shirt", "top", "blue"),
        EngineItem("b1", "trousers", "bottom", "black"),
        EngineItem("b2", "trousers", "bottom", "gray"),
        EngineItem("d", "dress", "dress", "green"),
        EngineItem("o", "layer", "outerwear", "black"),
        EngineItem("s", "shoes", "shoes", "white"),
    ]
    ranker = RecommendationEngine()
    common = []
    for owner, name in [(engine, "color_score"), (engine, "compute_aesthetic_score"), (ranker, "_fit_score"),
                        (ranker, "_context_constraint_score")]:
        spy = Mock(wraps=getattr(owner, name))
        monkeypatch.setattr(owner, name, spy)
        common.append(spy)

    result = await ranker.generate(
        items, target_date=date(2026, 6, 1), weather=WeatherInfo(19, 19, 0, "clear"), context_constraints=["comfort"],
        recent_worn_outfit_item_ids=[{"t1", "b2", "s"}], recent_worn_main_item_ids={"t1"}, disliked_colors={"white"},
        style_profile={"color_weights": {"blue": 0.9}} if branch == "style" else None,
        fit_profile={"top": "prefers_loose"} if branch == "fit" else None,
    )
    # Four top/bottom pairs plus one dress, each with and without the layer.
    assert len(result.candidates) == 30
    assert [spy.call_count for spy in common] == [10, 10, 10, 10]
    for start in range(0, len(result.candidates), 3):
        variants = result.candidates[start:start + 3]
        assert [v.outfit_type for v in variants] == ["safe", "fast", "stylish"]
        assert all(v.item_ids == variants[0].item_ids and v.score_breakdown == variants[0].score_breakdown
                   for v in variants)
        variants[0].item_ids.append("mutated")
        variants[0].score_breakdown["mutated"] = -1
        variants[0].reasoning.append({"type": "mutated"})
        assert all("mutated" not in v.item_ids and "mutated" not in v.score_breakdown and not v.reasoning
                   for v in variants[1:])
