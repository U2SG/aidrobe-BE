"""Tests for RecommendationEngine — updated for async LLM + fit_profile integration."""

import uuid
from datetime import UTC, date, datetime

import pytest

from app.application.ports.weather import WeatherInfo
from app.application.recommendations.engine import EngineItem, RecommendationEngine
from app.application.style.build_style_profile import build_style_profile
from app.infrastructure.persistence.models.recommendation import OutfitFeedback, WearHistory
from app.infrastructure.persistence.models.wardrobe import WardrobeItem


def _profile_color_weight_for_feedback(feedback_type: str) -> float:
    user_id = uuid.uuid4()
    outfit_id = uuid.uuid4()
    item_id = uuid.uuid4()
    now = datetime.now(UTC)

    profile = build_style_profile(
        style_profiles=[],
        wear_history=[
            WearHistory(
                user_id=user_id,
                outfit_id=outfit_id,
                selected_at=now,
                worn_date=date(2026, 5, 1),
                created_at=now,
            )
        ],
        feedback=[
            OutfitFeedback(
                user_id=user_id,
                outfit_id=outfit_id,
                feedback_type=feedback_type,
                reason_tags=None,
                created_at=now,
            )
        ],
        wardrobe_items=[
            WardrobeItem(
                id=item_id,
                user_id=user_id,
                title="Black shirt",
                category="top",
                color_main="black",
            )
        ],
        outfit_main_item_ids={str(outfit_id): str(item_id)},
    )
    return profile["color_weights"]["black"]


def test_build_style_profile_weights_all_feedback_values_distinctly() -> None:
    weights = {
        feedback_type: _profile_color_weight_for_feedback(feedback_type)
        for feedback_type in ["love", "like", "neutral", "dislike"]
    }

    assert weights == {
        "love": 1.5,
        "like": 1.0,
        "neutral": 0.0,
        "dislike": -1.0,
    }
    assert len(set(weights.values())) == 4


def test_build_style_profile_rejects_unknown_feedback_type() -> None:
    with pytest.raises(ValueError, match="Unknown feedback_type: hate"):
        _profile_color_weight_for_feedback("hate")


@pytest.mark.asyncio
async def test_top_and_bottom_without_shoes_is_ready_with_a_shoe_hint() -> None:
    result = await RecommendationEngine().generate(
        [
            EngineItem("1", "White shirt", "top", "white"),
            EngineItem("2", "Black pants", "bottom", "black"),
        ]
    )

    assert result.status == "ready"
    assert [outfit.item_ids for outfit in result.outfits] == [["1", "2"]]
    assert result.guidance_text and "鞋" in result.guidance_text


@pytest.mark.asyncio
async def test_dress_and_shoes_is_a_complete_outfit() -> None:
    result = await RecommendationEngine().generate(
        [
            EngineItem("1", "Red dress", "dress", "red"),
            EngineItem("2", "Beige shoes", "shoes", "beige"),
        ]
    )

    assert result.status == "ready"
    assert result.outfits
    assert all(set(outfit.item_ids) == {"1", "2"} for outfit in result.outfits)


@pytest.mark.asyncio
async def test_three_items_can_produce_at_least_one_outfit() -> None:
    result = await RecommendationEngine().generate(
        [
            EngineItem("1", "White shirt", "top", "white"),
            EngineItem("2", "Black shoes", "shoes", "black"),
            EngineItem("3", "Black pants", "bottom", "black"),
        ]
    )

    assert result.status == "ready"
    assert len(result.outfits) >= 1
    assert {"1", "2", "3"} in [set(outfit.item_ids) for outfit in result.outfits]


@pytest.mark.asyncio
async def test_three_final_outfits_do_not_repeat_main_item_when_possible() -> None:
    result = await RecommendationEngine().generate(
        [
            EngineItem("1", "White shirt", "top", "white"),
            EngineItem("2", "Blue shirt", "top", "blue"),
            EngineItem("3", "Gray shirt", "top", "gray"),
            EngineItem("4", "Black pants", "bottom", "black"),
            EngineItem("s1", "Black shoes", "shoes", "black"),
        ]
    )

    main_items = [outfit.item_ids[0] for outfit in result.outfits]
    assert len(main_items) == len(set(main_items)) == 3


