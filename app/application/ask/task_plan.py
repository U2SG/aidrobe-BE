"""Deterministic, auditable task plans for one Designer Ask turn."""

from __future__ import annotations

import hashlib
import re
from typing import Literal, Self, cast
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.application.ports.llm_context import (
    QUALITY_EXECUTION_POLICY_VERSIONS,
    SCHEDULED_DESIGN_POLICY_VERSIONS,
    STYLE_EVIDENCE_POLICY_VERSIONS,
    AskExecutionPolicy,
)

Slot = Literal["top", "bottom", "outerwear", "dress", "shoes"]
PlanMode = Literal["local_adjustment", "additive_refinement", "full_redesign"]

_SLOT_ORDER: tuple[Slot, ...] = ("top", "bottom", "outerwear", "dress", "shoes")
_SEPARATE_SLOTS: frozenset[Slot] = frozenset({"top", "bottom"})
_SLOT_PATTERNS: dict[Slot, re.Pattern[str]] = {
    "top": re.compile(
        r"上衣|上装|衬衫|T恤|\b(?:tops?|shirts?|blouses?|sweaters?|tees?)\b",
        re.I,
    ),
    "bottom": re.compile(
        r"裤子|长裤|牛仔裤|短裤|裙子|下装|\b(?:bottoms?|pants|trousers|jeans|shorts|skirts?)\b",
        re.I,
    ),
    "outerwear": re.compile(
        r"外套|大衣|夹克|风衣|羽绒服|外搭|\b(?:outerwear|coats?|jackets?|trench coats?)\b",
        re.I,
    ),
    "dress": re.compile(r"连衣裙|裙装|\bdresses?\b", re.I),
    "shoes": re.compile(
        r"鞋子|鞋|球鞋|运动鞋|靴子|凉鞋|\b(?:shoes?|sneakers?|boots?|sandals?|footwear)\b",
        re.I,
    ),
}
_CHANGE_VERBS = re.compile(
    r"换|替换|更换|改成|调整|重新设计|设计(?!师)|"
    r"重搭|重新搭|挑选|选一|换成|"
    r"\b(?:replace|swap|change|adjust|switch|make|redesign|rebuild)\b",
    re.I,
)
_ADDITIVE_ACTION = (
    r"(?:加上|加一|加件|加双|增加|补充|添一|搭配加|加)"
    r"(?=\s*(?:一件(?:外套|大衣|夹克|风衣|羽绒服|外搭|上衣|衬衫|T恤|卫衣|毛衣)"
    r"|件(?:外套|大衣|夹克|风衣|羽绒服|外搭|上衣|衬衫|T恤|卫衣|毛衣)"
    r"|一双(?:鞋|球鞋|运动鞋|靴子|凉鞋)|双(?:鞋|球鞋|运动鞋|靴子|凉鞋)"
    r"|一条(?:裤子|长裤|牛仔裤|短裤|裙子)|条(?:裤子|长裤|牛仔裤|短裤|裙子)"
    r"|外套|大衣|夹克|风衣|羽绒服|外搭|上衣|衬衫|T恤|卫衣|毛衣|"
    r"鞋子|鞋|球鞋|运动鞋|靴子|凉鞋|裤子|长裤|牛仔裤|短裤|裙子|连衣裙))"
    r"|\b(?:add|include|layer on)\s+(?:(?:a|an|the)\s+)?"
    r"(?:coat|jacket|outerwear|top|shirt|sweater|pants|trousers|skirt|dress|shoes|sneakers|boots)\b"
)
_ADDITIVE_VERBS = re.compile(_ADDITIVE_ACTION, re.I)
_NEGATION = r"(?:不要|不想|不需要|无需|不必|不能|不应|不|别|\b(?:do not|don't|never|no need to)\b)"
_CHANGE_ACTION = (
    r"(?:换|替换|更换|改成|调整|重新设计|设计(?!师)|重搭|重新搭|"
    r"replace|swap|change|adjust|switch|redesign|rebuild)"
)
_NEGATED_CHANGE_BEFORE = re.compile(
    _NEGATION + r"\s*(?:再)?" + _CHANGE_ACTION + r"\s*$",
    re.I,
)
_NEGATED_CHANGE_AFTER = re.compile(
    r"^\s*" + _NEGATION + r"\s*(?:再)?" + _CHANGE_ACTION,
    re.I,
)
_NEGATED_CHANGE_ANY = re.compile(
    _NEGATION + r"\s*(?:再)?" + _CHANGE_ACTION,
    re.I,
)
_NEGATED_PRESERVE_AFTER = re.compile(
    r"^\s*" + _NEGATION + r"\s*(?:再)?(?:保留|保持|维持|keep|preserve|leave)",
    re.I,
)
_NEGATED_ADDITIVE_BEFORE = re.compile(
    _NEGATION + r"\s*(?:再)?" + _ADDITIVE_ACTION + r"\s*$",
    re.I,
)
_NEGATED_ADDITIVE = re.compile(
    _NEGATION + r"\s*(?:再)?" + _ADDITIVE_ACTION,
    re.I,
)
_NEGATED_FULL_REDESIGN = re.compile(
    (
        _NEGATION
        + r"\s*(?:再)?(?:(?:整套|全套|一整套|全身).{0,8})?"
        + r"(?:重新设计|重新搭配|重新搭|重做|从头搭配|从头设计|换一整套|换一套|"
        + r"redesign|rebuild|start over|from scratch)"
        + r"|"
        + _NEGATION
        + r"\s*(?:再)?(?:给我|帮我)?\s*(?:设计|搭配|推荐|做|来).{0,8}"
        + r"(?:一套|一整套|整套|全套)"
        + r"|"
        + _NEGATION
        + r"\s*(?:再)?(?:给我|帮我)?\s*(?:一套|一整套|整套|全套)"
    ),
    re.I,
)
_FULL_REDESIGN = re.compile(
    (
        r"(?:整套|全套|一整套|全身|整个造型|全部).{0,10}"
        r"(?:重新设计|重新搭配|重新搭|换掉|换一套|改造|重做|重搭)|"
        r"(?:重新设计|重新搭配|重新搭一套).{0,8}(?:一套|整套|全套|全身|造型|搭配)|"
        r"(?:给我|帮我|再来|设计|搭配|推荐|做).{0,8}(?:一整套|全套|整套|(?<!下)一套)|"
        r"(?:从头搭配|从头设计|换一整套|换一套|全部重做)|"
        r"\b(?:redesign|rebuild)\s+(?:the\s+)?(?:whole|entire|full)\s+(?:outfit|look)\b|"
        r"\b(?:full|entire|whole)\s+(?:outfit|look)\s+redesign\b|"
        r"\bstart\s+over\b|\bfrom\s+scratch\b"
    ),
    re.I,
)
_PRESERVE_ONLY = re.compile(
    r"保留|保持|不变|维持原样|\b(?:keep|preserve|leave)\b",
    re.I,
)
_BROAD_STYLE_INTENT = re.compile(
    r"更正式|更休闲|更简洁|更有层次|更温柔|更通勤|更保暖|更清爽|更轻松|"
    r"更好看|更协调|更有质感|更利落|更精致|更时髦|更高级|更舒服|更精神|更优雅|"
    r"街头风|通勤风|休闲风|正式风|极简风|复古风|法式风|日系风|美式风|运动风|"
    r"搭配更|整体风格更|整体搭配更|正式一些|正式一点|休闲一些|休闲一点|"
    r"更有氛围|更有氛围感|加一点层次|多一点层次|"
    r"优化整体|改善整体|提升整体|调整整体|调整一版|改一版|优化一版|"
    r"重新搭配一版|再搭配一版|按.{0,12}(?:调整|搭配|换)|"
    r"换个(?:颜色|风格|感觉|色系|搭配)|"
    r"\b(?:more formal|more casual|more elegant|more minimal|more polished|"
    r"style it|make the outfit|improve the outfit|change the style|improve the overall look)\b",
    re.I,
)
_NEXT_OUTFIT_INTENT = re.compile(
    r"下一套|\b(?:next|another|new)\s+(?:outfit|look)\b",
    re.I,
)
_NEGATED_NEXT_OUTFIT = re.compile(
    _NEGATION + r"\s*(?:再)?(?:给我|帮我)?\s*(?:下一套|(?:the\s+)?(?:next|another|new)\s+(?:outfit|look))",
    re.I,
)
_PRESERVE_VERBS = re.compile(
    r"保留|保持|维持原样|不变|\b(?:keep|preserve|leave)\b",
    re.I,
)


