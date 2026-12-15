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
from uuid import UUID

from app.common.enums import FitIntent, FitScene, FitStatus
from app.common.style_tags import normalize_style_tags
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


def verified_style_evidence(
    items_by_position: Mapping[int, WardrobeItem], *, locale: str,
) -> dict[str, Any]:
    """Recorded design evidence, not an aesthetic score or a body assessment."""
    english = locale == "en"
    pieces: list[dict[str, Any]] = []
    palette: dict[str, list[int]] = {}
    known_materials: dict[str, list[int]] = {}
    known_styles = {"minimal", "classic", "formal", "professional", "casual", "sporty", "street",
                    "elegant", "vintage", "soft", "tailored", "layered"}
    for position, item in sorted(items_by_position.items()):
        color = item.color_main.casefold() if isinstance(item.color_main, str) else ""
        material = item.material.casefold() if isinstance(item.material, str) else ""
        fit = item.fit_intent
        status = item.fit_status
        tags = sorted(set(normalize_style_tags(item.style_tags)) & known_styles)
        if color == "grey":
            color = "gray"
        if color in _COLORS:
            palette.setdefault(color, []).append(position)
        if material in _MATERIALS:
            known_materials.setdefault(material, []).append(position)
        pieces.append({
            "position": position, "name": _piece(item, english=english),
            "slot": _label(item.category, _SLOTS, int(english)) or ("garment" if english else "单品"),
            "primary_color": color if color in _COLORS else None,
            "material": material if material in _MATERIALS else None,
            "fit_intent": fit if fit in {value.value for value in FitIntent} else None,
            "fit_status": status if status in {value.value for value in FitStatus} - {"unknown"} else None,
            "recorded_styles": tags,
            "formality": item.formality_score
            if type(item.formality_score) is int and 0 <= item.formality_score <= 100 else None,
        })
    return {
        "pieces": pieces, "palette": palette, "recorded_materials": known_materials,
        "limits": (
            "Null/empty means unrecorded. Fit intent is not proof of actual fit. "
            "Body proportions, garment construction, thickness and physical comfort are not established. "
            "The supplied selection does not establish what else the user owns."
        ),
    }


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


def _joined_pieces(items: Sequence[WardrobeItem], *, english: bool) -> str:
    labels = [_piece(item, english=english) for item in items]
    if not english:
        return "、".join(labels)
    return ", ".join(labels[:-1]) + " and " + labels[-1] if len(labels) > 1 else labels[0]


def _palette_comment(items: Sequence[WardrobeItem], *, english: bool) -> str:
    # Aesthetic observations are drawn only from recognized recorded primary
    # colors. They are not claims about warmth, fabric performance or fit.
    by_color: dict[str, list[WardrobeItem]] = {}
    for item in items:
        color = item.color_main.strip().casefold() if isinstance(item.color_main, str) else ""
        if color == "grey":
            color = "gray"
        if color in _COLORS:
            by_color.setdefault(color, []).append(item)
    if len(by_color) == 1 and sum(map(len, by_color.values())) == len(items):
        color = next(iter(by_color))
        label = _COLORS[color][int(english)]
        return (
            f" Keeping {label} as the main color gives the look a consistent palette."
            if english else f"主色都是{label}，配色比较统一。"
        )
    if set(by_color) == {"black", "white"} and sum(map(len, by_color.values())) == len(items):
        return (
            " The black-and-white contrast keeps the look clean."
            if english else "黑白对比很清楚，整体会显得简洁利落。"
        )
    for color, pieces in by_color.items():
        if len(pieces) < 2:
            continue
        slots = [_label(item.category, _SLOTS, int(english)) for item in pieces]
        if not all(slots) or len(set(slots)) != len(slots):
            continue
        label = _COLORS[color][int(english)]
        if english:
            return f" The {' and '.join(slots)} repeat {label}, tying the palette together."
        return f"{'和'.join(slots)}都用了{label}，配色上有个呼应。"
    if len(by_color) == 2 and sum(map(len, by_color.values())) == len(items):
        colors = [_COLORS[color][int(english)] for color in by_color]
        return (
            f" I would keep the main palette focused on {colors[0]} and {colors[1]}."
            if english else f"主色就围绕{colors[0]}和{colors[1]}展开，配色思路比较简单。"
        )
    return ""