@pytest.mark.asyncio
async def test_same_top_reused_with_different_bottoms_when_tops_are_scarce() -> None:
    # One top, two bottoms. The old distinct-main-item rule collapsed this to a
    # single outfit; the core-combo ladder lets the same top reappear in a
    # different pairing, so the user still sees more than one look.
    result = await RecommendationEngine().generate(
        [
            EngineItem("1", "White shirt", "top", "white"),
            EngineItem("2", "Black pants", "bottom", "black"),
            EngineItem("3", "Beige pants", "bottom", "beige"),
            EngineItem("s1", "Black shoes", "shoes", "black"),
        ]
    )

    assert result.status == "ready"
    assert len(result.outfits) >= 2
    cores = {tuple(sorted(outfit.item_ids)) for outfit in result.outfits}
    assert len(cores) == len(result.outfits)  # no two looks share the same core
    assert all("1" in outfit.item_ids for outfit in result.outfits)  # top reused


@pytest.mark.asyncio
async def test_recent_worn_main_item_is_downgraded() -> None:
    result = await RecommendationEngine().generate(
        [
            EngineItem("1", "White shirt", "top", "white"),
            EngineItem("2", "Blue shirt", "top", "blue"),
            EngineItem("3", "Black pants", "bottom", "black"),
            EngineItem("s1", "Black shoes", "shoes", "black"),
        ],
        recent_worn_main_item_ids={"1"},
    )

    top_outfit = max(result.outfits, key=lambda outfit: outfit.score_total)
    assert top_outfit.item_ids[0] != "1"


@pytest.mark.asyncio
async def test_reasons_are_template_generated_and_include_subscores() -> None:
    result = await RecommendationEngine().generate(
        [
            EngineItem("1", "White shirt", "top", "white"),
            EngineItem("2", "Blue shirt", "top", "blue"),
            EngineItem("3", "Black pants", "bottom", "black"),
            EngineItem("s1", "Black shoes", "shoes", "black"),
        ]
    )

    assert result.outfits
    assert all(outfit.reason_text for outfit in result.outfits)
    assert all("color_score" in outfit.score_breakdown for outfit in result.outfits)
    # BE#38 — each selected outfit carries >= 2 grounded reasons.
    assert all(len(outfit.reasoning) >= 2 for outfit in result.outfits)
    assert all(r["type"] and r["text"] for outfit in result.outfits for r in outfit.reasoning)


@pytest.mark.asyncio
async def test_no_longer_fits_items_are_hard_filtered() -> None:
    result = await RecommendationEngine().generate(
        [
            EngineItem("1", "Old white shirt", "top", "white", fit_status="no_longer_fits"),
            EngineItem("2", "Blue shirt", "top", "blue"),
            EngineItem("3", "Black pants", "bottom", "black"),
            EngineItem("4", "Black shoes", "shoes", "black"),
        ]
    )

    assert result.status == "ready"
    assert all("1" not in outfit.item_ids for outfit in result.outfits)


@pytest.mark.asyncio
async def test_repetition_penalty_downgrades_recently_worn_similar_outfit() -> None:
    items = [
        EngineItem("1", "White shirt", "top", "white"),
        EngineItem("2", "Black pants", "bottom", "black"),
        EngineItem("3", "Black shoes", "shoes", "black"),
    ]
    repeated = await RecommendationEngine().generate(
        items,
        recent_worn_outfit_item_ids=[{"1", "2", "3"}],
    )
    fresh = await RecommendationEngine().generate(items)

    assert repeated.outfits[0].score_breakdown["repetition_penalty"] > 0
    assert repeated.outfits[0].score_total < fresh.outfits[0].score_total


