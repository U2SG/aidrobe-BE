from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import date
from itertools import combinations
from typing import Any

from app.application.llm_prompts.persona import stylist_persona
from app.application.ports.llm import LlmPort
from app.application.ports.weather import WeatherInfo
from app.application.recommendations.colors import color_score
from app.application.recommendations.context_override import (
    COMFORT,
    EXCLUDE_DRESS,
    FORMAL,
    LOW_KEY,
    PACKING_SCENE_PREFIX,
    REDUCE_WEATHER,
    REMOVABLE_LAYER,
)
from app.application.recommendations.feasibility import (
    OPTIONAL_SHOES_GUIDANCE,
    missing_outfit_guidance,
    missing_outfit_slots,
)
from app.application.recommendations.indoor_climate import IndoorClimateSignal
from app.application.recommendations.reasoning import build_reasoning
from app.application.recommendations.warmth_rules import (
    WarmthExclusion,
    combo_warmth_violation,
    feels_like_c,
    garment_warmth_traits,
    item_warmth_violation,
)
from app.application.safety.copy_guard import sanitize_generated_copy
from app.application.style.build_style_profile import aesthetic_score as compute_aesthetic_score
from app.common.enums import Category, OutfitType
from app.common.season import current_season, in_season
from app.infrastructure.llm.sanitizer import sanitize_llm_text
from app.infrastructure.persistence.models.wardrobe_relationship import (
    POSITIVE_RELATIONSHIP_TYPES,
    REJECTED_RELATIONSHIP_TYPES,
)

# BE#66 — short cap for any value that enters the reason-polish prompt. These are
# enum/derived strings today, but bounding them keeps the "no unbounded user text
# in a prompt" invariant if a free-text field is ever added to the combo.
_PROMPT_VALUE_MAX_LEN = 40


def _clip(value: str) -> str:
    return sanitize_llm_text(value, max_len=_PROMPT_VALUE_MAX_LEN)

LIGHT_SHOE_COLORS = {
    "white",
    "ivory",
    "cream",
    "beige",
    "light gray",
    "light grey",
    "silver",
    "pink",
    "yellow",
}
# BE#78 — non-neutral colors down-weighted under a "low key" (低调) override.
BRIGHT_COLORS = {
    "red", "orange", "yellow", "pink", "hot pink", "fuchsia", "magenta",
    "purple", "green", "lime", "cyan", "gold",
}
FIT_DOWNGRADE_STATUSES = {"tight", "needs_alteration"}
NO_LONGER_FITS = "no_longer_fits"
REPETITION_SIMILARITY_THRESHOLD = 0.6
REPETITION_PENALTY = 0.2
# BE#67 — feedback suppression: an outfit whose item-set closely matches one the
# user recently dismissed/disliked is down-ranked. Stronger than the repetition
# penalty (explicit negative feedback > "you wore this lately"), but a bounded
# soft penalty — never a hard exclude — so it stays reversible.
SUPPRESSION_SIMILARITY_THRESHOLD = REPETITION_SIMILARITY_THRESHOLD
SUPPRESSION_PENALTY = 0.5
# Thermal feedback (see feedback_learning.thermal_offset_c). Runs warm: an outer
# layer on a mild "feels like" day is what they complained about. Runs cold: no
# layer on a cold "feels like" day. Either loses to the same look adjusted.
# Garments tagged for other seasons (season_tags, untagged = fine).
OUT_OF_SEASON_PENALTY = 0.15
OUT_OF_SEASON_PENALTY_CAP = 0.3
# Formality on the 0..100 item scale (recognition stores 10/30/50/70/90).
BUSINESS_FORMALITY = 60.0
CASUAL_FORMALITY = 40.0
FORMAL_CONTEXT_BONUS = 0.10
FORMALITY_FEEDBACK_PENALTY = 0.3
# Weather term: neutral baseline score and its weight in every scoring branch.
WEATHER_BASE_SCORE = 0.8
WEATHER_WEIGHT = 0.15
MILD_FOR_WARM_RUNNER_C = 15.0
COLD_FEELS_LIKE_C = 10.0
THERMAL_FEEDBACK_PENALTY = 0.3
# BE#46 — per-item penalty applied when an item's color matches an explicit
# user-stated NEGATIVE color preference. Multiplied by how many items in the
# combo match, so an outfit built mostly of disliked colors is pushed well below
# alternatives without being hard-excluded (the user might still own only those).
DISLIKED_COLOR_PENALTY = 0.3
WARDROBE_GRAPH_PAIR_BOOST = 0.18
WARDROBE_GRAPH_REJECTION_PENALTY = 0.8

_TYPE_BOOSTS = {
    OutfitType.SAFE.value: 0.05,
    OutfitType.FAST.value: 0.03,
    OutfitType.STYLISH.value: 0.01,
}

_REASON_TEMPLATES: dict[str, str] = {
    OutfitType.SAFE.value: "经典颜色搭配，适合日常通勤",
    OutfitType.FAST.value: "你最近常穿的单品，省时间",
    OutfitType.STYLISH.value: "换个风格试试：{title}",
}

_TITLE_TEMPLATES: dict[str, str] = {
    OutfitType.SAFE.value: "最稳妥",
    OutfitType.FAST.value: "最省时间",
    OutfitType.STYLISH.value: "更有风格感",
}


