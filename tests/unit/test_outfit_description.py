from uuid import uuid4

import pytest

from app.application.ask.outfit_description import (
    climate_description_needed,
    describe_climate_outfit,
    describe_verified_outfit,
    render_verified_narration,
    verified_narration_issue,
    verified_style_evidence,
)
from app.common.enums import FitScene
from app.infrastructure.persistence.models.wardrobe import WardrobeItem


def piece(category, color, material, formality=None):
    return WardrobeItem(
        id=uuid4(), user_id=uuid4(), title="PRIVATE_RAW_TITLE", category=category,
        color_main=color, material=material, formality_score=formality,
    )


@pytest.mark.parametrize("question", [
    "预计明天气温4度，无雨", "雨天通勤防水鞋", "Will this be warm enough?", "outdoor formal event",
    "户外保暖", "热天透气一些",
])
def test_climate_context_gate(question):
    assert climate_description_needed(question, weather_checked=False)


def test_plain_design_is_not_replaced_without_weather_evidence():
    assert not climate_description_needed("只换黑裤，白色上衣保持。", weather_checked=False)
    assert climate_description_needed("只换黑裤", weather_checked=True)


def test_factual_description_uses_only_selected_recorded_attributes_and_comparison():
    items = [
        piece("top", "white", "cotton", 85), piece("bottom", "black", "wool", 90),
        piece("outerwear", "navy", "wool", 90), piece("shoes", "black", "leather", 85),
    ]
    result = describe_climate_outfit(
        items, locale="zh", weather_checked=False, occasion=FitScene.FORMAL,
        comparison={"dimensions": [{"axis": "formality", "direction": "first"}]},
    )
    assert "白色棉质上衣、黑色羊毛下装、藏蓝色羊毛外套、黑色皮质鞋子" in result
    assert "与另一套已核实的备选相比，这套更正式" in result
    assert "未核实实际天气" in result and "不足以确认实际保暖、防风防水性能或个人体感" in result
    assert "PRIVATE_RAW_TITLE" not in result and "全为羊毛" not in result
    assert "4度" not in result


def test_unknown_attributes_and_missing_formality_do_not_become_claims():
    result = describe_climate_outfit(
        [piece("top", "private color", "PRIVATE_MATERIAL"), piece("bottom", "blue", "denim"),
         piece("shoes", "white", "PRIVATE_MATERIAL")],
        locale="en", weather_checked=True, occasion=FitScene.FORMAL, comparison=None,
    )
    assert "blue denim bottoms" in result
    assert "PRIVATE_MATERIAL" not in result and "private color" not in result
    assert "occasion check" not in result and "more formal" not in result
    assert "weather reading was considered" in result and "do not establish insulation" in result


def test_description_never_invents_an_outfit_for_empty_selection():
    with pytest.raises(ValueError):
        describe_climate_outfit([], locale="zh", weather_checked=False, occasion=None, comparison=None)


def test_ordinary_verified_outfit_has_factual_labels_and_aesthetic_reason():
    items = [piece("top", "white", "cotton"), piece("bottom", "black", "wool"),
             piece("shoes", "black", "leather")]
    result = describe_verified_outfit(
        items, locale="zh", previous_item_ids=set(), previous_categories={},
        comparison=None, preferences={},
    )
    assert "白色棉质上衣、黑色羊毛下装、黑色皮质鞋子" in result
    assert "黑白对比" in result
    assert "PRIVATE_RAW_TITLE" not in result
    assert "保暖" not in result and "舒适" not in result


def test_verified_local_edit_describes_actual_retained_pieces_and_color_preference():
    old_top, new_top = piece("top", "white", "cotton"), piece("top", "blue", "wool")
    bottom, shoes = piece("bottom", "black", "wool"), piece("shoes", "black", "leather")
    result = describe_verified_outfit(
        [new_top, bottom, shoes], locale="zh",
        previous_item_ids={old_top.id, bottom.id, shoes.id},
        previous_categories={str(old_top.id): "top", str(bottom.id): "bottom", str(shoes.id): "shoes"},
        comparison=None, preferences={"positive": [{"type": "color", "value": "blue"}]},
    )
    assert "这次只换上衣" in result and "蓝色羊毛上衣" in result
    assert "黑色羊毛下装、黑色皮质鞋子都照旧" in result
    assert "配色上有个呼应" in result and "偏好的颜色" in result
    assert "白色" not in result


def test_verified_additive_outfit_keeps_original_and_does_not_invent_unknown_attributes():
    items = [piece("top", "private color", "PRIVATE_MATERIAL"), piece("bottom", "black", "wool"),
             piece("shoes", "black", "leather")]
    outerwear = piece("outerwear", "navy", "wool")
    result = describe_verified_outfit(
        [*items, outerwear], locale="en", previous_item_ids={item.id for item in items},
        previous_categories={str(item.id): item.category for item in items},
        comparison={"dimensions": [{"axis": "formality", "direction": "first"}]}, preferences={},
    )
    assert "I'd add navy wool outerwear" in result and "as they are" in result
    assert "PRIVATE_MATERIAL" not in result and "private color" not in result
    assert "recorded formality is higher" in result


