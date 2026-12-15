from datetime import UTC, date, datetime

import pytest

from app.application.ask.answer_question import saved_trip_intent
from app.application.ask.trip_request import (
    companion_trip_voice,
    continue_conversational_trip,
    is_trip_continuation,
    parse_conversational_trip,
    parse_itinerary_reply,
    parse_trip_request,
    pending_trip_context,
    restore_trip,
    trip_from_context,
)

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
    "下周五或下周六去苏州旅游5天，帮我打包",
    "下周末去苏州旅游5天，帮我打包",
    "不是下周三去苏州旅游5天，帮我打包",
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


def test_conversational_packing_collects_itinerary_without_repeating_pack_keyword():
    first = "我要出门旅游，帮我打个包吧"
    assert parse_trip_request(first, DAY) is None
    pending = parse_conversational_trip(first, DAY)
    assert pending is not None
    assert pending.destination is None and pending.days is None and pending.departure is None
    restored = trip_from_context(pending_trip_context(pending))
    assert restored is not None
    full = continue_conversational_trip(restored, "我要去苏州，3天，后天出发，晚上到", DAY)
    assert full is not None
    assert (full.destination, full.days, full.departure) == ("苏州", 3, date(2026, 12, 16))
    assert full.arrival_period == "晚上"
    assert full.inherited and not full.needs_clarification


def test_partial_itinerary_preserves_original_date_anchor():
    pending = parse_conversational_trip("帮我收拾一下行李", DAY)
    assert pending is not None
    dated = continue_conversational_trip(pending, "后天出发", DAY)
    assert dated is not None and dated.departure == date(2026, 12, 16)
    full = continue_conversational_trip(dated, "去苏州旅游，三天", date(2026, 12, 15))
    assert full is not None and full.departure == date(2026, 12, 16)
    assert full.days == 3 and full.destination == "苏州"


@pytest.mark.parametrize("message", [
    "我今天有点累", "去上班", "帮我换蓝色上衣", "3天后要开会", "3天，5天",
    "明天，后天出发", "明天出发，顺便帮我换件衣服", "不用打个包了",
])
def test_itinerary_reply_does_not_absorb_unrelated_or_conflicting_turns(message):
    assert parse_itinerary_reply(message, DAY) is None


def test_cancelled_or_complex_trip_is_not_silently_planned():
    assert parse_conversational_trip("我要旅游，不用打个包", DAY) is None
    assert parse_conversational_trip("我要旅游，别准备一下行李", DAY) is None
    pending = parse_conversational_trip("去苏州旅行，帮我打个包，不带鞋", DAY)
    assert pending is not None and pending.needs_clarification
    assert continue_conversational_trip(pending, "3天，后天出发", DAY) is None


@pytest.mark.parametrize(("day", "target"), [
    ("下周一", 21), ("下周三", 23), ("下星期五", 25), ("下周日", 27), ("下礼拜天", 27),
])
def test_specific_weekday_and_legacy_pending_trip(day: str, target: int) -> None:
    text = f"我{day}去苏州旅游三天，帮我打个包吧"
    trip = parse_conversational_trip(text, date(2026, 12, 15))
    assert trip is not None and not trip.needs_clarification and not trip.date_assumed
    assert (trip.destination, trip.days, trip.departure) == ("苏州", 3, date(2026, 12, target))
    pending = {"departure": "2026-12-21", "date_assumed": True, "needs_clarification": True,
               "scene": "casual", "destination": "苏州", "days": 3}
    assert restore_trip(pending, text) == trip
    intent = saved_trip_intent({"trip_intent": {"is_trip": True}, "pending_trip": pending}, text)
    assert intent and (intent.destination, intent.departure_date, intent.duration_days) == ("苏州", trip.departure, 3)
    followup = parse_itinerary_reply(day + "出发", DAY)
    assert followup is not None and followup.departure == trip.departure


@pytest.mark.parametrize("question", [
    "我想在附近玩两天，打包一套衣服", "去周边玩2天，只带一套", "在附近逛两天，帮我准备一套衣服",
])
def test_nearby_single_outfit_needs_neither_calendar_date_nor_location(question):
    trip = parse_conversational_trip(question, DAY)
    assert trip and trip.local_outing and trip.days == 2 and trip.single_outfit
    assert not trip.needs_clarification and trip.departure is None and not trip.date_assumed
    restored = trip_from_context(pending_trip_context(trip))
    assert restored and restored.single_outfit
    failed = {"failure_reason": "invalid_output"}
    stamp = datetime(2026, 12, 15, tzinfo=UTC)
    intent = saved_trip_intent(failed, question, stamp)
    assert intent and intent.single_outfit and intent.duration_days == 2 and intent.departure_date is None
    assert saved_trip_intent({}, question, stamp) is None
    assert saved_trip_intent(failed, "明天" + question, stamp) is None


def test_nearby_outing_respects_negation_constraints_and_daily_changes():
    for question in ("在附近玩两天，不要打包衣服", "去附近玩两天打包外卖", "附近玩两天穿什么"):
        assert parse_conversational_trip(question, DAY) is None
    daily = parse_conversational_trip("在附近玩两天，帮我打包，每天一套衣服", DAY)
    assert daily and not daily.single_outfit
    restricted = parse_conversational_trip("附近玩两天，只带一套衣服，不穿裙子", DAY)
    assert restricted and restricted.needs_clarification


@pytest.mark.parametrize("action", ["帮我打个包", "行李清单", "帮我理一下行李", "要带什么衣服"])
@pytest.mark.parametrize("place", ["苏州", "南京", "成都"])
@pytest.mark.parametrize("itinerary", ["明天去{}两天", "明天前往{}住2天", "明天去{}，三日游"])
def test_packing_slots_are_independent_of_wording_and_order(action, place, itinerary):
    for text in (f"{action}，{itinerary.format(place)}", f"{itinerary.format(place)}，{action}"):
        trip = parse_conversational_trip(text, DAY)
        assert trip and not trip.needs_clarification
        assert (trip.destination, trip.departure) == (place, date(2026, 12, 15))
        assert trip.days == (3 if "三日游" in itinerary else 2)


@pytest.mark.parametrize("reply", ["附近玩两天", "在周边住2天", "本地，2天"])
def test_nearby_reply_completes_pending_trip(reply):
    pending = parse_conversational_trip("帮我整理行李", DAY)
    assert pending
    trip = continue_conversational_trip(pending, reply, DAY)
    assert trip and trip.local_outing and trip.days == 2 and trip.departure is None


@pytest.mark.parametrize("question", [
    "翻译明天去苏州两天的行李清单", "明天去苏州两天，不用帮我整理行李",
    "帮我查看之前那份行李清单", "去苏州旅游两天，打包外卖", "我明天去苏州两天，推荐一家餐厅",
    "帮我打包衣服寄给朋友，两天能到吗", "明天出差，想穿得稳重一点", "今天去上班穿什么",
])
def test_non_creating_requests_do_not_plan_a_trip(question):
    assert parse_conversational_trip(question, DAY) is None