@dataclass(frozen=True)
class EngineItem:
    item_id: str
    title: str
    category: str
    color_main: str
    location: str | None = None
    fit_status: str = "unknown"
    fit_intent: str | None = None
    # BE#78 — needed so an "exclude dresses/skirts" override can also drop skirts,
    # which are stored as bottom items with sub_category == "skirt".
    sub_category: str | None = None
    # Recognised attributes (None / () = unknown, never penalised).
    formality_score: int | None = None
    season_tags: tuple[str, ...] = ()
    # Warmth rules read garment type from the names + material (None = unknown).
    canonical_name: str | None = None
    material: str | None = None
    # Traits recorded in a decision trace; trace replay uses them instead of re-deriving
    # (the trace keeps derived labels, not titles or materials).
    recorded_warmth_traits: frozenset[str] | None = None
    # Explicit, normalized garment tags for an itinerary, never inferred user preferences.
    packing_occasions: frozenset[str] = frozenset()

    @property
    def warmth_traits(self) -> frozenset[str]:
        if self.recorded_warmth_traits is not None:
            return self.recorded_warmth_traits
        return garment_warmth_traits(
            category=self.category,
            names=(self.canonical_name, self.title),
            sub_category=self.sub_category,
            material=self.material,
            season_tags=self.season_tags,
        )


@dataclass(frozen=True)
class RelationshipEdge:
    source_item_id: str
    target_item_id: str
    relationship_type: str
    score: float
    confidence: float


@dataclass(frozen=True)
class FormalSwapPenalty:
    item_id: str
    event_ids: tuple[str, ...]
    # Matches the existing suppression term and can offset the freshness and
    # repetition advantage of an otherwise comparable, recently unworn top.
    penalty: float = 0.5


@dataclass(frozen=True)
class EngineOutfit:
    outfit_type: str
    title: str
    reason_text: str
    item_ids: list[str]
    score_total: float
    score_breakdown: dict[str, float]
    # BE#38/#85 — grounded {type, text, source, referenced_item_ids, confidence}
    # reasons; populated for the selected outfits.
    reasoning: list[dict[str, Any]] = field(default_factory=list)
    llm_boundary_used: bool = False


@dataclass(frozen=True)
class EngineResult:
    status: str
    outfits: list[EngineOutfit]
    guidance_text: str | None = None
    candidates: list[EngineOutfit] = field(default_factory=list)
    llm_boundary_used: bool = False
    # Warmth rules (warmth_rules.py): the feels-like they were judged at, the
    # combos they hard-excluded, and whether they were relaxed because nothing
    # would have survived them.
    feels_like_c: float | None = None
    warmth_exclusions: list[WarmthExclusion] = field(default_factory=list)
    warmth_rules_relaxed: bool = False


