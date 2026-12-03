"""Check complete engine outputs and time selection on a pre-scored pool."""

import argparse
import asyncio
import importlib.util
import platform
import statistics
import sys
from copy import deepcopy
from dataclasses import asdict, replace
from pathlib import Path
from time import perf_counter
from types import ModuleType
from typing import Any
from unittest import TestCase
from unittest.mock import AsyncMock

from app.application.ports.weather import WeatherInfo
from app.application.recommendations import engine as current
from evals.recommendations import runner


def load_baseline(path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location("baseline_ranking_engine", path)
    if spec is None or spec.loader is None:
        raise ValueError(f"Cannot load baseline engine at {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


async def check_generation(
    baseline: ModuleType, name: str, items: list[current.EngineItem], **options: Any,
) -> int:
    # Use each revision's own input dataclasses and computed item properties.
    results = []
    for module in (baseline, current):
        wardrobe = [module.EngineItem(**asdict(item)) for item in items]
        result = await module.RecommendationEngine().generate(wardrobe, **deepcopy(options))
        results.append(asdict(result))
    TestCase().assertDictEqual(results[0], results[1], msg=f"Full generation differs for {name}")
    count = len(results[0]["candidates"])
    print(f"| {name} | {count} |")
    return count


async def compare_generation(baseline: ModuleType) -> None:
    print("## Full generation equivalence")
    print()
    print("Checks complete EngineResult values, including every ordered candidate, score, breakdown and reason.")
    print()
    print("| Scenario | Candidates |")
    print("| --- | ---: |")
    corpus = runner.load_corpus(runner.DEFAULT_CORPUS_PATH)
    clock = runner.FixedClock(corpus.fixed_clock)
    counts = []
    for scenario in corpus.scenarios:
        repo = runner.InMemoryScenarioRepository(scenario)
        learned = scenario.learned_signals
        counts.append(await check_generation(
            baseline, scenario.id, repo.wearable_items(), target_date=scenario.request.target_date,
            style_profile=learned.style_profile, fit_profile=learned.fit_profile,
            weather=await runner._resolve_weather(scenario, runner.FakeWeatherAdapter(scenario), clock),
            indoor_climate=runner._derive_indoor_climate(repo, clock),
            context_constraints=scenario.request.active_constraints, disliked_colors=set(learned.disliked_colors),
            recent_worn_main_item_ids=repo.recent_main_item_ids(),
            recent_worn_outfit_item_ids=repo.recent_outfit_item_ids(),
            avoid_exact_repeats=learned.avoid_exact_repeats,
            suppressed_outfit_item_ids=[set(ids) for ids in learned.suppressed_outfits],
            relationship_edges=[current.RelationshipEdge(**edge.model_dump()) for edge in learned.relationship_edges],
        ))

    # Item IDs can coincide across recognition rows. Keep this no-shoes case
    # outside the curated corpus, whose schema enforces unique wardrobe IDs.
    wardrobe = [
        current.EngineItem("x", "Shirt", "top", "white", formality_score=20, season_tags=("winter",)),
        current.EngineItem("b", "Trousers", "bottom", "black", formality_score=30),
        current.EngineItem("x", "Jacket", "outerwear", "red", formality_score=90),
        current.EngineItem("d", "Dress", "dress", "blue", formality_score=70),
    ]
    options = dict(
        target_date=clock.now.date(), weather=WeatherInfo(17, 17, 0.7, "rain"),
        thermal_offset_c=3.0, formality_bias=1, recent_worn_main_item_ids={"x"},
        recent_worn_outfit_item_ids=[{"x", "b"}], avoid_exact_repeats=True,
        context_constraints=["comfort", "formal"], disliked_colors={"red"},
        relationship_edges=[current.RelationshipEdge("x", "b", "pairs_well", 0.7, 0.85),
                            current.RelationshipEdge("d", "x", "avoid_pairing", 0.6, 0.95)],
        suppressed_outfit_item_ids=[{"x", "b"}],
    )
    for name, items, profile in (
        ("cold-start-feedback", wardrobe, {}),
        ("fit-only-feedback", [replace(item, fit_status="tight") for item in wardrobe], {}),
        ("style-profile-feedback", wardrobe, {"color_weights": {"red": 0.12525, "white": 0.81235}}),
    ):
        counts.append(await check_generation(baseline, name, items, style_profile=profile, **options))
    print(f"\nMatched {len(counts)} cases and {sum(counts)} ordered candidates.\n")


async def compare(baseline: ModuleType, n: int, samples: int) -> None:
    # All inputs are built outside the measured region. Both revisions see the same
    # 100 x 100 core pairs, repeated in each of the three slots, including score ties.
    wardrobe = [current.EngineItem(f"t{i}", "top", "top", "black") for i in range(n)]
    wardrobe += [current.EngineItem(f"b{i}", "bottom", "bottom", "black") for i in range(n)]
    wardrobe += [current.EngineItem("s", "shoes", "shoes", "black")]
    pool = [current.EngineOutfit(slot, slot, "reason", [f"t{i}", f"b{j}", "s"], 1.0, {})
            for i in range(100) for j in range(100) for slot in ("safe", "fast", "stylish")]
    engines = [module.RecommendationEngine() for module in (baseline, current)]
    for engine in engines:
        engine._build_candidates = AsyncMock(return_value=(pool, [], False))

    measurements: list[list[float]] = [[], []]
    reference = None
    matched = True
    for pair in range(samples + 1):
        for side in ((0, 1) if pair % 2 == 0 else (1, 0)):
            start = perf_counter()
            result = await engines[side].generate(wardrobe)
            elapsed = 1000 * (perf_counter() - start)
            if pair:
                measurements[side].append(elapsed)
            # Check returned candidates (including order) and all selected fields outside the timer.
            selected = [asdict(outfit) for outfit in result.outfits]
            if reference is None:
                reference = selected
            matched = matched and result.candidates == pool and result.status == "ready" and selected == reference

    old, new = (statistics.median(group) for group in measurements)
    print(f"| {len(wardrobe)} | {len(pool)} | {samples} | {old:.2f} | {new:.2f} | {old / new:.2f}× | {matched} |")
    if not matched:
        raise AssertionError(f"Selection changed on the {len(wardrobe)}-item wardrobe")


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline_engine", type=Path)
    args = parser.parse_args()
    baseline = load_baseline(args.baseline_engine)
    await compare_generation(baseline)
    print("## Pre-scored selection elapsed time")
    print()
    print(f"Python {platform.python_version()}, paired on one runner, alternating order, one warm-up per revision.")
    print("Production generate() over a fixed candidate pool, including choice and reasons. "
          "Excludes candidate construction, scoring, persistence, network and HTTP.")
    print("Each pool combines the first 100 tops and 100 bottoms with one pair of shoes in three slots.")
    print()
    print("| Wardrobe | Candidates | Samples / revision | Base median ms | Head median ms | Ratio | Output match |")
    print("| ---: | ---: | ---: | ---: | ---: | ---: | :---: |")
    for n in (100, 500):
        await compare(baseline, n, samples=7)


if __name__ == "__main__":
    asyncio.run(main())
