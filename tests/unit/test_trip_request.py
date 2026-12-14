from datetime import date

import pytest

from app.application.ask.trip_request import companion_trip_voice, is_trip_continuation, parse_trip_request

REQUEST = "我打算下周去苏州玩一圈，去5天吧，帮我打包一份衣物"
DAY = date(2026, 12, 14)


def test_actual_natural_trip_and_followup_keep_date_and_duration():
    trip = parse_trip_request(REQUEST, DAY)
    assert trip is not None
    assert (trip.destination, trip.days, trip.departure, trip.scene) == ("苏州", 5, date(2026, 12, 21), "casual")
    assert trip.date_assumed and not trip.needs_clarification
    again = parse_trip_request("就是旅游啊", date(2026, 12, 21), REQUEST, DAY)
    assert again is not None and again.inherited and again.departure == trip.departure
    assert again.days == 5 and again.destination == "苏州"
    assert is_trip_continuation("再试一次")


@pytest.mark.parametrize("message", [
    "今天穿什么", "翻译下周去苏州旅游5天的打包清单", "不要生成旅行打包清单",
    "帮我看看刚保存的北京行李清单", "就是旅游啊",
])
def test_other_requests_are_not_misrouted(message):
    assert parse_trip_request(message, DAY) is None


@pytest.mark.parametrize("message", [
    "下周五去苏州旅游5天，帮我打包",
    "下周去苏州旅行5天，帮我打包，不带鞋",
    "下周去苏州旅行5天，打包，气温4度",
])
def test_explicit_complex_constraints_are_not_silently_dropped(message):
    trip = parse_trip_request(message, DAY)
    assert trip is not None and trip.needs_clarification


def test_companion_copy_is_specific_and_does_not_claim_complete_outfit():
    trip = parse_trip_request(REQUEST, DAY)
    assert trip is not None
    answer = companion_trip_voice(
        "zh-CN", trip, pieces=7, planned_days=4,
        missing_shoes=True, missing_outerwear=False, weather_summary="未核实天气",
    )
    assert "苏州" in answer and "5天" in answer and "12月21日" in answer
    assert "挑了7件" in answer and "还有1天" in answer
    assert "鞋子" in answer and "留待确认" in answer and "天气还没查到" in answer
    assert "已验证保暖" not in answer and "没能核实穿搭建议" not in answer
