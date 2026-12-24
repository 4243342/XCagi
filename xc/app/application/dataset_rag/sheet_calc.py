"""AI 指定口径、程序精确执行的表格计算层（AI-first 表格问答）。

模型负责理解问题与列语义并给出小 JSON 计算计划（取单元格、按条件聚合某列、组合加减乘除），
Python 用 Decimal 对完整工作表网格执行确定性计算，避免模型对上百行数字做文本片段心算。
"""

from __future__ import annotations

import ast
import datetime
import json
import math
import re
from decimal import Decimal, DivisionByZero, InvalidOperation, localcontext
from typing import Any

from app.utils.operational_errors import RECOVERABLE_ERRORS

_PLANNER_SYSTEM = (
    "你是表格计算规划器。只输出一个 JSON 对象，严禁输出任何解释、Markdown 或 <tool_call>。 "
    '格式：{"calculations": [ ... ]}。每个元素含 id（如 c1,c2）、label（简短中文说明）和 op。 '
    "支持 op："
    '1) {"op":"cell","sheet":"工作表名","coord":"E3","as_date":false,"document":"可选文件名片段"} 取某单元格；'
    '2) {"op":"agg_col","sheet":"工作表名","col":"L","agg":"sum","start_row":2,"end_row":9999,"where":[{"col":"A","op":"eq","value":"2026-09-27"}],"document":"可选文件名片段","as_date":false} '
    "其中 agg 支持 sum/count/count_rows/avg/min/max/positive_sum/negative_sum（sum 会自动同时给出正值合计与负值合计）；"
    "where 条件 op 支持 eq/ne/gt/gte/lt/lte/contains/not_contains/empty/not_empty；end_row 写大行号会自动覆盖到表尾全部行；"
    '3) {"op":"expr","expr":"c1 - c2"} 用前面已定义 id 和数字做加减乘除括号运算（如占比写 "c2 / c1 * 100"）。 '
    "规划要点："
    "① 严格根据问题指定的文件（用 document 写文件名关键部分）和工作表计算，不要拿无关文件的工作表凑数；"
    "② 看预览表头与列字母选准目标列，区分单价/金额/数量/日期列；同名工作表在不同文件时务必带 document；"
    "③ 默认从第 2 行开始扫描（start_row 缺省为 2，第 1 行常是标题或表头；若确认第 1 行就是有效明细且用户要求包含首行，可显式传 start_row=1），"
    "并注意不要把期初/结转、合计/汇总标签行混进求和区间（用 start_row/end_row 或 where 排除）；"
    "where 条件比较日期时 value 可直接写 \"2026-09-27\" 这样的日期字符串，程序会自动和 Excel 日期序列号精确比对，不要自己换算序列号；"
    "只计算问题真正问到的指标，不要为凑答案去取一个无关的孤立单元格冒充合计；"
    "④ 滚动余额类列（每行是上期加本期滚动得出的“期末/余额”列）不可整列相加，累计发生额应取发生额列或合计行单元格；"
    "⑤ 若工作表开头明确标有汇总金额单元格且问题问该表汇总，优先用 cell 取该单元格，可另加 agg_col 交叉核对；"
    "⑥ 问日期范围时分别对日期列用 agg='min' 和 agg='max' 并传 \"as_date\":true，程序会给准确 YYYY-MM-DD，禁止心算序列号；"
    "⑦ 控制在 1–5 项计算内，优先用带 where 的 agg_col 完成，严禁罗列十几二十个 cell 再逐个相加。"
)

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


