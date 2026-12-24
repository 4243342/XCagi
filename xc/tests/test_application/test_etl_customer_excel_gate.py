"""B31 发布门槛：客户原件闭环，不把单项或合成 Excel 当成通过。"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from openpyxl import Workbook


def _matrix_book(path, *, marks=("√", "✘"), extra_rows=()):
    import calendar

    book = Workbook()
    sheet = book.active
    sheet.title = "考勤"
    for year, month in ((2026, 2), (2026, 3)):
        days = calendar.monthrange(year, month)[1]
        sheet.append([f"{year}年{month}月考勤表"])
        sheet.append(
            [
                "",
                *(
                    "一二三四五六日"[calendar.weekday(year, month, day)]
                    for day in range(1, days + 1)
                ),
            ]
        )
        sheet.append(["姓名", *range(1, days + 1)])
        sheet.append(["张三", marks[0], marks[1]])
        sheet.append(["李四"])
        sheet.append(["备注：月底结算"])
    for row in extra_rows:
        sheet.append(row)
    book.save(path)
    book.close()


def test_unknown_mark_is_an_exception_not_a_silent_value(tmp_path):
    from app.application.elt.attendance_pipeline import parse_attendance_dataset

    path = tmp_path / "考勤.xlsx"
    _matrix_book(path, marks=("√", "Ⅹ"))
    dataset = parse_attendance_dataset(path, max_rows=100)
    issues = [row.provenance["clean"]["validation_result"] for row in dataset.rows]
    assert len(dataset.rows) == 4
    assert sum(1 for item in issues if item) == 2
    assert all(issue["code"] == "ELT_ATTENDANCE_MARK_UNKNOWN" for item in issues for issue in item)
    assert all(not row.values["business_id"] for row, item in zip(dataset.rows, issues) if item)


def _synthetic_daily_book(path, *, sheets=1, wide=False):
    book = Workbook()
    columns = (0, 26, 27, 28, 29) if wide else range(5)
    for index in range(sheets):
        sheet = book.active if index == 0 else book.create_sheet()
        sheet.title = f"业务{index + 1}"
        for values in (
            ("姓名", "工号", "日期", "上班1打卡时间", "下班1打卡时间"),
            ("测试甲", f"E{index}", "2026-03-02", "2026-03-02 08:00", "2026-03-02 17:30"),
        ):
            line = [None] * (max(columns) + 1)
            for column, value in zip(columns, values):
                line[column] = value
            sheet.append(line)
    book.save(path)
    book.close()


def _source_evidence_case(tmp_path):
    import hashlib

    original = tmp_path / "customer-original.xlsx"
    workbook = Workbook()
    workbook.active.append(["姓名", "工号", "日期", "上班1打卡时间", "下班1打卡时间"])
    workbook.active.append(["甲", "E01", "2026-03-02", "08:00", "17:30"])
    workbook.save(original)
    workbook.close()
    sha = hashlib.sha256(original.read_bytes()).hexdigest()
    base = {
        "version": "1.0.0.7",
        "task_id": "t1",
        "tenant_id": "tenant1",
        "customer_id": "customer1",
        "build_sha": "a" * 40,
    }
    evidence = {
        **base,
        "evidence_class": "customer_original",
        "sha256": sha,
        "confirmed": True,
        "source_receipt": {
            **base,
            "source_sha256": sha,
            "upload_receipt_id": "upload1",
            "uploaded_by": "customer1",
        },
        "approval_receipt": {
            **base,
            "source_sha256": sha,
            "status": "approved",
            "approval_id": "approval1",
            "approved_by": "reviewer1",
            "plan_sha256": "b" * 64,
        },
    }
    oracle = tmp_path / "baseline.json"
    env = {
        "XCAGI_ELT_CUSTOMER_EXCEL": str(original),
        "XCAGI_ELT_MANUAL_BASELINE": str(oracle),
        "XCAGI_ELT_GATE_BUILD_SHA": "a" * 40,
    }
    return original, oracle, evidence, env