class RecommendationEngine:
    def __init__(self, llm: LlmPort | None = None) -> None:
        self.llm = llm

    async def generate(
        self,
        items: list[EngineItem],
        recent_worn_main_item_ids: set[str] | None = None,
        target_date: date | None = None,
        style_profile: dict[str, Any] | None = None,
        weather: WeatherInfo | None = None,
        recent_worn_outfit_item_ids: list[set[str]] | None = None,
        fit_profile: dict[str, Any] | None = None,
        avoid_exact_repeats: bool = False,
        disliked_colors: set[str] | None = None,
        relationship_edges: list[RelationshipEdge] | None = None,
        suppressed_outfit_item_ids: list[set[str]] | None = None,
        indoor_climate: IndoorClimateSignal | None = None,
        context_constraints: list[str] | None = None,
        thermal_offset_c: float = 0.0,
        formality_bias: int = 0,
        formal_swap_penalties: Sequence[FormalSwapPenalty] = (),
    ) -> EngineResult:
        recent_worn_main_item_ids = recent_worn_main_item_ids or set()
        context_constraints = context_constraints or []
        recent_worn_outfit_item_ids = recent_worn_outfit_item_ids or []
        disliked_colors = disliked_colors or set()
        wearable = [item for item in items if item.fit_status != NO_LONGER_FITS]
        allow_dress = EXCLUDE_DRESS not in context_constraints
        if not allow_dress:
            wearable = [
                item for item in wearable if item.category != Category.DRESS.value and item.sub_category != "skirt"
            ]
        categories = {item.category for item in wearable}
        missing = missing_outfit_slots(categories, allow_dress=allow_dress)
        dress_feels_like_c = feels_like_c(weather, thermal_offset_c)
        if missing:
            return EngineResult(
                status="insufficient_items",
                outfits=[],
                guidance_text=missing_outfit_guidance(missing),
                feels_like_c=dress_feels_like_c,
            )

        candidates, warmth_exclusions, warmth_relaxed = await self._build_candidates(
            wearable,
            recent_worn_main_item_ids,
            style_profile or {},
            weather,
            recent_worn_outfit_item_ids,
            fit_profile or {},
            disliked_colors,
            indoor_climate,
            context_constraints,
            thermal_offset_c,
            current_season(target_date) if target_date is not None else None,
            formality_bias,
        )
        candidates = self._apply_relationship_ranking(
            candidates,
            relationship_edges or [],
        )
        candidates = self._apply_suppression(
            candidates,
            suppressed_outfit_item_ids or [],
        )

        item_by_id = {item.item_id: item for item in wearable}
        unadjusted = candidates
        penalties = {
            entry.item_id: entry.penalty
            for entry in formal_swap_penalties
            if FORMAL in context_constraints
            and entry.item_id in item_by_id and item_by_id[entry.item_id].category == Category.TOP.value
        }
        if penalties:
            candidates = self._apply_formal_swap_penalties(candidates, penalties)

        selected = self._select_candidates(candidates, item_by_id, recent_worn_outfit_item_ids, avoid_exact_repeats)
        formal_swap_changed_pick = False
        if selected and candidates is not unadjusted:
            baseline = self._select_candidates(
                unadjusted, item_by_id, recent_worn_outfit_item_ids, avoid_exact_repeats,
            )
            formal_swap_changed_pick = any(
                item_id in penalties and item_id not in selected[0].item_ids
                for item_id in baseline[0].item_ids
            )

        # BE#38 — attach grounded reasoning to the chosen outfits only (cheap:
        # ≤3, not per-candidate). Grounded in the same signals scoring used.
        preferred_colors = set((style_profile or {}).get("color_weights", {}))
        selected = [
            replace(
                outfit,
                reasoning=build_reasoning(
                    categories=[item_by_id[i].category for i in outfit.item_ids if i in item_by_id],
                    colors=[item_by_id[i].color_main for i in outfit.item_ids if i in item_by_id],
                    fit_statuses=[
                        item_by_id[i].fit_status for i in outfit.item_ids if i in item_by_id
                    ],
                    is_fresh=self._main_item(outfit.item_ids, item_by_id)
                    not in recent_worn_main_item_ids,
                    weather=weather,
                    preferred_colors=preferred_colors,
                    # BE#85 — pass item ids (parallel to categories/colors/fit_statuses)
                    # and the freshness-relevant main item so provenance can attach
                    # specific UUIDs to each reason entry.
                    item_ids=[i for i in outfit.item_ids if i in item_by_id],
                    main_item_id=self._main_item(outfit.item_ids, item_by_id),
                    indoor_climate=indoor_climate.tendency if indoor_climate else None,
                    thermal_offset_c=thermal_offset_c,
                    formality_bias=formality_bias,
                    formal_swap_changed_pick=rank == 0 and formal_swap_changed_pick,
                    formality_mean=_mean_formality(
                        [item_by_id[i] for i in outfit.item_ids if i in item_by_id]
                    ),
                ),
            )
            for rank, outfit in enumerate(selected)
        ]
        # The LLM only rewrites the reason of outfits the user will actually see
        # (≤3). Polishing every scored candidate made one generation cost
        # hundreds of serial calls on a mid-sized wardrobe.
        selected = [
            await self._polish_reason(outfit, item_by_id, weather, recent_worn_main_item_ids)
            for outfit in selected
        ]

        return EngineResult(
            status="ready",
            outfits=selected,
            guidance_text=OPTIONAL_SHOES_GUIDANCE if Category.SHOES.value not in categories else None,
            candidates=candidates,
            llm_boundary_used=any(outfit.llm_boundary_used for outfit in selected),
            feels_like_c=dress_feels_like_c,
            warmth_exclusions=warmth_exclusions,
            warmth_rules_relaxed=warmth_relaxed,
        )

    def _select_candidates(
        self,
        candidates: list[EngineOutfit],
        item_by_id: dict[str, EngineItem],
        recent_worn_outfit_item_ids: list[set[str]],
        avoid_exact_repeats: bool,
    ) -> list[EngineOutfit]:
        # Fill one outfit per type (safe / fast / stylish) via a de-dup *ladder*,
        # not a hard distinct-main-item rule. The old rule reserved each top for a
        # single variant, so a small wardrobe (or one dominant top) silently
        # collapsed to a single outfit. Level 1 still prefers a distinct main item
        # (most varied); level 2 fills the leftover slots allowing the same top in
        # a *different core pairing* (same shirt, different trousers). We stop at
        # the core combo — two variants never differ by shoes/accessory alone.
        ordered_types = [OutfitType.SAFE.value, OutfitType.FAST.value, OutfitType.STYLISH.value]
        chosen: dict[str, EngineOutfit] = {}
        used_main: set[str] = set()
        used_core: set[tuple[str, ...]] = set()
        # BE#39 — hard-exclude outfits whose EXACT item-set repeats one seen in the
        # recent window. The caller merges worn + recently-recommended sets into
        # `recent_worn_outfit_item_ids`, so "the exact same look again" is blocked
        # (the soft Jaccard penalty still down-ranks merely-similar outfits). Gated
        # by `avoid_exact_repeats` so flag-off behavior is unchanged.
        recent_sets = {frozenset(s) for s in recent_worn_outfit_item_ids}

        def _fill(
            key_fn: Callable[[EngineOutfit], Any],
            blocked: set[Any],
            *,
            exclude_recent: bool,
        ) -> None:
            for outfit_type in ordered_types:
                if outfit_type in chosen:
                    continue
                pool = [
                    candidate
                    for candidate in candidates
                    if candidate.outfit_type == outfit_type
                    and key_fn(candidate) not in blocked
                    and not (exclude_recent and frozenset(candidate.item_ids) in recent_sets)
                ]
                if not pool:
                    continue
                best = max(pool, key=lambda candidate: candidate.score_total)
                chosen[outfit_type] = best
                main_item = self._main_item(best.item_ids, item_by_id)
                if main_item:
                    used_main.add(main_item)
                used_core.add(self._core_key(best.item_ids, item_by_id))

        _fill(
            lambda candidate: self._main_item(candidate.item_ids, item_by_id),
            used_main,
            exclude_recent=avoid_exact_repeats,
        )
        _fill(
            lambda candidate: self._core_key(candidate.item_ids, item_by_id),
            used_core,
            exclude_recent=avoid_exact_repeats,
        )
        if avoid_exact_repeats:
            # Small-wardrobe fallback: if excluding exact recent repeats left a
            # type unfilled, relax the exclusion so we still return outfits
            # rather than fewer than the wardrobe could otherwise support.
            _fill(
                lambda candidate: self._core_key(candidate.item_ids, item_by_id),
                used_core,
                exclude_recent=False,
            )

        selected = [chosen[outfit_type] for outfit_type in ordered_types if outfit_type in chosen]
        if not selected and candidates:
            selected.append(max(candidates, key=lambda candidate: candidate.score_total))
        return selected[:3]

    async def _build_candidates(
        self,
        items: list[EngineItem],
        recent_worn_main_item_ids: set[str],
        style_profile: dict[str, Any],
        weather: WeatherInfo | None,
        recent_worn_outfit_item_ids: list[set[str]],
        fit_profile: dict[str, Any],
        disliked_colors: set[str],
        indoor_climate: IndoorClimateSignal | None = None,
        context_constraints: list[str] | None = None,
        thermal_offset_c: float = 0.0,
        season: str | None = None,
        formality_bias: int = 0,
    ) -> tuple[list[EngineOutfit], list[WarmthExclusion], bool]:
        """Score every buildable combo. Returns (candidates, combos the warmth
        rules excluded, whether those rules were relaxed because they would have
        left nothing — Today must never go empty because of them)."""
        context_constraints = context_constraints or []
        dress_feels_like_c = feels_like_c(weather, thermal_offset_c)
        traits = {item.item_id: item.warmth_traits for item in items}
        tops = [item for item in items if item.category == Category.TOP.value]
        bottoms = [item for item in items if item.category == Category.BOTTOM.value]
        dresses = [item for item in items if item.category == Category.DRESS.value]
        outerwears = [item for item in items if item.category == Category.OUTERWEAR.value]
        shoes = [item for item in items if item.category == Category.SHOES.value]
        candidates: list[EngineOutfit] = []

        combos: list[list[EngineItem]] = []
        for top in tops:
            for bottom in bottoms:
                combos.append([top, bottom])
        for dress in dresses:
            combos.append([dress])

        packing_scene = _packing_scene(context_constraints)

        # Attach one layer and one pair of shoes. For trips, prefer the first
        # weather-safe scene match. For Today meetings, prefer higher formality.
        def _weather_ok_first(pool: list[EngineItem]) -> EngineItem:
            weather_safe = (
                item for item in pool
                if item_warmth_violation(traits[item.item_id], dress_feels_like_c) is None
            )
            if packing_scene is None and FORMAL in context_constraints:
                return max(
                    weather_safe,
                    key=lambda item: (item.formality_score is not None, item.formality_score or 0),
                    default=pool[0],
                )
            first_safe = None
            for item in weather_safe:
                if first_safe is None:
                    first_safe = item
                if (
                    packing_scene is None
                    or packing_scene in item.packing_occasions
                    or _matches_dress_code(packing_scene, item.formality_score)
                ):
                    return item
            return first_safe or pool[0]

        if outerwears:
            outer = _weather_ok_first(outerwears)
            combos = combos + [
                combo + [outer]
                for combo in combos
                if all(item.category != Category.OUTERWEAR.value for item in combo)
            ]

        if shoes:
            shoe = _weather_ok_first(shoes)
            combos = [combo + [shoe] for combo in combos]

        warmth_exclusions: list[WarmthExclusion] = []
        kept: list[list[EngineItem]] = []
        for combo in combos:
            rule = combo_warmth_violation([traits[item.item_id] for item in combo], dress_feels_like_c)
            if rule is None:
                kept.append(combo)
            else:
                warmth_exclusions.append(WarmthExclusion(tuple(item.item_id for item in combo), rule))
        warmth_relaxed = bool(combos) and not kept
        if not warmth_relaxed:
            combos = kept

        for combo in combos:
            candidates.extend(self._score_variants(
                combo, recent_worn_main_item_ids, style_profile, weather, recent_worn_outfit_item_ids,
                fit_profile, disliked_colors, indoor_climate, context_constraints,
                thermal_offset_c, season, formality_bias,
            ))
        return candidates, warmth_exclusions, warmth_relaxed

    def _score_variants(
        self,
        combo: list[EngineItem],
        recent_worn_main_item_ids: set[str],
        style_profile: dict[str, Any],
        weather: WeatherInfo | None,
        recent_worn_outfit_item_ids: list[set[str]],
        fit_profile: dict[str, Any],
        disliked_colors: set[str],
        indoor_climate: IndoorClimateSignal | None = None,
        context_constraints: list[str] | None = None,
        thermal_offset_c: float = 0.0,
        season: str | None = None,
        formality_bias: int = 0,
    ) -> list[EngineOutfit]:
        context_constraints = context_constraints or []
        colors = [item.color_main for item in combo]
        categories = [item.category for item in combo]
        utility_score = color_score(colors)
        item_ids = [item.item_id for item in combo]
        main_item_id = self._main_item(item_ids, {item.item_id: item for item in combo})
        freshness_score = 0.3 if main_item_id in recent_worn_main_item_ids else 1.0
        aesthetic_score = compute_aesthetic_score(colors, categories, style_profile)
        time_cost_score = self._time_cost_score(combo)
        weather_score = self._weather_score(combo, weather)
        # The profile branch weighs weather_score directly; the cold-start
        # branches only lacked aesthetic/time-cost signals, not weather, so they
        # take the same weather term as a deficit from the neutral 0.8 baseline
        # (identical ranking effect, unchanged totals when nothing is off).
        weather_deficit = (WEATHER_BASE_SCORE - weather_score) * WEATHER_WEIGHT if weather is not None else 0.0
        thermal_penalty = self._thermal_feedback_penalty(combo, weather, thermal_offset_c)
        season_penalty = self._out_of_season_penalty(combo, season)
        formality_penalty = self._formality_feedback_penalty(combo, formality_bias)
        fit_score = self._fit_score(combo, fit_profile)
        repetition_penalty = self._repetition_penalty(combo, recent_worn_outfit_item_ids)
        # BE#46 — explicit negative color preference: one penalty unit per item
        # whose color the user dislikes. Empty set (flag off) → 0.0, legacy.
        disliked_penalty = self._disliked_color_penalty(combo, disliked_colors)
        # BE#82 — indoor-climate nudge: prefer a removable outer layer when a
        # tendency was inferred. None (flag off) → 0.0, byte-identical to legacy.
        indoor_climate_bonus = self._indoor_climate_score(combo, indoor_climate)
        # BE#78 — session-scoped context-override nudges. Empty (flag off / no
        # override) → 0.0, byte-identical to legacy.
        context_bonus = self._context_constraint_score(
            combo, context_constraints, weather_score, time_cost_score
        )
        has_profile = bool(style_profile.get("color_weights") or style_profile.get("category_weights"))
        if has_profile:
            base_score = (
                utility_score * 0.25
                + time_cost_score * 0.20
                + aesthetic_score * 0.20
                + weather_score * WEATHER_WEIGHT
                + freshness_score * 0.10
                + fit_score * 0.10
            )
        elif fit_profile or any(item.fit_status != "unknown" for item in combo):
            base_score = utility_score * 0.50 + freshness_score * 0.30 + fit_score * 0.20
        else:
            base_score = utility_score * 0.6 + freshness_score * 0.4

        score_breakdown = {
            "utility_score": utility_score,
            "color_score": utility_score,
            "freshness_score": freshness_score,
            "aesthetic_score": aesthetic_score,
            "time_cost_score": time_cost_score,
            "weather_score": weather_score,
            "fit_score": fit_score,
            "repetition_penalty": repetition_penalty,
            "disliked_color_penalty": disliked_penalty,
        }
        # BE#82 — only surface the key when the feature is actually applied, so a
        # flag-off breakdown keeps its exact legacy shape.
        if indoor_climate is not None:
            score_breakdown["indoor_climate_bonus"] = indoor_climate_bonus
        # BE#78 — same rule: only surface when an override is actually applied.
        if context_constraints:
            score_breakdown["context_bonus"] = context_bonus
        if thermal_penalty:
            score_breakdown["thermal_feedback_penalty"] = thermal_penalty
        if season_penalty:
            score_breakdown["out_of_season_penalty"] = season_penalty
        if formality_penalty:
            score_breakdown["formality_feedback_penalty"] = formality_penalty
        variants = []
        for outfit_type, type_boost in _TYPE_BOOSTS.items():
            # The cold-start branches apply the boost before penalties. Keep this order through rounding.
            total = base_score if has_profile else base_score + type_boost - weather_deficit
            total = (
                total - repetition_penalty - disliked_penalty - thermal_penalty - season_penalty - formality_penalty
                + indoor_climate_bonus + context_bonus
            )
            variants.append(EngineOutfit(
                outfit_type=outfit_type,
                title=_TITLE_TEMPLATES[outfit_type],
                reason_text=_REASON_TEMPLATES[outfit_type].format(title=combo[0].title),
                item_ids=item_ids.copy(),
                score_total=round(max(0.0, total), 4),
                score_breakdown=score_breakdown.copy(),
            ))
        return variants

    async def _polish_reason(
        self,
        outfit: EngineOutfit,
        item_by_id: dict[str, EngineItem],
        weather: WeatherInfo | None,
        recent_worn_main_item_ids: set[str],
    ) -> EngineOutfit:
        """LLM-polish one selected outfit's reason; the template stays on failure."""
        if self.llm is None:
            return outfit
        combo = [item_by_id[item_id] for item_id in outfit.item_ids if item_id in item_by_id]
        if not combo:
            return outfit
        reason = outfit.reason_text
        try:
            prompt = self._build_reason_prompt(
                outfit.outfit_type,
                combo,
                [item.color_main for item in combo],
                [item.category for item in combo],
                weather=weather,
                is_fresh=self._main_item(outfit.item_ids, item_by_id) not in recent_worn_main_item_ids,
            )
            polished = await self.llm.polish_reason(prompt)
            if polished.strip():
                reason = sanitize_generated_copy(polished.strip(), fallback=reason)
        except Exception:
            # Fall through to template reason
            pass
        return replace(outfit, reason_text=reason, llm_boundary_used=True)

    def _build_reason_prompt(
        self,
        outfit_type: str,
        combo: list[EngineItem],
        colors: list[str],
        categories: list[str],
        *,
        weather: WeatherInfo | None = None,
        is_fresh: bool = False,
    ) -> str:
        # BE#66 — bound every value that reaches the prompt (closes the prior
        # sanitizer bypass on raw weather.condition / item fields) and lead with
        # the shared stylist persona so Today speaks the same voice as Ask.
        items_desc = "、".join(
            f"{_clip(item.category)}（{_clip(item.color_main)}）" for item in combo
        )
        type_labels = {
            OutfitType.SAFE.value: "稳妥通勤",
            OutfitType.FAST.value: "省时快捷",
            OutfitType.STYLISH.value: "风格尝试",
        }
        # BE#37 — ground the copy in real context (weather + wear recency) so it
        # reads as personalized for today, not a generic template. Only facts
        # that are actually true are added, so the model can't over-claim.
        context_lines = ""
        if weather is not None:
            context_lines += f"今日天气：{_clip(weather.condition)}，约 {round(weather.temperature_c)}°C"
            felt_c = feels_like_c(weather)
            if felt_c is not None and abs(felt_c - weather.temperature_c) >= 2:
                context_lines += f"（体感 {round(felt_c)}°C）"
            if weather.rain_probability > 0.5:
                context_lines += "，可能有雨"
            context_lines += "\n"
        if is_fresh:
            context_lines += "这套的主要单品用户最近没穿过\n"
        colors_desc = " + ".join(_clip(c) for c in colors)
        categories_desc = " + ".join(_clip(c) for c in categories)
        return (
            f"{stylist_persona('zh')}\n"
            f"请为一个推荐结果写一条简短的理由，15字以内，中文。\n"
            f"搭配风格：{type_labels.get(outfit_type, outfit_type)}\n"
            f"包含单品：{items_desc}\n"
            f"颜色组合：{colors_desc}\n"
            f"品类组合：{categories_desc}\n"
            f"{context_lines}\n"
            f"结合今日天气与穿着情况，写出自然、有说服力的推荐理由，"
            f"不要重复\"经典颜色搭配\"等套话，不要编造未提供的信息。"
        )

    def _time_cost_score(self, combo: list[EngineItem]) -> float:
        locations = [item.location for item in combo if item.location]
        if locations:
            max_same_location = max(locations.count(location) for location in set(locations))
            score = 0.5 + 0.5 * (max_same_location / len(combo))
        else:
            score = 0.5
        if any(item.fit_status in FIT_DOWNGRADE_STATUSES for item in combo):
            score -= 0.15
        return _clamp_score(score)

    def _weather_score(self, combo: list[EngineItem], weather: WeatherInfo | None) -> float:
        # Provider feels-like; the user's own offset is _thermal_feedback_penalty's job.
        dress_feels_like_c = feels_like_c(weather)
        if weather is None or dress_feels_like_c is None:
            return 0.5
        score = WEATHER_BASE_SCORE
        categories = {item.category for item in combo}
        if dress_feels_like_c < COLD_FEELS_LIKE_C and Category.OUTERWEAR.value not in categories:
            score -= 0.35
        if weather.rain_probability > 0.5 and any(
            item.category == Category.SHOES.value and item.color_main.lower() in LIGHT_SHOE_COLORS
            for item in combo
        ):
            score -= 0.25
        return _clamp_score(score)

    def _thermal_feedback_penalty(
        self, combo: list[EngineItem], weather: WeatherInfo | None, thermal_offset_c: float
    ) -> float:
        """Penalty from the user's own "too warm" / "too cold" feedback.

        Judged on provider feels-like shifted by the user's offset (the weather
        term only sees provider feels-like): the user told us, so the opposite
        look loses clearly. 0 without feedback or weather → legacy ranking.
        """
        personal_feels_like_c = feels_like_c(weather, thermal_offset_c)
        if personal_feels_like_c is None or thermal_offset_c == 0:
            return 0.0
        has_outer = any(item.category == Category.OUTERWEAR.value for item in combo)
        if thermal_offset_c > 0 and personal_feels_like_c >= MILD_FOR_WARM_RUNNER_C and has_outer:
            return THERMAL_FEEDBACK_PENALTY  # was too warm with a layer on
        if thermal_offset_c < 0 and personal_feels_like_c < COLD_FEELS_LIKE_C and not has_outer:
            return THERMAL_FEEDBACK_PENALTY  # was too cold without one
        return 0.0

    def _out_of_season_penalty(self, combo: list[EngineItem], season: str | None) -> float:
        """Down-rank looks that need a garment tagged for other seasons. Untagged
        garments never count (unknown is not "wrong"); 0 when nothing is tagged."""
        if season is None:
            return 0.0
        off = sum(1 for item in combo if not in_season(item.season_tags, season))
        return min(OUT_OF_SEASON_PENALTY * off, OUT_OF_SEASON_PENALTY_CAP)

    def _formality_feedback_penalty(self, combo: list[EngineItem], formality_bias: int) -> float:
        """Penalty from the user's "too formal" / "too casual" feedback, applied
        only when the look's formality is actually known."""
        mean = _mean_formality(combo)
        if formality_bias == 0 or mean is None:
            return 0.0
        if formality_bias < 0 and mean >= BUSINESS_FORMALITY:
            return FORMALITY_FEEDBACK_PENALTY  # said "too formal"
        if formality_bias > 0 and mean <= CASUAL_FORMALITY:
            return FORMALITY_FEEDBACK_PENALTY  # said "too casual"
        return 0.0

    def _indoor_climate_score(
        self, combo: list[EngineItem], indoor_climate: IndoorClimateSignal | None
    ) -> float:
        """BE#82 — small additive nudge toward a removable outer layer when an
        indoor-climate tendency was inferred: an outer layer can be added when the
        office AC runs cold, or shed when it runs warm, closing the indoor/outdoor
        gap. None (flag off / no inference) → 0.0, so ranking stays legacy."""
        if indoor_climate is None:
            return 0.0
        has_outerwear = any(item.category == Category.OUTERWEAR.value for item in combo)
        return 0.08 if has_outerwear else 0.0

    def _context_constraint_score(
        self,
        combo: list[EngineItem],
        constraints: list[str],
        weather_score: float,
        time_cost_score: float,
    ) -> float:
        """BE#78 — session-scoped context-override nudges (exclude_dress is a
        filter handled in _build_candidates; the rest are scoring). Empty → 0.0,
        byte-identical to legacy."""
        if not constraints:
            return 0.0
        bonus = 0.0
        categories = {item.category for item in combo}
        has_outer = Category.OUTERWEAR.value in categories
        if REMOVABLE_LAYER in constraints and has_outer:
            bonus += 0.10
        scene = FORMAL if FORMAL in constraints else _packing_scene(constraints)
        if scene in (FORMAL, "casual"):
            mean = _mean_formality(combo)
            if FORMAL in constraints and mean is not None:
                bonus += FORMAL_CONTEXT_BONUS * _clamp_score(
                    (mean - CASUAL_FORMALITY) / (BUSINESS_FORMALITY - CASUAL_FORMALITY)
                )
            elif _matches_dress_code(scene, mean):
                bonus += 0.10
            elif scene == FORMAL and mean is None and has_outer:
                # No formality metadata; a layer reads more polished — a mild,
                # honest nudge. applied_context tells FE what was requested regardless.
                bonus += 0.06
        elif scene is not None and any(scene in item.packing_occasions for item in combo):
            bonus += 0.10  # A matching outfit receives one bonus, regardless of tag count.
        if COMFORT in constraints:
            # Reward low-effort, easy-to-wear looks (time_cost already captures this).
            bonus += 0.10 * time_cost_score
        if LOW_KEY in constraints:
            bright = sum(1 for item in combo if item.color_main.lower() in BRIGHT_COLORS)
            bonus -= 0.08 * bright
        if REDUCE_WEATHER in constraints:
            # Neutralize the weather term (weighted 0.15 in the profile branch) so
            # weather stops driving the pick when the user is mostly indoors.
            bonus += (0.8 - weather_score) * 0.15
        return bonus

    def _fit_score(self, combo: list[EngineItem], fit_profile: dict[str, Any]) -> float:
        """Score fit quality per item, adjusted by learned user preferences.

        fit_profile may be either the persisted profile shape or a legacy
        category → preference mapping:
          "prefers_loose" → boosts items with loose/oversized signals
          "prefers_fitted" → boosts items with fitted/tight signals
          "balanced" → neutral
        """
        category_preferences = _category_fit_preferences(fit_profile)
        body_shape_weights = _body_shape_tag_weights(fit_profile)
        scores = []
        for item in combo:
            score = 0.5
            if item.fit_status == "fits_well":
                score += 0.1
            elif item.fit_status in FIT_DOWNGRADE_STATUSES:
                score -= 0.15

            # Cross-item preference adjustment from learned fit profile
            pref = category_preferences.get(item.category)
            if pref == "prefers_loose":
                if item.fit_status in ("loose", "oversized_ok"):
                    score += 0.1
                elif item.fit_status == "tight":
                    score -= 0.1
            elif pref == "prefers_fitted":
                if item.fit_status == "tight":
                    score += 0.05
                elif item.fit_status in ("loose", "oversized_ok"):
                    score -= 0.1

            if item.fit_intent:
                score += _fit_weight(body_shape_weights.get(item.fit_intent)) * 0.08
                score += _fit_weight(body_shape_weights.get(f"{item.category}:{item.fit_intent}")) * 0.12

            scores.append(score)
        return _clamp_score(sum(scores) / len(scores)) if scores else 0.5

    def _disliked_color_penalty(
        self, combo: list[EngineItem], disliked_colors: set[str]
    ) -> float:
        """One `DISLIKED_COLOR_PENALTY` unit per combo item whose color the user
        explicitly dislikes. 0.0 when the set is empty (flag off)."""
        if not disliked_colors:
            return 0.0
        hits = sum(
            1 for item in combo if item.color_main and item.color_main.lower() in disliked_colors
        )
        return round(hits * DISLIKED_COLOR_PENALTY, 4)

    def _repetition_penalty(
        self, combo: list[EngineItem], recent_worn_outfit_item_ids: list[set[str]]
    ) -> float:
        current_item_ids = {item.item_id for item in combo}
        for worn_item_ids in recent_worn_outfit_item_ids:
            union = current_item_ids | worn_item_ids
            if not union:
                continue
            similarity = len(current_item_ids & worn_item_ids) / len(union)
            if similarity > REPETITION_SIMILARITY_THRESHOLD:
                return REPETITION_PENALTY
        return 0.0

    def _apply_relationship_ranking(
        self,
        candidates: list[EngineOutfit],
        relationship_edges: list[RelationshipEdge],
    ) -> list[EngineOutfit]:
        if not relationship_edges:
            return candidates
        relationship_index = _relationship_index(relationship_edges)
        adjusted: list[EngineOutfit] = []
        for candidate in candidates:
            boost, penalty = _relationship_adjustment(candidate.item_ids, relationship_index)
            if boost == 0.0 and penalty == 0.0:
                adjusted.append(candidate)
                continue
            score_breakdown = dict(candidate.score_breakdown)
            score_breakdown["wardrobe_graph_boost"] = round(boost, 4)
            score_breakdown["wardrobe_graph_penalty"] = round(penalty, 4)
            adjusted.append(
                replace(
                    candidate,
                    score_total=round(max(0.0, candidate.score_total + boost - penalty), 4),
                    score_breakdown=score_breakdown,
                )
            )
        return adjusted

    def _apply_suppression(
        self,
        candidates: list[EngineOutfit],
        suppressed_outfit_item_ids: list[set[str]],
    ) -> list[EngineOutfit]:
        """BE#67 — down-rank candidates whose item-set closely matches a recently
        dismissed/disliked outfit (Jaccard ≥ threshold). Mirrors the relationship
        post-scoring step; records the penalty in score_breakdown for auditability."""
        if not suppressed_outfit_item_ids:
            return candidates
        suppressed_sets = [set(s) for s in suppressed_outfit_item_ids if s]
        if not suppressed_sets:
            return candidates
        adjusted: list[EngineOutfit] = []
        for candidate in candidates:
            current = set(candidate.item_ids)
            penalize = False
            for disliked in suppressed_sets:
                union = current | disliked
                if union and len(current & disliked) / len(union) >= SUPPRESSION_SIMILARITY_THRESHOLD:
                    penalize = True
                    break
            if not penalize:
                adjusted.append(candidate)
                continue
            score_breakdown = dict(candidate.score_breakdown)
            score_breakdown["feedback_suppression_penalty"] = SUPPRESSION_PENALTY
            adjusted.append(
                replace(
                    candidate,
                    score_total=round(max(0.0, candidate.score_total - SUPPRESSION_PENALTY), 4),
                    score_breakdown=score_breakdown,
                )
            )
        return adjusted

    def _apply_formal_swap_penalties(
        self, candidates: list[EngineOutfit], penalties: dict[str, float],
    ) -> list[EngineOutfit]:
        adjusted: list[EngineOutfit] = []
        for candidate in candidates:
            penalty = max((penalties.get(item_id, 0.0) for item_id in candidate.item_ids), default=0.0)
            if penalty:
                candidate = replace(
                    candidate,
                    score_total=round(max(0.0, candidate.score_total - penalty), 4),
                    score_breakdown={**candidate.score_breakdown, "formal_swap_penalty": penalty},
                )
            adjusted.append(candidate)
        return adjusted

    def _main_item(self, item_ids: list[str], item_by_id: dict[str, EngineItem]) -> str | None:
        for item_id in item_ids:
            item = item_by_id[item_id]
            if item.category in {Category.TOP.value, Category.DRESS.value}:
                return item_id
        return item_ids[0] if item_ids else None

    def _core_key(self, item_ids: list[str], item_by_id: dict[str, EngineItem]) -> tuple[str, ...]:
        """Identity of an outfit's *core* (top + bottom, or a dress) — the pieces
        that decide whether two variants are genuinely different looks. Shoes,
        outerwear and accessories are deliberately excluded so that swapping only
        a bag/shoe does not count as a new outfit."""
        core_categories = {Category.TOP.value, Category.BOTTOM.value, Category.DRESS.value}
        return tuple(
            sorted(
                item_id
                for item_id in item_ids
                if item_by_id[item_id].category in core_categories
            )
        )


