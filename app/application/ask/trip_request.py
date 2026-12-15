"""Narrow explicit travel intent before the single-outfit provider loop."""

import re
from dataclasses import dataclass, replace
from datetime import date, timedelta

_PACK = re.compile(
    r"打包|行李清单|打包清单|带些什么|带什么衣服|带哪些衣服|packing list|pack (?:my|some|clothes|for)", re.I,
)
LOCAL_DESTINATIONS = frozenset({"附近", "周边", "本地", "近郊", "周围", "周遭"})
_LOCAL_OUTING = re.compile(
    r"(?:附近|周边|周围|本地|近郊|周遭)\s*(?:游|走走|逛|玩|转|度假|散心|待|短途|旅行|出行|住|过夜)"
)
_LOCAL_REPLY = re.compile(r"(?:(?:我想|就)?(?:去|在))?(?:附近|周边|周围|本地|近郊|周遭)(?:玩|逛|住|待|游)?")
_BAG = re.compile(r"(?:行李|衣物|衣服|行囊|行装|旅行箱|换洗)(?:清单|怎么带|带什么|带哪些|怎么收拾|怎么打包)")
_BAG_ACTION = re.compile(r"(?:列|理|整理|收拾|准备|安排|带|备|装|打包).{0,6}(?:行李|行囊|行装|旅行箱|换洗|衣物|衣服清单)")
_CLOTHES = re.compile(r"(?:衣服|衣物|行李|穿搭|换洗|衣裤|外套|带什么穿)")
_SINGLE = re.compile(r"(?<![\d十])(?:一|1)套(?:衣服|衣物|穿搭|搭配|衣裤|就够|够了|[，。！, ]|$)")
_TRAVEL = re.compile(r"旅行|旅游|出差|度假|玩一圈|去.{1,14}玩|出行|\b(?:trip|travel|vacation)\b", re.I)
_DURATION = re.compile(
    r"(?<![\d.])(\d{1,3})\s*(?:天|日游|days?\b)|"
    r"(?<![一二两三四五六七八九十])([一二两三四五六七八九十]{1,3})(?:天|日游)", re.I,
)
_ZH_DAYS = {word: i for i, word in enumerate("一二三四五六七八九十", start=1)} | {"两": 2}
_CITY = re.compile(
    r"(?:去|到|前往)([\u4e00-\u9fff]{1,12}?)(?=玩|旅游|旅行|出差|度假|[，。！、,]|$|"
    r"(?:待|住|呆|停留)?\s*(?:\d{1,3}|[一二两三四五六七八九十]{1,3})(?:天|日游))"
)
_EN_CITY = re.compile(r"\b(?:to|in) ([A-Za-z][A-Za-z -]{0,40}?)(?= for | on | next |[,.!?]|$)", re.I)
_NEXT_WEEKDAY = re.compile(r"(?<!下)下(?:周|星期|礼拜)([一二三四五六日天])")
_WEEKDAYS = "一二三四五六日天"


def _next_weekday(local_day: date, weekday: str) -> date:
    monday = local_day + timedelta(days=7 - local_day.weekday())
    return monday + timedelta(days=min(_WEEKDAYS.index(weekday), 6))