_NO_DESIGN_MUTATION = re.compile(
    r"(?:先|暂时|今天|现在)?\s*(?:不想聊|不聊)(?:穿搭|搭配|衣服)"
    r"|(?:先|暂时|今天|现在)?\s*(?:不|别|不要|不用|无需|不必)(?:再)?(?:修改|改动|改|换|调整)"
    r"(?:刚才的|原来的|这套|那套|当前的|现在的|我的|整套|这身)?(?:衣服|搭配|穿搭|造型|整套)"
    r"|(?:只|仅)(?:需要)?(?:记住|告诉我有没有)(?:就好|就行|即可)"
    r"|\b(?:don't|do not|no need to)\s+(?:change|modify|redesign|edit)\s+"
    r"(?:(?:the|this|my|current|previous)\s+)*(?:outfit|look)\b"
    r"|\b(?:don't|do not|not now)\s+(?:want to\s+)?(?:talk about|discuss)\s+(?:clothes|outfits|fashion)\b",
    re.I,
)


def explicit_no_design_mutation(question: str) -> bool:
    """An explicit no-write instruction, not a topic/intent classifier.

    Mixed requests such as 'don't redo everything; replace the shoes' still
    allow scoped design. Quoted examples are not permission directives.
    """
    if re.search(r'[「」『』“”"]|翻译|举例|示例|假设|\b(?:translate|example|suppose)\b', question, re.I):
        return False
    if not _NO_DESIGN_MUTATION.search(question):
        return False
    remainder = _NO_DESIGN_MUTATION.sub("", question)
    return not (
        _requested_slots(remainder, clause_scoped=True)
        or _FULL_REDESIGN.search(remainder)
        or _ADDITIVE_VERBS.search(remainder)
        or _NEXT_OUTFIT_INTENT.search(remainder)
        or re.search(r"帮我(?:搭|选)|怎么穿|穿什么|\bwhat (?:should i|to) wear\b", remainder, re.I)
    )


