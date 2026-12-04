"""Whole-trip capacity and feasibility for explicitly limited luggage."""

from collections.abc import Awaitable, Callable, Iterator, Sequence
from dataclasses import dataclass, replace
from itertools import product

from app.application.recommendations.engine import (
    BUSINESS_FORMALITY,
    CASUAL_FORMALITY,
    NO_LONGER_FITS,
    EngineItem,
    EngineOutfit,
    EngineResult,
)
from app.application.recommendations.feasibility import missing_first_outfit_slots
from app.application.recommendations.warmth_rules import combo_warmth_violation, item_warmth_violation


@dataclass(frozen=True)
class TripDay:
    number: int
    formal: bool
    feels_like: float | None


@dataclass(frozen=True)
class CapsuleGap:
    day: int
    category: str
    required: int | None = None
    weather_related: bool = False
    saved_design: bool = False


type Pick = tuple[list[str], bool]  # ordered garment IDs and evidence for the requested occasion
type RankDay = Callable[[int, list[EngineItem], list[set[str]]], Awaitable[EngineResult]]


def _formality(look: Sequence[EngineItem]) -> int:
    scores = [item.formality_score for item in look if item.formality_score is not None]
    if not scores:
        return 0
    if max(scores) <= CASUAL_FORMALITY:
        return -1
    return int(sum(scores) / len(scores) >= BUSINESS_FORMALITY)


def _suits(look: Sequence[EngineItem], day: TripDay) -> bool:
    return (not day.formal or _formality(look) >= 0) and (
        combo_warmth_violation([item.warmth_traits for item in look], day.feels_like) is None
    )


def _roles(look: Sequence[EngineItem]) -> list[str]:
    return missing_first_outfit_slots(item.category for item in look)


async def _ranked_pick(
    day: TripDay, items: list[EngineItem], by_id: dict[str, EngineItem], packed: set[str],
    limit: int, picks: dict[int, Pick], rank_day: RankDay,
) -> Pick | None:
    prior = [set(ids) for n, (ids, _) in picks.items() if n < day.number]
    result = await rank_day(day.number, items, prior)
    best_key: tuple[int, float, int] | None = None
    best: EngineOutfit | None = None
    for outfit in result.candidates or result.outfits:
        if outfit.outfit_type != "safe":
            continue
        bag_size = len(packed.union(outfit.item_ids))
        if bag_size > limit:
            continue
        look = [by_id[i] for i in outfit.item_ids]
        if _roles(look) or not _suits(look, day):
            continue
        key = (_formality(look) if day.formal else 0, outfit.score_total, -bag_size)
        if best_key is None or key > best_key:
            best, best_key = outfit, key
    if best is None:
        return None
    if day.formal:
        return best.item_ids, _formality([by_id[i] for i in best.item_ids]) == 1
    return best.item_ids, best.score_breakdown.get("context_bonus", 0) > 0


def _representative_looks(items: list[EngineItem], fixed: set[str]) -> Iterator[tuple[EngineItem, ...]]:
    # The feasibility rules only inspect slot, warmth traits, and whether each
    # known formality is casual. The highest score in each class preserves
    # formal looks too. Keep a separate representative for the user's fixed
    # items, which are free to reuse even if another item scores higher.
    groups: dict[tuple[str, frozenset[str], int, bool], EngineItem] = {}
    for item in sorted(items, key=lambda i: (-(i.formality_score or 0), i.item_id)):
        formal = item.formality_score
        formality_class = 0 if formal is None else (1 if formal > CASUAL_FORMALITY else -1)
        groups.setdefault((item.category, item.warmth_traits, formality_class, item.item_id in fixed), item)
    slots: dict[str, list[EngineItem]] = {}
    for item in groups.values():
        slots.setdefault(item.category, []).append(item)
    cores: list[tuple[EngineItem, ...]] = list(product(slots.get("top", []), slots.get("bottom", [])))
    cores.extend((dress,) for dress in slots.get("dress", []))
    for core, shoes in product(cores, slots.get("shoes", [])):
        yield (*core, shoes)
        for outer in slots.get("outerwear", []):
            yield (*core, outer, shoes)


@dataclass(frozen=True)
class _Option:
    ids: frozenset[str]
    order: tuple[str, ...]
    coverage: int


def _recover_coverage(
    options: list[_Option], fixed: set[str], limit: int, initial: set[str], formal: int, day_bits: int,
) -> set[str]:
    """Find a capsule serving the most dates, preferring client days on ties.

    One look can cover many dates. Branch only when adding a whole feasible
    look covers a new date; memoize equivalent bags regardless of insertion
    order. The search ends immediately once all individually reachable dates
    can be served together.
    """
    target = 0
    affordable: list[_Option] = []
    for option in options:
        if len(option.ids | fixed) <= limit:
            target |= option.coverage
            affordable.append(option)

    def coverage(bag: frozenset[str]) -> int:
        mask = 0
        for option in affordable:
            if option.ids <= bag:
                mask |= option.coverage
        return mask

    def priority(mask: int) -> tuple[int, int, int]:
        days = mask & ((1 << day_bits) - 1)
        return (days.bit_count(), (days & formal).bit_count(), (mask >> day_bits).bit_count())

    best = frozenset(initial)
    best_mask = coverage(best)
    visited: set[frozenset[str]] = set()

    def visit(bag: frozenset[str]) -> None:
        nonlocal best, best_mask
        if bag in visited or best_mask == target:
            return
        visited.add(bag)
        mask = coverage(bag)
        if priority(mask) > priority(best_mask):
            best, best_mask = bag, mask
        if mask == target:
            return
        additions = [o for o in affordable if o.coverage & ~mask and len(bag | o.ids) <= limit]
        reachable = mask
        for option in additions:
            reachable |= option.coverage
        if priority(reachable) <= priority(best_mask):
            return
        additions.sort(key=lambda o: (-(o.coverage & ~mask).bit_count(), len(o.ids - bag)))
        for option in additions:
            visit(bag | option.ids)
            if best_mask == target:
                break

    visit(frozenset(fixed))
    return set(best)