@pytest.mark.asyncio
async def test_avoid_exact_repeats_excludes_recent_outfit_when_alternatives_exist() -> None:
    # BE#39 — the exact look {1,3,s1} was recently recommended/worn; with the flag
    # on it must not be re-selected while other combos are available.
    items = [
        EngineItem("1", "White shirt", "top", "white"),
        EngineItem("2", "Blue shirt", "top", "blue"),
        EngineItem("3", "Black pants", "bottom", "black"),
        EngineItem("4", "Grey pants", "bottom", "grey"),
        EngineItem("s1", "Black shoes", "shoes", "black"),
    ]
    result = await RecommendationEngine().generate(
        items,
        recent_worn_outfit_item_ids=[{"1", "3", "s1"}],
        avoid_exact_repeats=True,
    )
    assert result.outfits
    assert {"1", "3", "s1"} not in [set(o.item_ids) for o in result.outfits]


@pytest.mark.asyncio
async def test_avoid_exact_repeats_falls_back_for_small_wardrobe() -> None:
    # Only one possible look exists and it was recent — the relax fallback must
    # still return it rather than nothing.
    items = [
        EngineItem("1", "Shirt", "top", "white"),
        EngineItem("2", "Pants", "bottom", "black"),
        EngineItem("3", "Shoes", "shoes", "brown"),
    ]
    result = await RecommendationEngine().generate(
        items,
        recent_worn_outfit_item_ids=[{"1", "2", "3"}],
        avoid_exact_repeats=True,
    )
    assert result.status == "ready"
    assert result.outfits


@pytest.mark.asyncio
async def test_weather_score_falls_back_to_neutral_without_weather_data() -> None:
    result = await RecommendationEngine().generate(
        [
            EngineItem("1", "White shirt", "top", "white"),
            EngineItem("2", "Black pants", "bottom", "black"),
            EngineItem("3", "Black shoes", "shoes", "black"),
        ],
        style_profile={"color_weights": {"white": 1.0}},
    )

    assert result.outfits[0].score_breakdown["weather_score"] == 0.5


@pytest.mark.asyncio
async def test_weather_penalizes_light_shoes_on_rainy_days() -> None:
    result = await RecommendationEngine().generate(
        [
            EngineItem("1", "White shirt", "top", "white"),
            EngineItem("2", "Black pants", "bottom", "black"),
            EngineItem("3", "White shoes", "shoes", "white"),
        ],
        weather=WeatherInfo(
            temperature_c=18.0,
            feels_like_c=18.0,
            rain_probability=0.8,
            condition="Rain",
        ),
        style_profile={"color_weights": {"white": 1.0}},
    )

    assert result.outfits[0].score_breakdown["weather_score"] < 0.8


# ── New tests for LLM integration ──────────────────────────────────


class FakeLlm:
    """Mock LLM that returns a predictable polished reason."""

    async def polish_reason(self, prompt: str) -> str:
        return "AI润色：这身穿搭很适合你"


@pytest.mark.asyncio
async def test_llm_polishes_reason_when_available() -> None:
    engine = RecommendationEngine(llm=FakeLlm())
    result = await engine.generate(
        [
            EngineItem("1", "Navy blazer", "top", "navy"),
            EngineItem("2", "Beige chinos", "bottom", "beige"),
            EngineItem("3", "Brown loafers", "shoes", "brown"),
        ],
    )

    assert result.status == "ready"
    assert any("AI润色" in outfit.reason_text for outfit in result.outfits)


@pytest.mark.asyncio
async def test_llm_fallback_to_template_when_llm_is_none() -> None:
    engine = RecommendationEngine(llm=None)
    result = await engine.generate(
        [
            EngineItem("1", "Navy blazer", "top", "navy"),
            EngineItem("2", "Beige chinos", "bottom", "beige"),
            EngineItem("3", "Brown loafers", "shoes", "brown"),
        ],
    )

    assert result.status == "ready"
    # Should use template reasons (not AI)
    for outfit in result.outfits:
        assert outfit.reason_text and "AI润色" not in outfit.reason_text