def explicit_conversation_only(question: str) -> bool:
    """Conservative refinement of explicit no-design scope, not an intent router."""
    if not explicit_no_design_mutation(question):
        return False
    # A mixed request must retain access to evidence. Never infer this scope
    # merely from emotion, a preference statement, or a saved design.
    if re.search(
        r"天气|气温|预报|冷不冷|热不热|查询|查一下|查查|看看|看一下|有没有|多少件|几件|哪一件|"
        r"库存|顺便|同时|另外|再帮|\b(?:weather|forecast|temperature|check|look up|how many|"
        r"do i (?:have|own)|also|as well)\b",
        question, re.I,
    ):
        return False
    chat = re.search(
        r"(?:不想聊|不聊)(?:穿搭|搭配|衣服)|"
        r"\b(?:don't|do not)\s+(?:want to\s+)?(?:talk about|discuss)\s+(?:clothes|outfits|fashion)\b",
        question, re.I,
    )
    invitation = re.search(r"(?:陪我|跟我|和我|随便)(?:聊|说|扯)|\b(?:just chat|chat with me)\b", question, re.I)
    memory_only = re.search(r"(?:记住|记下|记着)(?:就好|就行|即可)|\bjust remember\b", question, re.I)
    preference = re.search(r"喜欢|偏好|讨厌|更爱|\b(?:like|prefer|dislike|preference)\b", question, re.I)
    return bool((chat and invitation) or (memory_only and preference))