def describe_verified_outfit(
    items: Sequence[WardrobeItem], *, locale: str, previous_item_ids: set[UUID],
    previous_categories: Mapping[str, str], comparison: Mapping[str, Any] | None,
    preferences: Mapping[str, list[dict[str, Any]]], target_date: date | None = None,
    describe_removal: bool = False,
) -> str:
    """Natural, grounded wording for a verified ordinary outfit.

    The provider still chooses the actual pieces, including any alternative.
    The final garment descriptions and change scope are reconstructed from
    that exact selection. No extra model call or free-text factual claims.
    """
    if not items:
        raise ValueError("A selected outfit is required")
    english = locale == "en"
    order = {name: index for index, name in enumerate(_SLOTS)}
    ordered = sorted(items, key=lambda item: order.get(item.category, 99))
    kept = [item for item in ordered if item.id in previous_item_ids]
    added = [item for item in ordered if item.id not in previous_item_ids]
    removed = previous_item_ids - {item.id for item in ordered}
    labels = _joined_pieces(ordered, english=english)
    if kept and added and not removed:
        new = _joined_pieces(added, english=english)
        old = _joined_pieces(kept, english=english)
        result = (
            f"I'd add {new}, and keep {old} as they are."
            if english else f"我会加上{new}，原来的{old}都保留。"
        )
    elif (
        kept and len(added) == len(removed) == 1
        and previous_categories.get(str(next(iter(removed)))) == added[0].category
    ):
        new = _piece(added[0], english=english)
        old = _joined_pieces(kept, english=english)
        slot = _label(added[0].category, _SLOTS, int(english))
        result = (
            f"I'd swap the {slot} for {new}, keeping {old} unchanged."
            if english else f"这次只换{slot}，选{new}；{old}都照旧。"
        ) if slot else (
            f"I'd use {new} and keep {old}." if english else f"这次选{new}，{old}继续保留。"
        )
    elif kept and added:
        new = _joined_pieces(added, english=english)
        old = _joined_pieces(kept, english=english)
        result = (
            f"I'd use {new} and keep {old} from the previous look."
            if english else f"这次选{new}，保留之前的{old}。"
        )
    elif describe_removal and kept and removed and not added:
        slots = [
            _label(slot, _SLOTS, int(english))
            for slot in sorted({previous_categories.get(str(item_id), "") for item_id in removed})
        ]
        removed_names = ", ".join(slot for slot in slots if slot) if english else "、".join(
            slot for slot in slots if slot
        )
        result = (
            f"I'd remove the {removed_names} and keep {labels}."
            if english else f"去掉{removed_names}，保留原来的{labels}。"
        ) if removed_names else (f"I'd keep {labels}." if english else f"保留{labels}。")
    elif kept and not added and not removed:
        result = f"I'd keep this look: {labels}." if english else f"这套我会保留：{labels}。"
    else:
        result = f"I'd put together {labels}." if english else f"我会这样搭：{labels}。"
    if target_date is not None:
        result = (
            f"For {target_date.isoformat()}: " + result
            if english else f"{target_date.month}月{target_date.day}日的话，{result}"
        )
    result += _palette_comment(ordered, english=english)
    positive_colors = {
        pref.get("value") for pref in preferences.get("positive", [])
        if pref.get("type") == "color" and isinstance(pref.get("value"), str)
    }
    preferred = next((
        _label(item.color_main, _COLORS, int(english)) for item in ordered
        if item.color_main in positive_colors and _label(item.color_main, _COLORS, int(english))
    ), None)
    if preferred:
        result += (
            f" {preferred.capitalize()} also matches a saved color preference."
            if english else f"{preferred}也正好在你偏好的颜色里。"
        )
    if comparison is not None:
        formality = next((
            value.get("direction") for value in comparison.get("dimensions", [])
            if isinstance(value, dict) and value.get("axis") == "formality"
        ), None)
        if formality == "first":
            result += (
                " Its recorded formality is higher than the other checked option."
                if english else "相比另一套已核实的备选，这套的正式度记录更高。"
            )
        elif formality == "second":
            result += (
                " Its recorded formality is lower than the other checked option."
                if english else "相比另一套已核实的备选，这套的正式度记录更低。"
            )
    return result