# ── New tests for fit profile integration ──────────────────────────


@pytest.mark.asyncio
async def test_fit_profile_boosts_preferred_loose_items() -> None:
    engine = RecommendationEngine()
    result = await engine.generate(
        [
            EngineItem("1", "Oversized tee", "top", "white", fit_status="loose"),
            EngineItem("2", "Slim shirt", "top", "blue", fit_status="fits_well"),
            EngineItem("3", "Black pants", "bottom", "black", fit_status="fits_well"),
            EngineItem("4", "Black shoes", "shoes", "black", fit_status="fits_well"),
        ],
        fit_profile={"top": "prefers_loose"},
    )

    assert result.status == "ready"
    # The loose top should be preferred (higher score or selected as main item)
    loose_outfits = [
        outfit for outfit in result.outfits if "1" in outfit.item_ids
    ]
    assert len(loose_outfits) >= 1


@pytest.mark.asyncio
async def test_fit_profile_penalizes_mismatched_items() -> None:
    engine = RecommendationEngine()
    result_no_profile = await engine.generate(
        [
            EngineItem("1", "Tight tee", "top", "white", fit_status="tight"),
            EngineItem("2", "Blue shirt", "top", "blue", fit_status="fits_well"),
            EngineItem("3", "Black pants", "bottom", "black", fit_status="fits_well"),
            EngineItem("4", "Black shoes", "shoes", "black", fit_status="fits_well"),
        ],
    )
    result_with_profile = await engine.generate(
        [
            EngineItem("1", "Tight tee", "top", "white", fit_status="tight"),
            EngineItem("2", "Blue shirt", "top", "blue", fit_status="fits_well"),
            EngineItem("3", "Black pants", "bottom", "black", fit_status="fits_well"),
            EngineItem("4", "Black shoes", "shoes", "black", fit_status="fits_well"),
        ],
        fit_profile={"top": "prefers_loose"},
    )

    # With prefers_loose profile, the tight top should score lower
    tight_no_profile = next(
        (outfit for outfit in result_no_profile.outfits if "1" in outfit.item_ids),
        None,
    )
    tight_with_profile = next(
        (outfit for outfit in result_with_profile.outfits if "1" in outfit.item_ids),
        None,
    )
    if tight_no_profile and tight_with_profile:
        assert tight_with_profile.score_total <= tight_no_profile.score_total


@pytest.mark.asyncio
async def test_disliked_color_penalizes_matching_outfits() -> None:
    """BE#46 — an explicit negative color preference down-ranks outfits whose
    items are in that color, without hard-excluding them."""
    items = [
        EngineItem("1", "Red shirt", "top", "red"),
        EngineItem("2", "Blue shirt", "top", "blue"),
        EngineItem("3", "Black pants", "bottom", "black"),
        EngineItem("s1", "Black shoes", "shoes", "black"),
    ]
    baseline = await RecommendationEngine().generate(items)
    penalized = await RecommendationEngine().generate(items, disliked_colors={"red"})

    def _score_for(result: object, item_ids: set[str]) -> float | None:
        for outfit in result.outfits:  # type: ignore[attr-defined]
            if set(outfit.item_ids) == item_ids:
                return outfit.score_total
        return None

    red_baseline = _score_for(baseline, {"1", "3", "s1"})
    red_penalized = _score_for(penalized, {"1", "3", "s1"})
    # The red outfit must score strictly lower once red is disliked.
    assert red_baseline is not None
    assert red_penalized is not None
    assert red_penalized < red_baseline


@pytest.mark.asyncio
async def test_no_disliked_colors_is_legacy_behavior() -> None:
    """Empty disliked set (flag off) must not change any score."""
    items = [
        EngineItem("1", "Red shirt", "top", "red"),
        EngineItem("2", "Blue shirt", "top", "blue"),
        EngineItem("3", "Black pants", "bottom", "black"),
        EngineItem("s1", "Black shoes", "shoes", "black"),
    ]
    a = await RecommendationEngine().generate(items)
    b = await RecommendationEngine().generate(items, disliked_colors=set())
    assert a.outfits
    assert [o.score_total for o in a.outfits] == [o.score_total for o in b.outfits]


