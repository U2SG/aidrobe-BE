from datetime import date

import pytest

from app.application.ask.design_date import contains_conflicting_iso_date, explicit_design_date

DAY = date(2026, 12, 31)


@pytest.mark.parametrize(("question", "expected"), [
    ("明天参加正式活动，根据明天实际天气搭配", date(2027, 1, 1)),
    ("预计明天气温4度、无雨，不需要查询天气。继续刚才的设计。", date(2027, 1, 1)),
    ("后天上班怎么穿？", date(2027, 1, 2)),
    ("Outfit for the day after tomorrow", date(2027, 1, 2)),
    ("今日正式商务搭配", DAY),
    ("2027-01-03 参加活动", date(2027, 1, 3)),
    ("明天（2027-01-01）正式会议", date(2027, 1, 1)),
    ("明天参加会议，看看当天的天气", date(2027, 1, 1)),
    ("今天和明天分别推荐", None),
    ("明天或者2027-01-03", None),
    ("不是明天，而是后天", None),
    ("旅行行程从明天开始", None),
    ("帮我翻译“明天上班”", None),
    ("当天搭配", None),
    ("大后天出门", None),
    ("2027-02-30 搭配", None),
])
def test_single_day_resolution_is_conservative(question, expected):
    assert explicit_design_date(question, DAY) == expected


def test_goal_date_cannot_contradict_resolved_calendar_date():
    assert not contains_conflicting_iso_date("Formal event 2027-01-01", date(2027, 1, 1))
    assert contains_conflicting_iso_date("Formal event 2026-12-31", date(2027, 1, 1))
    assert contains_conflicting_iso_date("Formal event 2027-02-30", date(2027, 1, 1))
