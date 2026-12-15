from datetime import date

import pytest

from app.application.ask.agent_actions import AgentActions
from app.application.ask.answer_question import _strip_ordinal_leaks

DAY = date(2026, 12, 15)


@pytest.mark.parametrize("place", ["苏州", "成都", "南京"])
@pytest.mark.parametrize("phrase", ["下周三", "下礼拜三", "下星期三"])
async def test_calendar_is_grounded_after_agent_selection(place, phrase):
    text = f"{phrase}去{place}，三天，帮我打包"
    actions = AgentActions(DAY, [text], packing=True, exact=False)
    assert actions.choice is None and actions.trip is None
    result = await actions.plan({"action": "draft", "days": 3, "destination": place, "departure": phrase})
    assert result.content["selected"] == "draft"
    assert actions.trip and actions.trip.departure == date(2026, 12, 23)
    assert actions.trip.destination == place and actions.trip.days == 3


async def test_nearby_does_not_require_a_trigger_word_or_an_assumed_date():
    actions = AgentActions(DAY, ["就在家门口晃悠个两日，换洗的给我配一身即可"], packing=True, exact=False)
    result = await actions.plan({"action": "draft", "nearby": True, "days": 2, "single_outfit": True})
    assert result.content["selected"] == "draft"
    assert actions.trip and actions.trip.departure is None and actions.trip.single_outfit
    assert actions.trip.local_outing
    assert "error" in (await actions.find({})).content


@pytest.mark.parametrize("invalid", [
    {"days": 91}, {"days": False}, {"departure_date": "2027-01-01"}, {"destination": "巴黎"},
    {"departure": "下周三"}, {"action": "delete"}, {"item_ids": ["a"]},
])
async def test_invalid_agent_arguments_remain_side_effect_free(invalid):
    actions = AgentActions(DAY, ["附近两天"], packing=True, exact=False)
    assert "error" in (await actions.plan({"action": "draft", **invalid})).content
    assert actions.choice is None and actions.trip is None


def test_internal_garment_markers_do_not_leak_to_chat():
    assert _strip_ordinal_leaks("用[[item:12]] 的灰色上衣配[[item:2]]米色裤子") == "用灰色上衣配米色裤子"


async def test_trip_exclusions_do_not_change_preferences_or_another_turn():
    action = AgentActions(DAY, ["两天，不穿裙子和蓝色"], packing=True, exact=False)
    await action.plan({
        "action": "draft", "nearby": True, "days": 2, "excluded_categories": ["dress"],
        "excluded_colors": ["blue", "Blue"],
    })
    assert action.choice and action.choice.exclusions() == {"categories": ["dress"], "colors": ["blue"]}
    other = AgentActions(DAY, ["下周去北京"], packing=True, exact=False)
    await other.plan({"action": "draft", "destination": "北京", "days": 3})
    assert other.choice and not other.choice.exclusions()


@pytest.mark.parametrize("reference", [None, "让我看行李清单"])
async def test_list_read_cannot_use_previous_turn_as_authorization(reference):
    actions = AgentActions(DAY, ["我偏爱什么颜色？", "让我看行李清单"], packing=True, exact=False)
    result = await actions.plan({"action": "read", "read_reference": reference})
    assert result.content["error"] == "missing_current_list_request"
    assert actions.choice is None and actions.trip is None


async def test_agent_can_resolve_an_implicit_current_request_to_reopen():
    actions = AgentActions(DAY, ["把刚才那份再打开", "打包两天"], packing=True, exact=False)
    result = await actions.plan({"action": "read", "read_reference": "刚才那份再打开"})
    assert result.content["selected"] == "read"
    assert actions.trip is None