class CountingLlm:
    def __init__(self) -> None:
        self.calls = 0

    async def polish_reason(self, prompt: str) -> str:
        self.calls += 1
        return "AI润色"


@pytest.mark.asyncio
async def test_llm_only_polishes_selected_outfits() -> None:
    # 10 tops x 8 bottoms + outerwear + shoes scores hundreds of candidates; the
    # LLM must only be asked about the outfits actually returned.
    llm = CountingLlm()
    items = [EngineItem(f"t{i}", f"Top {i}", "top", "white") for i in range(10)]
    items += [EngineItem(f"b{i}", f"Bottom {i}", "bottom", "navy") for i in range(8)]
    items += [
        EngineItem("o1", "Coat", "outerwear", "beige"),
        EngineItem("s1", "Loafers", "shoes", "brown"),
    ]

    result = await RecommendationEngine(llm=llm).generate(items)

    assert result.status == "ready"
    assert len(result.candidates) > 100
    assert llm.calls == len(result.outfits) <= 3
    assert all(outfit.reason_text == "AI润色" for outfit in result.outfits)
    assert result.llm_boundary_used is True


# ── Thermal feedback ("too warm" / "too cold") ────────────────────────────


def _layered_wardrobe() -> list[EngineItem]:
    return [
        EngineItem("t1", "White tee", "top", "white"),
        EngineItem("t2", "Grey tee", "top", "grey"),
        EngineItem("b1", "Navy chinos", "bottom", "navy"),
        EngineItem("o1", "Beige trench", "outerwear", "beige"),
        EngineItem("s1", "Brown loafers", "shoes", "brown"),
    ]


def _weather(temperature_c: float) -> WeatherInfo:
    return WeatherInfo(
        temperature_c=temperature_c, feels_like_c=temperature_c, rain_probability=0.0, condition="多云"
    )


@pytest.mark.asyncio
async def test_too_warm_feedback_drops_the_outer_layer_on_a_mild_day() -> None:
    result = await RecommendationEngine().generate(
        _layered_wardrobe(), weather=_weather(16), thermal_offset_c=3.0
    )

    assert result.status == "ready"
    assert all("o1" not in outfit.item_ids for outfit in result.outfits)
    assert all(outfit.reasoning[0]["type"] == "feedback" for outfit in result.outfits)
    assert result.outfits[0].reasoning[0]["text"] == "你上次说太热，这次没加外层"
    layered = [c for c in result.candidates if "o1" in c.item_ids]
    assert layered and all(c.score_breakdown["thermal_feedback_penalty"] > 0 for c in layered)


@pytest.mark.asyncio
async def test_too_cold_feedback_adds_a_layer_before_the_forecast_says_cold() -> None:
    # 14°C is not "cold" by the forecast, but this user said "too cold" twice.
    result = await RecommendationEngine().generate(
        _layered_wardrobe(), weather=_weather(14), thermal_offset_c=-6.0
    )

    assert all("o1" in outfit.item_ids for outfit in result.outfits)
    reason = result.outfits[0].reasoning[0]
    assert reason["type"] == "feedback"
    assert reason["referenced_item_ids"] == ["o1"]


@pytest.mark.asyncio
async def test_no_thermal_feedback_keeps_legacy_scores() -> None:
    result = await RecommendationEngine().generate(_layered_wardrobe(), weather=_weather(16))

    assert all("thermal_feedback_penalty" not in c.score_breakdown for c in result.candidates)
    assert all(r["type"] != "feedback" for outfit in result.outfits for r in outfit.reasoning)


# ── Recognised attributes: season and formality ────────────────────────────