def _resolve_sheet(
    item: dict[str, Any], grids: list[dict[str, Any]]
) -> tuple[str, dict[str, Any], dict[str, Any]]:
    doc_ref = str(item.get("document") or "").strip().lower()
    sheet_ref = str(item.get("sheet") or "").strip().strip("'\"")

    candidates: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for g in grids:
        source = str(g.get("source") or "")
        if doc_ref and doc_ref not in source.lower() and doc_ref not in str(g.get("document_id") or "").lower():
            continue
        for s in g.get("sheets") or []:
            candidates.append((g, s))
    if not candidates:
        for g in grids:
            for s in g.get("sheets") or []:
                candidates.append((g, s))

    exact = [(g, s) for g, s in candidates if str(s.get("name") or "").strip().lower() == sheet_ref.lower()]
    pool = exact
    if not pool and sheet_ref:
        pool = [
            (g, s)
            for g, s in candidates
            if sheet_ref.lower() in str(s.get("name") or "").lower()
            or str(s.get("name") or "").lower() in sheet_ref.lower()
        ]
        pool.sort(key=lambda pair: len(str(pair[1].get("name") or "")))
    if not pool and doc_ref and len(candidates) == 1:
        pool = candidates
    if not pool:
        raise ValueError(f"找不到工作表 {sheet_ref!r}（文档提示 {doc_ref!r}）")
    if len(pool) > 1 and doc_ref:
        exact_doc = [p for p in pool if str(p[0].get("source") or "").lower().startswith(doc_ref)]
        if len(exact_doc) == 1:
            return exact_doc[0][0]["source"], exact_doc[0][1], pool[0][0]
    g, s = pool[0]
    if not doc_ref and len(pool) > 1 and len({p[0]["source"] for p in pool}) > 1:
        sources = [p[0]["source"] for p in pool[:4]]
        raise ValueError(f"工作表名 {sheet_ref!r} 对应多个文件 {sources}，请加 document 字段指定文件名")
    return str(g.get("source") or ""), s, g


def _eval_expr(expr: str, values: dict[str, Decimal]) -> Decimal:
    node = ast.parse(str(expr or ""), mode="eval").body

    def visit(n: ast.AST) -> Decimal:
        with localcontext() as ctx:
            ctx.prec = 28
            if isinstance(n, ast.Constant):
                if isinstance(n.value, bool) or not isinstance(n.value, (int, float)):
                    raise ValueError("表达式只允许数字常量")
                return Decimal(str(n.value))
            if isinstance(n, ast.Name):
                if n.id not in values:
                    raise ValueError(f"表达式引用了未定义的计算 id: {n.id}")
                return values[n.id]
            if isinstance(n, ast.UnaryOp) and isinstance(n.op, (ast.UAdd, ast.USub)):
                v = visit(n.operand)
                return v if isinstance(n.op, ast.UAdd) else -v
            if isinstance(n, ast.BinOp) and isinstance(n.op, (ast.Add, ast.Sub, ast.Mult, ast.Div)):
                left, right = visit(n.left), visit(n.right)
                if isinstance(n.op, ast.Add):
                    return left + right
                if isinstance(n.op, ast.Sub):
                    return left - right
                if isinstance(n.op, ast.Mult):
                    return left * right
                if right == 0:
                    raise DivisionByZero("除数为零")
                return left / right
        raise ValueError("表达式只允许数字、已定义 id 和 +-*/() 运算")

    return visit(node)