def test_removing_a_layer_is_not_described_as_only_replacing_one_slot():
    items = [piece("top", "blue", "cotton"), piece("bottom", "black", "wool"),
             piece("shoes", "black", "leather")]
    old_top, old_coat = piece("top", "white", "cotton"), piece("outerwear", "navy", "wool")
    previous = [old_top, old_coat, *items[1:]]
    result = describe_verified_outfit(
        items, locale="zh", previous_item_ids={item.id for item in previous},
        previous_categories={str(item.id): item.category for item in previous},
        comparison=None, preferences={},
    )
    assert "只换" not in result and "外套" not in result
    assert "保留" in result

def test_natural_narration_renders_only_verified_positions():
    items = {2: piece("top", "green", "linen"), 7: piece("shoes", "white", "canvas")}
    natural = "朋友聚会不用太隆重，[[item:2]]作为主角，[[item:7]]让整体更轻松。"
    assert render_verified_narration(natural, items, locale="zh") == (
        "朋友聚会不用太隆重，绿色亚麻上衣作为主角，白色帆布鞋子让整体更轻松。"
    )
    for invalid in (
        "保证舒服，不会太闷，配红色腰带。",
        "选[[item:2]]和[[item:99]]。",
        "选[[item:2]]和[[item:bad]]。",
        "[[item:2]]保证舒服。",
    ):
        assert render_verified_narration(invalid, items, locale="zh") is None

def test_narration_issue_distinguishes_format_from_grounded_reference_errors():
    assert verified_narration_issue("白色上衣配黑裤。", {1, 2, 3}) == "missing_garment_markers"
    assert verified_narration_issue("选[[item:4]]。", {1, 2, 3}) == "unknown_garment_marker"
    assert verified_narration_issue("[[item:1]]配[[item:bad]]。", {1, 2, 3}) == "malformed_garment_marker"
    assert verified_narration_issue("[[item:1]]保证舒服。", {1, 2, 3}) == "unsupported_climate_or_performance_wording"
    assert verified_narration_issue("让[[item:1]]做主角，和[[item:2]]形成深浅对比。", {1, 2, 3}) is None

def test_style_evidence_contains_known_attributes_without_guessing():
    top = piece("top", "green", "linen", 45)
    top.fit_intent = "relaxed"
    top.fit_status = "unknown"
    top.style_tags = ["minimal", "untrusted free text"]
    bottom = piece("bottom", "beige", "cotton", 40)
    evidence = verified_style_evidence({1: top, 3: bottom}, locale="zh")
    assert evidence["palette"] == {"green": [1], "beige": [3]}
    assert evidence["recorded_materials"] == {"linen": [1], "cotton": [3]}
    assert evidence["pieces"][0]["name"] == "绿色亚麻上衣"
    assert evidence["pieces"][0]["fit_intent"] == "relaxed"
    assert evidence["pieces"][0]["fit_status"] is None
    assert evidence["pieces"][0]["recorded_styles"] == ["minimal"]
    assert evidence["pieces"][1]["fit_intent"] is None
    assert "Body proportions" in evidence["limits"]


def test_style_aware_narration_repairs_duplicate_names_without_disallowing_color_analysis():
    items = {1: piece("top", "green", "linen"), 2: piece("bottom", "beige", "cotton")}
    duplicate = "[[item:1]] 的绿色亚麻与米色很协调。"
    assert verified_narration_issue(duplicate, {1, 2}) is None
    evidence = verified_style_evidence(items, locale="zh")
    assert verified_narration_issue(duplicate, {1, 2}, style_evidence=evidence) == "duplicated_garment_label"
    assert render_verified_narration(duplicate, items, locale="zh", style_aware=True) is None
    good = "让[[item:1]]做主角，下半身用米色承接。"
    assert render_verified_narration(good, items, locale="zh", style_aware=True) == (
        "让绿色亚麻上衣做主角，下半身用米色承接。"
    )


def test_style_aware_fallback_describes_actual_removal():
    items = [piece("top", "white", "cotton"), piece("bottom", "black", "wool"),
             piece("shoes", "black", "leather")]
    coat = piece("outerwear", "navy", "wool")
    previous = [*items, coat]
    result = describe_verified_outfit(
        items, locale="zh", previous_item_ids={item.id for item in previous},
        previous_categories={str(item.id): item.category for item in previous},
        comparison=None, preferences={}, describe_removal=True,
    )
    assert "去掉外套" in result and "保留原来的" in result