async def plan_capsule(
    days: list[TripDay], items: list[EngineItem], limit: int, saved: tuple[int, list[str]] | None,
    rank_day: RankDay,
) -> tuple[dict[int, Pick], list[CapsuleGap]]:
    items = [replace(i, recorded_warmth_traits=i.warmth_traits) for i in items if i.fit_status != NO_LONGER_FITS]
    by_id = {i.item_id: i for i in items}
    fixed: set[str] = set()
    picks: dict[int, Pick] = {}
    gaps: list[CapsuleGap] = []
    if saved is not None and 1 <= saved[0] <= len(days):
        number, ids = saved
        saved_day = days[number - 1]
        look = [by_id[i] for i in ids if i in by_id]
        missing = _roles(look)
        if len(look) != len(ids):
            gaps.append(CapsuleGap(number, "unavailable"))
        elif missing:
            gaps.extend(CapsuleGap(number, role) for role in missing)
        elif len(set(ids)) > limit:
            gaps.append(CapsuleGap(number, "capacity", len(set(ids)), saved_design=True))
        elif not _suits(look, saved_day):
            gaps.append(CapsuleGap(number, "formal" if saved_day.formal and _formality(look) < 0 else "weather"))
        else:
            fixed.update(ids)
            picks[number] = (ids, saved_day.formal and _formality(look) == 1)

    open_days = [day for day in days if saved is None or day.number != saved[0]]
    missing_roles = _roles(items)
    if missing_roles:
        gaps.extend(CapsuleGap(day.number, role) for day in open_days for role in missing_roles)
        return picks, gaps
    packed = fixed.copy()
    minimum_size = 2 if any(i.category == "dress" for i in items) else 3
    ranked_days = sorted(open_days, key=lambda d: not d.formal) if limit >= minimum_size else []
    for day in ranked_days:
        scope = items if len(packed) < limit else [i for i in items if i.item_id in packed]
        pick = await _ranked_pick(day, scope, by_id, packed, limit, picks, rank_day)
        if pick is None and packed and len(packed) < limit:
            pick = await _ranked_pick(day, [by_id[i] for i in sorted(packed)], by_id, packed, limit, picks, rank_day)
        if pick is not None:
            picks[day.number] = pick
            packed.update(pick[0])
    if all(
        d.number in picks and (not d.formal or picks[d.number][1])
        for d in open_days
    ):
        return picks, gaps

    # A high-scoring early look can consume slots needed by a later day. Search
    # complete, interchangeable core/layer/shoe combinations, including shoes
    # and layers that were not the engine's first choice on an unrestricted day.
    options: list[_Option] = []
    weather_safe: set[int] = set()
    # Low bits mark wearable days; upper bits mark explicitly formal client
    # outfits. A neutral outfit can cover a day when no formal option fits.
    day_bits = len(days) + 1

    def add_option(combo: Sequence[EngineItem]) -> None:
        mask = 0
        traits = [i.warmth_traits for i in combo]
        formality = _formality(combo)
        for day in open_days:
            if combo_warmth_violation(traits, day.feels_like) is None:
                weather_safe.add(day.number)
                if not day.formal or formality >= 0:
                    mask |= 1 << day.number
                    if day.formal and formality == 1:
                        mask |= 1 << (day_bits + day.number)
        if mask:
            order = tuple(i.item_id for i in combo)
            options.append(_Option(frozenset(order), order, mask))

    for combo in _representative_looks(items, fixed):
        add_option(combo)
    formal_mask = sum(1 << d.number for d in open_days if d.formal)
    # Original picks may contain non-representative IDs. Include their
    # witnesses so searching cannot drop a day the ranked plan already serves.
    for n, (ids, _) in picks.items():
        if saved is not None and n == saved[0]:
            continue
        add_option([by_id[i] for i in ids])
    bag = _recover_coverage(options, fixed, limit, packed, formal_mask, day_bits)
    capsule = [i for i in items if i.item_id in bag]
    result = {n: pick for n, pick in picks.items() if saved is not None and n == saved[0]}
    capacity_gaps: list[tuple[int, list[_Option]]] = []
    for day in open_days:
        for_day = [o for o in options if o.coverage & (1 << day.number)]
        formal_bit = 1 << (day_bits + day.number)
        available = [o for o in for_day if o.ids <= bag]
        witness = next((o for o in available if o.coverage & formal_bit), available[0] if available else None)
        if witness is not None:
            pick = await _ranked_pick(day, capsule, by_id, bag, limit, result, rank_day)
            if pick is None or (witness.coverage & formal_bit and not pick[1]):
                pick = (list(witness.order), bool(witness.coverage & formal_bit))
            result[day.number] = pick
        elif for_day:
            capacity_gaps.append((day.number, for_day))
        elif day.number in weather_safe:
            gaps.append(CapsuleGap(day.number, "formal"))
        else:
            roles = _roles([i for i in items if item_warmth_violation(i.warmth_traits, day.feels_like) is None])
            gaps.extend(CapsuleGap(day.number, role, weather_related=True) for role in roles or ["weather"])
    # Quote the cost of a concrete additional look with the pieces actually
    # shown on other days, after those dates have been ranked inside the bag.
    used = {item_id for ids, _ in result.values() for item_id in ids}
    for number, choices in capacity_gaps:
        gaps.append(CapsuleGap(number, "capacity", min(len(used | option.ids) for option in choices)))
    return result, gaps