def _execute_plan(
    plan: dict[str, Any], grids: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], list[str]]:
    items = plan.get("calculations") if isinstance(plan, dict) else None
    if not isinstance(items, list):
        return [], ["计划缺少 calculations 数组"]
    results: list[dict[str, Any]] = []
    errors: list[str] = []
    numeric_by_id: dict[str, Decimal] = {}
    id_re = re.compile(r"^[a-zA-Z][a-zA-Z0-9_]{0,20}$")

    for raw in items[:40]:
        if not isinstance(raw, dict):
            continue
        rid = str(raw.get("id") or f"c{len(results) + 1}").strip()
        if not id_re.fullmatch(rid):
            rid = f"c{len(results) + 1}"
        label = str(raw.get("label") or rid).strip()[:120]
        op = str(raw.get("op") or "").strip()
        try:
            if op == "expr":
                with localcontext() as ctx:
                    ctx.prec = 28
                    val = _eval_expr(str(raw.get("expr") or ""), numeric_by_id)
                public: dict[str, Any] = {
                    "id": rid,
                    "label": label,
                    "op": op,
                    "expr": raw.get("expr"),
                    "value": _fmt_dec(val),
                    "value_2dp": _fmt_dec(val, 2),
                }
                numeric_by_id[rid] = val
                results.append(public)
                continue

            source, sheet, _ = _resolve_sheet(raw, grids)
            sname = str(sheet.get("name") or "")
            rows = sheet.get("rows") or []
            if op == "cell":
                r_idx, c_idx = _parse_coord(str(raw.get("coord") or ""))
                v = _cell_at(rows, r_idx, c_idx)
                dec = _to_decimal(v)
                public = {
                    "id": rid,
                    "label": label,
                    "op": op,
                    "sheet": sname,
                    "source": source,
                    "coord": raw.get("coord"),
                    "value": _fmt_dec(dec) if dec is not None else ("" if v is None else str(v)),
                    "value_2dp": _fmt_dec(dec, 2) if dec is not None else "",
                }
                if raw.get("as_date") and dec is not None:
                    iso = _excel_serial_to_iso(dec)
                    if iso:
                        public["date_value"] = iso
                elif dec is not None and Decimal("38000") <= dec <= Decimal("55000"):
                    iso = _excel_serial_to_iso(dec)
                    if iso:
                        public["date_if_excel_serial"] = iso
                if dec is not None:
                    numeric_by_id[rid] = dec
                results.append(public)
                continue

            if op == "agg_col":
                agg = str(raw.get("agg") or "sum").strip().lower()
                if agg not in {
                    "sum", "count", "count_rows", "avg", "min", "max",
                    "positive_sum", "negative_sum",
                }:
                    raise ValueError(f"不支持的聚合方式: {agg}")
                col_idx = _col_to_idx(raw.get("col"))
                start_row = max(1, int(raw.get("start_row") or 2))
                end_row = min(len(rows), int(raw.get("end_row") or len(rows) or 1))
                if end_row < start_row:
                    raise ValueError(f"行区间为空: {start_row}-{end_row}")
                where = raw.get("where") or []
                if not isinstance(where, list):
                    raise ValueError("where 必须是数组")
                matched_rows: list[int] = []
                nums: list[Decimal] = []
                for r_num in range(start_row, end_row + 1):
                    row = rows[r_num - 1] or []
                    if not any(c is not None and str(c).strip() != "" for c in row):
                        continue
                    if not _match_where(row, where):
                        continue
                    matched_rows.append(r_num)
                    d = _to_decimal(_cell_at(rows, r_num, col_idx))
                    if d is not None:
                        nums.append(d)

                public = {
                    "id": rid,
                    "label": label,
                    "op": op,
                    "agg": agg,
                    "sheet": sname,
                    "source": source,
                    "col": raw.get("col"),
                    "row_span": f"{start_row}-{end_row}",
                    "matched_rows": len(matched_rows),
                }
                with localcontext() as ctx:
                    ctx.prec = 28
                    if agg in ("count_rows",):
                        val = Decimal(len(matched_rows))
                    elif agg == "count":
                        val = Decimal(len(nums))
                    elif not nums:
                        raise ValueError("筛选后没有可计算的数值单元格")
                    elif agg == "sum":
                        val = sum(nums, Decimal(0))
                    elif agg == "positive_sum":
                        val = sum((n for n in nums if n > 0), Decimal(0))
                    elif agg == "negative_sum":
                        val = sum((n for n in nums if n < 0), Decimal(0))
                    elif agg == "avg":
                        val = sum(nums, Decimal(0)) / Decimal(len(nums))
                    elif agg == "min":
                        val = min(nums)
                    elif agg == "max":
                        val = max(nums)
                public["value"] = _fmt_dec(val, 6 if agg == "avg" else None)
                public["value_2dp"] = _fmt_dec(val, 2)
                public["numeric_count"] = len(nums)
                if agg == "sum":
                    pos = sum((n for n in nums if n > 0), Decimal(0))
                    neg = sum((n for n in nums if n < 0), Decimal(0))
                    public["positive_sum"] = _fmt_dec(pos, 2)
                    public["negative_sum"] = _fmt_dec(neg, 2)
                    public["positive_count"] = sum(1 for n in nums if n > 0)
                    public["negative_count"] = sum(1 for n in nums if n < 0)
                if agg in ("min", "max") and raw.get("as_date"):
                    iso = _excel_serial_to_iso(val)
                    if iso:
                        public["date_value"] = iso
                elif agg in ("min", "max"):
                    iso = _excel_serial_to_iso(val)
                    if iso:
                        public["date_if_excel_serial"] = iso
                if matched_rows:
                    public["row_numbers_sample"] = (
                        matched_rows[:4] + (["..."] if len(matched_rows) > 8 else []) + matched_rows[-4:]
                    )
                numeric_by_id[rid] = val
                results.append(public)
                continue

            raise ValueError(f"不支持的 op: {op!r}")
        except (ValueError, InvalidOperation, DivisionByZero, TypeError) as exc:
            errors.append(f"{rid}({label}) 计算失败: {exc}")

    return results, errors


