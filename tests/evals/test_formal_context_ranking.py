import pytest

from app.application.ports.weather import WeatherInfo
from app.application.recommendations.context_override import FORMAL
from app.application.recommendations.engine import EngineItem, RecommendationEngine


def _wardrobe(*, winter_blazer: bool = False) -> list[EngineItem]:
    return [
        EngineItem("half-zip", "黑色半拉链长袖运动上衣", "top", "black", formality_score=30),
        EngineItem("cardigan", "米白色纽扣针织上衣", "top", "cream", formality_score=50),
        EngineItem("crewneck", "酒红色圆领长袖上衣", "top", "burgundy", formality_score=30),
        EngineItem("leggings", "黑色运动紧身裤", "bottom", "black", formality_score=30),
        EngineItem("tailored", "黑色直筒西装裤", "bottom", "black", formality_score=70),
        EngineItem("wide-leg", "白色阔腿裤", "bottom", "white", formality_score=50),
        EngineItem(
            "blazer", "黑色西装外套", "outerwear", "black", formality_score=70,
            season_tags=("winter",) if winter_blazer else (),
        ),
        EngineItem("running", "白色网面跑鞋", "shoes", "white", formality_score=30),
        EngineItem("canvas", "米白色帆布鞋", "shoes", "cream", formality_score=10),
    ]


@pytest.mark.parametrize(("temperature", "winter_blazer"), [(20, False), (28, False), (28, True)])
async def test_today_meeting_ranks_tailored_trousers_above_leggings(
    temperature: int, winter_blazer: bool,
) -> None:
    items = _wardrobe(winter_blazer=winter_blazer)
    weather = WeatherInfo(temperature, temperature, 0.0, "clear")
    engine = RecommendationEngine()

    neutral = await engine.generate(items, weather=weather)
    # Selection and scores captured on main (1538bc4).
    assert [(outfit.item_ids, outfit.score_total) for outfit in neutral.outfits] == [
        (["half-zip", "leggings", "running"], 1.05),
        (["cardigan", "leggings", "running"], 1.03),
        (["crewneck", "leggings", "running"], 1.01),
    ]

    meeting = await engine.generate(items, weather=weather, context_constraints=[FORMAL])
    first = meeting.outfits[0]
    assert "tailored" in first.item_ids
    assert "leggings" not in first.item_ids
    # An ordinary blazer remains eligible at 28°C. A winter-only layer is too warm.
    if winter_blazer:
        assert "blazer" not in first.item_ids
        assert {entry.rule for entry in meeting.warmth_exclusions} == {"winter_outer_when_hot"}
    else:
        assert "blazer" in first.item_ids


async def test_today_meeting_prefers_the_most_formal_weather_safe_outerwear() -> None:
    items = [
        EngineItem("winter-coat", "羽绒大衣", "outerwear", "black", formality_score=90),
        EngineItem("jacket", "黑色夹克", "outerwear", "black", formality_score=30),
        *_wardrobe(),
    ]
    result = await RecommendationEngine().generate(
        items, weather=WeatherInfo(28, 28, 0.0, "clear"), context_constraints=[FORMAL],
    )
    assert "blazer" in result.outfits[0].item_ids


def test_today_formal_bonus_is_graded_by_known_mean_formality() -> None:
    engine = RecommendationEngine()
    top = EngineItem("top", "Top", "top", "black", formality_score=40)
    layer = EngineItem("layer", "Layer", "outerwear", "black")
    bonuses = [
        engine._context_constraint_score(
            [top, EngineItem("bottom", "Bottom", "bottom", "black", formality_score=score), layer],
            [FORMAL], weather_score=0.8, time_cost_score=0.5,
        )
        for score in (20, 40, 60, 70, 80, 100)
    ]
    assert bonuses == pytest.approx([0.0, 0.0, 0.05, 0.075, 0.10, 0.10])
    assert engine._context_constraint_score([layer], [FORMAL], weather_score=0.8, time_cost_score=0.5) == 0.06