def _packing_scene(constraints: list[str]) -> str | None:
    for value in constraints:
        if value.startswith(PACKING_SCENE_PREFIX):
            return value.removeprefix(PACKING_SCENE_PREFIX)
    return None


def _matches_dress_code(scene: str | None, formality: float | None) -> bool:
    if formality is None:
        return False
    return (scene == FORMAL and formality >= BUSINESS_FORMALITY) or (
        scene == "casual" and formality <= CASUAL_FORMALITY
    )


def _mean_formality(combo: list[EngineItem]) -> float | None:
    """Average recognised formality of the look; None when no piece has one."""
    known = [item.formality_score for item in combo if item.formality_score is not None]
    return sum(known) / len(known) if known else None


def _clamp_score(value: float) -> float:
    return min(1.0, max(0.0, value))


def _relationship_index(
    relationship_edges: list[RelationshipEdge],
) -> dict[frozenset[str], list[RelationshipEdge]]:
    indexed: dict[frozenset[str], list[RelationshipEdge]] = {}
    for edge in relationship_edges:
        key = frozenset((edge.source_item_id, edge.target_item_id))
        indexed.setdefault(key, []).append(edge)
    return indexed


def _relationship_adjustment(
    item_ids: list[str],
    relationship_index: dict[frozenset[str], list[RelationshipEdge]],
) -> tuple[float, float]:
    boost = 0.0
    penalty = 0.0
    for left, right in combinations(item_ids, 2):
        for edge in relationship_index.get(frozenset((left, right)), []):
            confidence = _clamp_score(edge.confidence)
            if edge.relationship_type in REJECTED_RELATIONSHIP_TYPES or edge.score < -0.3:
                penalty += max(abs(edge.score), 0.5) * confidence * WARDROBE_GRAPH_REJECTION_PENALTY
            elif edge.relationship_type in POSITIVE_RELATIONSHIP_TYPES and edge.score > 0:
                boost += edge.score * confidence * WARDROBE_GRAPH_PAIR_BOOST
    return min(0.3, boost), min(1.0, penalty)


def _category_fit_preferences(fit_profile: dict[str, Any]) -> dict[str, str]:
    preferences = fit_profile.get("category_preferences")
    if isinstance(preferences, dict):
        return {
            str(category): str(preference)
            for category, preference in preferences.items()
            if isinstance(preference, str)
        }
    return {
        str(category): str(preference)
        for category, preference in fit_profile.items()
        if isinstance(preference, str)
    }


def _body_shape_tag_weights(fit_profile: dict[str, Any]) -> dict[str, float]:
    weights = fit_profile.get("body_shape_tag_weights")
    if not isinstance(weights, dict):
        return {}
    return {
        str(tag): _fit_weight(weight)
        for tag, weight in weights.items()
        if isinstance(weight, int | float)
    }


def _fit_weight(value: Any) -> float:
    if not isinstance(value, int | float):
        return 0.0
    return min(1.0, max(-1.0, float(value)))