def _query_terms(query: str) -> list[str]:
    terms: set[str] = set()
    for m in re.findall(r"[0-9]{2,}(?:\.[0-9]+)?", query):
        terms.add(m)
    for run in re.findall(r"[\u4e00-\u9fff]{2,}", query):
        if len(run) <= 6:
            terms.add(run)
        for i in range(len(run) - 1):
            terms.add(run[i : i + 2])
    return sorted(terms)


def _select_sheets(
    query: str, grids: list[dict[str, Any]], max_sheets: int = 8
) -> list[tuple[dict[str, Any], dict[str, Any], int]]:
    terms = _query_terms(query)
    stem_hits: dict[int, int] = {}
    scored: list[tuple[dict[str, Any], dict[str, Any], int, int]] = []
    for gi, g in enumerate(grids):
        source = str(g.get("source") or "")
        stem = source.rsplit("/", 1)[-1].rsplit(".", 1)[0]
        s_score = 0
        for t in terms:
            if t and t in stem:
                s_score += min(len(t), 5) * (3 if t.isdigit() else 5)
        stem_hits[gi] = s_score
        for s in g.get("sheets") or []:
            sname = str(s.get("name") or "")
            n_score = 0
            for t in terms:
                if t and t in sname:
                    n_score += min(len(t), 5)
            if sname and sname in query:
                n_score += len(sname) * 3
            total = s_score * 2 + n_score
            if str(s.get("state") or "visible") != "visible" and n_score == 0:
                total -= 10
            if n_score > 0 or total >= 5:
                size_bonus = min(len(s.get("rows") or []), 200) // 25
                total = total * 100 + size_bonus
                scored.append((g, s, total, gi))
    has_stem_match = any(v >= 5 for v in stem_hits.values())
    if has_stem_match:
        scored = [item for item in scored if stem_hits.get(item[3], 0) >= 5]
    scored.sort(key=lambda item: item[2], reverse=True)
    return [(g, s, sc) for g, s, sc, _ in scored[:max_sheets]]


def _format_sheet_preview(
    g: dict[str, Any], s: dict[str, Any], query: str, max_chars: int
) -> str:
    rows: list[list[Any]] = s.get("rows") or []
    sname = str(s.get("name") or "")
    state = str(s.get("state") or "visible")
    header = f"=== 文档《{g.get('source')}》工作表「{sname}」（状态={state}，总行数={len(rows)}） ==="
    date_cols: set[int] = set()
    for c_idx in range(max((len(r) for r in rows[:80]), default=0)):
        vals = [r[c_idx] for r in rows[:80] if c_idx < len(r) and isinstance(r[c_idx], (int, float)) and not isinstance(r[c_idx], bool)]
        in_rng = sum(1 for v in vals if 30000 <= v <= 60000)
        if in_rng >= 3 and in_rng >= 0.6 * len(vals):
            date_cols.add(c_idx + 1)

    def fmt_row(r_num: int, row: list[Any]) -> str:
        parts = []
        for c_idx, v in enumerate(row, start=1):
            if v is None or str(v).strip() == "":
                continue
            col_l = _col_letter(c_idx)
            iso = _iso_date_text(v) if c_idx in date_cols else None
            parts.append(f"{col_l}{r_num}={v}({iso})" if iso and isinstance(v, (int, float)) else f"{col_l}{r_num}={v}")
        return f"R{r_num}: " + " ".join(parts) if parts else ""

    non_empty = [(i + 1, r) for i, r in enumerate(rows) if r and any(x is not None and str(x).strip() for x in r)]
    lines = [header]
    all_text = "\n".join(fmt_row(n, r) for n, r in non_empty)
    if len(all_text) <= max_chars - len(header) - 50:
        lines.append(all_text)
        return "\n".join(lines)

    selected: list[tuple[int, list[Any]]] = []
    head_budget = max_chars // 2
    used = 0
    for n, r in non_empty:
        ln = fmt_row(n, r)
        if used + len(ln) + 1 > head_budget and len(selected) >= 15:
            break
        selected.append((n, r))
        used += len(ln) + 1
    selected_set = {n for n, _ in selected}
    # 带上与问题关键词匹配的中间行（如客户名、特定月份）
    terms = [t for t in _query_terms(query) if len(t) >= 2][:12]
    matched_mid: list[tuple[int, list[Any]]] = []
    mid_budget = max_chars // 4
    mid_used = 0
    for n, r in non_empty:
        if n in selected_set:
            continue
        raw_s = str(r)
        if any(t in raw_s for t in terms):
            ln = fmt_row(n, r)
            if mid_used + len(ln) + 1 > mid_budget:
                break
            matched_mid.append((n, r))
            mid_used += len(ln) + 1
    tail_pool = [p for p in non_empty[-12:] if p[0] not in selected_set and p[0] not in {n for n, _ in matched_mid}]
    combined = selected + matched_mid + tail_pool
    combined.sort(key=lambda p: p[0])
    prev_n = 0
    for n, r in combined:
        if n != prev_n + 1 and prev_n:
            lines.append(f"...（省略第 {prev_n + 1} 至 {n - 1} 行预览；计算时写大 end_row 会自动遍历全部行） ...")
        ln = fmt_row(n, r)
        lines.append(ln)
        prev_n = n
    body = "\n".join(lines)
    if len(body) > max_chars:
        body = body[:max_chars] + "\n...（预览截断）"
    return body