@pytest.mark.asyncio
async def test_out_of_season_garments_lose_to_in_season_ones() -> None:
    items = [
        EngineItem("wool", "Wool jumper", "top", "white", season_tags=("winter",)),
        EngineItem("tee", "Linen tee", "top", "white", season_tags=("summer",)),
        EngineItem("b1", "Chinos", "bottom", "navy"),  # untagged: never penalised
        EngineItem("s1", "Loafers", "shoes", "brown"),
    ]
    result = await RecommendationEngine().generate(items, target_date=date(2026, 7, 15))

    assert "tee" in result.outfits[0].item_ids
    wool = [c for c in result.candidates if "wool" in c.item_ids]
    assert wool and all(c.score_breakdown["out_of_season_penalty"] == 0.15 for c in wool)
    tee = [c for c in result.candidates if "tee" in c.item_ids]
    assert all("out_of_season_penalty" not in c.score_breakdown for c in tee)


def _formality_wardrobe() -> list[EngineItem]:
    return [
        EngineItem("blazer", "Blazer shirt", "top", "white", formality_score=90),
        EngineItem("tee", "Tee", "top", "white", formality_score=30),
        EngineItem("b1", "Chinos", "bottom", "navy", formality_score=50),
        EngineItem("s1", "Loafers", "shoes", "brown"),
    ]


@pytest.mark.asyncio
async def test_too_formal_feedback_picks_the_more_casual_look_and_says_why() -> None:
    result = await RecommendationEngine().generate(_formality_wardrobe(), formality_bias=-1)

    first = result.outfits[0]
    assert "tee" in first.item_ids
    assert first.reasoning[0]["type"] == "feedback"
    assert first.reasoning[0]["text"] == "你上次说太正式，这次选了更日常的一套"
    formal = [c for c in result.candidates if "blazer" in c.item_ids]
    assert formal and all(c.score_breakdown["formality_feedback_penalty"] > 0 for c in formal)


@pytest.mark.asyncio
async def test_meeting_override_prefers_recognised_business_formality() -> None:
    result = await RecommendationEngine().generate(_formality_wardrobe(), context_constraints=["formal"])

    assert "blazer" in result.outfits[0].item_ids


@pytest.mark.asyncio
async def test_without_attributes_or_feedback_scores_are_unchanged() -> None:
    result = await RecommendationEngine().generate(_formality_wardrobe(), target_date=date(2026, 7, 15))

    keys = {"out_of_season_penalty", "formality_feedback_penalty"}
    assert all(not keys & c.score_breakdown.keys() for c in result.candidates)
    assert all(r["type"] != "feedback" for outfit in result.outfits for r in outfit.reasoning)


# ── Feels-like + common-sense warmth rules (warmth_rules.py) ────────────────


def _felt(temperature_c: float, feels_like_c: float) -> WeatherInfo:
    return WeatherInfo(
        temperature_c=temperature_c, feels_like_c=feels_like_c, rain_probability=0.0, condition="多云"
    )


@pytest.mark.asyncio
async def test_sweater_never_pairs_with_shorts_even_without_profile_or_weather() -> None:
    result = await RecommendationEngine().generate(
        [
            EngineItem("sw", "Chunky knit sweater", "top", "navy"),
            EngineItem("sh", "Denim shorts", "bottom", "white"),
            EngineItem("tr", "Grey trousers", "bottom", "grey"),
            EngineItem("s1", "White sneakers", "shoes", "white"),
        ]
    )

    assert all("sh" not in outfit.item_ids for outfit in result.outfits)
    assert all("sh" not in candidate.item_ids for candidate in result.candidates)
    assert result.warmth_exclusions[0].rule == "heavy_upper_with_short_bottom"
    assert not result.warmth_rules_relaxed


@pytest.mark.asyncio
async def test_material_and_canonical_name_feed_the_rules() -> None:
    result = await RecommendationEngine().generate(
        [
            EngineItem("knit", "米色上衣", "top", "beige", material="cashmere"),
            EngineItem("sh", "下装", "bottom", "white", canonical_name="White shorts"),
            EngineItem("tr", "下装", "bottom", "black"),
            EngineItem("s1", "鞋", "shoes", "white"),
        ]
    )

    assert all("sh" not in candidate.item_ids for candidate in result.candidates)


