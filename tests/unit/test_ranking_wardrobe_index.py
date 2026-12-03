from datetime import date
from unittest.mock import AsyncMock

import pytest

from app.application.recommendations.engine import EngineItem, EngineOutfit, RecommendationEngine, RelationshipEdge


def garment(item_id: str, category: str) -> EngineItem:
    return EngineItem(item_id, item_id, category, "black")


def candidate(slot: str, ids: list[str]) -> EngineOutfit:
    return EngineOutfit(slot, slot, "reason", ids, 1.0, {})


@pytest.mark.parametrize("candidate_count", [3, 240])
async def test_ranked_candidates_share_one_wardrobe_scan(
    monkeypatch: pytest.MonkeyPatch, candidate_count: int,
) -> None:
    wardrobe = [garment(f"top{i}", "top") for i in range(40)] + [garment("pants", "bottom"), garment("shoe", "shoes")]
    slots = ["safe", "fast", "stylish"]
    pool = [candidate(slots[i % 3], [f"top{i % 40}", "pants", "shoe"]) for i in range(candidate_count)]
    engine = RecommendationEngine()
    monkeypatch.setattr(engine, "_build_candidates", AsyncMock(return_value=(pool, [], False)))

    # Count full-wardrobe ID reads after scoring, independent of wall-clock time.
    id_reads = 0
    get_attribute = EngineItem.__getattribute__

    def count_reads(item: EngineItem, name: str) -> object:
        nonlocal id_reads
        if name == "item_id":
            id_reads += 1
        return get_attribute(item, name)

    monkeypatch.setattr(EngineItem, "__getattribute__", count_reads)
    result = await engine.generate(wardrobe, target_date=date(2026, 6, 1))
    assert result.candidates == pool
    assert [outfit.outfit_type for outfit in result.outfits] == slots
    assert [outfit.item_ids[0] for outfit in result.outfits] == ["top0", "top1", "top2"]
    assert id_reads <= len(wardrobe)


def legacy_main(ids: list[str], source: list[EngineItem] | dict[str, EngineItem]) -> str | None:
    by_id = {item.item_id: item for item in (source.values() if isinstance(source, dict) else source)}
    return next((key for key in ids if by_id[key].category in {"top", "dress"}), ids[0] if ids else None)


def legacy_core(ids: list[str], source: list[EngineItem] | dict[str, EngineItem]) -> tuple[str, ...]:
    by_id = {item.item_id: item for item in (source.values() if isinstance(source, dict) else source)}
    return tuple(sorted(key for key in ids if by_id[key].category in {"top", "dress", "bottom"}))


@pytest.mark.parametrize("avoid_repeats", [False, True])
@pytest.mark.parametrize("reverse", [False, True])
async def test_full_results_match_rebuilding_lookup_with_duplicates_ties_and_repeat_fallback(
    monkeypatch: pytest.MonkeyPatch, avoid_repeats: bool, reverse: bool,
) -> None:
    wardrobe = [garment("t", "top"), garment("b0", "bottom"), garment("b1", "bottom"), garment("s", "shoes"),
                garment("duplicate", "top"), garment("duplicate", "outerwear"), garment("d", "dress")]
    if reverse:
        wardrobe.reverse()
    reference = RecommendationEngine()
    monkeypatch.setattr(reference, "_main_item", legacy_main)
    monkeypatch.setattr(reference, "_core_key", legacy_core)
    current = RecommendationEngine()
    baseline = await reference.generate(wardrobe)
    recent = [set(outfit.item_ids) for outfit in baseline.candidates]
    options = dict(target_date=date(2026, 6, 1), recent_worn_main_item_ids={"duplicate"},
                   avoid_exact_repeats=avoid_repeats, recent_worn_outfit_item_ids=recent,
                   relationship_edges=[RelationshipEdge("b1", "t", "pairs_well", 0.9, 1.0)])
    expected = await reference.generate(wardrobe, **options)
    assert expected.candidates and len(expected.outfits) == 3
    assert await current.generate(wardrobe, **options) == expected


@pytest.mark.parametrize("last_category, expected", [("bottom", "other"), ("top", "t")])
async def test_last_record_for_a_duplicate_id_decides_which_main_slot_is_already_taken(
    monkeypatch: pytest.MonkeyPatch, last_category: str, expected: str,
) -> None:
    first_category = "top" if last_category == "bottom" else "bottom"
    wardrobe = [garment("x", first_category), garment("x", last_category), garment("t", "top"),
                garment("other", "top"), garment("s", "shoes")]
    pool = [candidate("safe", ["x", "t", "s"]), candidate("fast", ["t", "s"]), candidate("fast", ["other", "s"])]
    engine = RecommendationEngine()
    monkeypatch.setattr(engine, "_build_candidates", AsyncMock(return_value=(pool, [], False)))
    result = await engine.generate(wardrobe)
    assert [outfit.item_ids for outfit in result.outfits] == [["x", "t", "s"], [expected, "s"]]


async def test_scoring_uses_the_items_in_the_combo_when_other_garments_share_their_ids() -> None:
    wardrobe = [garment("x", "top"), garment("y", "bottom"), garment("s", "shoes"),
                garment("x", "outerwear"), garment("y", "dress")]
    result = await RecommendationEngine().generate(wardrobe, recent_worn_main_item_ids={"x"})
    scores = [entry.score_breakdown["freshness_score"] for entry in result.candidates
              if entry.item_ids == ["x", "y", "s"]]
    assert scores == [0.3, 0.3, 0.3]


@pytest.mark.parametrize("ids", [[], ["s"], ["missing"]])
async def test_empty_noncore_and_unknown_ids_keep_existing_lookup_behavior(
    monkeypatch: pytest.MonkeyPatch, ids: list[str],
) -> None:
    wardrobe = [garment("t", "top"), garment("b", "bottom"), garment("s", "shoes")]
    pool = [candidate("safe", ids)]
    engine = RecommendationEngine()
    monkeypatch.setattr(engine, "_build_candidates", AsyncMock(return_value=(pool, [], False)))
    if ids == ["missing"]:
        with pytest.raises(KeyError, match="missing"):
            await engine.generate(wardrobe)
    else:
        result = await engine.generate(wardrobe)
        assert result.outfits[0].item_ids == ids and result.candidates == pool
