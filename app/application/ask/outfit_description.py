"""Ground weather-sensitive design descriptions in the selected wardrobe rows.

The provider chooses the outfit and comparison. Actual thermal comfort and
waterproofness are not measurable from our recorded materials or season tags.
For these designs, render the final factual description on the server rather
than trust a free-text temperature guarantee or a list of unselected pieces.
"""

import re
from collections.abc import Mapping, Sequence
from datetime import date
from typing import Any

from app.common.enums import FitScene
from app.infrastructure.persistence.models.wardrobe import WardrobeItem

# Broad performance-related terms determine whether to disclose limitations,
# not whether an outfit is valid. No model-generated claim is matched or banned.
_CLIMATE_CONTEXT = re.compile(
    r"天气|气温|温度|保暖|防寒|寒冷|低温|防风|防水|防雨|雨天|下雨|降温|户外|体感|透气|炎热|高温|"
    r"\d+\s*(?:度|°[CFcf])|"
    r"\b(?:weather|forecast|temperature|warmth|warm|cold|hot|heat|rain|snow|outdoors?|"
    r"waterproof|windproof|breathable|thermal|insulation)\b",
    re.IGNORECASE,
)
_COLORS = {
    "white": ("白色", "white"), "black": ("黑色", "black"), "gray": ("灰色", "gray"),
    "grey": ("灰色", "gray"), "navy": ("藏蓝色", "navy"), "blue": ("蓝色", "blue"),
    "beige": ("米色", "beige"), "cream": ("奶油色", "cream"), "brown": ("棕色", "brown"),
    "green": ("绿色", "green"), "olive": ("橄榄绿", "olive"), "khaki": ("卡其色", "khaki"),
    "red": ("红色", "red"), "pink": ("粉色", "pink"), "purple": ("紫色", "purple"),
    "orange": ("橙色", "orange"), "yellow": ("黄色", "yellow"), "burgundy": ("酒红色", "burgundy"),
    "silver": ("银色", "silver"), "gold": ("金色", "gold"),
}
_MATERIALS = {
    "cotton": ("棉质", "cotton"), "denim": ("牛仔", "denim"), "linen": ("亚麻", "linen"),
    "wool": ("羊毛", "wool"), "cashmere": ("羊绒", "cashmere"), "silk": ("丝质", "silk"),
    "leather": ("皮质", "leather"), "suede": ("绒面皮", "suede"),
    "polyester": ("聚酯纤维", "polyester"), "nylon": ("尼龙", "nylon"),
    "down": ("羽绒", "down"), "fleece": ("抓绒", "fleece"), "canvas": ("帆布", "canvas"),
    "knit": ("针织", "knit"), "synthetic": ("合成纤维", "synthetic"),
}
_SLOTS = {
    "top": ("上衣", "top"), "bottom": ("下装", "bottoms"), "dress": ("连衣裙", "dress"),
    "outerwear": ("外套", "outerwear"), "shoes": ("鞋子", "shoes"),
}


def climate_description_needed(question: str, *, weather_checked: bool) -> bool:
    return weather_checked or _CLIMATE_CONTEXT.search(question) is not None


def _label(value: object, vocabulary: Mapping[str, tuple[str, str]], index: int) -> str:
    key = value.strip().casefold() if isinstance(value, str) else ""
    return vocabulary.get(key, ("", ""))[index]


def _piece(item: WardrobeItem, *, english: bool) -> str:
    index = int(english)
    parts = [
        _label(item.color_main, _COLORS, index),
        _label(item.material, _MATERIALS, index),
        _label(item.category, _SLOTS, index) or ("garment" if english else "单品"),
    ]
    # Never render arbitrary titles, raw model strings or unknown material
    # aliases as if these were verified textile specifications.
    return (" " if english else "").join(part for part in parts if part)


def describe_climate_outfit(
    items: Sequence[WardrobeItem], *, locale: str, weather_checked: bool,
    occasion: FitScene | None, comparison: Mapping[str, Any] | None, target_date: date | None = None,
) -> str:
    if not items:
        raise ValueError("A selected outfit is required")
    english = locale == "en"
    occasion_checked = occasion in (FitScene.FORMAL, FitScene.CASUAL) and any(
        item.formality_score is not None for item in items
    )
    order = {name: index for index, name in enumerate(_SLOTS)}
    labels = [_piece(item, english=english) for item in sorted(items, key=lambda i: order.get(i.category, 99))]
    formality = None
    if comparison is not None:
        formality = next((
            value.get("direction") for value in comparison.get("dimensions", [])
            if isinstance(value, dict) and value.get("axis") == "formality"
        ), None)
    if english:
        prefix = f"For {target_date.isoformat()}, I'd choose " if target_date is not None else "I'd choose "
        result = prefix + ", ".join(labels[:-1]) + (" and " if len(labels) > 1 else "") + labels[-1] + "."
        if occasion_checked:
            result += " The available formality scores passed the occasion check."
        if formality == "first":
            result += " It is more formal than the other checked option."
        elif formality == "second":
            result += " It is less formal than the other checked option."
        result += (
            " The weather reading was considered in the outfit checks."
            if weather_checked else " This is a conditional suggestion, not a live-weather assessment."
        )
        return result + (
            " The wardrobe records do not establish insulation, wind or water resistance, or personal comfort. "
            "Before going out, check garment thickness, layering and the actual conditions."
        )
    prefix = f"{target_date.month}月{target_date.day}日，我会选" if target_date is not None else "我会选"
    result = prefix + "、".join(labels) + "这套搭配。"
    if occasion_checked:
        result += "已有正式度记录符合本次场合的检查规则。"
    if formality == "first":
        result += "与另一套已核实的备选相比，这套更正式。"
    elif formality == "second":
        result += "与另一套已核实的备选相比，这套的正式程度相对较低。"
    result += (
        "搭配检查已参考天气读数。" if weather_checked else "这是按现有条件给出的建议，未核实实际天气。"
    )
    return result + (
        "衣橱记录还不足以确认实际保暖、防风防水性能或个人体感。"
        "出门前建议确认衣物厚度、内层搭配及实际天气，再决定是否增减衣物。"
    )
