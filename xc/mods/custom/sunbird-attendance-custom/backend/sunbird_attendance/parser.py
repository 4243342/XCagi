"""Resolve workbook types and parsing against the currently installed engine."""

from typing import TYPE_CHECKING

from app.mod_sdk.attendance import _engine_export

if TYPE_CHECKING:
    from attendance_engine.parser import (
        DATE_RE,
        DATETIME_FORMATS,
        AttendanceDayRecord,
        ParsedAttendanceWorkbook,
        ResolvedHeader,
        dingtalk_work_hours_as_hours,
        distinct_people_for_detail_template,
        extract_month_label,
        parse_attendance_workbook,
        parse_clock_datetime,
        parse_work_date,
        resolve_daily_stats_header,
        resolve_raw_records_header,
    )

__all__ = [
    "DATE_RE",
    "DATETIME_FORMATS",
    "ResolvedHeader",
    "resolve_daily_stats_header",
    "resolve_raw_records_header",
    "parse_work_date",
    "parse_clock_datetime",
    "extract_month_label",
    "distinct_people_for_detail_template",
    "AttendanceDayRecord",
    "ParsedAttendanceWorkbook",
    "dingtalk_work_hours_as_hours",
    "parse_attendance_workbook",
]


def __getattr__(name: str):
    if name not in __all__:
        raise AttributeError(name)
    return _engine_export("parser", name)
