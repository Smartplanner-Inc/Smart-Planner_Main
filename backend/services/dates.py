"""Deterministic resolution of relative due-date expressions.

LLMs are unreliable at calendar arithmetic, so syllabus ingest re-resolves
every ``due_expression`` here against an explicit anchor and only falls back
to the model's ISO date when the expression is not understood.

Conventions (documented so results are predictable):

* ``"Friday"`` / ``"this Friday"`` / ``"due Fri"``: the next Friday on or
  after the anchor date (today counts).
* ``"next Tuesday"``: the Tuesday in the *following* Monday-start week.
* ``"Week 3"``: week 1 is the Monday-start week containing the semester start;
  a bare week resolves to that week's Friday, ``"Week 3 Monday"`` /
  ``"Monday of week 3"`` to the named day.
* ``"end of month"`` / ``"end of next month"``: the month's last day;
  ``"end of week"``: Friday of the current week (or today if past Friday).
* ``"Dec 5"``, ``"5 December"``, ``"12/5"`` (US month/day): the next
  occurrence no earlier than one week before the semester start (or anchor).
"""

import calendar
import re
from dataclasses import dataclass
from datetime import date, time, timedelta
from typing import Optional

WEEKDAYS = {
    "monday": 0, "mon": 0,
    "tuesday": 1, "tue": 1, "tues": 1,
    "wednesday": 2, "wed": 2, "weds": 2,
    "thursday": 3, "thu": 3, "thur": 3, "thurs": 3,
    "friday": 4, "fri": 4,
    "saturday": 5, "sat": 5,
    "sunday": 6, "sun": 6,
}
MONTHS = {
    "january": 1, "jan": 1, "february": 2, "feb": 2, "march": 3, "mar": 3,
    "april": 4, "apr": 4, "may": 5, "june": 6, "jun": 6, "july": 7, "jul": 7,
    "august": 8, "aug": 8, "september": 9, "sep": 9, "sept": 9,
    "october": 10, "oct": 10, "november": 11, "nov": 11, "december": 12, "dec": 12,
}
NUMBER_WORDS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
    "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "a": 1, "an": 1,
}

_WD = r"(monday|mon|tuesday|tues|tue|wednesday|weds|wed|thursday|thurs|thur|thu|friday|fri|saturday|sat|sunday|sun)"
_MON = r"(january|jan|february|feb|march|mar|april|apr|may|june|jun|july|jul|august|aug|september|sept|sep|october|oct|november|nov|december|dec)"


@dataclass(frozen=True)
class ResolvedDate:
    date: date
    time: Optional[time]
    rule: str


def _end_of_month(year, month):
    return date(year, month, calendar.monthrange(year, month)[1])


