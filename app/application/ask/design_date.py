"""Resolve unambiguous single-day design requests using the user's local day.

This is deliberately not a general date/intent parser. Multiple distinct dates,
negated dates, quoted examples, and travel/multi-day requests remain on the
existing context path. Relative dates are anchored to original admission time.
"""

import re
from datetime import date, timedelta

_ISO_DATE = re.compile(r"(?<!\d)\d{4}-\d{2}-\d{2}(?!\d)")
_RELATIVE = re.compile(
    r"大后天|后天|明天|明日|今天|今日|当天|\b(?:the day after tomorrow|day after tomorrow|tomorrow|today)\b",
    re.IGNORECASE,
)
_OFFSETS = {
    "今天": 0, "今日": 0, "today": 0, "明天": 1, "明日": 1, "tomorrow": 1,
    "后天": 2, "day after tomorrow": 2, "the day after tomorrow": 2,
}
_UNSUPPORTED = re.compile(
    r'[「」『』“”"]|翻译|假设示例|举例|示例|多日|每天|行程|旅行|出差|'
    r"\b(?:translate|example|itinerary|multi.day|travel|trip|each day)\b",
    re.IGNORECASE,
)
_NEGATIVE_DATE = re.compile(
    r"(?:不是|不要|不在|不是在|改掉|而不是|别在)\s*(?:今天|今日|明天|明日|后天|\d{4}-\d{2}-\d{2})"
    r"|\b(?:not|instead of)\s+(?:today|tomorrow|the day after tomorrow|\d{4}-\d{2}-\d{2})\b",
    re.IGNORECASE,
)


def explicit_design_date(question: str, local_day: date) -> date | None:
    if _UNSUPPORTED.search(question) or _NEGATIVE_DATE.search(question):
        return None
    dates: set[date] = set()
    for match in _ISO_DATE.finditer(question):
        try:
            dates.add(date.fromisoformat(match.group()))
        except ValueError:
            return None
    for match in _RELATIVE.finditer(question):
        word = match.group().casefold()
        if word == "当天":
            # "当天" points to an already identified event, not necessarily today.
            continue
        offset = _OFFSETS.get(word)
        if offset is None:
            return None
        dates.add(local_day + timedelta(days=offset))
    return next(iter(dates)) if len(dates) == 1 else None


def contains_conflicting_iso_date(text: str, target: date) -> bool:
    """Catch contradictory calendar dates in newly generated brief prose."""
    for match in _ISO_DATE.finditer(text):
        try:
            if date.fromisoformat(match.group()) != target:
                return True
        except ValueError:
            return True
    return False