def _build_prompt(query: str, selected: list[tuple[dict[str, Any], dict[str, Any], int]]) -> str:
    total_budget = 40000
    per_sheet = max(4000, min(10000, total_budget // max(1, len(selected))))
    blocks: list[str] = []
    used = 0
    for g, s, _ in selected:
        block = _format_sheet_preview(g, s, query, per_sheet)
        if used + len(block) > total_budget:
            break
        blocks.append(block)
        used += len(block)
    sheets_text = "\n\n".join(blocks)
    return (
        f"用户问题：{query}\n\n"
        "下面是候选工作表的单元格坐标预览（A1 形式）。请给出能回答该问题的计算计划 JSON："
        "只要涉及合计、总额、求和、计数、均值、最大最小、差额、占比、指定单元格取值，都优先用 op 计算，"
        "不要凭预览心算多行数字。若计算计划无法覆盖则返回 {\"calculations\": []}。\n\n"
        f"{sheets_text}"
    )


def _call_planner_llm(prompt: str) -> dict[str, Any] | None:
    try:
        from app.infrastructure.llm.knowledge_answer import (
            _disabled,
            _timeout_seconds,
            platform_provider,
        )
        from app.infrastructure.llm.structured_output import complete_text_sync
    except RECOVERABLE_ERRORS:
        return None
    if _disabled():
        return None
    provider = platform_provider()
    if provider is None:
        return None
    try:
        raw = complete_text_sync(
            [
                {"role": "system", "content": _PLANNER_SYSTEM},
                {"role": "user", "content": prompt},
            ],
            timeout_seconds=min(60.0, _timeout_seconds() + 15.0),
            temperature=0.0,
            max_tokens=2200,
            provider=provider,
        )
    except RECOVERABLE_ERRORS:
        return None
    if not raw:
        return None
    text = raw.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        parsed = json.loads(text[start : end + 1])
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _format_evidence(results: list[dict[str, Any]], errors: list[str]) -> str:
    if not results:
        return ""
    lines = [
        "【程序精确计算结果】（由程序按以下明确的单元格/列与筛选口径对整表实际数据计算得出，非模型估算；请直接采用其中的精确数值并注明来源工作表/单元格，同时可用方括号引用检索片段）"
    ]
    for r in results:
        parts = [f"{r['id']}（{r['label']}）"]
        if r.get("expr"):
            parts.append(f"公式={r['expr']}")
        parts.append(f"值={r.get('value')}")
        if r.get("value_2dp"):
            parts.append(f"两位小数={r['value_2dp']}")
        for extra_key, label in (
            ("date_value", "日期"),
            ("date_if_excel_serial", "若为日期序列号对应日期"),
            ("positive_sum", "其中正值合计"),
            ("negative_sum", "其中负值合计"),
            ("positive_count", "正值个数"),
            ("negative_count", "负值个数"),
            ("matched_rows", "满足条件的非空行数(含文字备注行)"),
            ("numeric_count", "其中列有数值的行数"),
            ("row_numbers_sample", "行号样例"),
            ("coord", "单元格"),
            ("col", "列"),
            ("row_span", "扫描行范围"),
        ):
            if extra_key in r and r[extra_key] not in (None, ""):
                parts.append(f"{label}={r[extra_key]}")
        if r.get("sheet"):
            parts.append(f"来源=文档《{r.get('source')}》工作表「{r['sheet']}」")
        lines.append("- " + " ｜ ".join(parts))
    if errors:
        lines.append("- 部分未完成计算: " + "；".join(errors[:4]))
    text = "\n".join(lines)
    return text[:8000]


_MATH_INTENT_RE = re.compile(
    r"合计|总额|总和|求和|平均|均值|最大|最小|最高|最低|多少行|多少条|几行|占比|比例|差额|净额|汇总|出货|购货|用量|成本|总计"
)


def _skip_for_statement_query(clean_query: str) -> bool:
    low = clean_query.lower()
    explicit_sheet = ".xls" in low or "工作表" in clean_query
    if explicit_sheet:
        return False
    if "对账单" in clean_query and not any(w in clean_query for w in ("出货", "销售", "材料")):
        return True
    if "欠" in clean_query and not any(w in clean_query for w in ("出货", "销售", "材料")):
        return True
    return False


def _parse_plan_json(raw: str) -> dict[str, Any] | None:
    text = str(raw or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        parsed = json.loads(text[start : end + 1])
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _date_cols_in(rows: list[list[Any]]) -> set[int]:
    date_cols: set[int] = set()
    for c_idx in range(max((len(r) for r in rows[:80]), default=0)):
        vals = [
            r[c_idx]
            for r in rows[:80]
            if c_idx < len(r) and isinstance(r[c_idx], (int, float)) and not isinstance(r[c_idx], bool)
        ]
        in_rng = sum(1 for v in vals if 30000 <= v <= 60000)
        if in_rng >= 3 and in_rng >= 0.6 * len(vals):
            date_cols.add(c_idx + 1)
    return date_cols


def _column_profiles(
    query: str, selected: list[tuple[dict[str, Any], dict[str, Any], int]], max_sheets: int = 5
) -> str:
    """零模型参与的确定性列级精确统计，保证整列求和/行数/日期范围不随 LLM 抽样漂移。"""
    terms = _query_terms(query)
    blocks: list[str] = []
    total_used = 0
    for g, s, _ in selected[:max_sheets]:
        rows: list[list[Any]] = s.get("rows") or []
        sname = str(s.get("name") or "")
        date_cols = _date_cols_in(rows)
        max_c = max((len(r) for r in rows[:6]), default=0)
        headers: dict[int, str] = {}
        titles: dict[int, str] = {}
        for c in range(1, max_c + 1):
            for r_i in range(min(len(rows), 4)):
                if r_i == 0 and c == 1:
                    continue
                v = rows[r_i][c - 1] if c - 1 < len(rows[r_i]) else None
                if (
                    isinstance(v, str)
                    and 2 <= len(v.strip()) <= 24
                    and _to_decimal(v) is None
                    and not re.match(r"^[\dA-Za-z\-#()（）./]+$", v.strip())
                    and not any(k in v for k in ("型号", "单号", "编码"))
                ):
                    headers[c] = v.strip()
                    break
            for c2 in range(c, 0, -1):
                v = rows[0][c2 - 1] if rows and c2 - 1 < len(rows[0]) else None
                if isinstance(v, str) and v.strip():
                    raw_t = v.strip()[:32]
                    clean_t = re.sub(r"\d{4}\s*年|\d{1,2}\s*月\s*\d{0,2}\s*[日号]?", "", raw_t)
                    clean_t = re.sub(r"\s{2,}", " ", clean_t).strip(" -–—")[:24]
                    titles[c] = clean_t or raw_t[:16]
                    break
        lines = [f"◆ 工作表「{sname}」（文档《{g.get('source')}》，{str(s.get('state') or 'visible')}，共 {len(rows)} 行）"]
        header_cells: list[str] = []
        summary_lines: list[str] = []
        for r_i in range(min(len(rows), 4)):
            for c in range(1, len(rows[r_i]) + 1):
                v = rows[r_i][c - 1]
                if c in date_cols or _to_decimal(v) is None or isinstance(v, bool):
                    continue
                dv = _to_decimal(v)
                if dv is None or abs(dv) < Decimal("100") or (Decimal("30000") <= abs(dv) <= Decimal("60000")):
                    continue
                label = ""
                if r_i >= 1 and c - 1 < len(rows[r_i - 1]) and isinstance(rows[r_i - 1][c - 1], str):
                    label = rows[r_i - 1][c - 1].strip()
                if not label and r_i == 0:
                    for c2 in range(c - 1, max(0, c - 8), -1):
                        lv = rows[r_i][c2 - 1] if c2 - 1 < len(rows[r_i]) else None
                        if isinstance(lv, str) and lv.strip():
                            label = lv.strip()[:20]
                            break
                if not label or (r_i > 0 and not (rows[r_i - 1][c - 1] if c - 1 < len(rows[r_i - 1]) else None)):
                    continue
                above = rows[r_i - 1][c - 1] if (r_i > 0 and c - 1 < len(rows[r_i - 1])) else None
                if r_i > 0 and _to_decimal(above) is not None:
                    continue
                header_cells.append(
                    f"{_col_letter(c)}{r_i + 1}={_fmt_dec(dv, 2)}(标签:{label or '无'})"
                )
        if header_cells:
            lines.append("  表头区(前4行)已填数值单元格: " + "；".join(header_cells[:8]))

        raw_cols: list[tuple[int, str, list[Decimal]]] = []
        max_n = 0
        for c in range(1, max((len(r) for r in rows), default=0) + 1):
            if c in date_cols:
                continue
            label = headers.get(c, "")
            if "单价" in label:
                continue
            vals2 = []
            for r_i in range(1, len(rows)):
                r = rows[r_i]
                if c - 1 < len(r):
                    dv = _to_decimal(r[c - 1])
                    if dv is not None:
                        vals2.append(dv)
            if len(vals2) >= 3:
                raw_cols.append((c, label, vals2))
                max_n = max(max_n, len(vals2))

        num_cols: list[tuple[int, str, int, Decimal, list[Decimal]]] = []
        for c, label, vals2 in raw_cols:
            has_amount_label = ("金额" in label or "货款" in label) and "期末" not in label
            if not has_amount_label and len(vals2) < 0.5 * max_n:
                continue
            bonus = 0
            if any(k in label for k in ("金额", "货款")) and "期末" not in label:
                bonus += 100000
            elif "合计" in label or "总额" in label:
                bonus += 50000
            rel = sum(1 for t in terms if t in label)
            bonus += rel * 200
            abs_sorted = sorted(abs(x) for x in vals2)
            median_abs = abs_sorted[len(abs_sorted) // 2]
            num_cols.append((c, label, bonus, median_abs, vals2))
        num_cols.sort(key=lambda item: (-item[2], -item[3], item[0]))

        for c, label, bonus, _med, vals2 in num_cols[:6]:
            col_l = _col_letter(c)
            t_str = titles.get(c, "")
            desc = f"列 {col_l}"
            extra_info: list[str] = []
            if label:
                extra_info.append(f"表头:{label}")
            if t_str and t_str != label:
                extra_info.append(f"区块:{t_str}")
            if extra_info:
                desc += "（" + "，".join(extra_info) + "）"
            vals1 = [
                dv
                for r in rows
                if c - 1 < len(r) and (dv := _to_decimal(r[c - 1])) is not None
            ]
            if "期末" in label or "余额" in label or "结存" in label:
                lines.append(
                    f"  {desc}: 滚动余额类列（不可整列相加），数值行数={len(vals2)}，"
                    f"最小={_fmt_dec(min(vals2), 2)}，最大={_fmt_dec(max(vals2), 2)}，末值={_fmt_dec(vals2[-1], 2)}"
                )
                continue
            pos2 = sum((n for n in vals2 if n > 0), Decimal(0))
            neg2 = sum((n for n in vals2 if n < 0), Decimal(0))
            s2 = sum(vals2, Decimal(0))
            s1 = sum(vals1, Decimal(0))
            seg = (
                f"  {desc}: 第2行起 sum={_fmt_dec(s2, 2)}"
                f"（正值合计={_fmt_dec(pos2, 2)}，负值合计={_fmt_dec(neg2, 2)}，数值行数={len(vals2)}"
            )
            if neg2 < 0 and pos2 > 0:
                ratio = (abs(neg2) / pos2 * Decimal(100)).quantize(Decimal("0.01"))
                seg += f"，负值占正值比={ratio}%"
            seg += "）"
            if len(vals1) != len(vals2) or s1 != s2:
                seg += f"；若含第1行则 sum={_fmt_dec(s1, 2)}（数值行数={len(vals1)}）"
            lines.append(seg)
            if bonus >= 100000:
                scope_tag = titles.get(c, "") or label or f"列{col_l}"
                summary_lines.append(f"列{col_l}({scope_tag})={_fmt_dec(s2, 2)}")
        if summary_lines:
            lines.insert(1, "  → 主金额列整列合计速览（Python精确值，回答对应对象金额合计时优先直接采用）: " + "；".join(summary_lines[:4]))

        for c in sorted(date_cols)[:3]:
            iso2 = [
                iso
                for r_i in range(1, len(rows))
                if c - 1 < len(rows[r_i]) and (iso := _iso_date_text(rows[r_i][c - 1]))
            ]
            if iso2:
                lines.append(
                    f"  列 {_col_letter(c)}（日期列{('，表头:' + headers[c]) if headers.get(c) else ''}）: "
                    f"第2行起 最早日期={min(iso2)}，最晚日期={max(iso2)}（共 {len(iso2)} 个日期值）"
                )
        block = "\n".join(lines)[:2600]
        if total_used + len(block) > 6500:
            break
        blocks.append(block)
        total_used += len(block)
    return "\n\n".join(blocks)


def compute_sheet_evidence(
    query: str,
    grids: list[dict[str, Any]],
    llm_call: Any | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    """根据查询与授权候选工作表网格生成精确计算证据；无可用表格或失败时返回 ("", [])。"""
    clean_query = str(query or "").strip()
    if not clean_query or not grids or _skip_for_statement_query(clean_query):
        return "", []
    selected = _select_sheets(clean_query, grids)
    if not selected:
        return "", []
    profiles_text = _column_profiles(clean_query, selected)
    has_filter_intent = bool(
        re.search(r"\d{1,2}\s*月\s*\d{1,2}\s*[日号]|\d{4}[-/.]\d{1,2}[-/.]\d{1,2}|剔除|不含|仅看|只看|筛选|过滤", clean_query)
    )
    if not has_filter_intent and profiles_text:
        return f"【程序精确计算结果】以下为 Python 对完整工作表（Decimal 精度）算出的确定值，非片段抽样估算。\n\n{profiles_text}"[:11500], []

    prompt = _build_prompt(clean_query, selected)
    call = (lambda p: llm_call(p)) if llm_call is not None else _call_planner_llm

    def run_plan(raw: str) -> dict[str, Any] | None:
        if isinstance(raw, dict):
            return raw
        return _parse_plan_json(str(raw or ""))

    raw_plan = call(prompt)
    plan = run_plan(raw_plan)
    retried = False
    if not isinstance(plan, dict) or not isinstance(plan.get("calculations"), list):
        retried = True
        plan = run_plan(
            call(
                prompt
                + "\n\n提醒：上一次输出不是合法的含 calculations 数组的 JSON。请只输出 JSON，严禁输出任何 <tool_call> 或解释文字。"
            )
        )
    results: list[dict[str, Any]] = []
    errors: list[str] = []
    if isinstance(plan, dict) and isinstance(plan.get("calculations"), list):
        results, errors = _execute_plan(plan, grids)
        if errors and not results and not retried:
            retry_prompt = (
                prompt
                + "\n\n上一次计划执行出现以下错误，请修正工作表名、document 文件名或列字母后重新只输出 JSON：\n"
                + "\n".join(errors[:6])
            )
            retry_plan = run_plan(call(retry_prompt))
            if isinstance(retry_plan, dict):
                r2, e2 = _execute_plan(retry_plan, grids)
                if r2:
                    results, errors = r2, e2

    where_ids: set[str] = set()
    if isinstance(plan, dict):
        for item in plan.get("calculations") or []:
            if isinstance(item, dict) and item.get("where") and item.get("id") is not None:
                where_ids.add(str(item["id"]))
    filtered_results = [
        r for r in results
        if r.get("op") == "cell"
        or str(r.get("id")) in where_ids
        or (
            r.get("op") == "expr"
            and any(wid in str(r.get("expr") or "") for wid in where_ids)
        )
    ]
    parts = ["【程序精确计算结果】以下为 Python 对完整工作表（Decimal 精度）算出的确定值，非片段抽样估算。"]
    if profiles_text:
        parts.append(profiles_text)
    if filtered_results:
        plan_block = _format_evidence(filtered_results, [])
        parts.append("【按条件筛选的精确计算结果】（仅用于回答对应筛选条件，不要与上方整列口径混用）\n" + plan_block)
    return "\n\n".join(parts)[:11500], filtered_results


def _col_letter(index: int) -> str:
    letters = ""
    while index > 0:
        index, rem = divmod(index - 1, 26)
        letters = chr(65 + rem) + letters
    return letters