def _add_months(d, months):
    m = d.month - 1 + months
    return date(d.year + m // 12, m % 12 + 1, 1)


def _upcoming_weekday(anchor, weekday):
    return anchor + timedelta(days=(weekday - anchor.weekday()) % 7)


def _week_monday(d):
    return d - timedelta(days=d.weekday())


def _extract_time(text):
    """Pull a clock time out of the text. Returns (time|None, text_without_time)."""
    if re.search(r"\bnoon\b", text):
        return time(12, 0), re.sub(r"\bnoon\b", " ", text)
    if re.search(r"\bmidnight\b", text):
        return time(23, 59), re.sub(r"\bmidnight\b", " ", text)
    m = re.search(r"\b(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*(a\.?m\.?|p\.?m\.?)(?=\s|$|[,.;])", text)
    if m:
        hour, minute = int(m.group(1)), int(m.group(2) or 0)
        meridian = m.group(3).replace(".", "")
        if not (1 <= hour <= 12 and 0 <= minute < 60):
            return None, text
        if meridian == "pm" and hour != 12:
            hour += 12
        if meridian == "am" and hour == 12:
            hour = 0
        return time(hour, minute), text[:m.start()] + " " + text[m.end():]
    m = re.search(r"\b(?:at\s+)([01]?\d|2[0-3]):([0-5]\d)\b", text) or re.search(
        r"\b([01]?\d|2[0-3]):([0-5]\d)\b", text
    )
    if m:
        return time(int(m.group(1)), int(m.group(2))), text[:m.start()] + " " + text[m.end():]
    return None, text


def _normalize(expression):
    text = str(expression or "").lower().strip()
    text = re.sub(r"[()\[\]]", " ", text)
    text = re.sub(r"\b(\d+)(st|nd|rd|th)\b", r"\1", text)
    text = re.sub(r"\b(due|by|on|before|deadline|is|submit|submitted|the|end of day|eod)\b[:]?", " ", text)
    return re.sub(r"\s+", " ", text).strip(" ,.;:-")


def _year_for(month, day, threshold):
    year = threshold.year
    for candidate_year in (year, year + 1):
        try:
            candidate = date(candidate_year, month, day)
        except ValueError:
            continue
        if candidate >= threshold:
            return candidate
    return None


def resolve_relative_date(expression, anchor, semester_start=None):
    """Resolve ``expression`` to a :class:`ResolvedDate`, or None if not understood.

    ``anchor`` is "today" in the user's timezone (a ``date``).
    """
    if not expression or not isinstance(anchor, date):
        return None
    raw = str(expression)
    text = _normalize(raw)
    clock, text = _extract_time(text)
    text = re.sub(r"\s+", " ", text).strip(" ,.;:-@")
    year_threshold = (semester_start or anchor) - timedelta(days=7)

    def done(d, rule):
        return ResolvedDate(d, clock, rule)

    # ISO 8601 date
    m = re.search(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b", text)
    if m:
        try:
            return done(date(int(m.group(1)), int(m.group(2)), int(m.group(3))), "iso")
        except ValueError:
            return None

    if re.fullmatch(r"(today|tonight|this evening)", text):
        return done(anchor, "today")
    if re.fullmatch(r"(day after tomorrow|overmorrow)", text):
        return done(anchor + timedelta(days=2), "day_after_tomorrow")
    if re.fullmatch(r"(tomorrow|tmrw|tmr)( night| morning| evening)?", text):
        return done(anchor + timedelta(days=1), "tomorrow")

    # in N days / weeks, N days from now
    m = re.fullmatch(r"(?:in )?(\d+|" + "|".join(NUMBER_WORDS) + r") (day|days|week|weeks)(?: from now| later)?", text)
    if m and (text.startswith("in ") or "from now" in text or "later" in text):
        n = int(m.group(1)) if m.group(1).isdigit() else NUMBER_WORDS[m.group(1)]
        days = n * (7 if m.group(2).startswith("week") else 1)
        return done(anchor + timedelta(days=days), "offset")

    # end of (this|next) month / week
    m = re.fullmatch(r"end of (this |next |current )?(month|week)", text)
    if m:
        which = (m.group(1) or "").strip()
        if m.group(2) == "month":
            base = _add_months(anchor, 1) if which == "next" else anchor
            return done(_end_of_month(base.year, base.month), "end_of_month")
        monday = _week_monday(anchor) + (timedelta(days=7) if which == "next" else timedelta())
        friday = monday + timedelta(days=4)
        return done(max(friday, anchor) if which != "next" else friday, "end_of_week")

    # next week (no weekday) -> Friday of next week
    if text == "next week":
        return done(_week_monday(anchor) + timedelta(days=7 + 4), "next_week")

    # Week N [weekday] | weekday of week N | week N, weekday
    m = re.fullmatch(r"(?:" + _WD + r" (?:of |in )?)?week (\d{1,2})(?:,? " + _WD + r")?", text)
    if m:
        if semester_start is None:
            return None
        week = int(m.group(2))
        if not 1 <= week <= 30:
            return None
        weekday_name = m.group(1) or m.group(3)
        weekday = WEEKDAYS[weekday_name] if weekday_name else 4
        monday = _week_monday(semester_start) + timedelta(weeks=week - 1)
        return done(monday + timedelta(days=weekday), "semester_week")

    # (this|next|coming) weekday
    m = re.fullmatch(r"(this |next |coming |this coming )?" + _WD, text)
    if m:
        qualifier = (m.group(1) or "").strip()
        weekday = WEEKDAYS[m.group(2)]
        if qualifier == "next":
            return done(_week_monday(anchor) + timedelta(days=7 + weekday), "next_weekday")
        return done(_upcoming_weekday(anchor, weekday), "upcoming_weekday")

    # Month day [year] | day Month [year]  (optional leading weekday)
    text_md = re.sub(r"^" + _WD + r",? ", "", text)
    m = re.fullmatch(_MON + r"\.? (\d{1,2})(?:,? (\d{4}))?", text_md) or None
    if m:
        month, day, year = MONTHS[m.group(1)], int(m.group(2)), m.group(3)
    else:
        m2 = re.fullmatch(r"(\d{1,2}) " + _MON + r"\.?(?:,? (\d{4}))?", text_md)
        if m2:
            month, day, year = MONTHS[m2.group(2)], int(m2.group(1)), m2.group(3)
        else:
            m3 = re.fullmatch(r"(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?", text_md)
            if not m3:
                return None
            month, day, year = int(m3.group(1)), int(m3.group(2)), m3.group(3)
            if year and len(year) == 2:
                year = "20" + year
    try:
        if year:
            return done(date(int(year), month, day), "month_day")
        resolved = _year_for(month, day, year_threshold)
        return done(resolved, "month_day") if resolved else None
    except ValueError:
        return None
