"""Compare selection on a pre-scored pool using two production engine revisions."""

import argparse
import asyncio
import importlib.util
import platform
import statistics
import sys
from dataclasses import asdict
from pathlib import Path
from time import perf_counter
from types import ModuleType
from unittest.mock import AsyncMock

from app.application.recommendations import engine as current


def load_baseline(path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location("baseline_ranking_engine", path)
    if spec is None or spec.loader is None:
        raise ValueError(f"Cannot load baseline engine at {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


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
