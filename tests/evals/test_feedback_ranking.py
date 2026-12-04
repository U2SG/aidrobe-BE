"""Feedback-changes-ranking scenario for the recommendation engine (BE#67).

The eval harness validates baked outputs; this drives the ENGINE directly to
prove a derived feedback signal (dismissed/disliked outfit suppression) actually
changes ranking — criterion: "evals include at least one scenario where feedback
changes ranking". No DB.
"""

from __future__ import annotations

from app.application.recommendations.context_override import COMFORT, FORMAL
from app.application.recommendations.engine import EngineItem, FormalSwapPenalty, RecommendationEngine


def _items() -> list[EngineItem]:
    # Two tops + two bottoms + a shoe → several SAFE combos, so suppressing the
    # top-ranked look leaves real alternatives for the slot.
    return [
        EngineItem("t1", "Top one", "top", "white"),
        EngineItem("t2", "Top two", "top", "navy"),
        EngineItem("b1", "Bottom one", "bottom", "black"),
        EngineItem("b2", "Bottom two", "bottom", "beige"),
        EngineItem("s1", "Shoe one", "shoes", "brown"),
    ]


async def test_suppressing_a_disliked_look_changes_ranking() -> None:
    engine = RecommendationEngine()
    items = _items()

    baseline = await engine.generate(items)
    assert baseline.outfits
    top = baseline.outfits[0]
    disliked_signature = set(top.item_ids)

    suppressed = await engine.generate(items, suppressed_outfit_item_ids=[disliked_signature])
    assert suppressed.outfits

    chosen_signatures = [set(o.item_ids) for o in suppressed.outfits]
    # The disliked look is down-ranked: either displaced from the selection, or —
    # if it is the only option for its slot — it carries the suppression penalty
    # and a strictly lower score than before.
    if disliked_signature in chosen_signatures:
        penalized = next(o for o in suppressed.outfits if set(o.item_ids) == disliked_signature)
        assert penalized.score_breakdown.get("feedback_suppression_penalty")
        assert penalized.score_total < top.score_total
    else:
        # Replaced by a different look for that slot — ranking changed.
        assert disliked_signature not in chosen_signatures


async def test_no_suppression_signal_leaves_ranking_unchanged() -> None:
    engine = RecommendationEngine()
    items = _items()
    a = await engine.generate(items)
    b = await engine.generate(items, suppressed_outfit_item_ids=[])
    assert [o.item_ids for o in a.outfits] == [o.item_ids for o in b.outfits]


async def test_worn_swap_changes_only_the_formal_pick() -> None:
    engine = RecommendationEngine()
    items = [
        EngineItem("a", "Top A", "top", "white", formality_score=70),
        EngineItem("b", "Top B", "top", "white", formality_score=70),
        EngineItem("pants", "Pants", "bottom", "black", formality_score=70),
        EngineItem("shoes", "Shoes", "shoes", "black", formality_score=70),
    ]
    evidence = [FormalSwapPenalty("a", ("event-1", "event-2"))]
    baseline = await engine.generate(
        items, context_constraints=[FORMAL], recent_worn_main_item_ids={"b"},
        recent_worn_outfit_item_ids=[{"b", "pants", "shoes"}],
    )
    learned = await engine.generate(
        items, context_constraints=[FORMAL], recent_worn_main_item_ids={"b"},
        recent_worn_outfit_item_ids=[{"b", "pants", "shoes"}], formal_swap_penalties=evidence,
    )
    assert baseline.outfits[0].item_ids[0] == "a"
    assert learned.outfits[0].item_ids[0] == "b"
    assert learned.outfits[0].reasoning[0]["type"] == "feedback"
    assert not any(reason["type"] == "feedback" for outfit in learned.outfits[1:] for reason in outfit.reasoning)
    assert {
        candidate.score_breakdown["formal_swap_penalty"]
        for candidate in learned.candidates if "a" in candidate.item_ids
    } == {0.5}

    for constraints in ([], [COMFORT]):
        control = await engine.generate(items, context_constraints=constraints)
        assert await engine.generate(
            items, context_constraints=constraints, formal_swap_penalties=evidence,
        ) == control

    already_preferred = await engine.generate(
        items, context_constraints=[FORMAL], recent_worn_main_item_ids={"a"}, formal_swap_penalties=evidence,
    )
    assert already_preferred.outfits[0].item_ids[0] == "b"
    only_top = await engine.generate(
        [item for item in items if item.item_id != "b"],
        context_constraints=[FORMAL], formal_swap_penalties=evidence,
    )
    assert only_top.outfits[0].item_ids[0] == "a"
    for result in (already_preferred, only_top):
        assert not any(reason["type"] == "feedback" for outfit in result.outfits for reason in outfit.reasoning)
