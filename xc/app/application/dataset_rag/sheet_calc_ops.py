"""表格计算的纯值解析与条件匹配函数（从 sheet_calc 拆出以控制单文件体积）。"""

from __future__ import annotations

import datetime
import math
import re
from decimal import Decimal, InvalidOperation, localcontext
from typing import Any

_NUM_RE = re.compile(r"^-?\d+(?:\.\d+)?$")
_COORD_RE = re.compile(r"^\$?([A-Za-z]{1,3})\$?([0-9]{1,7})$")


def _to_decimal(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        if isinstance(value, float) and not math.isfinite(value):
            return None
        try:
            return Decimal(str(value))
        except InvalidOperation:
            return None
    text = str(value).strip()
    if not text:
        return None
    neg = text.startswith("(") and text.endswith(")")
    cleaned = text.strip("()").replace("￥", "").replace("¥", "").replace("$", "")
    cleaned = cleaned.replace(",", "").replace("，", "").replace(" ", "").replace("\u3000", "")
    if cleaned.endswith("元"):
        cleaned = cleaned[:-1]
    if not _NUM_RE.fullmatch(cleaned):
        return None
    try:
        dec = Decimal(cleaned)
        return -dec if neg else dec
    except InvalidOperation:
        return None


def _fmt_dec(d: Decimal, places: int | None = None) -> str:
    with localcontext() as ctx:
        ctx.prec = 28
        val = +d
    if places is not None:
        quant = Decimal(1).scaleb(-places)
        return format(val.quantize(quant), "f")
    rounded = val.quantize(Decimal("0.000001"))
    return format(rounded.normalize(), "f")


def _col_to_idx(col: Any) -> int:
    if isinstance(col, int) and not isinstance(col, bool):
        return col
    s = str(col or "").strip().upper().lstrip("$")
    if s.isdigit():
        return int(s)
    if not re.fullmatch(r"[A-Z]{1,3}", s):
        raise ValueError(f"无效列标识: {col!r}")
    n = 0
    for ch in s:
        n = n * 26 + (ord(ch) - 64)
    return n


def _parse_coord(coord: str) -> tuple[int, int]:
    m = _COORD_RE.fullmatch(str(coord or "").strip())
    if not m:
        raise ValueError(f"无效单元格坐标: {coord!r}")
    return int(m.group(2)), _col_to_idx(m.group(1))


def _cell_at(rows: list[list[Any]], row_1: int, col_1: int) -> Any:
    if row_1 < 1 or row_1 > len(rows):
        return None
    row = rows[row_1 - 1] or []
    if col_1 < 1 or col_1 > len(row):
        return None
    return row[col_1 - 1]


def _excel_serial_to_iso(value: Decimal) -> str:
    try:
        from openpyxl.utils.datetime import from_excel

        dt = from_excel(float(value))
        return dt.strftime("%Y-%m-%d")
    except (ValueError, TypeError, OverflowError):
        return ""


def _iso_date_text(v: Any) -> str | None:
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (datetime.datetime, datetime.date)):
        return v.date().isoformat() if isinstance(v, datetime.datetime) else v.isoformat()
    num = _to_decimal(v)
    if num is not None:
        if Decimal("30000") <= num <= Decimal("60000"):
            return _excel_serial_to_iso(num)
        return None
    m = re.match(r"^\s*(\d{4})\s*[-/.年]\s*(\d{1,2})\s*[-/.月]\s*(\d{1,2})\s*日?\s*$", str(v))
    if m:
        try:
            return datetime.date(int(m.group(1)), int(m.group(2)), int(m.group(3))).isoformat()
        except ValueError:
            return None
    return None


def _match_where(row: list[Any], where: list[dict[str, Any]]) -> bool:
    for cond in where or []:
        if not isinstance(cond, dict):
            continue
        col_idx = _col_to_idx(cond.get("col"))
        op = str(cond.get("op") or "eq").strip().lower()
        raw = _cell_at([row], 1, col_idx)
        sval = "" if raw is None else str(raw).strip()
        if op == "empty":
            if sval:
                return False
            continue
        if op == "not_empty":
            if not sval:
                return False
            continue
        target = cond.get("value")
        target_s = "" if target is None else str(target).strip()
        d_target = _iso_date_text(target)
        if d_target and op in ("eq", "ne", "gt", "gte", "lt", "lte"):
            d_raw = _iso_date_text(raw)
            if d_raw is not None:
                date_ok = {
                    "eq": d_raw == d_target,
                    "ne": d_raw != d_target,
                    "gt": d_raw > d_target,
                    "gte": d_raw >= d_target,
                    "lt": d_raw < d_target,
                    "lte": d_raw <= d_target,
                }[op]
                if not date_ok:
                    return False
                continue
        if op == "contains":
            if target_s.lower() not in sval.lower():
                return False
            continue
        if op == "not_contains":
            if target_s.lower() in sval.lower():
                return False
            continue
        dv = _to_decimal(raw)
        dt = _to_decimal(target)
        if dv is not None and dt is not None:
            a_d, b_d = dv, dt
            cmp_ok = {
                "eq": a_d == b_d,
                "ne": a_d != b_d,
                "gt": a_d > b_d,
                "gte": a_d >= b_d,
                "lt": a_d < b_d,
                "lte": a_d <= b_d,
            }.get(op)
            if cmp_ok is None:
                raise ValueError(f"不支持的筛选条件 op: {op}")
            if not cmp_ok:
                return False
            continue
        cmp_s = {
            "eq": sval.lower() == target_s.lower(),
            "ne": sval.lower() != target_s.lower(),
        }.get(op)
        if cmp_s is None:
            raise ValueError(f"字符串筛选仅支持 eq/ne/contains/not_contains，收到: {op}")
        if not cmp_s:
            return False
    return True