class DesignerPlanBudget(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    provider: str
    model: str
    route_mode: str
    route_reason: str
    complexity_score: int = Field(ge=0)
    policy_version: str
    max_rounds: int = Field(gt=0)
    max_total_tokens: int = Field(gt=0)
    max_output_tokens_per_round: int = Field(gt=0)
    timeout_seconds: float = Field(gt=0)


class DesignerTaskPlan(BaseModel):
    """The exact wardrobe scope and verification contract pinned to one Run."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    version: Literal[1] = 1
    execution_id: str | None = None
    request_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    mode: PlanMode
    target_slots: list[Slot]
    source_item_ids: list[str]
    source_item_categories: dict[str, str]
    change_item_ids: list[str]
    preserved_item_ids: list[str]
    flexible_item_ids: list[str]
    required_target_slots: list[Slot]
    locked_item_ids: list[str]
    locked_item_categories: dict[str, str]
    excluded_item_ids: list[str]
    minimum_replacement_count: int = Field(default=0, ge=0, le=5)
    verification_required: Literal[True] = True
    budget: DesignerPlanBudget | None = None

    @model_validator(mode="after")
    def consistent(self) -> Self:
        if self.execution_id is not None and str(UUID(self.execution_id)) != self.execution_id:
            raise ValueError("execution_id must be a canonical UUID")
        for field_name in (
            "source_item_ids", "change_item_ids", "preserved_item_ids",
            "flexible_item_ids", "locked_item_ids", "excluded_item_ids",
        ):
            for item_id in getattr(self, field_name):
                if str(UUID(item_id)) != item_id:
                    raise ValueError(f"{field_name} must contain canonical UUIDs")
        for field_name in (
            "target_slots", "source_item_ids", "change_item_ids",
            "preserved_item_ids", "flexible_item_ids", "required_target_slots",
            "locked_item_ids", "excluded_item_ids",
        ):
            values = getattr(self, field_name)
            if len(values) != len(set(values)):
                raise ValueError(f"{field_name} must be unique")
        if set(self.preserved_item_ids) & set(self.excluded_item_ids):
            raise ValueError("preserved items cannot be excluded")
        if set(self.locked_item_ids) & set(self.excluded_item_ids):
            raise ValueError("locked items cannot be excluded")
        if set(self.change_item_ids) & set(self.locked_item_ids):
            raise ValueError("locked items cannot be changed")
        if set(self.source_item_categories) != set(self.source_item_ids):
            raise ValueError("source item categories must match the pinned source outfit")
        if set(self.locked_item_categories) != set(self.locked_item_ids):
            raise ValueError("locked item categories must match the pinned locks")
        external_locked_categories = {
            self.locked_item_categories[item_id]
            for item_id in set(self.locked_item_ids) - set(self.source_item_ids)
        }
        if external_locked_categories & set(self.target_slots):
            raise ValueError("a target slot cannot be occupied by a locked wardrobe item")
        changed_core_categories = {
            self.source_item_categories[item_id]
            for item_id in self.change_item_ids
            if self.source_item_categories[item_id] in _SLOT_ORDER
        }
        if not changed_core_categories.issubset(self.target_slots):
            raise ValueError("every replaced source slot must be allowed by the plan")
        shared_locked_ids = set(self.locked_item_ids) & set(self.source_item_ids)
        if any(
            self.locked_item_categories[item_id] != self.source_item_categories[item_id]
            for item_id in shared_locked_ids
        ):
            raise ValueError("a locked source item cannot change its pinned category")
        if not set(self.change_item_ids).issubset(self.source_item_ids):
            raise ValueError("only current outfit items can be marked for replacement")
        if set(self.change_item_ids) & set(self.preserved_item_ids):
            raise ValueError("changed items cannot also be preserved")
        if not set(self.preserved_item_ids).issubset(self.source_item_ids):
            raise ValueError("preserved items must belong to the source outfit")
        if not set(self.flexible_item_ids).issubset(self.source_item_ids):
            raise ValueError("flexible items must belong to the source outfit")
        if (
            set(self.change_item_ids) & set(self.flexible_item_ids)
            or set(self.preserved_item_ids) & set(self.flexible_item_ids)
            or set(self.flexible_item_ids) & set(self.locked_item_ids)
            or set(self.flexible_item_ids) & set(self.excluded_item_ids)
        ):
            raise ValueError("changed, preserved and flexible items must be disjoint and safe")
        excluded_source_ids = set(self.excluded_item_ids) & set(self.source_item_ids)
        if not excluded_source_ids.issubset(self.change_item_ids):
            raise ValueError("excluded source items must be marked for change")
        if set(self.source_item_ids) != (
            set(self.change_item_ids) | set(self.preserved_item_ids) | set(self.flexible_item_ids)
        ):
            raise ValueError("every source item must be changed, preserved or flexible")
        locked_source_ids = set(self.locked_item_ids) & set(self.source_item_ids)
        if not locked_source_ids.issubset(self.preserved_item_ids):
            raise ValueError("locked source items must be preserved")
        if not set(self.required_target_slots).issubset(self.target_slots):
            raise ValueError("required target slots must be allowed by the plan")
        if self.minimum_replacement_count > len(self.target_slots):
            raise ValueError("minimum replacements cannot exceed the allowed target slots")
        if self.minimum_replacement_count > len(self.flexible_item_ids):
            raise ValueError("minimum replacements must be supported by flexible source items")
        return self


def _negated_change(text: str, match: re.Match[str]) -> bool:
    context = text[max(0, match.start() - 12):match.end()]
    return _NEGATED_CHANGE_BEFORE.search(context) is not None


def _negated_preserve(text: str, match: re.Match[str]) -> bool:
    context = text[max(0, match.start() - 12):match.end()]
    return re.search(
        _NEGATION + r"\s*(?:再)?(?:保留|保持|维持|keep|preserve|leave)\s*$",
        context,
        re.I,
    ) is not None


_CLAUSE_BOUNDARY = re.compile(r"[,，。；;!?！？\n]")
_COORDINATED_SLOT = "(?:" + "|".join(pattern.pattern for pattern in _SLOT_PATTERNS.values()) + ")"
_COORDINATED_KEEP_AFTER = re.compile(
    r"^\s*(?:(?:和|与|以及|及|、|\band\b)\s*" + _COORDINATED_SLOT + r"\s*)*"
    r"(?:都|均|全部|both|all)?\s*(?:保持原样|保持不变|保持不动|维持原样|不变|unchanged|as-is)",
    re.I,
)


def _slot_context(
    question: str, match: re.Match[str], before_limit: int, after_limit: int, *, clause_scoped: bool,
) -> tuple[str, str]:
    before = question[max(0, match.start() - before_limit):match.start()]
    after = question[match.end():match.end() + after_limit]
    if clause_scoped:
        # A change verb in the preceding clause cannot grant authority to
        # modify pieces named in a subsequent keep/description clause.
        before = _CLAUSE_BOUNDARY.split(before)[-1]
        after = _CLAUSE_BOUNDARY.split(after, maxsplit=1)[0]
    return before, after


def _requested_slots(question: str, *, clause_scoped: bool = False) -> set[Slot]:
    """Recognize a slot only when its nearest instruction changes or adds it."""
    result: set[Slot] = set()
    for slot, pattern in _SLOT_PATTERNS.items():
        for match in pattern.finditer(question):
            before, after = _slot_context(question, match, 20, 16, clause_scoped=clause_scoped)
            change_matches = list(_CHANGE_VERBS.finditer(before))
            preserve_matches = list(_PRESERVE_VERBS.finditer(before))
            last_change = change_matches[-1] if change_matches else None
            last_preserve = preserve_matches[-1] if preserve_matches else None
            change_before = (
                last_change is not None
                and (last_preserve is None or last_change.start() > last_preserve.start())
                and len(before) - last_change.end() <= 16
                and not _negated_change(before, last_change)
            )
            negated_preserve_before = (
                last_preserve is not None and _negated_preserve(before, last_preserve)
            )
            negated_preserve_after = _NEGATED_PRESERVE_AFTER.search(after) is not None
            change_after = (
                re.match(
                    r"^\s*"
                    r"(?:换|替换|更换|改成|调整|重新设计|设计(?!师)|重搭|重新搭|"
                    r"to\s+replace|replace|swap|change|switch|redesign|rebuild)",
                    after,
                    re.I,
                )
                is not None
                and _NEGATED_CHANGE_AFTER.search(after) is None
            )
            additive_context = before + match.group()
            additive_matches = list(_ADDITIVE_VERBS.finditer(additive_context))
            last_additive = additive_matches[-1] if additive_matches else None
            add_before = (
                last_additive is not None
                and len(additive_context) - last_additive.end() <= 8
                and _NEGATED_ADDITIVE_BEFORE.search(
                    additive_context[max(0, last_additive.start() - 12):]
                ) is None
            )
            if (
                change_before or change_after or add_before
                or negated_preserve_before or negated_preserve_after
            ):
                result.add(slot)
                break
    return result


def _preserved_slots(question: str, *, clause_scoped: bool = False) -> set[Slot]:
    """Slots the user explicitly said to keep, including positive preservation."""
    result: set[Slot] = set()
    for slot, pattern in _SLOT_PATTERNS.items():
        for match in pattern.finditer(question):
            before, after = _slot_context(question, match, 24, 24, clause_scoped=clause_scoped)
            change_matches = list(_CHANGE_VERBS.finditer(before))
            preserve_matches = list(_PRESERVE_VERBS.finditer(before))
            last_change = change_matches[-1] if change_matches else None
            last_preserve = preserve_matches[-1] if preserve_matches else None
            negated_change_before = (
                last_change is not None and _negated_change(before, last_change)
            )
            additive_after_preserve = (
                before[last_preserve.end():] + match.group() if last_preserve is not None else ""
            )
            later_additive = (
                last_preserve is not None
                and _ADDITIVE_VERBS.search(additive_after_preserve) is not None
            )
            positive_preserve_before = (
                last_preserve is not None
                and (last_change is None or last_preserve.start() > last_change.start())
                and not later_additive
                and not _negated_preserve(before, last_preserve)
            )
            positive_preserve_after = (
                _COORDINATED_KEEP_AFTER.match(after) is not None if clause_scoped else re.match(
                    r"^\s*(?:保持原样|保持不变|保持不动|维持原样|不变|unchanged|as-is)",
                    after,
                    re.I,
                ) is not None
            )
            if (
                negated_change_before
                or _NEGATED_CHANGE_AFTER.search(after)
                or positive_preserve_before
                or positive_preserve_after
            ):
                result.add(slot)
                break
    return result


# A narrow, clause-local authorization for adding/removing an optional layer.
# Garment attributes between the verb and the layer noun do not change scope.
_LAYER_NOUN = r"(?:外套|大衣|夹克|风衣|羽绒服|外搭)"
_LAYER_ADD = re.compile(
    r"(?:加上|增加|添|加)(?:一?件)?[一-鿿]{0,10}?" + _LAYER_NOUN + r"(?:吧|就好|即可)?$"
)
_LAYER_REMOVE = re.compile(
    r"(?:去掉|脱掉|拿掉|移除|取消|不要|不用|不需要|不穿|不加)"
    r"(?!\s*(?:再)?(?:加|增加|添|换|更换|保留))"
    r"(?:这件|那件|一件)?[一-鿿]{0,10}?" + _LAYER_NOUN + r"(?:了|吧)?$"
    r"|" + _LAYER_NOUN + r"(?:就)?(?:不用了|不要了|不需要了|去掉|脱掉|拿掉|取消了)(?:吧)?$"
)
_LAYER_NEGATION = re.compile(r"(?:不要|不用|不需要|别|不想|不能|无需|不必|不)\s*(?:再)?$")


def explicit_outerwear_edit(question: str) -> Literal["add", "remove"] | None:
    """Authorize only a clear layer operation, not a hypothetical or quotation."""
    if re.search(r'[「」『』“”"]|翻译|举例|示例|假设|如果|要不要|能不能|是否|怎么样|[?？]', question):
        return None
    actions: set[Literal["add", "remove"]] = set()
    for raw_clause in _CLAUSE_BOUNDARY.split(question):
        clause = raw_clause.strip()
        removal = _LAYER_REMOVE.search(clause)
        addition = _LAYER_ADD.search(clause)
        if (
            removal and not _LAYER_NEGATION.search(clause[:removal.start()])
            and not _NEGATED_ADDITIVE.search(clause)
        ):
            actions.add("remove")
        if addition and not _LAYER_NEGATION.search(clause[:addition.start()]):
            actions.add("add")
    return next(iter(actions)) if len(actions) == 1 else None


def is_outerwear_removal_plan(plan: DesignerTaskPlan) -> bool:
    """The new plan encodes removal with a changed slot and no required replacement.

    No extra serialized fields: historical plan digests and replay stay unchanged.
    """
    return (
        plan.budget is not None and plan.budget.policy_version in QUALITY_EXECUTION_POLICY_VERSIONS
        and plan.mode == "local_adjustment" and plan.target_slots == ["outerwear"]
        and not plan.required_target_slots and bool(plan.change_item_ids)
        and all(plan.source_item_categories[item] == "outerwear" for item in plan.change_item_ids)
    )


def planned_layer_removal(plan: DesignerTaskPlan) -> bool:
    """Derive the optional-layer operation from the pinned scope, not provider prose."""
    if is_outerwear_removal_plan(plan):
        return True
    return (
        plan.budget is not None and plan.budget.policy_version in STYLE_EVIDENCE_POLICY_VERSIONS
        and plan.mode == "local_adjustment" and "outerwear" in plan.target_slots
        and "outerwear" not in plan.required_target_slots
        and not plan.minimum_replacement_count
        and not plan.flexible_item_ids
        and any(plan.source_item_categories[item] == "outerwear" for item in plan.change_item_ids)
    )


def _composable_layer_edit(question: str) -> tuple[Literal["add", "remove"], set[Slot]] | None:
    """Compose independently authorized clauses without granting model-selected scope.

    Reuse the existing action and preservation grammar. A second independently
    expressed change must be supported by its own clause; neither a quoted
    example nor an ambiguous sentence grants new edit authority.
    """
    layer = explicit_outerwear_edit(question)
    if layer is None or _FULL_REDESIGN.search(question):
        return None
    replacements: set[Slot] = set()
    layer_count = 0
    for raw_clause in _CLAUSE_BOUNDARY.split(question):
        clause = raw_clause.strip()
        if not clause:
            continue
        if explicit_outerwear_edit(clause) is not None:
            if _requested_slots(clause, clause_scoped=True) - {"outerwear"}:
                return None
            layer_count += 1
            continue
        slots = _requested_slots(clause, clause_scoped=True)
        if "outerwear" in slots or (_ADDITIVE_VERBS.search(clause) and slots):
            return None
        replacements.update(slots)
    if layer_count != 1 or not replacements or "dress" in replacements:
        return None
    return layer, replacements


def _policy_budget(policy: AskExecutionPolicy | None) -> DesignerPlanBudget | None:
    if policy is None:
        return None
    return DesignerPlanBudget(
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


def build_designer_task_plan(
    *,
    question: str,
    item_categories: dict[UUID, str],
    current_outfit_ids: list[UUID],
    selected_change_ids: list[UUID],
    locked_item_ids: list[UUID],
    excluded_item_ids: list[UUID],
    redesign_all: bool,
    execution_id: str | None,
    budget: AskExecutionPolicy | None,
) -> DesignerTaskPlan:
    """Build a deterministic plan; model-proposed scope cannot broaden user intent."""
    current = set(current_outfit_ids)
    selected = set(selected_change_ids)
    locked = set(locked_item_ids)
    excluded = set(excluded_item_ids)
    known_ids = set(item_categories)
    if (
        not current.issubset(known_ids)
        or not selected.issubset(current)
    ):
        raise ValueError("the current outfit or requested change positions are not grounded")
    if not locked.issubset(known_ids):
        raise ValueError("locked positions are not grounded in the wardrobe snapshot")
    if not excluded.issubset(known_ids):
        raise ValueError("excluded positions are not grounded in the wardrobe snapshot")
    if locked & excluded:
        raise ValueError("an item cannot be both locked and excluded")
    if selected & locked:
        raise ValueError("a locked item cannot be replaced")
    for item_id in selected:
        if item_categories[item_id] not in _SLOT_ORDER:
            raise ValueError("change_positions can only replace a supported outfit slot")

    explicit_full = bool(
        _FULL_REDESIGN.search(question) and not _NEGATED_FULL_REDESIGN.search(question)
    )
    if redesign_all and current and not explicit_full:
        raise ValueError("a full redesign requires an explicit request from the user")

    # Old pinned policy remains replay-compatible. New runs and non-Durable
    # calls use clause-local scope; explicit contradictions still fail closed.
    clause_scoped = budget is None or budget.policy_version in SCHEDULED_DESIGN_POLICY_VERSIONS
    requested = _requested_slots(question, clause_scoped=clause_scoped)
    layer_edit = (
        explicit_outerwear_edit(question)
        if budget is not None and budget.policy_version in QUALITY_EXECUTION_POLICY_VERSIONS and current
        else None
    )
    composite = (
        _composable_layer_edit(question)
        if layer_edit and budget is not None and budget.policy_version in STYLE_EVIDENCE_POLICY_VERSIONS
        else None
    )
    if layer_edit and not explicit_full:
        if requested - {"outerwear"} and composite is None:
            raise ValueError("a layer edit cannot implicitly change other outfit slots")
        requested.add("outerwear")
        if composite is not None:
            requested.update(composite[1])
    preserved_categories = _preserved_slots(question, clause_scoped=clause_scoped)
    broad_style_intent = bool(_BROAD_STYLE_INTENT.search(question)) or (
        bool(_NEXT_OUTFIT_INTENT.search(question))
        and not bool(_NEGATED_NEXT_OUTFIT.search(question))
    )
    # Accessories and unclassified wardrobe pieces do not occupy one of the
    # five core outfit slots. Keep them by default instead of silently dropping
    # them or allowing the model to mutate them through a core-slot plan.
    current_categories: set[Slot] = {
        cast(Slot, item_categories[item_id])
        for item_id in current if item_categories[item_id] in _SLOT_ORDER
    }
    locked_categories: set[Slot] = {
        cast(Slot, item_categories[item_id])
        for item_id in locked if item_categories[item_id] in _SLOT_ORDER
    }
    locked_source_categories: set[Slot] = {
        cast(Slot, item_categories[item_id])
        for item_id in locked & current if item_categories[item_id] in _SLOT_ORDER
    }
    # A locked wardrobe item outside the current outfit already occupies its
    # category for this design. A current locked slot is still editable when
    # another source item in that same category remains flexible.
    blocked_locked_categories = locked_categories - locked_source_categories
    blocked_locked_categories.update(
        slot for slot in locked_source_categories
        if not any(
            item_id not in locked and item_categories[item_id] == slot
            for item_id in current
        )
    )
    excluded_current = current & excluded
    excluded_categories = {
        cast(Slot, item_categories[item_id])
        for item_id in excluded_current if item_categories[item_id] in _SLOT_ORDER
    }
    if excluded_categories & preserved_categories:
        raise ValueError("a slot cannot be both explicitly preserved and excluded")
    if requested & preserved_categories:
        raise ValueError("a slot cannot be both explicitly preserved and requested for change")
    if requested & blocked_locked_categories:
        raise ValueError("a requested slot is occupied by a locked wardrobe item")

    targets: set[Slot]
    required_targets: set[Slot]
    flexible: set[UUID] = set()
    implicit_replacement_slots: set[Slot] = set()
    minimum_replacement_count = 0
    if explicit_full:
        mode: PlanMode = "full_redesign"
        targets = set(_SLOT_ORDER) - preserved_categories - blocked_locked_categories
        changed = {
            item_id for item_id in current
            if item_id not in locked
            and item_categories[item_id] in _SLOT_ORDER
            and item_categories[item_id] not in preserved_categories
            and item_categories[item_id] not in blocked_locked_categories
        }
        if current_categories and not changed:
            raise ValueError("full redesign has no replaceable current outfit pieces")
        # Full redesign changes the source core, but may switch between a
        # dress and separates. Completeness is enforced by _outfit_issues;
        # requiring the old category set here would incorrectly forbid that.
        required_targets = set()
    elif not current:
        mode = "full_redesign"
        targets = set(_SLOT_ORDER) - preserved_categories - blocked_locked_categories
        changed = set()
        required_targets = set(requested)
    elif composite is not None:
        operation, replacements = composite
        mode = "local_adjustment"
        # The existing dress/separates transition is handled by the original
        # path; do not silently reinterpret it as an optional layer edit.
        if not replacements.issubset(current_categories):
            raise ValueError("each replacement must identify a current outfit slot")
        if "outerwear" in locked_categories or replacements & locked_categories:
            raise ValueError("a requested slot contains a locked item")
        if excluded_categories - (replacements | {"outerwear"}):
            raise ValueError("the combined edit cannot exclude another current slot")
        changed = {item for item in current if item_categories[item] in replacements}
        targets = set(replacements)
        required_targets = set(replacements)
        if operation == "add":
            if "outerwear" in current_categories:
                raise ValueError("an additive refinement cannot duplicate an occupied layer")
            targets.add("outerwear")
            required_targets.add("outerwear")
        else:
            removed = {item for item in current if item_categories[item] == "outerwear"}
            if removed:
                changed.update(removed)
                targets.add("outerwear")
            implicit_replacement_slots.add("outerwear")
        if selected - changed:
            raise ValueError("the model selected a slot the user did not ask to change")
    elif layer_edit:
        # A single optional layer may be added or removed without redesigning
        # the three core pieces. Explicit exclusions/locks still bind.
        if "outerwear" in locked_categories:
            raise ValueError("the outerwear slot contains a locked item")
        if excluded_current and any(item_categories[item] != "outerwear" for item in excluded_current):
            raise ValueError("a layer edit cannot exclude another current piece")
        if layer_edit == "add":
            if selected or "outerwear" in current_categories:
                raise ValueError("an additive refinement cannot replace or duplicate an occupied layer")
            mode = "additive_refinement"
            targets = {"outerwear"}
            required_targets = {"outerwear"}
            changed = set()
        else:
            mode = "local_adjustment"
            changed = {item for item in current if item_categories[item] == "outerwear"}
            if selected - changed:
                raise ValueError("the model selected a slot the user did not ask to change")
            targets = {"outerwear"} if changed else set()
            required_targets = set()
            # An excluded old layer does not imply a replacement is required.
            implicit_replacement_slots.add("outerwear")
    elif _ADDITIVE_VERBS.search(question) and not _NEGATED_ADDITIVE.search(question):
        if selected:
            raise ValueError("an additive refinement cannot also replace current pieces")
        mode = "additive_refinement"
        if "dress" in requested and current_categories & _SEPARATE_SLOTS:
            raise ValueError("a dress replaces the current top/bottom core; use a replacement request")
        targets = set(requested) or (
            {"outerwear"} if "outerwear" not in current_categories else set()
        )
        remaining_categories = current_categories - excluded_categories
        remaining_categories.update(locked_categories)
        if targets & remaining_categories:
            raise ValueError("an additive refinement cannot add a second item to an occupied outfit slot")
        if (
            ("dress" in targets and remaining_categories & _SEPARATE_SLOTS)
            or ("dress" in remaining_categories and targets & _SEPARATE_SLOTS)
        ):
            raise ValueError("a dress and separates cannot be layered as one outfit core")
        changed = set(excluded_current)
        required_targets = set(targets)
    else:
        mode = "local_adjustment"
        if requested:
            targets = set(requested) - preserved_categories
            if requested & preserved_categories:
                raise ValueError("a slot cannot be both requested for change and preserved")
            if requested & blocked_locked_categories:
                raise ValueError("a requested slot is occupied by a locked wardrobe item")
            current_separates = current_categories & _SEPARATE_SLOTS
            if "dress" in requested and current_separates:
                if locked_categories & current_separates or preserved_categories & current_separates:
                    raise ValueError(
                        "a locked or preserved separate cannot be removed to switch to a dress"
                    )
                targets.update(current_separates)
                implicit_replacement_slots.update(current_separates)
            if "dress" in current_categories and requested & _SEPARATE_SLOTS:
                if not {"top", "bottom"}.issubset(requested):
                    raise ValueError(
                        "a one-piece dress cannot be partially replaced; request both separates or the dress"
                    )
                if "dress" in locked_categories or "dress" in preserved_categories:
                    raise ValueError("the current dress is locked or preserved")
                targets.add("dress")
                implicit_replacement_slots.add("dress")
            if selected:
                selected_categories = {
                    cast(Slot, item_categories[item_id]) for item_id in selected
                }
                if not selected_categories.issubset(targets):
                    raise ValueError("the model selected a slot the user did not ask to change")
                required_existing = targets & current_categories
                if not required_existing.issubset(selected_categories):
                    raise ValueError("change_positions must cover every requested current slot")
                changed = set(selected)
                changed.update(
                    item_id for item_id in current
                    if item_categories[item_id] in implicit_replacement_slots
                )
            else:
                changed = {
                    item_id for item_id in current
                    if item_categories[item_id] in targets and item_id not in locked
                }
                blocked_slots = {
                    slot for slot in targets & current_categories
                    if not any(
                        item_categories[item_id] == slot and item_id not in locked
                        for item_id in current
                    )
                }
                if blocked_slots:
                    raise ValueError("a requested slot contains only locked items")
            required_targets = set(requested)
        elif selected:
            if not broad_style_intent:
                raise ValueError("change_positions require an explicit slot or broad style request")
            selected_categories = {
                cast(Slot, item_categories[item_id]) for item_id in selected
            }
            if selected_categories & preserved_categories:
                raise ValueError("the model selected a slot explicitly preserved by the user")
            if selected_categories & blocked_locked_categories:
                raise ValueError("the model selected a slot occupied by a locked wardrobe item")
            targets = selected_categories
            changed = set(selected)
            required_targets = set(targets)
        elif (
            _PRESERVE_ONLY.search(question)
            or _NEGATED_CHANGE_ANY.search(question)
            or _NEGATED_FULL_REDESIGN.search(question)
        ) and not broad_style_intent:
            targets = set()
            changed = set()
            required_targets = set()
        elif broad_style_intent:
            # Broad style refinement: the model may retain or replace eligible
            # source pieces. A locked piece does not block another eligible piece
            # in the same category from changing.
            flexible = {
                item_id for item_id in current
                if item_id not in locked
                and item_id not in excluded_current
                and item_categories[item_id] in _SLOT_ORDER
                and item_categories[item_id] not in preserved_categories
                and item_categories[item_id] not in blocked_locked_categories
            }
            targets = {
                cast(Slot, item_categories[item_id]) for item_id in flexible
            }
            changed = set(excluded_current)
            required_targets = set(excluded_categories)
            if not flexible:
                raise ValueError("no eligible current outfit slots can be changed for this style refinement")
            minimum_replacement_count = 1
        else:
            # No explicit change intent: preserve the current outfit and answer
            # conversationally rather than letting the model invent a redesign.
            targets = set()
            changed = set(excluded_current)
            required_targets = set(excluded_categories)

    targets.update(excluded_categories)
    required_targets.update(excluded_categories - implicit_replacement_slots)
    changed.update(excluded_current)
    changed.difference_update(locked)
    flexible.difference_update(changed | locked)

    preserved = current - changed - flexible
    if locked & excluded:
        raise ValueError("a locked item cannot be excluded")
    if required_targets - targets:
        raise ValueError("required slots must be part of the allowed change scope")
    target_slots = [slot for slot in _SLOT_ORDER if slot in targets]
    required_target_slots = [slot for slot in _SLOT_ORDER if slot in required_targets]
    budget_snapshot = _policy_budget(budget)
    request_hash = hashlib.sha256(question.encode("utf-8")).hexdigest()
    return DesignerTaskPlan(
        execution_id=execution_id,
        request_sha256=request_hash,
        mode=mode,
        target_slots=target_slots,
        source_item_ids=sorted(str(item_id) for item_id in current),
        source_item_categories={
            str(item_id): item_categories[item_id]
            for item_id in sorted(current, key=str)
        },
        change_item_ids=sorted(str(item_id) for item_id in changed),
        preserved_item_ids=sorted(str(item_id) for item_id in preserved),
        flexible_item_ids=sorted(str(item_id) for item_id in flexible),
        required_target_slots=required_target_slots,
        locked_item_ids=sorted(str(item_id) for item_id in locked),
        locked_item_categories={
            str(item_id): item_categories[item_id] for item_id in sorted(locked, key=str)
        },
        excluded_item_ids=sorted(str(item_id) for item_id in excluded),
        minimum_replacement_count=minimum_replacement_count,
        verification_required=True,
        budget=budget_snapshot,
    )
