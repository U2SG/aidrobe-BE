"""Narrow explicit travel intent before the single-outfit provider loop."""

import re
from dataclasses import dataclass
from datetime import date, timedelta

_PACK = re.compile(
    r"打包|行李清单|打包清单|带些什么|带什么衣服|带哪些衣服|packing list|pack (?:my|some|clothes|for)", re.I,
)
_TRAVEL = re.compile(r"旅行|旅游|出差|度假|玩一圈|去.{1,14}玩|出行|\b(?:trip|travel|vacation)\b", re.I)
_DURATION = re.compile(
    r"(?<![\d.])(\d{1,3})\s*(?:天|日游|days?\b)|"
    r"(?<![一二两三四五六七八九十])([一二两三四五六七八九十]{1,3})天", re.I,
)
_ZH_DAYS = {word: i for i, word in enumerate("一二三四五六七八九十", start=1)} | {"两": 2}
_CITY = re.compile(r"(?:去|到)([\u4e00-\u9fff]{1,12}?)(?:玩(?:一圈)?|旅游|旅行|出差|度假|[，。！、,]|$)")
_EN_CITY = re.compile(r"\b(?:to|in) ([A-Za-z][A-Za-z -]{0,40}?)(?= for | on | next |[,.!?]|$)", re.I)
_ISO = re.compile(r"(?<!\d)\d{4}-\d{2}-\d{2}(?!\d)")
_CONFIRM = re.compile(
    r"^(?:就是|是|对[，, ]*就是|对[，, ]*是)?(?:旅游|旅行|休闲旅游|休闲旅行)(?:啊|呀|吧|嘛|的)?[。！! ]*$"
    r"|^(?:再试试|再试一次|再来一次|继续|接着来|帮我继续)[。！! ]*$"
    r"|^(?:yes[ ,.!]*|just )?(?:a )?(?:leisure trip|vacation|travel)[.! ]*$"
    r"|^(?:try again|retry|continue)[.! ]*$", re.I,
)
_COMPLEX = re.compile(
    r"翻译|举例|示例|假设|不需要打包|不打包|不要打包|不要生成|不用生成|已保存|刚保存|刚生成|"
    r"重新排|重排|替换|换掉|删掉|多目的地|分别|"
    r"\b(?:translate|example|instead of|saved packing list|don't pack|do not pack|don't create)\b", re.I,
)


@dataclass(frozen=True)
class TripRequest:
    destination: str | None
    days: int | None
    departure: date | None
    date_assumed: bool = False
    inherited: bool = False
    scene: str = "casual"
    needs_clarification: bool = False


def is_trip_continuation(question: str) -> bool:
    return _CONFIRM.fullmatch(question.strip()) is not None


def _duration(raw: str) -> int:
    if "十" not in raw:
        return _ZH_DAYS.get(raw, 0)
    tens, units = raw.split("十", 1)
    return (_ZH_DAYS.get(tens, 1) if tens else 1) * 10 + _ZH_DAYS.get(units, 0)


