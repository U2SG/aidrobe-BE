"""Read-only wardrobe tools with turn-local item positions and outfit approvals."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import date, timedelta
from itertools import combinations, product
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError
from sqlalchemy import Select, func, nulls_last, or_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from app.application.ask.agent_actions import AgentActions
from app.application.ask.candidate_search import DESIGNER_SAMPLE_LIMIT, plan_feasible_sets, position_fingerprint
from app.application.ask.design_date import contains_conflicting_iso_date
from app.application.ask.design_types import PreferenceOverride, StylingConstraints
from app.application.ask.outfit_comparison import OutfitEvidence, compare_outfit_evidence, outfit_evidence
from app.application.ask.outfit_description import (
    climate_description_needed,
    describe_climate_outfit,
    describe_verified_outfit,
    render_verified_narration,
    verified_style_evidence,
)
from app.application.ask.task_plan import (
    DesignerPlanBudget,
    DesignerTaskPlan,
    build_designer_task_plan,
    explicit_outerwear_edit,
    planned_layer_removal,
)
from app.application.ask.tools import AskTool, ToolRegistry
from app.application.durable.ask_process import EVIDENCE_ACTIVITY, PLAN_ACTIVITY, public_plan_content
from app.application.llm_prompts.self_critique import negative_preference_violations
from app.application.ports.ask_database import current_ask_tool_read_factory
from app.application.ports.ask_process import report_ask_process
from app.application.ports.llm import ToolResult, ToolSpec
from app.application.ports.llm_context import (
    DESCRIPTION_POLICY_VERSIONS,
    DESIGNER_DATE_POLICY_VERSIONS,
    EFFICIENT_ASK_POLICY_VERSIONS,
    GROUNDED_OUTFIT_POLICY_VERSIONS,
    NARRATIVE_EXECUTION_POLICY_VERSIONS,
    QUALITY_EXECUTION_POLICY_VERSIONS,
    RANKED_OUTFIT_POLICY_VERSIONS,
    SCHEDULED_DESIGN_POLICY_VERSIONS,
    SCOPED_ASK_POLICY_VERSIONS,
    STYLE_EVIDENCE_POLICY_VERSIONS,
    WEATHER_EVIDENCE_POLICY_VERSIONS,
    ToolReplayUnsafe,
    current_ask_execution_policy,
    current_provider_correlation_id,
    load_designer_task_plan,
    record_designer_task_plan,
)
from app.application.ports.weather import WeatherInfo, WeatherPort
from app.application.preferences.memory import read_preference_memory
from app.application.recommendations.engine import (
    BRIGHT_COLORS,
    BUSINESS_FORMALITY,
    CASUAL_FORMALITY,
    COLD_FEELS_LIKE_C,
)
from app.application.recommendations.feasibility import has_first_outfit_core, missing_first_outfit_slots
from app.common.enums import Category, FitScene, FitStatus, WardrobeItemStatus
from app.common.season import SeasonName, current_season, in_season, season_tags_of
from app.common.style_tags import normalize_style_tags
from app.config.settings import get_settings
from app.infrastructure.llm.sanitizer import sanitize_for_llm, sanitize_llm_text
from app.infrastructure.persistence.models.wardrobe import WardrobeItem
from app.infrastructure.persistence.repositories.preference_memory_repo import SqlAlchemyPreferenceMemoryRepository

_CORE_CATEGORIES = frozenset(category.value for category in Category)
_VIVID_STYLES = frozenset({"vivid", "bright", "colorful", "鲜艳", "亮色", "多彩"})


# This is a narrow, deterministic capability gate, not a general intent classifier.
# Unqualified what-to-wear questions, mixed instructions and active design sessions
# keep the full tool set. Only an explicit one-piece limit can remove validation.
_SINGLE_PIECE_ZH = re.compile(
    r"(?:只|仅)"
    r"(?:从(?:我的)?(?:衣橱|衣柜|衣物|衣服)(?:里|中)?|从我现有的(?:衣物|衣服)里)?"
    r"(?:给我|帮我|为我)?"
    r"(?:推荐|挑选|选择|挑|选|找|要|需要|想要)\s*[一1]\s*[件条双顶]"
)
_SINGLE_PIECE_EN = re.compile(
    r"\b(?:(?:only|just)\s+(?:recommend|suggest|pick|choose|show me|give me)|"
    r"(?:recommend|suggest|pick|choose|show me|give me)\s+(?:only|just))\s+"
    r"(?:one|a single)\s+(?:[a-z-]+\s+){0,3}"
    r"(?:item|piece|garment|top|shirt|blouse|jacket|coat|sweater|dress|skirt|pair)\b",
    re.IGNORECASE,
)
_NO_COMPLETE_LOOK = re.compile(
    r"(?:不要|不用|无需|不必|不需要|别|而不是)\s*(?:再)?(?:推荐|提供|给出|生成|搭配)?\s*"
    r"(?:一套|整套|全套|完整(?:的)?(?:搭配|穿搭))(?:搭配|穿搭)?|"
    r"\b(?:do not|don't|no need to|not|rather than|instead of|no)\s+"
    r"(?:(?:recommend|suggest|give|build|create|provide)\s+)?(?:me\s+)?(?:a\s+)?"
    r"(?:full|complete|entire|whole)\s+(?:outfit|look)\b",
    re.IGNORECASE,
)
_MIXED_OR_QUOTED_SCOPE = re.compile(
    r"[「」『』“”\"]|(?:不只|不仅|不止|如果|假设|示例|提示词|翻译)|"
    r"(?:不要|别|不必|不需要|不想|不能|不应|不可以|不是)\s*(?:只|仅)|"
    r"(?:整套|一套|全套|完整(?:的)?(?:搭配|穿搭))|"
    r"(?:再|同时|另外|并(?:且)?)\s*(?:推荐|挑选|选择|选|搭配|配上|加上)|"
    r"(?:[两二三四五2-5]\s*[件条双顶]|(?:多个|多件|几件|若干)|"
    r"(?:和|与|以及|或者)\s*(?:[一1]\s*[件条双顶]|裤子|鞋子|裙子|上衣|外套))|"
    r"\b(?:not only|(?:do not|don't|never|not)\s+(?:only|just)|"
    r"if|suppose|example|translate|prompt|then|also|along with|as well as|"
    r"(?:and|or)\s+(?:recommend|suggest|pick|choose|add|pair|one|a single|two|three|"
    r"shoes|pants|trousers|jeans|skirts?|tops?|shirts?|coats?|jackets?)|"
    r"(?:full|complete|entire|whole)\s+(?:outfit|look))\b",
    re.IGNORECASE,
)


def explicit_single_piece_request(question: str) -> bool:
    """Keep ambiguous/mixed turns on the existing complete-look path."""
    if not (_SINGLE_PIECE_ZH.search(question) or _SINGLE_PIECE_EN.search(question)):
        return False
    return _MIXED_OR_QUOTED_SCOPE.search(_NO_COMPLETE_LOOK.sub("", question)) is None


def explicit_indoor_outfit_verification(question: str) -> bool:
    """Reserve a direct validation round only for an explicitly scoped indoor look."""
    if (
        explicit_single_piece_request(question) or _NO_COMPLETE_LOOK.search(question)
        or re.search(r"(?:不|别|无需|不用|不必|不要)\s*(?:核实|验证|校验|检查)|"
                     r"\b(?:not|don't|never|no need to)\s+(?:verify|validate|check)\b", question, re.IGNORECASE)
    ):
        return False
    if re.search(r"[「」『』“”\"\n]|翻译|假设|示例|如果|室外|户外|天气|气温|下雨|明天|后天|\d{1,2}[月日]|"
                 r"\b(?:weather|temperature|outdoor|tomorrow|forecast|translate|suppose|if)\b",
                 question, re.IGNORECASE):
        return False
    indoor = re.search(r"室内|办公室内|办公室里|\bindoor(?:s)?\b", question, re.IGNORECASE)
    verification = re.search(
        r"(?:核实|验证|校验|检查)\s*(?:一套)?(?:完整(?:的)?(?:搭配|穿搭)|整套搭配)"
        r"|\b(?:verify|validate|check)\s+(?:a |the )?(?:complete|full)\s+(?:outfit|look)\b",
        question, re.IGNORECASE,
    )
    return indoor is not None and verification is not None


def explicit_indoor_design(question: str) -> bool:
    """Only explicit indoor requests with no unresolved weather/date context.

    This gates a scheduling optimization, not design intent or permissions.
    The task plan and final validator remain authoritative.
    """
    if _NO_COMPLETE_LOOK.search(question) or explicit_single_piece_request(question):
        return False
    if re.search(
        r"[「」『』“”\"\n]|翻译|假设|示例|如果|室外|室内外|户外|天气|气温|下雨|降温|明天|后天|"
        r"\d{1,2}[月日]|旅行|出差|"
        r"\b(?:weather|temperature|outdoor|tomorrow|forecast|translate|suppose|if|travel)\b",
        question, re.IGNORECASE,
    ):
        return False
    if re.search(r"(?:不要|不在|不是|别在|非)\s*(?:室内|办公室内|办公室里)", question):
        return False
    if re.search(r"\b(?:not|never|no)\s+(?:indoors?|inside)\b", question, re.IGNORECASE):
        return False
    return re.search(r"室内|办公室内|办公室里|\bindoors?\b", question, re.IGNORECASE) is not None


def explicit_weather_requirement(question: str) -> bool:
    """Only treat explicit actual-weather dependencies as hard evidence needs.

    Ordinary context mentions, negation and conditional fallback remain on
    the existing advisory path. This is not an inferred dress-code constraint.
    """
    if re.search(r"[「」『』“”\"\n]|翻译|假设|示例|translate|suppose", question, re.I):
        return False
    if re.search(
        r"(?:我提供|我告诉|我给的|我说的|用户提供)[^，。；;]{0,16}(?:天气|气温|温度)"
        r"|\b(?:weather|temperature)\b[^.;]{0,30}\b(?:I provided|I supplied)\b",
        question, re.I,
    ):
        return False
    if re.search(
        r"(?:不需要|不必|无需|不用|不要|不依赖|不考虑|不查)[^，。；;]{0,12}(?:天气|气温|预报)"
        r"|(?:如果|若|即使|万一)[^，。；;]{0,24}(?:天气|气温|预报)"
        r"|(?:天气|气温|预报)[^，。；;]{0,12}(?:查不到|不可用|无法获取|无法核实)"
        r"|\b(?:without|ignore|don't check|no need to check)\b[^.;]{0,30}\b(?:weather|forecast)\b"
        r"|\bif\b[^.;]{0,45}\b(?:weather|forecast)\b",
        question, re.I,
    ):
        return False
    return re.search(
        r"(?:根据|结合|依据|按照|参考)[^，。；;]{0,24}"
        r"(?:(?:实际|实时|当地|当天|明天|今日)[^，。；;]{0,8}(?:天气|气温)|天气预报)"
        r"|(?:查询|查一下|核实|获取|查查)[^，。；;]{0,20}(?:天气|气温|预报)"
        r"|\b(?:based on|according to|check|verify|look up)\b[^.;]{0,40}\b(?:weather|forecast)\b",
        question, re.I,
    ) is not None


def _style_terms(raw: str | None) -> set[str]:
    return set(normalize_style_tags(re.split(r"[,，、;/；]+", raw or "")))


class _ToolArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class _WeatherArgs(_ToolArgs):
    when: str = Field(default="today", max_length=10, description="now, today, tomorrow, or YYYY-MM-DD")
    place: str | None = Field(default=None, min_length=1, max_length=120, description="A city named by the user")


class _SearchArgs(_ToolArgs):
    category: Annotated[str, StringConstraints(min_length=1, max_length=32)] | None = None
    color: str | None = Field(default=None, min_length=1, max_length=32)
    season: SeasonName | None = None
    min_formality: int | None = Field(default=None, ge=0, le=100)
    max_formality: int | None = Field(default=None, ge=0, le=100)
    status: WardrobeItemStatus = WardrobeItemStatus.WEARABLE
    fit_status: FitStatus | None = None
    text: str | None = Field(default=None, min_length=1, max_length=120, description="Literal title or garment type")
    style: str | None = Field(default=None, max_length=80, description="Desired style tags, comma-separated")
    limit: int = Field(default=12, ge=1, le=20)


class _MaterialSearchArgs(_SearchArgs):
    material: str | None = Field(default=None, min_length=1, max_length=64,
                                 description="Exact recorded material, e.g. wool or cotton (not a title search)")


def _search_cache_key(raw: dict[str, Any], *, material_enabled: bool = False) -> str | None:
    """Canonicalize only filters that use the same query semantics."""
    try:
        args = (_MaterialSearchArgs if material_enabled else _SearchArgs).model_validate(raw)
    except ValidationError:
        return None
    values = args.model_dump(mode="json")
    for key in ("category", "color", *(("material",) if material_enabled else ())):
        value = values[key]
        if isinstance(value, str):
            values[key] = value.lower()
    # The query and ranking both consume the normalized set of style tags.
    values["style"] = sorted(_style_terms(args.style))
    # Keep literal title queries distinct rather than applying broad fuzzy
    # equivalence; the DB's case/collation behavior remains authoritative.
    return json.dumps(values, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


class _OutfitArgs(_WeatherArgs):
    positions: list[Annotated[int, Field(strict=True, ge=1)]] = Field(min_length=2, max_length=8)
    occasion: FitScene | None = None
    alternative_positions: list[Annotated[int, Field(strict=True, ge=1)]] | None = Field(
        default=None, min_length=2, max_length=8,
        description="Optional different complete candidate under the same conditions; validate both in one call",
    )


class _BriefArgs(_ToolArgs):
    evidence_text: str | None = Field(
        default=None,
        min_length=1,
        max_length=600,
        description=(
            "Optional exact quote from the current user message; "
            "the server already has the full current message"
        ),
    )
    goal: str | None = Field(default=None, max_length=600)
    target_style: str | None = Field(default=None, max_length=120)
    exploration: bool | None = None
    notes: list[str] | None = Field(default=None, max_length=8)
    locked_positions: list[Annotated[int, Field(strict=True, ge=1)]] | None = Field(default=None, max_length=8)
    excluded_positions: list[Annotated[int, Field(strict=True, ge=1)]] | None = Field(default=None, max_length=100)
    change_positions: list[Annotated[int, Field(strict=True, ge=1)]] = Field(
        default_factory=list, max_length=8,
        description="Existing outfit pieces the user wants to change; retain all others",
    )
    redesign_all: bool = Field(
        default=False, description="True only for an explicit request to redesign the whole look"
    )
    preference_overrides: list[PreferenceOverride] | None = Field(default=None, max_length=8)
    when: str | None = None
    scene: str | None = Field(default=None, max_length=32)


class _DateBoundBriefArgs(_BriefArgs):
    target_date: str | None = Field(
        default=None, min_length=10, max_length=10,
        description="Optional echo of the exact server-resolved ISO date; never a new date",
    )


@dataclass(frozen=True)
class _CheckedOutfit:
    args: _OutfitArgs
    target: date
    evidence: OutfitEvidence



def _spec(
    name: str, description: str, args: type[_ToolArgs], *,
    stage: Literal["setup", "verification"] | None = None,
    replay_policy: Literal["reexecute", "fail_closed"] = "fail_closed",
) -> ToolSpec:
    return ToolSpec(
        name=name, description=description, parameters=args.model_json_schema(),
        stage=stage, replay_policy=replay_policy,
    )


def _positions(raw: object, size: int, *, limit: int = 20) -> list[int] | None:
    if not isinstance(raw, list) or len(raw) > limit:
        return None
    if any(type(pos) is not int or not 1 <= pos <= size for pos in raw):
        return None
    if len(set(raw)) != len(raw):
        return None
    return list(raw)


_ISO_DATE = re.compile(r"(?<!\d)\d{4}-\d{2}-\d{2}(?!\d)")


def _args_date(when: str, today: date) -> date | None:
    if when in {"now", "today"}:
        return today
    if when == "tomorrow":
        return today + timedelta(days=1)
    # Models sometimes decorate the ISO date ("周五（2026-11-20）"); accept exactly one embedded date.
    found = set(_ISO_DATE.findall(when))
    if len(found) != 1:
        return None
    try:
        return date.fromisoformat(found.pop())
    except ValueError:
        return None


def _outfit_issues(
    items: list[WardrobeItem], target: date, occasion: FitScene | None, weather: WeatherInfo | None,
    *, soft_casual: bool = False,
) -> dict[str, Any]:
    categories = [item.category for item in items]
    missing = missing_first_outfit_slots(categories)
    if missing:
        return {"missing_categories": missing}
    core = [category for category in categories if category in _CORE_CATEGORIES]
    if len(set(core)) < len(core) or ("dress" in core and {"top", "bottom"}.intersection(core)):
        return {"error": "conflicting outfit slots"}
    if any(not in_season(season_tags_of(item.season_tags), current_season(target)) for item in items):
        return {"error": "includes out-of-season pieces"}
    if weather is not None and weather.feels_like_c < COLD_FEELS_LIKE_C and "outerwear" not in categories:
        return {"missing_categories": ["outerwear"]}
    scores = [item.formality_score for item in items if item.formality_score is not None]
    if scores:
        mean = sum(scores) / len(scores)
        if occasion == FitScene.FORMAL and mean < BUSINESS_FORMALITY:
            return {"error": "not formal enough"}
        if occasion == FitScene.CASUAL and mean > CASUAL_FORMALITY and not soft_casual:
            return {"error": "too formal"}
    return {}


def pick_inspiration_outfit(
    items: list[WardrobeItem], constraints: StylingConstraints, *, target: date,
    weather: WeatherInfo | None, palette: set[str], styles: set[str],
    negative_preferences: list[dict[str, Any]],
) -> list[WardrobeItem]:
    """Rank complete wardrobe looks by the saved photo's visual signals."""
    required = set(constraints.locked_item_ids)
    excluded = set(constraints.excluded_item_ids)
    buckets: dict[str, list[WardrobeItem]] = {category: [] for category in _CORE_CATEGORIES}
    locked_extras: list[WardrobeItem] = []
    season = current_season(target)
    for item in items:
        if (
            item.id in excluded or item.status != WardrobeItemStatus.WEARABLE
            or item.fit_status == FitStatus.NO_LONGER_FITS or not in_season(season_tags_of(item.season_tags), season)
        ):
            continue
        if item.category in buckets:
            buckets[item.category].append(item)
        elif item.id in required:
            locked_extras.append(item)
    for category, choices in buckets.items():
        locked = [item for item in choices if item.id in required]
        if locked:
            buckets[category] = locked

    matches = {item.id: len(styles.intersection(normalize_style_tags(item.style_tags))) for item in items}
    penalties = {
        item.id: len(negative_preference_violations([{
            "id": str(item.id), "color_main": item.color_main, "material": item.material,
            "fit_status": item.fit_status, "sub_category": item.sub_category,
        }], negative_preferences)) for item in items
    }
    colors_by_id = {item.id: item.color_main.lower() for item in items}
    outerwear = buckets[Category.OUTERWEAR]
    layers: list[WardrobeItem | None] = [*outerwear, None]
    occasion = FitScene(constraints.scene) if constraints.scene else None
    best: list[WardrobeItem] = []
    best_score: tuple[int, int, int, int, int] | None = None
    for core in ((Category.TOP, Category.BOTTOM, Category.SHOES), (Category.DRESS, Category.SHOES)):
        for combo in product(*(buckets[category] for category in core), layers):
            look = [item for item in combo if item is not None] + locked_extras
            if len(look) > 8 or not required.issubset(item.id for item in look):
                continue
            colors = [colors_by_id[item.id] for item in look]
            # A reference photo does not authorize ignoring the user's effective dislikes.
            score = (
                -sum(penalties[item.id] for item in look),
                len(set(colors) & palette), sum(color in palette for color in colors),
                sum(matches[item.id] for item in look), -len(look),
            )
            if (best_score is None or score > best_score) and not _outfit_issues(look, target, occasion, weather):
                best = look
                best_score = score
    return best