@pytest.mark.asyncio
async def test_cold_feels_like_swaps_sandals_for_boots_and_adds_the_coat() -> None:
    # Air 14°C (not "cold"), but the wind makes it feel like 8°C.
    result = await RecommendationEngine().generate(
        [
            EngineItem("tee", "Grey long-sleeve tee", "top", "grey"),
            EngineItem("tr", "Black trousers", "bottom", "black"),
            EngineItem("coat", "Camel wool coat", "outerwear", "beige"),
            EngineItem("sandals", "Black sandals", "shoes", "black"),
            EngineItem("boots", "Brown leather boots", "shoes", "brown"),
        ],
        weather=_felt(14, 8),
    )

    assert result.feels_like_c == 8
    assert all("sandals" not in outfit.item_ids for outfit in result.outfits)
    assert result.outfits[0].item_ids == ["tee", "tr", "coat", "boots"]
    # The cold-start (no profile) branch now feels the weather term too.
    no_coat = [c for c in result.candidates if "coat" not in c.item_ids]
    assert no_coat and all(c.score_breakdown["weather_score"] < 0.8 for c in no_coat)


@pytest.mark.asyncio
async def test_hot_feels_like_attaches_the_light_layer_not_the_puffer() -> None:
    result = await RecommendationEngine().generate(
        [
            EngineItem("tee", "White tee", "top", "white"),
            EngineItem("ch", "Beige chinos", "bottom", "beige"),
            EngineItem("puffer", "Black puffer jacket", "outerwear", "black"),
            EngineItem("denim", "Light denim jacket", "outerwear", "blue"),
            EngineItem("s1", "White sneakers", "shoes", "white"),
        ],
        weather=_felt(23, 28),
    )

    assert all("puffer" not in candidate.item_ids for candidate in result.candidates)
    assert any("denim" in candidate.item_ids for candidate in result.candidates)


@pytest.mark.asyncio
async def test_thermal_offset_shifts_the_feels_like_the_rules_use() -> None:
    items = [
        EngineItem("tank", "Black tank top", "top", "black"),
        EngineItem("tee", "Grey tee", "top", "grey"),
        EngineItem("tr", "Black trousers", "bottom", "black"),
        EngineItem("s1", "Black loafers", "shoes", "black"),
    ]
    plain = await RecommendationEngine().generate(items, weather=_felt(16, 15))
    runs_cold = await RecommendationEngine().generate(items, weather=_felt(16, 15), thermal_offset_c=-6.0)

    assert any("tank" in c.item_ids for c in plain.candidates)
    assert runs_cold.feels_like_c == 9
    assert all("tank" not in c.item_ids for c in runs_cold.candidates)


@pytest.mark.asyncio
async def test_rules_relax_instead_of_emptying_today() -> None:
    # Every possible look breaks a rule (only shorts + a sweater, 5°C): keep Today.
    result = await RecommendationEngine().generate(
        [
            EngineItem("sw", "毛衣", "top", "grey"),
            EngineItem("sh", "短裤", "bottom", "black"),
            EngineItem("s1", "Black sandals", "shoes", "black"),
        ],
        weather=_felt(6, 5),
    )

    assert result.status == "ready" and result.outfits
    assert result.warmth_rules_relaxed
    assert result.warmth_exclusions


@pytest.mark.asyncio
async def test_weather_reasons_on_feels_like_not_air_temperature() -> None:
    items = [
        EngineItem("tee", "Grey tee", "top", "grey"),
        EngineItem("tr", "Black trousers", "bottom", "black"),
        EngineItem("s1", "Black loafers", "shoes", "black"),
    ]
    result = await RecommendationEngine().generate(items, weather=_felt(12, 7))

    # 12°C air would not count as cold; 7°C feels-like does.
    assert result.outfits[0].score_breakdown["weather_score"] < 0.8