# Natural provider prose can refer to selected garments through typed position
# markers. Only the server renders garment labels; the surrounding language
# is stylistic opinion, not a verified measurement or new wardrobe fact.
_ITEM_REFERENCE = re.compile(r"\[\[item:([1-9][0-9]{0,3})\]\]")
_PERFORMANCE_CLAIM = re.compile(
    r"保证|一定(?:舒服|舒适|不冷|不热)|不(?:闷|冷|热)|舒适|舒服|防晒|"
    r"\b(?:guarantee|comfortable|comfort|waterproof|breathable)\b", re.I,
)


def verified_narration_issue(
    text: object, positions: set[int], *, style_evidence: Mapping[str, Any] | None = None,
) -> str | None:
    """Mechanical reference/claim check, not a semantic assessment of prose."""
    if not isinstance(text, str) or not 1 <= len(text.strip()) <= 1200:
        return "invalid_length"
    matches = list(_ITEM_REFERENCE.finditer(text))
    if not matches:
        return "missing_garment_markers"
    if any(int(match.group(1)) not in positions for match in matches):
        return "unknown_garment_marker"
    if style_evidence is not None:
        raw_pieces = style_evidence.get("pieces")
        labels = {
            piece["position"]: piece["name"] for piece in (raw_pieces if isinstance(raw_pieces, list) else [])
            if isinstance(piece, dict) and type(piece.get("position")) is int and isinstance(piece.get("name"), str)
        }
        for match in matches:
            label = labels.get(int(match.group(1)), "")
            if not label:
                continue
            left = text[max(0, match.start() - 40):match.start()].rstrip().casefold()
            right = text[match.end():match.end() + 40].lstrip().casefold()
            # Check only direct duplicated labels/attributes at a marker
            # boundary. Do not ban ordinary colour discussion elsewhere.
            prefixes = {label.casefold()}
            for zh, en in (*_COLORS.values(), *_MATERIALS.values()):
                prefixes.update(value.casefold() for value in (zh, en) if label.casefold().startswith(value.casefold()))
            if any(
                left.endswith(prefix) or right.startswith(prefix) or right.startswith("的" + prefix)
                for prefix in prefixes if prefix
            ):
                return "duplicated_garment_label"
    prose = _ITEM_REFERENCE.sub("", text)
    if "[[" in prose or "]]" in prose:
        return "malformed_garment_marker"
    if _CLIMATE_CONTEXT.search(prose) or _PERFORMANCE_CLAIM.search(prose):
        return "unsupported_climate_or_performance_wording"
    return None


def render_verified_narration(
    text: object, items_by_position: Mapping[int, WardrobeItem], *, locale: str, style_aware: bool = False,
) -> str | None:
    """Render only authorized reference markers; retain the existing safe fallback.

    This is not semantic verification of arbitrary prose. Unknown or malformed
    markers and recognizable unsupported performance claims fail closed.
    """
    evidence = verified_style_evidence(items_by_position, locale=locale) if style_aware else None
    if (
        verified_narration_issue(text, set(items_by_position), style_evidence=evidence) is not None
        or not isinstance(text, str)
    ):
        return None
    return _ITEM_REFERENCE.sub(
        lambda match: _piece(items_by_position[int(match.group(1))], english=locale == "en"),
        text.strip(),
    )
