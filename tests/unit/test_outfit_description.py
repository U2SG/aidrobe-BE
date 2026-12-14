from uuid import uuid4

import pytest

from app.application.ask.outfit_description import climate_description_needed, describe_climate_outfit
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