def parse_trip_request(
    question: str, local_day: date, previous_question: str | None = None, previous_day: date | None = None,
) -> TripRequest | None:
    """Only explicit packing requests; inherit a immediately preceding trip for a short confirmation."""
    inherited = False
    leisure_confirmation = bool(re.search(r"旅游|旅行|vacation|leisure trip|travel", question, re.I))
    if is_trip_continuation(question) and previous_question:
        question = previous_question
        local_day = previous_day or local_day
        inherited = True
    if _COMPLEX.search(question) or not (_PACK.search(question) and _TRAVEL.search(question)):
        return None
    # Detailed constraints need the richer planning form rather than being
    # silently dropped by this narrow automatic draft route.
    extra_constraints = bool(re.search(
        r"(?:不要|不穿|不带|只带|必须|保留|指定|两地|转机|婚礼|宴会|登山|海滩|"
        r"温度|气温|下雨|雨天|天气|洗衣)|\b(?:avoid|without|only pack|must|hiking|wedding|weather)\b",
        question, re.I,
    ))
    durations = {
        int(match.group(1)) if match.group(1) else _duration(match.group(2))
        for match in _DURATION.finditer(question)
    }
    days = next(iter(durations)) if len(durations) == 1 else None
    if days is not None and not 2 <= days <= 90:
        return None
    cities = {
        match.group(1) for match in _CITY.finditer(question)
        if not re.search(r"天(?:吧|啊|呀)?$", match.group(1))
    }
    if not cities:
        cities = {match.group(1).strip() for match in _EN_CITY.finditer(question)}
    city = next(iter(cities)) if len(cities) == 1 else None
    dates: set[date] = set()
    invalid_date = False
    for raw in _ISO.findall(question):
        try:
            dates.add(date.fromisoformat(raw))
        except ValueError:
            invalid_date = True
    if "明天" in question or re.search(r"\btomorrow\b", question, re.I):
        dates.add(local_day + timedelta(days=1))
    if "后天" in question:
        dates.add(local_day + timedelta(days=2))
    assumed = False
    if not dates and ("下周" in question or re.search(r"\bnext week\b", question, re.I)):
        dates.add(local_day + timedelta(days=7 - local_day.weekday()))
        assumed = True
    departure = next(iter(dates)) if len(dates) == 1 else None
    # Exact day unspecified is okay, but don't silently guess a conflicting date,
    # multiple destinations, or more elaborate itinerary constraints.
    complex_date = bool(re.search(
        r"下周[一二三四五六日天末]|周[一二三四五六日天末]出发|星期[一二三四五六日天]|"
        r"\d{1,2}月\d{1,2}[日号]|\d{1,2}号出发|大后天|"
        r"(?:不是|不要|不在|改到)[^，。；]{0,8}(?:明天|下周|后天|今天)|"
        r"\b(?:next (?:monday|tuesday|wednesday|thursday|friday|saturday|sunday)|"
        r"not tomorrow|not next week)\b",
        question, re.I,
    ))
    scene = "business" if "出差" in question or re.search(r"\bbusiness trip\b", question, re.I) else "casual"
    if inherited and leisure_confirmation:
        scene = "casual"
    return TripRequest(city, days, departure, assumed, inherited, scene,
                       invalid_date or len(dates) > 1 or complex_date or len(cities) > 1 or extra_constraints)


def companion_trip_voice(
    locale: str, trip: TripRequest, *, pieces: int, planned_days: int,
    missing_shoes: bool, missing_outerwear: bool, weather_summary: str | None,
) -> str:
    english = locale.startswith("en")
    place = trip.destination or ("your trip" if english else "这趟旅行")
    if english:
        lines = [f"Let's keep the suitcase light. I've saved a draft for your {trip.days}-day trip to {place}."]
        if trip.date_assumed and trip.departure:
            lines.append(f"I've used {trip.departure.isoformat()} as a provisional start; it isn't confirmed.")
        lines.append(
            f"I've found {pieces} wardrobe pieces across {planned_days}/{trip.days} days. Check the list below."
        )
        if missing_shoes:
            lines.append("Shoes are the sticking point: I don't have a season-appropriate pair I can confidently pack.")
        if missing_outerwear:
            lines.append("Check the outer layer before leaving; I haven't verified warmth.")
        if weather_summary:
            lines.append(weather_summary + ".")
        return " ".join(lines)
    purpose = "出差" if trip.scene == "business" else "玩"
    lines = [f"去{place}{purpose}{trip.days}天，我先帮你搭一份能互相配着穿的行李草稿。"]
    if trip.date_assumed and trip.departure:
        lines.append(f"你说下周，我暂按{trip.departure.month}月{trip.departure.day}日出发，等你确定日期再调整。")
    if pieces:
        lines.append(f"从你已有的衣橱挑了{pieces}件，先排了{planned_days}天的衣物，不用每一天都带一整套新的。")
    else:
        lines.append("我找了一圈，目前没有能放心组成整套的衣物，先把待补的部分记在清单里。")
    if 0 < planned_days < (trip.days or 0):
        lines.append(f"还有{(trip.days or 0) - planned_days}天没能搭出来，我把空缺留在清单里了。")
    if missing_shoes:
        lines.append("鞋子这一项我有点犯难，现有记录里没挑出合适的。衣服先排好，鞋子留待确认；旅行走路多，别勉强。")
    if missing_outerwear:
        lines.append("外套也要出发前确认一下，单凭衣橱标签我没法保证实际保暖。")
    if weather_summary:
        if "未核实天气" in weather_summary:
            lines.append("那几天的天气还没查到，我先按已有衣物安排，出发前记得再看看预报。")
        else:
            lines.append(weather_summary + "。")
    return "".join(lines) + "清单已经放在下面，你可以边看边调整。"
