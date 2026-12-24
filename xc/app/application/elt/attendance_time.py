"""Parse workbook dates and clocks, and apply the attendance shift and rounding rules."""
from __future__ import annotations

import re
from datetime import date, datetime, time

_DATE_RE = re.compile(r"(20\d{2}|\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})")


def _hours(work_date: str | None, clock_in: str | None, clock_out: str | None) -> dict[str, float]:
    """Weekday windows 08:00–12:00 and 13:30–17:30; Sunday is overtime; night starts at 18:00."""
    parsed_date = _parse_date(work_date or "")
    start = _parse_clock(clock_in or "", parsed_date)
    end = _parse_clock(clock_out or "", parsed_date)
    if parsed_date is None or start is None or end is None or end <= start:
        return {"regular_hours": 0.0, "sunday_overtime_hours": 0.0, "night_overtime_hours": 0.0}
    if parsed_date.weekday() == 6:
        regular = 0.0
        sunday = round((end - start).total_seconds() / 3600.0, 2)
    else:
        regular = round(
            _overlap(start, end, time(8, 0), time(12, 0))
            + _overlap(start, end, time(13, 30), time(17, 30)),
            2,
        )
        sunday = 0.0
    night = 0.0
    night_base = datetime.combine(parsed_date, time(18, 0))
    if end > night_base:
        night = _round_half_hour_with_25_minute_grace((end - night_base).total_seconds() / 3600.0)
    return {
        "regular_hours": regular,
        "sunday_overtime_hours": sunday,
        "night_overtime_hours": night,
    }


def _overlap(start: datetime, end: datetime, window_start: time, window_end: time) -> float:
    left = max(start, datetime.combine(start.date(), window_start))
    right = min(end, datetime.combine(start.date(), window_end))
    if right <= left:
        return 0.0
    return (right - left).total_seconds() / 3600.0


def _round_half_hour_with_25_minute_grace(value: float) -> float:
    if value <= 0:
        return 0.0
    whole = int(value * 2)
    remainder_minutes = (value - (whole / 2)) * 60
    if remainder_minutes >= 25:
        whole += 1
    return round(whole / 2, 2)


def _iso_date(value: str) -> str:
    parsed = _parse_date(value)
    return parsed.isoformat() if parsed else ""


def _parse_date(value: str) -> date | None:
    if not value:
        return None
    match = _DATE_RE.search(value.replace(" ", ""))
    if not match:
        return None
    year = int(match.group(1))
    if year < 100:
        year += 2000
    try:
        return date(year, int(match.group(2)), int(match.group(3)))
    except ValueError:
        return None


def _parse_clock(value: str, on: date | None) -> datetime | None:
    if not value or on is None:
        return None
    match = re.search(r"(\d{1,2}):(\d{2})", value)
    if not match:
        return None
    try:
        return datetime.combine(on, time(int(match.group(1)), int(match.group(2))))
    except ValueError:
        return None


def _clock_text(value: str) -> str:
    match = re.search(r"(\d{1,2}:\d{2})", value)
    return match.group(1) if match else ""