_ISO = re.compile(r"(?<!\d)\d{4}-\d{2}-\d{2}(?!\d)")
_CONFIRM = re.compile(
    r"^(?:就是|是|对[，, ]*就是|对[，, ]*是)?(?:旅游|旅行|休闲旅游|休闲旅行)(?:啊|呀|吧|嘛|的)?[。！! ]*$"
    r"|^(?:再试试|再试一次|再来一次|继续|接着来|帮我继续)[。！! ]*$"
    r"|^(?:yes[ ,.!]*|just )?(?:a )?(?:leisure trip|vacation|travel)[.! ]*$"
    r"|^(?:try again|retry|continue)[.! ]*$", re.I,
)
_COMPLEX = re.compile(
    r"翻译|举例|示例|假设|不需要打包|不打包|不要打包|不用打包|别打包|不想打包|不要生成|不用生成|已保存|刚保存|刚生成|"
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
    arrival_period: str | None = None
    single_outfit: bool = False

    @property
    def local_outing(self) -> bool:
        return self.destination in LOCAL_DESTINATIONS


def is_trip_continuation(question: str) -> bool:
    return _CONFIRM.fullmatch(question.strip()) is not None


def _duration(raw: str) -> int:
    if "十" not in raw:
        return _ZH_DAYS.get(raw, 0)
    tens, units = raw.split("十", 1)
    return (_ZH_DAYS.get(tens, 1) if tens else 1) * 10 + _ZH_DAYS.get(units, 0)


def _has_extra_constraints(question: str) -> bool:
    return bool(re.search(
        r"(?:不要|不穿|不带|只带|必须|保留|指定|两地|转机|婚礼|宴会|登山|海滩|"
        r"温度|气温|下雨|雨天|天气|洗衣)|\b(?:avoid|without|only pack|must|hiking|wedding|weather)\b",
        question, re.I,
    ))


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
    nearby = _LOCAL_OUTING.search(question)
    # Identify the action independently of a travel verb. A packing list
    # with an itinerary is actionable even when phrased as a terse noun phrase.
    luggage = _BAG.search(question) or _BAG_ACTION.search(question)
    packing = luggage or _PACK.search(question) or re.search(
        r"(?:带|装|备)(?:上|好)?(?:一|1)套(?:衣服|衣物|穿搭|[，。！, ]|$)", question,
    )
    if _COMPLEX.search(question) or not packing:
        return None
    duration = _DURATION.search(question)
    has_place = _CITY.search(question) or _EN_CITY.search(question)
    itinerary = _TRAVEL.search(question) or nearby or (duration and (has_place or _CLOTHES.search(question)))
    if not itinerary and not (luggage and (duration or has_place or _BAG_ACTION.search(question))):
        return None
    if re.search(
        r"快递|外卖|寄出|寄给|搬家|退货|打包带走|压缩包|(?:不想|别|不用)带|"
        r"(?:不要|不必|不用|别|取消|无需)(?:帮我)?(?:列|整理|收拾|准备|安排|打包)|"
        r"查看|翻看|查一下|上次的|之前的|之前那|上次那|原来的|刚才|这份|[「」『』“”]",
        question,
    ):
        return None
    single = bool(_SINGLE.search(question)) and not re.search(
        r"每天|一天一套|各一套|再带|另带|[2-9两二三四五六七八九十]套", question,
    )
    # Detailed constraints need the richer planning form rather than being
    # silently dropped by this narrow automatic draft route.
    extra_constraints = _has_extra_constraints(question)
    if single and "只带" in question:
        # Only remove the constraint we actually implement; keep other restrictions.
        stripped = re.sub(r"只带(?:一|1)套(?:衣服|衣物|穿搭|搭配|衣裤)?(?=[，。！, ]|$|就够)", "", question)
        if stripped != question:
            extra_constraints = _has_extra_constraints(stripped)
    durations = {
        int(match.group(1)) if match.group(1) else _duration(match.group(2))
        for match in _DURATION.finditer(question)
        if not question[match.end():].startswith(("后", "前"))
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
    if not cities and (nearby or any(
        part.strip() in LOCAL_DESTINATIONS for part in re.split(r"[，,。；;、]", question)
    )):
        city = "附近"
    dates: set[date] = set()
    invalid_date = False
    for raw in _ISO.findall(question):
        try:
            dates.add(date.fromisoformat(raw))
        except ValueError:
            invalid_date = True
    if "今天" in question:
        dates.add(local_day)
    if "明天" in question or re.search(r"\btomorrow\b", question, re.I):
        dates.add(local_day + timedelta(days=1))
    if "后天" in question:
        dates.add(local_day + timedelta(days=2))
    for weekday in _NEXT_WEEKDAY.findall(question):
        dates.add(_next_weekday(local_day, weekday))
    assumed = False
    if not dates and ("下周" in question or re.search(r"\bnext week\b", question, re.I)):
        dates.add(local_day + timedelta(days=7 - local_day.weekday()))
        assumed = True
    departure = next(iter(dates)) if len(dates) == 1 else None
    # Exact day unspecified is okay, but don't silently guess a conflicting date,
    # multiple destinations, or more elaborate itinerary constraints.
    complex_date = bool(re.search(
        r"下下(?:周|星期|礼拜)|下周末|(?<!下)(?:周|星期|礼拜)[一二三四五六日天末]|"
        r"(?:不是|不要|不在|改到)[^，。；]{0,8}下(?:周|星期|礼拜)|"
        r"\d{1,2}月\d{1,2}[日号]|\d{1,2}号出发|大后天|"
        r"(?:不是|不要|不在|改到)[^，。；]{0,8}(?:明天|下周|后天|今天)|"
        r"\b(?:next (?:monday|tuesday|wednesday|thursday|friday|saturday|sunday)|"
        r"not tomorrow|not next week)\b",
        question, re.I,
    ))
    if complex_date or invalid_date:
        departure, assumed = None, False
    scene = "business" if "出差" in question or re.search(r"\bbusiness trip\b", question, re.I) else "casual"
    if inherited and leisure_confirmation:
        scene = "casual"
    return TripRequest(city, days, departure, assumed, inherited, scene,
                       invalid_date or len(dates) > 1 or complex_date or len(cities) > 1 or extra_constraints,
                       single_outfit=single)


# Only the new runtime uses conversational collection. A pending trip is
# scoped to consecutive completed turns, not a global travel/chat mode.
_PACK_VARIANT = re.compile(r"打(?:个|一个|一份)包|收拾(?:一下|好)?行李|准备(?:一下)?行李")
_CANCEL_PACKING = re.compile(
    r"(?:不用|不要|不需要|不想|别|先不|取消)\s*(?:再)?"
    r"(?:打(?:个|一个|一份)?包|收拾(?:一下|好)?行李|准备(?:一下)?行李)"
)
_REPLY_PLACE = re.compile(
    r"(?:(?:我(?:要|想|打算|计划)?|打算|计划)?(?:去|到|前往))"
    r"([\u4e00-\u9fff]{2,12}?)(?:玩|旅游|旅行|度假|出差)?"
)
_REPLY_DURATION = re.compile(r"(?:待|玩|住|去)?(\d{1,3}|[一二两三四五六七八九十]{1,3})\s*天(?:左右|吧)?")
_REPLY_DATE = re.compile(r"(?:今天|明天|后天|下(?:周|星期|礼拜)[一二三四五六日天]|\d{4}-\d{2}-\d{2})(?:出发|走)?")
_REPLY_ARRIVAL = re.compile(r"(早上|上午|中午|下午|晚上|晚间|凌晨)(?:到达|抵达|到)")
_REPLY_BARE_PLACE = re.compile(r"[\u4e00-\u9fff]{2,8}")


def parse_itinerary_reply(question: str, local_day: date) -> TripRequest | None:
    """Parse unambiguous itinerary-only fields, not arbitrary natural conversation.

    A caller must additionally establish an active packing request. Unrecognized
    clauses, conflicting values and unrelated questions do not inherit a trip.
    """
    if len(question) > 200 or _COMPLEX.search(question) or _CANCEL_PACKING.search(question):
        return None
    parts = [part.strip() for part in re.split(r"[，,。；;、\n]+", question.strip()) if part.strip()]
    city: str | None = None
    days: int | None = None
    departure: date | None = None
    arrival: str | None = None
    unmatched: list[str] = []
    for part in parts:
        # Keep a destination and a duration together when punctuation is omitted.
        duration_match = _DURATION.search(part)
        if (
            duration_match and duration_match.end() == len(part)
            and _LOCAL_REPLY.fullmatch(part[:duration_match.start()])
        ):
            if city is not None:
                return None
            city = "附近"
            part = duration_match.group()
        if _LOCAL_REPLY.fullmatch(part):
            if city is not None:
                return None
            city = "附近"
        elif match := _REPLY_DURATION.fullmatch(part):
            if days is not None:
                return None
            raw = match.group(1)
            days = int(raw) if raw.isascii() else _duration(raw)
            if not 1 <= days <= 90:
                return None
        elif _REPLY_DATE.fullmatch(part):
            if departure is not None:
                return None
            raw = part.removesuffix("出发").removesuffix("走")
            if weekday := _NEXT_WEEKDAY.fullmatch(raw):
                departure = _next_weekday(local_day, weekday.group(1))
                continue
            offsets = {"今天": 0, "明天": 1, "后天": 2}
            try:
                departure = local_day + timedelta(days=offsets[raw]) if raw in offsets else date.fromisoformat(raw)
            except ValueError:
                return None
        elif match := _REPLY_ARRIVAL.fullmatch(part):
            if arrival is not None:
                return None
            arrival = match.group(1)
        elif match := _REPLY_PLACE.fullmatch(part):
            if city is not None:
                return None
            city = match.group(1)
        else:
            unmatched.append(part)
    if unmatched:
        # A bare place is safe to consider only in a clearly structured
        # itinerary with both duration and departure, never a lone chat reply.
        if len(unmatched) != 1 or city is not None or days is None or departure is None:
            return None
        if not _REPLY_BARE_PLACE.fullmatch(unmatched[0]):
            return None
        city = unmatched[0]
    if not any((city, days, departure, arrival)):
        return None
    if city is not None and city not in LOCAL_DESTINATIONS and days is None and departure is None and arrival is None:
        if not re.search(r"旅游|旅行|度假|出差|玩$|(?:市|县|区|省|国)$", question):
            return None
    return TripRequest(
        city, days, departure, scene="business" if "出差" in question else "casual", arrival_period=arrival,
    )


def parse_conversational_trip(question: str, local_day: date) -> TripRequest | None:
    if _CANCEL_PACKING.search(question):
        return None
    normalized = _PACK_VARIANT.sub("打包", question)
    if _PACK_VARIANT.search(question) and "行李" in question and not _TRAVEL.search(normalized):
        normalized += "，旅行"
    return parse_trip_request(normalized, local_day)


def continue_conversational_trip(pending: TripRequest, question: str, local_day: date) -> TripRequest | None:
    if is_trip_continuation(question):
        return replace(pending, inherited=True)
    if pending.needs_clarification:
        return None
    update = parse_itinerary_reply(question, local_day)
    if update is None:
        return None
    # Explicitly supplied fields replace earlier provisional ones. Missing
    # fields keep their original date anchor rather than reinterpret history.
    return TripRequest(
        update.destination or pending.destination,
        update.days if update.days is not None else pending.days,
        update.departure or pending.departure,
        date_assumed=pending.date_assumed and update.departure is None,
        inherited=True,
        scene="business" if "出差" in question else pending.scene,
        arrival_period=update.arrival_period or pending.arrival_period,
        single_outfit=pending.single_outfit,
    )


def pending_trip_context(trip: TripRequest) -> dict[str, object]:
    return {
        "destination": trip.destination, "days": trip.days, "single_outfit": trip.single_outfit,
        "departure": trip.departure.isoformat() if trip.departure else None,
        "date_assumed": trip.date_assumed, "scene": trip.scene,
        "needs_clarification": trip.needs_clarification, "arrival_period": trip.arrival_period,
    }


def trip_from_context(raw: object) -> TripRequest | None:
    if not isinstance(raw, dict):
        return None
    city, days, departure = raw.get("destination"), raw.get("days"), raw.get("departure")
    scene, arrival = raw.get("scene"), raw.get("arrival_period")
    if (
        (city is not None and (not isinstance(city, str) or not 1 <= len(city) <= 120))
        or (days is not None and (type(days) is not int or not 1 <= days <= 90))
        or (departure is not None and not isinstance(departure, str))
        or scene not in ("casual", "business")
        or (arrival is not None and arrival not in ("早上", "上午", "中午", "下午", "晚上", "晚间", "凌晨"))
    ):
        return None
    try:
        day = date.fromisoformat(departure) if departure else None
    except ValueError:
        return None
    return TripRequest(
        city, days, day, date_assumed=raw.get("date_assumed") is True, inherited=True, scene=scene,
        needs_clarification=raw.get("needs_clarification") is True, arrival_period=arrival,
        single_outfit=raw.get("single_outfit") is True,
    )


def restore_trip(raw: object, question: str) -> TripRequest | None:
    """Recover pre-fix weekday drafts relative to their stored Monday, never to the day of reopening."""
    trip = trip_from_context(raw)
    if (
        trip and trip.date_assumed and trip.needs_clarification and trip.departure
        and trip.departure.weekday() == 0 and _NEXT_WEEKDAY.search(question)
    ):
        parsed = parse_conversational_trip(question, trip.departure - timedelta(days=7))
        if parsed and parsed.destination == trip.destination and parsed.days == trip.days:
            return parsed
    return trip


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
    if trip.single_outfit:
        heading = f"{place}玩{trip.days}天" if trip.local_outing else f"去{place}{trip.days}天"
        if not pieces or not planned_days:
            return f"{heading}，还没找到一套能搭起来的衣服。清单里标出了缺的单品。"
        parts = [f"{heading}，按你说的只带一套。" if planned_days == trip.days
                 else f"{heading}，这套衣服暂时只能安排{planned_days}天，剩余日期请看清单。"]
        if trip.departure:
            prefix = "暂按" if trip.date_assumed else ""
            parts.append(f"{prefix}{trip.departure.month}月{trip.departure.day}日出发。")
        if missing_shoes:
            parts.append("没选到合适的鞋，出门时记得穿双走路舒服的。")
        if missing_outerwear:
            parts.append("外套也要另行确认。")
        if not trip.departure:
            parts.append("日期还没定，先按当季选，没参考天气预报。")
        elif weather_summary:
            parts.append(weather_summary + "。")
        return "".join(parts)
    purpose = "出差" if trip.scene == "business" else "玩"
    lines = [f"去{place}{purpose}{trip.days}天，我先帮你搭一份能互相配着穿的行李草稿。"]
    if not trip.departure:
        lines.append("还没定日期，先按当季安排。")
    if trip.date_assumed and trip.departure:
        lines.append(f"你说下周，我暂按{trip.departure.month}月{trip.departure.day}日出发，等你确定日期再调整。")
    elif trip.departure:
        lines.append(f"{trip.departure.month}月{trip.departure.day}日出发。")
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