def _search_fields(item: WardrobeItem) -> dict[str, Any]:
    # Text search may match a user title, but the title and storage location
    # never leave the server. Model-visible item attributes stay bounded.
    fields = sanitize_for_llm({
        "category": item.category,
        "sub_category": item.sub_category,
        "color_main": item.color_main,
        "color_secondary": item.color_secondary,
        "material": item.material,
        "status": item.status,
        "fit_status": item.fit_status,
        "formality_score": item.formality_score,
        "season_tags": [
            tag for tag in season_tags_of(item.season_tags)
            if tag in {"spring", "summer", "autumn", "winter", "all_season"}
        ],
    })
    return {
        key: sanitize_llm_text(value, max_len=64) if isinstance(value, str) else value
        for key, value in fields.items()
        if value is not None
    } | {"style_tags": [sanitize_llm_text(tag, max_len=50)
                       for tag in normalize_style_tags(item.style_tags)[:8]]}


class AskButler:
    def __init__(
        self,
        session: AsyncSession,
        user_id: uuid.UUID,
        items: list[WardrobeItem],
        *,
        today: date,
        location: str | None,
        weather: WeatherPort | None,
        lang: str,
        focused_item_id: uuid.UUID | None,
        excluded_ids: set[str],
        context: Mapping[str, object] | None,
        design_constraints: StylingConstraints | None = None,
        current_outfit_ids: list[uuid.UUID] | None = None,
        question: str = "",
        preference_memory_enabled: bool = False,
        reference_styles: set[str] | None = None,
        initial_preferences: dict[str, list[dict[str, Any]]] | None = None,
        modified_category_tendencies: list[tuple[str, int]] | None = None,
        image_reference: bool = False,
        candidate_snapshot_complete: bool = False,
        candidate_snapshot_sampled: bool = False,
        authoritative_date: date | None = None,
        optional_design: bool = False,
        read_only: bool = False,
        compact: bool = False,
        conversation_only: bool = False,
        agent_actions: AgentActions | None = None,
    ) -> None:
        self.session = session
        self.user_id = user_id
        self.today = today
        self.location = location
        self.weather = weather
        self.lang = lang
        self.focused_item_id = focused_item_id
        self.design_constraints = design_constraints
        self.optional_design = optional_design
        self.read_only = read_only
        self.compact = compact
        self.conversation_only = conversation_only
        self.authoritative_date = authoritative_date
        self.single_piece_only = design_constraints is None and explicit_single_piece_request(question)
        self.direct_material_verification = (
            image_reference and design_constraints is None and not self.single_piece_only
            and not context and focused_item_id is None and len(items) <= 12
            and has_first_outfit_core(item.category for item in items)
            and explicit_indoor_outfit_verification(question)
        )
        self._initial_items = tuple(items)
        # Rejection details are local to this turn. Never grant outfit approval
        # or save a design based on an incomplete candidate.
        self._incomplete_candidate: tuple[list[int], _OutfitArgs, date] | None = None
        self._candidate_snapshot_complete = candidate_snapshot_complete and len(items) <= 12
        self._candidate_snapshot_sampled = candidate_snapshot_sampled and len(items) <= DESIGNER_SAMPLE_LIMIT
        self.current_outfit_ids = set(current_outfit_ids or [])
        self.preserved_ids = set(self.current_outfit_ids)
        self.question = question
        policy = current_ask_execution_policy()
        self.scoped_setup = compact and policy is not None and policy.policy_version in SCOPED_ASK_POLICY_VERSIONS
        self.efficient = compact and policy is not None and policy.policy_version in EFFICIENT_ASK_POLICY_VERSIONS
        self.grounded_voice = (
            compact and policy is not None and policy.policy_version in GROUNDED_OUTFIT_POLICY_VERSIONS
        )
        self.quality_execution = policy is not None and policy.policy_version in QUALITY_EXECUTION_POLICY_VERSIONS
        self.narrative_execution = policy is not None and policy.policy_version in NARRATIVE_EXECUTION_POLICY_VERSIONS
        self.style_evidence = policy is not None and policy.policy_version in STYLE_EVIDENCE_POLICY_VERSIONS
        self.ranked_preflight = policy is not None and policy.policy_version in RANKED_OUTFIT_POLICY_VERSIONS
        self.soft_casual = self.ranked_preflight and optional_design
        self.weather_required = (
            design_constraints is not None and not optional_design and policy is not None
            and policy.policy_version in WEATHER_EVIDENCE_POLICY_VERSIONS
            and explicit_weather_requirement(question)
        )
        self.preference_memory_enabled = preference_memory_enabled
        self.modified_category_tendencies = [
            (category, count) for category, count in (modified_category_tendencies or ())
            if category in {"top", "bottom", "outerwear", "dress", "shoes"} and count >= 3
        ]
        self.reference_styles = set(normalize_style_tags(list(reference_styles or ())))
        self.effective_preferences: dict[str, list[dict[str, Any]]] = {}
        self._comparison_preferences = initial_preferences or {}
        self.selected_comparison: dict[str, Any] | None = None
        self.selected_description: str | None = None
        self.selected_climate_description = False
        self.brief_updated = False
        self.excluded_ids: set[uuid.UUID] = set()
        for item_id in (() if optional_design else excluded_ids):
            try:
                self.excluded_ids.add(uuid.UUID(item_id))
            except ValueError:
                continue
        if focused_item_id is not None and (
            design_constraints is None or focused_item_id not in design_constraints.excluded_item_ids
        ):
            self.excluded_ids.discard(focused_item_id)
        raw_date = (context or {}).get("date")
        self.requested_date = _args_date(raw_date, today) if isinstance(raw_date, str) else None
        if self.requested_date is not None and self.requested_date < today:
            self.requested_date = None
        raw_occasion = (context or {}).get("scene")
        self.requested_occasion = next((scene for scene in FitScene if scene.value == raw_occasion), None)
        if design_constraints is not None and not optional_design:
            self.excluded_ids.update(design_constraints.excluded_item_ids)
            self.requested_date = design_constraints.target_date or self.requested_date
            self.requested_occasion = next(
                (scene for scene in FitScene if scene.value == design_constraints.scene), self.requested_occasion
            )
        self.item_ids = [item.id for item in items]
        self._item_categories = {item.id: str(item.category) for item in items}
        self._known_positions = {item_id: pos for pos, item_id in enumerate(self.item_ids, start=1)}
        self.task_plan: DesignerTaskPlan | None = None
        self._weather: dict[tuple[date, bool, str], tuple[WeatherInfo, bool] | None] = {}
        self._weather_context: list[tuple[date, bool, str]] = []
        # get_weather shows a display name next to the lookup key (e.g. coordinates);
        # models often echo the name back, so map it to the key it stands for.
        self._place_names: dict[str, str] = {}
        self._checked: dict[frozenset[int], _CheckedOutfit] = {}
        tools = [
            AskTool(
                spec=replace(
                    _spec(
                        "get_weather", "Read weather for the requested date or current conditions.", _WeatherArgs,
                        replay_policy="reexecute",
                    ),
                    max_successful_calls=1 if self.single_piece_only else None,
                ),
                handler=self.get_weather,
            ),
            AskTool(
                spec=replace(
                    _spec(
                        "search_wardrobe",
                        "Search owned pieces by category, colour, title, season, formality or status. "
                        "Results use the same 1-based positions as the initial wardrobe list. "
                        "Use the supplied positions first. Search only for missing or ambiguous evidence. "
                        "For a category comparison, one category search can return multiple pieces; "
                        "do not search each known piece or repeat filters that already returned results. "
                        "Search by title only when identifying an ambiguous piece or checking wearability."
                        + (" Use material for fabrics; do not search a material name as text." if compact else ""),
                        _MaterialSearchArgs if compact else _SearchArgs,
                        replay_policy="reexecute",
                    ),
                    max_successful_calls=1 if self.single_piece_only else None,
                ),
                handler=self.search_wardrobe,
                cache_key=(lambda raw: _search_cache_key(raw, material_enabled=True)) if compact else _search_cache_key,
            ),
        ]
        if not self.single_piece_only and not read_only:
            tools.append(AskTool(
                spec=_spec(
                    "validate_outfit",
                    "Only for a complete outfit, not a single piece or partial pairing. "
                    "Check the exact set: top + bottom or a dress, and shoes. "
                    + (
                        "Normally send positions only; the current brief supplies date and occasion. "
                        "Optional place (singular) must be the city named by the user. "
                        "Omit when and occasion unless needed for an explicit request. "
                        "Use alternative_positions only for a meaningful trade-off or requested comparison."
                        if self.efficient and design_constraints is not None else
                        "Use the target date, requested city and occasion (formal for an interview or meeting). "
                        "For a meaningful trade-off, pass one real alternative_positions set in the same call; "
                        "both sets are checked independently."
                    ),
                    _OutfitArgs,
                    stage=(
                        "verification" if design_constraints is not None or self.direct_material_verification else None
                    ),
                    replay_policy="reexecute",
                ),
                handler=self.validate_outfit,
            ))
        if design_constraints is not None:
            brief_spec = _spec(
                "update_design_brief",
                ("Activate design only when the current user asks to create or modify a complete outfit. "
                 "Do not call for chat, wardrobe questions, preference statements or travel planning. "
                 if optional_design else "")
                + "Apply this turn's explicit goal and temporary exceptions first. "
                "When changing only certain pieces, list change_positions; all other current pieces stay. "
                "The current user message is the source of truth; evidence_text is optional and, if included, "
                "must be an exact quote. This never writes long-term memory.",
                _DateBoundBriefArgs if self.authoritative_date is not None else _BriefArgs,
                stage="setup",
                replay_policy="reexecute",
            )
            if self.scoped_setup:
                # Make the offered schema match this turn's actual permissions.
                # The existing domain validator remains authoritative, even if
                # a provider ignores the offered schema.
                parameters = dict(brief_spec.parameters)
                properties = dict(parameters["properties"])
                if not self.current_outfit_ids:
                    properties.pop("change_positions")
                    properties.pop("redesign_all")
                    scope = "No current outfit exists. Select the new pieces later with validate_outfit. "
                else:
                    change = dict(properties["change_positions"])
                    change["description"] = (
                        "Positions of OLD pieces in the current outfit to replace, not the new candidates. "
                        "Omit when retaining the existing pieces."
                    )
                    source_positions = sorted(
                        self._known_positions[item_id] for item_id in self.current_outfit_ids
                        if item_id in self._known_positions
                    )
                    if source_positions:
                        change["items"] = {**change["items"], "enum": source_positions}
                    else:
                        change["maxItems"] = 0
                    properties["change_positions"] = change
                    scope = "For an edit, identify only old source pieces in change_positions. Preserve all others. "
                properties["preference_overrides"] = {
                    **properties["preference_overrides"],
                    "description": (
                        "Only an explicit temporary exception to a saved preference. Identify it with "
                        "preference_id or type and value. Omit for normal scene, style, color and memory requests. "
                        "No polarity, operation, scope or evidence_text fields."
                    ),
                }
                if self.efficient:
                    properties["when"] = {
                        **properties["when"],
                        "description": (
                            "Omit unless the current request changes the date; use today, tomorrow or YYYY-MM-DD."
                        ),
                    }
                    properties["notes"] = {
                        **properties["notes"],
                        "description": "Only actual user constraints, not speculative garment properties.",
                    }
                parameters["properties"] = properties
                brief_spec = replace(
                    brief_spec, parameters=parameters,
                    description=(
                        "Create or edit a complete outfit only when requested; never for chat or lookup. "
                        + scope
                        + "Use goal, scene, when and notes for ordinary outfit requirements. "
                        "Omit unrelated optional fields. preference_overrides never records a preference; "
                        "only explicit temporary exceptions to saved preferences, "
                        "with type and value or preference_id. "
                        "Evidence_text is optional; if included it must quote the current message exactly."
                        + (" Omit when unless the user changes the date. target_date is accepted only if offered."
                           if self.efficient else "")
                    ),
                )
            tools.insert(0, AskTool(
                spec=replace(brief_spec, max_successful_calls=1, setup_optional=optional_design),
                handler=self.update_design_brief,
            ))
        self.agent_actions = agent_actions
        if agent_actions is not None:
            tools = [*agent_actions.tools(), *tools]
        self.registry = ToolRegistry(
            [] if self.conversation_only else tools,
            timeout_ms=max(1, int(get_settings().ASK_TOOL_TOTAL_TIMEOUT_SECONDS * 1000)),
        )

    @property
    def prompt_context(self) -> str:
        if self.compact:
            return self._compact_prompt_context()
        details = (
            f"\nLocal date: {self.today.isoformat()}."
            "\nUse the already supplied wardrobe positions when sufficient. "
            "Compare known pieces directly; search only for missing evidence. "
            "Do not repeat a search that already returned the needed positions."
        )
        if self.single_piece_only:
            details += (
                "\nThe current request explicitly limits this turn to one piece. "
                "Return one verified wardrobe position with item_advice, or general with no positions. "
                "Do not propose or validate a complete outfit. Use at most one weather lookup: "
                "choose now only for explicitly current conditions; otherwise use the requested day/forecast. "
                "Never query both current and daily weather for the same recommendation. "
                "If wardrobe search is necessary, combine category, title and style filters in one broad query; "
                "do not issue a second search for the same single-piece recommendation."
            )
        else:
            details += (
                " Keep full-outfit validation and requested weather checks unchanged."
                " If two genuinely useful alternatives exist, use alternative_positions in the SAME"
                " validate_outfit call, especially for a comparison or a trade-off request."
                " First means positions; second means comparison.other_positions."
                " Compare only the recorded dimensions; a higher formality value means more formal, not better."
                " Choose an exact independently verified set, never mix sets."
                " Do not invent a second outfit, extra provider calls, body proportions or an overall beauty score."
            )
        policy = current_ask_execution_policy()
        if (
            self.design_constraints is not None and policy is not None
            and policy.policy_version in DESCRIPTION_POLICY_VERSIONS
        ):
            details += (
                "\nGround item descriptions in recorded attributes. Season tags and materials do not establish "
                "a temperature rating, insulation, waterproofness or personal comfort. "
                "Do not guarantee these properties. For weather-sensitive outfits the server will describe "
                "the final selected pieces and evidence limits from verified wardrobe records."
            )
        if self.weather_required:
            details += (
                "\nThe user explicitly requested actual weather evidence. After confirming the design brief, "
                "look up the requested date and city before proposing or validating an outfit. "
                "If the weather cannot be verified, do not claim a weather-adapted recommendation. "
                "Never substitute another date or city."
            )
        if self.direct_material_verification:
            details += (
                "\nThe user explicitly asks to verify a complete indoor outfit. "
                "Use the supplied wardrobe positions and the reference observations, without copying unowned garments. "
                "Call validate_outfit on the exact proposed set before answering. "
                "Copy the approved positions exactly; explain any differences from the reference. "
                "If a complete set cannot be checked, return general with no positions."
            )
        if self.authoritative_date is not None:
            details += (
                f" The server resolved the user's explicit outfit date to {self.authoritative_date.isoformat()}. "
                "This date is authoritative; do not recalculate it from today, replace it, or put another date "
                "in the new goal or notes. You can omit when and target_date from update_design_brief; "
                "if you include target_date, echo the exact resolved ISO date."
            )
        if self.requested_date is not None:
            details += f" Requested outfit date: {self.requested_date.isoformat()}."
        if self.requested_occasion is not None:
            details += f" Requested occasion: {self.requested_occasion.value}."
        if self.design_constraints is not None and self.modified_category_tendencies:
            category_labels = {
                "top": "上装", "bottom": "下装", "outerwear": "外套",
                "dress": "连衣裙", "shoes": "鞋履",
            }
            repeated = [
                f"{category_labels[category]}（{count} 次独立设计）"
                for category, count in self.modified_category_tendencies
            ]
            details += (
                "\nRepeated Designer adjustments in the last 14 days (behavioral flexibility cue only, not a dislike): "
                + "、".join(repeated)
                + "。当本轮目标和衣橱条件允许时，可以为这些类别准备更有区分度的备选；"
                "这不是负面偏好，不得覆盖当前请求、保留项或锁定项。"
            )
        if self._candidate_snapshot_sampled:
            details += (
                "\nThe initial wardrobe positions are a season-aware, category-balanced SAMPLE, not the whole "
                "wardrobe. Use them first. If the current request needs a missing named item or attribute, "
                "use one focused search for the missing evidence instead of assuming it does not exist. "
                "Never claim all wardrobe items were examined."
            )
        if self.design_constraints is not None:
            brief = self.design_constraints.model_dump(mode="json", exclude={
                "inspiration_id", "locked_item_ids", "excluded_item_ids", "preference_overrides"
            })
            brief["goal"] = sanitize_llm_text(self.design_constraints.goal or "", max_len=600)
            brief["target_style"] = sanitize_llm_text(self.design_constraints.target_style or "", max_len=120)
            brief["notes"] = [sanitize_llm_text(note, max_len=240) for note in self.design_constraints.notes]
            brief["current_positions"] = [self._known_positions[ident] for ident in self.current_outfit_ids
                                          if ident in self._known_positions]
            brief["locked_positions"] = [
                self._known_positions[ident] for ident in self.design_constraints.locked_item_ids
                if ident in self._known_positions
            ]
            details += "\nDesign session: " + json.dumps(brief, ensure_ascii=False)
            if self.optional_design:
                details += (
                    "\nThis saved design is optional context, NOT a mode or an instruction to continue it. "
                    "For chat, feelings, preference statements and general questions answer directly using "
                    "general with empty references. For garment lookup or partial advice use search_wardrobe "
                    "and item_advice as appropriate; no design setup is needed. "
                    "Use the current request, not the previous outfit, to decide whether to activate design. "
                    "For a new complete outfit or a requested change to the saved outfit, call update_design_brief "
                    "before validate_outfit. Only activated and verified outfits can create a new version."
                )
                details += "\nFor an activated design, call update_design_brief before validation. "
            else:
                details += "\nFor a design, call update_design_brief first, before weather, search or validation. "
            details += ("The current user message is the source of truth; omit evidence_text unless you provide "
                        "an exact quote. "
                        "Set when only if this turn requests a new date. "
                        "Treat earlier trip dates as history and use the current design date for this outfit. "
                        "The task_plan returned by update_design_brief is binding. Preserve preserved_positions "
                        "and locked_positions; replace change_positions; flexible_positions may be retained or "
                        "replaced only inside target_slots. Include a new wearable item for every "
                        "required_target_slots entry. When minimum_replacement_count is positive, include at least "
                        "that many new items from target_slots. Never change a locked piece. "
                        "Use the wardrobe positions already "
                        "provided and search only if they are insufficient. When validate_outfit is the only "
                        "offered tool, check the exact set now if you have a candidate. If validation rejects "
                        "it, use the reason to adjust the affected slots with eligible wardrobe pieces and "
                        "validate the adjusted set. "
                        "Exploration describes a temporary experiment, not a durable preference. A style request "
                        "must shape the actual garment attributes and selection. If the wardrobe cannot achieve "
                        "it, explain the concrete gap. New complete results are drafts; do not claim adoption, "
                        "wear, favorite or image generation. Users adopt with the visible Use this outfit action.")
        return details

    def _compact_prompt_context(self) -> str:
        if self.conversation_only:
            return (
                "\nConversation or preference acknowledgment only. "
                "Wardrobe evidence is intentionally omitted. No tools or design writes."
            )
        details = (
            f"\nLocal date: {self.today.isoformat()}. Candidate items are numbered from 1; they may be a "
            "SAMPLE, not the whole wardrobe. Use supplied attributes before searching. "
            "Read weather only when relevant; never guess actual weather or substitute city/date."
        )
        if self.read_only:
            return details + " The current request explicitly forbids design mutations; no outfit setup or validation."
        if self.single_piece_only:
            return details + " The user requests one piece only; no outfit setup or validation."
        if self.design_constraints is None:
            return details
        brief = self.design_constraints.model_dump(mode="json", exclude={
            "inspiration_id", "locked_item_ids", "excluded_item_ids", "preference_overrides",
        })
        brief["goal"] = sanitize_llm_text(self.design_constraints.goal or "", max_len=600)
        brief["notes"] = [sanitize_llm_text(note, max_len=240) for note in self.design_constraints.notes]
        brief["target_style"] = sanitize_llm_text(self.design_constraints.target_style or "", max_len=120)
        brief["current_positions"] = [
            self._known_positions[ident] for ident in self.item_ids if ident in self.current_outfit_ids
        ]
        brief["locked_positions"] = [
            self._known_positions[ident] for ident in self.design_constraints.locked_item_ids
            if ident in self._known_positions
        ]
        details += "\nDesign session: " + json.dumps(brief, ensure_ascii=False, separators=(",", ":"))
        details += (
            "\nSaved design is optional context, NOT a mode. Direct chat or queries need no setup. "
            "Activate update_design_brief only for a requested new outfit or change; a preference statement "
            "uses stated_preferences instead. Preserve the task plan's locked and unchanged positions; "
            "replace requested slots only. Validate the exact outfit, never mix two verified sets. "
            "Use alternative_positions in the same validation when a real comparison is requested. "
            "If required weather is unavailable, do not present a weather-verified outfit. "
            "Season/material tags don't establish warmth, waterproofness or comfort. "
            "Do not claim adoption or wear; verified outfits are drafts."
        )
        if self.grounded_voice:
            if self.ranked_preflight and self.optional_design:
                details += (
                    " After successful validation, write a natural reply for this person and occasion. "
                    "Use [[item:N]] for each garment you name (N is its verified position). "
                    "The server renders those garment names. Explain your actual styling judgment in your own "
                    "words, not a list of records. Do not invent physical properties, pieces, or weather. "
                    "A casual formality score is advisory, not an exact dress code; respect explicit user "
                    "constraints and use your judgment. General replies do not need item markers."
                )
            else:
                details += (
                    " Once an outfit is verified, return its exact selected positions and a concise answer. "
                    "The server will describe the selected garments and real changes using recorded facts. "
                    "Do not invent performance claims or add other garments. General replies stay conversational."
                )
        if self.style_evidence and self.optional_design:
            details += (
                " Make a deliberate style choice based on purpose, palette, recorded fit intent, "
                "materials and style tags. "
                "Explain the visual relationship or trade-off that matters, not the list of items. "
                "One or two useful observations are often enough; expand only when the request benefits. "
                "Use garment names sparingly and don't repeat attributes adjacent to a name marker. "
                "Unknown fit, cut, closure, body shape and comfort remain unknown; if a styling technique depends on "
                "them, make it conditional. Do not claim the user lacks or owns other pieces from a sample. "
                "For mixed edits, use the independently authorized scope in the returned task plan."
            )
        elif self.narrative_execution and self.optional_design:
            details += (
                " The garment marker is the name, not a suffix: write [[item:2]], not 'white [[item:2]]'. "
                "Give your own styling judgment connected to this person's purpose: why the colors or style "
                "work together, what you changed and why, and useful ways to wear the selected pieces. "
                "The cards already show the items; don't merely list them. Don't assert unmeasured comfort "
                "or performance, or present an unselected item as part of the look. Match the user's language "
                "and level of detail. Use ordinary conversation for general replies."
            )
        elif self.quality_execution and self.optional_design:
            details += (
                " Write idiomatic Chinese if the user writes Chinese. For a garment marker [[item:N]], "
                "do not repeat its color, material or name outside the marker. Explain changes based on "
                "the exact before/after selections. Do not say a layer was removed if it wasn't there, "
                "and do not mention another owned piece unless it was actually selected. "
                "A rejected check is evidence to reconsider, not an instruction to retry unchanged."
            )
        if self.scoped_setup:
            details += (
                " Use only the necessary brief fields. Normal outfit requirements belong in goal, scene or notes, "
                "not preference_overrides. "
                + ("For a new outfit, omit change_positions."
                   if not self.current_outfit_ids else
                   "When editing, change_positions are old pieces to replace, never the replacement candidates.")
            )
        if self.authoritative_date is not None:
            details += (
                f" The server resolved the user's explicit outfit date to {self.authoritative_date.isoformat()}. "
                "Use exactly this date for design; omit when or echo target_date."
            )
        if self.modified_category_tendencies:
            details += (
                " Repeated adjustments may suggest flexible slots, never override an explicit lock or preference."
            )
        return details

    async def update_design_brief(self, raw: dict[str, Any]) -> ToolResult:
        if self.agent_actions and (self.agent_actions.choice or self.agent_actions.lookup):
            return ToolResult({"error": "another action selected"}, "")
        if self.design_constraints is None:
            return ToolResult({"error": "no design session"}, "")
        try:
            args = (
                _DateBoundBriefArgs.model_validate(raw) if self.authoritative_date is not None
                else _BriefArgs.model_validate(raw)
            )
            # The server already holds the exact current user message. Do not make
            # the model echo it just to pass setup validation; if it supplies a
            # shorter evidence quote, keep the exact-substring check.
            if args.evidence_text is not None and args.evidence_text not in self.question:
                return ToolResult({"error": "evidence must be an exact quote from the current message"}, "")
            changes = _positions(args.change_positions, len(self.item_ids), limit=8)
            if changes is None or not {self.item_ids[pos - 1] for pos in changes}.issubset(self.current_outfit_ids):
                return ToolResult({"error": "change_positions must identify current outfit pieces"}, "")
            values = self.design_constraints.model_dump()
            for name in ("goal", "target_style", "exploration", "notes", "scene"):
                value = getattr(args, name)
                if value is not None:
                    values[name] = value
            for name in ("locked", "excluded"):
                raw_positions = getattr(args, f"{name}_positions")
                if raw_positions is not None:
                    positions = _positions(raw_positions, len(self.item_ids), limit=100)
                    if positions is None:
                        return ToolResult({"error": "unknown item position"}, "")
                    values[f"{name}_item_ids"] = [self.item_ids[pos - 1] for pos in positions]
            if args.preference_overrides is not None:
                values["preference_overrides"] = [entry.model_dump() for entry in args.preference_overrides]
            if args.when is not None:
                target = _args_date(args.when, self.today)
                if target is None or target < self.today:
                    return ToolResult({"error": "use today or a future date"}, "")
                values["target_date"] = target
            if self.authoritative_date is not None:
                if (
                    (args.when is not None and values["target_date"] != self.authoritative_date)
                    or (isinstance(args, _DateBoundBriefArgs) and args.target_date is not None
                        and args.target_date != self.authoritative_date.isoformat())
                    or any(
                        contains_conflicting_iso_date(value, self.authoritative_date)
                        for value in [args.goal or "", *(args.notes or [])]
                    )
                ):
                    return ToolResult({
                        "error": "use the resolved requested date",
                        "target_date": self.authoritative_date.isoformat(),
                    }, "")
                values["target_date"] = self.authoritative_date
            values["target_date"] = values.get("target_date") or self.today
            if self.optional_design and values["target_date"] < self.today:
                return ToolResult({"error": "use today or a future date"}, "")
            if args.preference_overrides is None and (
                values["target_date"] != self.design_constraints.target_date
                or values.get("scene") != self.design_constraints.scene
            ):
                values["preference_overrides"] = []
            candidate = StylingConstraints.model_validate(values)
        except ValidationError:
            return ToolResult({"error": "invalid design brief"}, "")
        selected_change_ids = [self.item_ids[position - 1] for position in changes]
        pinned_payload = await load_designer_task_plan()
        if pinned_payload is not None:
            try:
                plan = DesignerTaskPlan.model_validate(pinned_payload)
            except ValidationError as exc:
                raise ToolReplayUnsafe("pinned Designer task plan does not match its schema") from exc
            expected_request = hashlib.sha256(self.question.encode("utf-8")).hexdigest()
            pinned_source_ids = {uuid.UUID(item_id) for item_id in plan.source_item_ids}
            pinned_locked_ids = {uuid.UUID(item_id) for item_id in plan.locked_item_ids}
            if not (pinned_source_ids | pinned_locked_ids).issubset(self._item_categories):
                raise ToolReplayUnsafe("a pinned Designer wardrobe item is no longer available")
            current_source_categories = {
                str(item_id): self._item_categories[item_id] for item_id in pinned_source_ids
            }
            current_locked_categories = {
                str(item_id): self._item_categories[item_id] for item_id in pinned_locked_ids
            }
            policy = current_ask_execution_policy()
            expected_budget = (
                DesignerPlanBudget(
                    provider=policy.provider,
                    model=policy.model,
                    route_mode=policy.route_mode,
                    route_reason=policy.route_reason,
                    complexity_score=policy.complexity_score,
                    policy_version=policy.policy_version,
                    max_rounds=policy.max_rounds,
                    max_total_tokens=policy.max_total_tokens,
                    max_output_tokens_per_round=policy.max_output_tokens_per_round,
                    timeout_seconds=policy.timeout_seconds,
                )
                if policy is not None else None
            )
            if (
                plan.request_sha256 != expected_request
                or plan.execution_id != current_provider_correlation_id()
                or plan.budget != expected_budget
                or pinned_source_ids != self.current_outfit_ids
                or plan.source_item_categories != current_source_categories
                or set(plan.locked_item_ids) != {str(item_id) for item_id in candidate.locked_item_ids}
                or plan.locked_item_categories != current_locked_categories
                or set(plan.excluded_item_ids) != {str(item_id) for item_id in candidate.excluded_item_ids}
                or not set(selected_change_ids).issubset(
                    {uuid.UUID(item_id) for item_id in plan.change_item_ids}
                )
            ):
                raise ToolReplayUnsafe("pinned Designer task plan no longer matches the replayed request")
            candidate = candidate.model_copy(update={
                "locked_item_ids": [uuid.UUID(item_id) for item_id in plan.locked_item_ids],
                "excluded_item_ids": [uuid.UUID(item_id) for item_id in plan.excluded_item_ids],
            })
        else:
            try:
                plan = build_designer_task_plan(
                    question=self.question,
                    item_categories=self._item_categories,
                    current_outfit_ids=list(self.current_outfit_ids),
                    selected_change_ids=selected_change_ids,
                    locked_item_ids=list(candidate.locked_item_ids),
                    excluded_item_ids=list(candidate.excluded_item_ids),
                    redesign_all=args.redesign_all,
                    execution_id=current_provider_correlation_id(),
                    budget=current_ask_execution_policy(),
                )
            except ValueError as exc:
                return ToolResult({"error": "task_plan_conflicts_with_user_scope", "reason": str(exc)}, "")
        await record_designer_task_plan(plan.model_dump(mode="json"))
        if self.preference_memory_enabled:
            async with self._tool_read_session() as tool_session:
                preferences = await read_preference_memory(
                    SqlAlchemyPreferenceMemoryRepository(tool_session), self.user_id,
                    scene=candidate.scene, target_date=candidate.target_date,
                    overrides=[
                        entry.model_dump(mode="json", exclude_none=True) for entry in candidate.preference_overrides
                    ],
                )
            self.effective_preferences = preferences
            self._comparison_preferences = preferences
        self.design_constraints = candidate
        if self.optional_design:
            policy = current_ask_execution_policy()
            self.weather_required = (
                policy is not None and policy.policy_version in WEATHER_EVIDENCE_POLICY_VERSIONS
                and explicit_weather_requirement(self.question)
            )
        self.task_plan = plan
        self.preserved_ids = {uuid.UUID(item_id) for item_id in plan.preserved_item_ids}
        self.excluded_ids = set(candidate.excluded_item_ids)
        self.requested_date = candidate.target_date
        self.requested_occasion = next((scene for scene in FitScene if scene.value == candidate.scene), None)
        self._checked.clear()
        self._incomplete_candidate = None
        self.brief_updated = True
        await report_ask_process(PLAN_ACTIVITY, public_plan_content(plan, committed=False))
        result: dict[str, Any] = {
            "updated": True,
            "preferences": self.effective_preferences,
            "task_plan": {
                "mode": plan.mode,
                "target_slots": plan.target_slots,
                "change_positions": [
                    self._known_positions[uuid.UUID(item_id)] for item_id in plan.change_item_ids
                    if uuid.UUID(item_id) in self._known_positions
                ],
                "preserved_positions": [
                    self._known_positions[uuid.UUID(item_id)] for item_id in plan.preserved_item_ids
                    if uuid.UUID(item_id) in self._known_positions
                ],
                "flexible_positions": [
                    self._known_positions[uuid.UUID(item_id)] for item_id in plan.flexible_item_ids
                    if uuid.UUID(item_id) in self._known_positions
                ],
                "required_target_slots": plan.required_target_slots,
                "minimum_replacement_count": plan.minimum_replacement_count,
                "locked_positions": [
                    self._known_positions[uuid.UUID(item_id)] for item_id in plan.locked_item_ids
                    if uuid.UUID(item_id) in self._known_positions
                ],
                "verification_required": plan.verification_required,
            },
        }
        if self.quality_execution and planned_layer_removal(plan):
            result["task_plan"]["remove_without_replacement"] = ["outerwear"]
        if self.weather_required:
            result["weather_required"] = True
        if self.authoritative_date is not None:
            result["target_date"] = self.authoritative_date.isoformat()
        candidate_sets = self._preflight_design_candidates()
        if self._candidate_snapshot_sampled:
            await report_ask_process(EVIDENCE_ACTIVITY, {
                "stage": "candidate_shortlist", "count": len(self._initial_items),
                "feasible_count": len(candidate_sets),
            })
        if candidate_sets:
            result["candidate_probe"] = {
                "position_sets": candidate_sets,
                **({"sampled": True} if self._candidate_snapshot_sampled else {}),
                "instruction": (
                    "Snapshot feasibility only, NOT a verification. Select or compare suitable sets "
                    "using the current request and references, then call validate_outfit. "
                    "These are examples, not required selections. Do not invent or copy unowned pieces."
                ),
            }
        return ToolResult(result, "Updated your design brief" if self.lang == "en" else "更新了本次穿搭目标")

    def _preflight_design_candidates(self) -> list[list[int]]:
        """Find a few scope-feasible sets in a complete small or bounded sampled snapshot.

        No new DB query and no approval cache entries. The real verification
        re-reads the exact set, checking availability, plan, date and occasion.
        A missing result never forbids the normal evidence/search path.
        """
        policy = current_ask_execution_policy()
        if (
            policy is None or policy.policy_version not in SCHEDULED_DESIGN_POLICY_VERSIONS
            or not (self._candidate_snapshot_complete or self._candidate_snapshot_sampled) or self.task_plan is None
            or self.design_constraints is None or self.design_constraints.scene == "travel"
            or (
                not explicit_indoor_design(self.question)
                and not (
                    self.quality_execution and self._candidate_snapshot_complete
                    and self.current_outfit_ids and not self.weather_required
                    and explicit_outerwear_edit(self.question) is not None
                )
            )
            or self.focused_item_id is not None
        ):
            return []
        # The old sample was selected for today's season. Only a complete
        # snapshot can safely probe a different date without fetching again.
        target = self.requested_date
        ranked_complete = self.ranked_preflight and self._candidate_snapshot_complete and not self.weather_required
        if target is None or target < self.today or (target != self.today and not ranked_complete):
            return []
        if self._candidate_snapshot_sampled or ranked_complete:
            return plan_feasible_sets(
                self._initial_items, self._known_positions, target=target, excluded=self.excluded_ids,
                question=self.question, target_style=self.design_constraints.target_style,
                preferences=self._comparison_preferences,
                feasible=lambda look: self._task_plan_violation(look) is None
                and not _outfit_issues(look, target, self.requested_occasion, None, soft_casual=self.soft_casual),
            )
        eligible = [
            item for item in self._initial_items
            if item.id not in self.excluded_ids and item.deleted_at is None
            and item.status == WardrobeItemStatus.WEARABLE.value
            and item.fit_status != FitStatus.NO_LONGER_FITS.value
            and item.category in _CORE_CATEGORIES
        ]
        # At most 12 input items (4096 subsets); no unbounded cartesian search.
        # Keep representative short sets. The model still chooses by style.
        sets: list[list[int]] = []
        for size in range(2, min(5, len(eligible)) + 1):
            for combination in combinations(eligible, size):
                items = list(combination)
                if (
                    self._task_plan_violation(items) is None
                    and not _outfit_issues(items, self.today, self.requested_occasion, None)
                ):
                    sets.append(sorted(self._known_positions[item.id] for item in items))
                    if len(sets) == 4:
                        return sets
        return sets

    def candidate_fingerprint(self) -> str:
        return position_fingerprint(self.item_ids)

    async def execute_with_identity(self, name: str, arguments: dict[str, Any]) -> ToolResult:
        result = await self.registry.execute(name, arguments)
        return replace(result, replay_context_sha256=self.candidate_fingerprint())

    def _tool_read_session(self) -> AsyncSession:
        # A provider's total deadline may cancel a DB query. Use an independent
        # connection so asyncpg cancellation cannot poison the request transaction
        # needed by final verification, fallback and persistence.
        factory = current_ask_tool_read_factory()
        if factory is not None:
            return factory()
        # Legacy non-Durable calls retain their independent read session.
        bind = self.session.bind
        assert bind is not None
        return AsyncSession(bind=bind.engine if isinstance(bind, AsyncConnection) else bind, expire_on_commit=False)

    def _owned_items(self) -> Select[tuple[WardrobeItem]]:
        return select(WardrobeItem).where(
            WardrobeItem.user_id == self.user_id,
            WardrobeItem.deleted_at.is_(None),
            WardrobeItem.id.not_in(self.excluded_ids),
        )

    async def search_wardrobe(self, raw: dict[str, Any]) -> ToolResult:
        if self.design_constraints is not None and not self.brief_updated and not self.optional_design:
            return ToolResult({"error": "update_design_brief first"}, "")
        try:
            args = (_MaterialSearchArgs if self.compact else _SearchArgs).model_validate(raw)
        except ValidationError:
            return ToolResult({"error": "invalid search filters"}, "")
        query = self._owned_items().where(WardrobeItem.status == args.status.value)
        if args.fit_status is not None:
            query = query.where(WardrobeItem.fit_status == args.fit_status.value)
        elif args.status == WardrobeItemStatus.WEARABLE:
            query = query.where(WardrobeItem.fit_status != FitStatus.NO_LONGER_FITS.value)
        if args.category is not None:
            query = query.where(func.lower(WardrobeItem.category) == args.category.lower())
        if args.color:
            query = query.where(func.lower(WardrobeItem.color_main) == args.color.lower())
        material = args.material if isinstance(args, _MaterialSearchArgs) else None
        if material:
            query = query.where(func.lower(WardrobeItem.material) == material.lower())
        # Inventory lookup remains season-independent. A design search must
        # agree with the exact day the validator will use, before SQL LIMIT.
        designing = self.brief_updated and self.design_constraints is not None
        season: str | None = args.season
        if designing and args.status == WardrobeItemStatus.WEARABLE and self.quality_execution:
            target_season = current_season(self.requested_date or self.today)
            if season and season != target_season:
                return ToolResult({
                    "items": [], "target_season": target_season,
                    "instruction": "The requested season conflicts with the target date. Use the target season.",
                }, "")
            season = target_season
        if season:
            query = query.where(or_(
                WardrobeItem.season_tags.is_(None),
                WardrobeItem.season_tags["tags"].is_(None),
                WardrobeItem.season_tags["tags"] == [],
                WardrobeItem.season_tags.contains({"tags": [season]}),
                WardrobeItem.season_tags.contains({"tags": ["all_season"]}),
            ))
        if (
            args.min_formality is not None
            and args.max_formality is not None
            and args.min_formality > args.max_formality
        ):
            return ToolResult({"error": "invalid formality range"}, "")
        if args.min_formality is not None:
            query = query.where(WardrobeItem.formality_score >= args.min_formality)
        if args.max_formality is not None:
            query = query.where(WardrobeItem.formality_score <= args.max_formality)
        if args.text:
            term = args.text
            query = query.where(or_(
                WardrobeItem.title.icontains(term, autoescape=True),
                WardrobeItem.canonical_name.icontains(term, autoescape=True),
                WardrobeItem.sub_category.icontains(term, autoescape=True),
            ))
        search_styles = _style_terms(args.style)
        if tag_filters := search_styles - _VIVID_STYLES:
            query = query.where(or_(
                *(clause for style in sorted(tag_filters) for clause in (
                    WardrobeItem.style_tags.contains({"tags": [style]}),
                    WardrobeItem.style_tags.contains([style]),
                )),
            ))
        active_constraints = self.design_constraints if not self.optional_design or self.brief_updated else None
        exploring = active_constraints is not None and active_constraints.exploration
        rank_by_style = active_constraints is not None or bool(search_styles)
        async with self._tool_read_session() as tool_session:
            rows = list(await tool_session.scalars(
                query.order_by(
                    WardrobeItem.wear_count.asc() if exploring else WardrobeItem.wear_count.desc(),
                    nulls_last(WardrobeItem.last_worn_at.desc()), WardrobeItem.id
                ).limit(80 if rank_by_style else args.limit)
            ))
        negatives: list[dict[str, Any]] = []
        desired_styles: set[str] = set()
        if rank_by_style:
            attributes = {
                "color": "color_main", "material": "material", "fit": "fit_status", "footwear": "sub_category"
            }
            negatives = self.effective_preferences.get("negative", [])
            desired_styles = search_styles | _style_terms(
                active_constraints.target_style if active_constraints is not None else None
            )
            if not desired_styles and (not self.optional_design or self.brief_updated):
                desired_styles = self.reference_styles
            vivid = bool(desired_styles & _VIVID_STYLES)

            def rank(item: WardrobeItem) -> tuple[int, int, int]:
                penalty = sum(1 for pref in negatives if attributes.get(str(pref.get("type")))
                              and str(getattr(item, attributes[str(pref["type"])], "")).casefold()
                              == str(pref.get("value", "")).casefold())
                tags = set(normalize_style_tags(item.style_tags))
                # shortcut: color names approximate vividness; use saturation when garment evidence supports it.
                color_match = vivid and item.color_main.casefold() in BRIGHT_COLORS
                return penalty, -int(color_match), -len(desired_styles & tags)

            rows.sort(key=rank)
            rows = rows[:args.limit]
        results: list[dict[str, Any]] = []
        for item in rows:
            position = self._known_positions.get(item.id)
            if position is None:
                self.item_ids.append(item.id)
                position = self._known_positions[item.id] = len(self.item_ids)
            results.append({"position": position, **_search_fields(item)})
        summary = (
            f"Searched your wardrobe ({len(rows)} shown)"
            if self.lang == "en"
            else f"搜索了衣橱，显示 {len(rows)} 件"
        )
        filters = [
            key for key, present in (
                ("category", args.category), ("color", args.color), ("season", season),
                ("formality", args.min_formality is not None or args.max_formality is not None),
                ("fit", args.fit_status is not None or args.status == WardrobeItemStatus.WEARABLE),
                ("name", args.text), ("style", search_styles or (rank_by_style and desired_styles)),
                ("preference", rank_by_style and negatives),
            ) if present
        ]
        evidence: dict[str, Any] = {
            "stage": "wardrobe_search", "count": len(results), "filters": filters,
        }
        if args.category and args.category.lower() in _CORE_CATEGORIES:
            evidence["category"] = args.category.lower()
        await report_ask_process(EVIDENCE_ACTIVITY, evidence)
        if designing and self.quality_execution and not results and season:
            return ToolResult({
                "items": [], "target_season": season,
                "instruction": (
                    "No eligible match for these filters. Do not reuse a season-rejected piece. "
                    "If this slot is unavailable, give item_advice for eligible pieces only and explain the gap."
                ),
            }, summary)
        return ToolResult({"items": results}, summary)

    def _weather_key(self, args: _WeatherArgs, day: date) -> tuple[date, bool, str]:
        return day, args.when == "now", (args.place or self.location or "").strip()

    def _validation_weather_args(self, args: _OutfitArgs, day: date) -> _OutfitArgs:
        if args.place is not None:
            args = args.model_copy(update={"place": self._place_names.get(args.place.strip(), args.place)})
        contexts = [
            key for key in reversed(self._weather_context)
            if key[0] == day and (args.place is None or key[2] == args.place)
        ]
        if not contexts:
            return args
        latest = contexts[0]
        resolved = args.model_copy(update={"place": latest[2] or None})
        if args.when == "now":
            for key in contexts:
                reading = self._weather.get(key)
                if key[2] == latest[2] and reading is not None and not reading[1]:
                    return resolved.model_copy(update={"when": "now" if key[1] else day.isoformat()})
            return resolved
        # A failed city lookup must not fall back to another city's cached weather.
        return resolved.model_copy(update={"when": "now" if latest[1] else day.isoformat()})

    def _checked_weather(self, args: _WeatherArgs, day: date) -> WeatherInfo | None:
        reading = self._weather.get(self._weather_key(args, day))
        return reading[0] if reading is not None else None

    def _matches_weather(self, args: _WeatherArgs, day: date) -> bool:
        # Explicit actual-weather requests cannot silently degrade to a
        # season-only check. Other requests retain advisory weather semantics.
        matched = self._weather.get(self._weather_key(args, day)) is not None
        return matched or (not self.weather_required and not any(self._weather.values()))

    async def _load_weather(self, args: _WeatherArgs, day: date) -> tuple[WeatherInfo, bool] | None:
        key = self._weather_key(args, day)
        _, current, place = key
        if not place or self.weather is None:
            return None
        if key not in self._weather:
            info = None if current else await self.weather.get_forecast(place, day)
            forecast = info is not None
            if info is None and day == self.today:
                info = await self.weather.get_today(place)
            self._weather[key] = (info, forecast) if info is not None else None
        return self._weather[key]

    async def get_weather(self, raw: dict[str, Any]) -> ToolResult:
        try:
            args = _WeatherArgs.model_validate(raw)
        except ValidationError:
            return ToolResult({"error": "invalid weather arguments"}, "")
        day = _args_date(args.when, self.today)
        if day is None or day < self.today:
            return ToolResult({"error": "date must be today or a future date"}, "")
        key = self._weather_key(args, day)
        self._weather_context.append(key)
        place = key[2]
        if not place:
            if self.weather_required:
                await report_ask_process(EVIDENCE_ACTIVITY, {"stage": "weather_read", "kind": "unavailable"})
            return ToolResult({"error": "no saved location; ask which city"}, "")
        if self.weather_required and self.requested_date is not None and day != self.requested_date:
            await report_ask_process(EVIDENCE_ACTIVITY, {"stage": "weather_read", "kind": "unavailable"})
            return ToolResult({"error": "use the requested date"}, "")
        # Preserve context/alias ordering even when the provider read is
        # reused: A -> B -> A must leave A as the latest validation context.
        was_cached = self._weather.get(key) is not None
        try:
            result = await self._load_weather(args, day)
        except Exception:
            if not self.weather_required:
                raise
            self._weather[key] = None
            result = None
        if result is None:
            await report_ask_process(EVIDENCE_ACTIVITY, {"stage": "weather_read", "kind": "unavailable"})
            return ToolResult(
                {"error": "weather unavailable for this date", "date": day.isoformat(), "place": place}, ""
            )
        info, forecast = result
        await report_ask_process(EVIDENCE_ACTIVITY, {
            "stage": "weather_read", "kind": "forecast" if forecast else "current",
        })
        place_label = sanitize_llm_text(info.location_name or place, max_len=120)
        self._place_names.setdefault(place_label, place)
        condition = sanitize_llm_text(info.condition, max_len=40)
        label = f"{day.isoformat()} {'forecast' if forecast else 'now'}"
        if self.lang != "en":
            label = f"{day.month}月{day.day}日{'预报' if forecast else '实况'}"
        return ToolResult(
            {
                "date": day.isoformat(),
                "place": place,
                "location_name": place_label,
                "kind": "daily_forecast" if forecast else "current",
                "temperature_c": info.temperature_c,
                "condition": condition,
                "rain_probability": info.rain_probability,
                **({} if forecast else {"feels_like_c": info.feels_like_c}),
            },
            f"{place_label} · {label} · {condition + ' ' if condition else ''}{round(info.temperature_c)}°C",
            cache_hit=was_cached,
        )

    async def _fetch_wearable(
        self, positions: list[int], *, session: AsyncSession | None = None,
    ) -> list[WardrobeItem] | None:
        ids = [self.item_ids[pos - 1] for pos in positions]
        rows = await (session or self.session).scalars(
            self._owned_items()
            .where(
                WardrobeItem.id.in_(ids),
                WardrobeItem.status == WardrobeItemStatus.WEARABLE.value,
                WardrobeItem.fit_status != FitStatus.NO_LONGER_FITS.value,
            )
            .execution_options(populate_existing=True)
        )
        by_id = {item.id: item for item in rows}
        return [by_id[item_id] for item_id in ids] if len(by_id) == len(ids) else None

    def _task_plan_violation(self, items: list[WardrobeItem]) -> str | None:
        plan = self.task_plan
        if plan is None or not plan.verification_required:
            return "designer task plan is missing"
        selected_ids = {item.id for item in items}
        category_snapshot = plan.source_item_categories | plan.locked_item_categories
        if any(
            category_snapshot.get(str(item.id)) != item.category
            for item in items if str(item.id) in category_snapshot
        ):
            return "a pinned wardrobe item's category changed after the plan was created"
        required_ids = self.preserved_ids | {uuid.UUID(item_id) for item_id in plan.locked_item_ids}
        if not required_ids.issubset(selected_ids):
            return "retain unchanged and locked pieces"
        if selected_ids & {uuid.UUID(item_id) for item_id in plan.excluded_item_ids}:
            return "excluded pieces cannot be selected"
        if selected_ids & {uuid.UUID(item_id) for item_id in plan.change_item_ids}:
            return "replace the pieces marked for change"
        target_slots = set(plan.target_slots)
        if planned_layer_removal(plan) and any(item.category == "outerwear" for item in items):
            return "remove the outerwear without a replacement"
        if any(item.id not in required_ids and item.category not in target_slots for item in items):
            return "only planned wardrobe slots may change"
        for slot in plan.required_target_slots:
            if not any(
                item.category == slot and item.id not in self.preserved_ids for item in items
            ):
                return f"include an eligible item for the required {slot} slot"
        source_ids = {uuid.UUID(item_id) for item_id in plan.source_item_ids}
        new_target_items = [
            item for item in items
            if item.id not in source_ids and item.category in plan.target_slots
        ]
        if len(new_target_items) < plan.minimum_replacement_count:
            return "replace at least one eligible piece to deliver the requested style refinement"
        return None

    async def _report_check(
        self, stage: str, items: list[WardrobeItem], args: _OutfitArgs, weather: WeatherInfo | None,
    ) -> None:
        criteria = ["wearable", "completeness", "season"]
        if self.design_constraints is not None:
            criteria.append("scope")
        if (
            args.occasion in (FitScene.FORMAL, FitScene.CASUAL)
            and not (self.soft_casual and args.occasion == FitScene.CASUAL)
            and any(item.formality_score is not None for item in items)
        ):
            criteria.append("occasion")
        if weather is not None:
            criteria.append("weather")
        await report_ask_process(EVIDENCE_ACTIVITY, {
            "stage": stage, "count": len(items), "criteria": criteria,
        })

    def _outfit_evidence(self, items: list[WardrobeItem]) -> OutfitEvidence:
        desired = _style_terms(self.design_constraints.target_style if self.design_constraints else None)
        return outfit_evidence(
            items, desired_styles=desired or self.reference_styles, preferences=self._comparison_preferences,
        )

    def _comparable_candidates(
        self, key: frozenset[int], approval: _CheckedOutfit,
    ) -> list[tuple[frozenset[int], _CheckedOutfit]]:
        # The same requested date, occasion and weather lookup context is
        # required. Keep the latest three alternatives, never run another model.
        context = self._weather_key(approval.args, approval.target)
        return [
            (positions, prior) for positions, prior in reversed(self._checked.items())
            if positions != key and prior.args.occasion == approval.args.occasion
            and self._weather_key(prior.args, prior.target) == context
            and self._matches_weather(prior.args, prior.target)
        ][:3]

    async def _final_comparison(
        self, key: frozenset[int], approval: _CheckedOutfit, items: list[WardrobeItem],
        *, focus_rejected: bool,
    ) -> dict[str, Any] | None:
        selected = self._outfit_evidence(items)
        if selected != approval.evidence:
            return None
        # Re-check the actual alternative, not a stale tool snapshot. At most
        # three small reads, and no additional read for a one-candidate turn.
        for positions, prior in self._comparable_candidates(key, approval):
            try:
                async with asyncio.timeout(2), self._tool_read_session() as tool_session:
                    other = await self._fetch_wearable(sorted(positions), session=tool_session)
            except (TimeoutError, SQLAlchemyError):
                continue
            if other is None or (
                self.design_constraints is not None and self._task_plan_violation(other) is not None
            ):
                continue
            if self.focused_item_id is not None and not focus_rejected and not any(
                item.id == self.focused_item_id for item in other
            ):
                continue
            if _outfit_issues(
                other, prior.target, prior.args.occasion, self._checked_weather(prior.args, prior.target),
                soft_casual=self.soft_casual,
            ):
                continue
            evidence = self._outfit_evidence(other)
            if evidence != prior.evidence:
                continue
            comparison = compare_outfit_evidence(selected, evidence, stage="selected_comparison")
            if comparison is not None:
                return comparison
        return None

    async def _validate_candidate(
        self, positions: list[int], args: _OutfitArgs, day: date, weather: WeatherInfo | None,
    ) -> tuple[list[WardrobeItem] | None, _CheckedOutfit | None, dict[str, Any]]:
        key = frozenset(positions)
        self._checked.pop(key, None)
        args = args.model_copy(update={"positions": positions, "alternative_positions": None})
        async with self._tool_read_session() as tool_session:
            items = await self._fetch_wearable(positions, session=tool_session)
        if items is None:
            await report_ask_process(EVIDENCE_ACTIVITY, {"stage": "candidate_rejected", "reason": "unavailable_item"})
            return None, None, {"error": "one or more pieces cannot be worn"}
        if self.design_constraints is not None:
            violation = self._task_plan_violation(items)
            if violation is not None:
                await report_ask_process(EVIDENCE_ACTIVITY, {"stage": "candidate_rejected", "reason": "scope"})
                return None, None, {"error": violation}
        issues = _outfit_issues(items, day, args.occasion, weather, soft_casual=self.soft_casual)
        if issues:
            reason = {
                "conflicting outfit slots": "conflicting_slots",
                "includes out-of-season pieces": "season",
                "not formal enough": "occasion", "too formal": "occasion",
            }.get(str(issues.get("error")))
            if reason is None and issues.get("missing_categories"):
                reason = "weather" if (
                    issues["missing_categories"] == ["outerwear"]
                    and weather is not None and weather.feels_like_c < COLD_FEELS_LIKE_C
                ) else "missing_piece"
            if reason is not None:
                await report_ask_process(EVIDENCE_ACTIVITY, {"stage": "candidate_rejected", "reason": reason})
            if self.quality_execution and reason in ("season", "missing_piece"):
                conflicts = [
                    pos for pos, item in zip(positions, items, strict=True)
                    if not in_season(season_tags_of(item.season_tags), current_season(day))
                ]
                if conflicts:
                    issues["out_of_season_positions"] = conflicts
                    issues["target_season"] = current_season(day)
                issues["repair_instruction"] = (
                    "Replace only incompatible positions using pieces for the target season. "
                    "If the missing slot cannot be filled, return item_advice for the wearable subset, "
                    "state the missing category and do not claim to have saved an outfit."
                )
                if self.optional_design and not self.current_outfit_ids:
                    self._incomplete_candidate = (positions, args, day)
            if self.ranked_preflight and reason == "occasion":
                scores = [item.formality_score for item in items if item.formality_score is not None]
                if scores:
                    issues["formality_check"] = {
                        "mean_recorded_score": round(sum(scores) / len(scores), 2),
                        "scored_count": len(scores),
                        "item_count": len(items),
                        "required": (
                            {"maximum": CASUAL_FORMALITY}
                            if args.occasion == FitScene.CASUAL else {"minimum": BUSINESS_FORMALITY}
                        ),
                    }
                    issues["repair_instruction"] = (
                        "Do not retry the unchanged set. Adjust only authorized pieces using the recorded "
                        "scores. If the requested pieces cannot pass, explain the constraint instead of guessing."
                    )
            return None, None, issues
        approval = _CheckedOutfit(args, day, self._outfit_evidence(items))
        self._checked[key] = approval
        await self._report_check("candidate_validated", items, args, weather)
        return items, approval, {}

    async def validate_outfit(self, raw: dict[str, Any]) -> ToolResult:
        if self.single_piece_only or self.read_only:
            reason = "single_piece_only" if self.single_piece_only else "read_only"
            return ToolResult({"valid": False, "error": reason}, "")
        if self.design_constraints is not None and not self.brief_updated:
            return ToolResult({"valid": False, "error": "update_design_brief first"}, "")
        invalid = ToolResult({"valid": False, "error": "invalid outfit arguments"}, "")
        try:
            contextual_defaults: dict[str, object] = {}
            if self.requested_date is not None:
                contextual_defaults["when"] = self.requested_date.isoformat()
            if self.requested_occasion is not None:
                contextual_defaults["occasion"] = self.requested_occasion
            args = _OutfitArgs.model_validate({**contextual_defaults, **raw})
        except ValidationError:
            return invalid
        positions = _positions(args.positions, len(self.item_ids), limit=8)
        day = _args_date(args.when, self.today)
        if positions is None or day is None or day < self.today:
            return invalid
        key = frozenset(positions)
        self._checked.pop(key, None)
        if self.requested_date is not None and day != self.requested_date:
            return ToolResult({"valid": False, "error": "use the requested date"}, "")
        if self.requested_occasion is not None and args.occasion != self.requested_occasion:
            return ToolResult({"valid": False, "error": "use the requested occasion"}, "")
        args = self._validation_weather_args(args, day)
        if not self._matches_weather(args, day):
            return ToolResult({"valid": False, "error": "use the date and place you looked up"}, "")
        weather = self._checked_weather(args, day)
        items, approval, issues = await self._validate_candidate(positions, args, day, weather)
        if items is None or approval is None:
            return ToolResult({"valid": False, **issues}, "")
        result: dict[str, Any] = {
            "valid": True, "positions": positions, "date": day.isoformat(), "weather_checked": weather is not None,
        }
        if self.soft_casual and args.occasion == FitScene.CASUAL:
            scores = [item.formality_score for item in items if item.formality_score is not None]
            if scores:
                result["style_advisory"] = {
                    "mean_recorded_formality": round(sum(scores) / len(scores), 2),
                    "usual_casual_reference": CASUAL_FORMALITY,
                    "above_reference": sum(scores) / len(scores) > CASUAL_FORMALITY,
                    "instruction": "Advisory only; do not claim a measured dress-code pass.",
                }
        if self.design_constraints is not None or self.direct_material_verification:
            result["reply_kind"] = "outfit"
            result["referenced_items"] = positions
            result["items"] = [
                {"position": pos, **_search_fields(item)} for pos, item in zip(positions, items, strict=True)
            ]
            result["reply_instruction"] = (
                "Copy reply_kind and referenced_items exactly into your final JSON. "
                "Describe only these verified pieces, using their wardrobe attributes."
            )
            if self.quality_execution and self.optional_design:
                selected_ids = {item.id for item in items}
                result["actual_changes"] = {
                    "kept_positions": [
                        pos for pos, item in zip(positions, items, strict=True) if item.id in self.current_outfit_ids
                    ],
                    "added_positions": [
                        pos for pos, item in zip(positions, items, strict=True)
                        if item.id not in self.current_outfit_ids
                    ],
                    "removed_positions": sorted(
                        self._known_positions[item_id] for item_id in self.current_outfit_ids - selected_ids
                        if item_id in self._known_positions
                    ),
                }
        if (
            self.narrative_execution and self.optional_design and self.design_constraints is not None
            and not climate_description_needed(
                " ".join([self.question, self.design_constraints.goal or "", *self.design_constraints.notes]),
                weather_checked=weather is not None,
            )
        ):
            # This private receipt opts into prose-only repair after a valid
            # checked selection. Climate descriptions keep their existing path.
            result["narration_contract"] = "verified_names_v1"
            if self.style_evidence:
                result["style_evidence"] = verified_style_evidence(
                    dict(zip(positions, items, strict=True)), locale=self.lang,
                )
        if args.alternative_positions is not None:
            other_positions = _positions(args.alternative_positions, len(self.item_ids), limit=8)
            if other_positions is None or frozenset(other_positions) == key:
                result["alternative"] = {"valid": False, "error": "alternative must be a different complete set"}
            else:
                try:
                    async with asyncio.timeout(2):
                        other_items, other, other_issues = await self._validate_candidate(
                            other_positions, args, day, weather,
                        )
                except (TimeoutError, SQLAlchemyError):
                    self._checked.pop(frozenset(other_positions), None)
                    other_items, other, other_issues = None, None, {"error": "alternative verification unavailable"}
                result["alternative"] = (
                    {"valid": True, "positions": other_positions} if other is not None
                    else {"valid": False, **other_issues}
                )
                if self.style_evidence and "style_evidence" in result and other_items is not None:
                    result["alternative"]["style_evidence"] = verified_style_evidence(
                        dict(zip(other_positions, other_items, strict=True)), locale=self.lang,
                    )
        for alternative_positions, alternative in self._comparable_candidates(key, approval):
            comparison = compare_outfit_evidence(
                approval.evidence, alternative.evidence, stage="candidate_comparison",
            )
            if comparison is not None:
                # Only the provider-facing tool result includes turn-local
                # positions; the public ledger receives categorical facts.
                result["comparison"] = {**comparison, "other_positions": sorted(alternative_positions)}
                if self.design_constraints is not None or self.direct_material_verification:
                    result["reply_instruction"] = (
                        "Choose either positions or comparison.other_positions. Copy that exact verified set "
                        "into referenced_items with reply_kind outfit. Never mix the sets."
                    )
                await report_ask_process(EVIDENCE_ACTIVITY, comparison)
                break
        return ToolResult(
            result,
            "Checked outfit" if self.lang == "en" else "检查了搭配",
        )

    async def partial_advice(self) -> tuple[list[WardrobeItem], str] | None:
        """Salvage item advice only from a checked, newly requested selection.

        Re-read ownership and season. A failed comparison, edit, weather
        requirement or locked slot must never turn into a different outfit.
        """
        if (
            self._incomplete_candidate is None or self._checked or self.focused_item_id
            or self.current_outfit_ids or not self.optional_design or not self.brief_updated
            or self.design_constraints is None or self.weather_required or self.task_plan is None
            or self.task_plan.locked_item_ids or self.task_plan.required_target_slots
            or self.task_plan.source_item_ids or self.task_plan.minimum_replacement_count
        ):
            return None
        positions, args, day = self._incomplete_candidate
        if not self._matches_weather(args, day) or (self.requested_date and day != self.requested_date):
            return None
        fresh = await self._fetch_wearable(positions)
        if not fresh or self._task_plan_violation(fresh):
            return None
        kept = [
            (pos, item) for pos, item in zip(positions, fresh, strict=True)
            if in_season(season_tags_of(item.season_tags), current_season(day))
        ]
        categories = [item.category for _, item in kept]
        gaps = missing_first_outfit_slots(categories)
        if not kept or len(gaps) != 1 or gaps[0] not in ("shoes", "top", "bottom"):
            return None
        if len(categories) != len(set(categories)) or (
            "dress" in categories and {"top", "bottom"}.intersection(categories)
        ):
            return None
        if not any(slot in categories for slot in ("top", "bottom", "dress")):
            return None
        weather = self._checked_weather(args, day)
        if weather and weather.feels_like_c < COLD_FEELS_LIKE_C and "outerwear" not in categories:
            return None
        approved = await self.resolve_reply(
            "item_advice", [pos for pos, _ in kept], tools_completed=True, focus_rejected=False,
        )
        if not approved or any(
            item.category != category or not in_season(season_tags_of(item.season_tags), current_season(day))
            for item, category in zip(approved, categories, strict=True)
        ) or self._task_plan_violation(approved):
            return None
        label = {"shoes": "鞋子", "top": "上装", "bottom": "下装"}[gaps[0]]
        explanation = (
            f"These pieces suit the season. I couldn't confirm a matching {gaps[0]} option, "
            "so I haven't saved a complete outfit."
            if self.lang == "en" else
            f"先给你看符合当季的单品。还没选到合适的{label}，这次没有保存成套搭配。"
        )
        return approved, explanation

    async def resolve_reply(
        self, reply_kind: object, raw_positions: object, *, tools_completed: bool, focus_rejected: bool
    ) -> list[WardrobeItem] | None:
        """Return current approved rows, or None to suppress the entire reply."""
        self.selected_comparison = None
        self.selected_description = None
        self.selected_climate_description = False
        positions = _positions(raw_positions, len(self.item_ids))
        if positions is None:
            return None
        if reply_kind == "general":
            return [] if not positions else None
        if self.conversation_only:
            return None
        if self.design_constraints is not None and (
            self.task_plan is None or not self.task_plan.verification_required
        ):
            if not (self.optional_design and not self.brief_updated and reply_kind == "item_advice"):
                return None
        if reply_kind not in ("item_advice", "outfit") or not positions:
            return None
        if self.read_only and reply_kind == "outfit":
            return None
        if self.single_piece_only and (reply_kind != "item_advice" or len(positions) != 1):
            return None
        items = await self._fetch_wearable(positions)
        if items is None:
            return None
        if reply_kind == "outfit" and self.design_constraints is not None:
            if self._task_plan_violation(items) is not None:
                return None
        if reply_kind == "item_advice":
            if self.quality_execution and self.brief_updated and self.design_constraints is not None and any(
                not in_season(season_tags_of(item.season_tags), current_season(self.requested_date or self.today))
                for item in items
            ):
                return None
            if has_first_outfit_core(item.category for item in items):
                return None
            if len(items) <= 8:
                await report_ask_process(EVIDENCE_ACTIVITY, {
                    "stage": "reply_checked", "count": len(items), "criteria": ["wearable"],
                })
            return items
        if self.focused_item_id is not None and not focus_rejected:
            if self.focused_item_id not in {item.id for item in items}:
                return None
        approval = self._checked.get(frozenset(positions)) if tools_completed else None
        if approval is None or not self._matches_weather(approval.args, approval.target):
            return None
        weather = self._checked_weather(approval.args, approval.target)
        if _outfit_issues(items, approval.target, approval.args.occasion, weather, soft_casual=self.soft_casual):
            return None
        await self._report_check("reply_checked", items, approval.args, weather)
        self.selected_comparison = await self._final_comparison(
            frozenset(positions), approval, items, focus_rejected=focus_rejected,
        )
        policy = current_ask_execution_policy()
        if (
            self.design_constraints is not None and policy is not None
            and policy.policy_version in DESCRIPTION_POLICY_VERSIONS
            and climate_description_needed(
                " ".join([self.question, self.design_constraints.goal or "", *self.design_constraints.notes]),
                weather_checked=weather is not None,
            )
        ):
            self.selected_climate_description = True
            self.selected_description = describe_climate_outfit(
                items, locale=self.lang, weather_checked=weather is not None,
                occasion=None if self.soft_casual and approval.args.occasion == FitScene.CASUAL
                else approval.args.occasion, comparison=self.selected_comparison,
                target_date=approval.target if policy.policy_version in DESIGNER_DATE_POLICY_VERSIONS else None,
            )
            await report_ask_process(EVIDENCE_ACTIVITY, {
                "stage": "outfit_limits", "weather_checked": weather is not None,
            })
        elif self.grounded_voice and self.design_constraints is not None and self.task_plan is not None:
            self.selected_description = describe_verified_outfit(
                items, locale=self.lang, previous_item_ids=self.current_outfit_ids,
                previous_categories=self.task_plan.source_item_categories,
                comparison=self.selected_comparison, preferences=self.effective_preferences,
                target_date=self.authoritative_date, describe_removal=self.style_evidence,
            )
        return items

    def render_verified_narration(self, text: object, items: list[WardrobeItem]) -> str | None:
        return render_verified_narration(
            text, {self._known_positions[item.id]: item for item in items}, locale=self.lang,
            style_aware=self.style_evidence,
        )
