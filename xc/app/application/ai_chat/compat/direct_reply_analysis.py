"""Capability inventory projection and deterministic/analysis helpers for foreground direct replies."""

from __future__ import annotations

import re
from typing import Any

from app.utils.operational_errors import RECOVERABLE_ERRORS

from .protocols import Context

_ANALYSIS_SYSTEM_PROMPT = (
    "先直接回答用户的具体问题，给出明确结论和精确数字（例如问哪个多、多多少就必须写出谁多以及具体差值；"
    "问占比或百分比就必须写出精确百分比），不要把加减法或比例计算留给用户。"
    "所有数字严格以观测数据与已核验计算为准，不编造、不篡改，不整段重复已有读数，不声称已修改。"
    "若用户询问故障原因、诊断或改进建议，按优先级逐项给出原因和完整修复方案，每项合并影响、步骤和恢复判断，"
    "区分事实和推测，缺证据就明说。"
)
_COMPARE_DIFF_RE = re.compile(
    r"哪个多|哪个少|谁多|谁少|多多少|少多少|差多少|相差|差值|差额|高多少|低多少|多出多少|少出多少|对比|比较"
)
_ASK_LESS_RE = re.compile(r"哪个少|谁少|少多少|低多少|少出多少")
_ASK_MORE_RE = re.compile(r"哪个多|谁多|多多少|高多少|多出多少")
_RATIO_RE = re.compile(
    r"占比|百分比|百分之|比例|比率|占几成|几成|占多少|占总|率是多少|在架率|下架率|成功率|失败率"
)
_EXTRA_ARITHMETIC_RE = re.compile(
    r"几倍|倍数|合计|总和|一共多少|相加|相减|求和|平均|排序|排名|最多|最少|最高|最低|是否超过|超过|有没有"
)
_OPEN_ANALYSIS_RE = re.compile(
    r"原因|建议|方案|诊断|排查|修复|改进|优化|为什么|为何|怎么|如何|分析|解释|评估|总结|风险"
)
_MARKET_STATUS_CATEGORIES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("listed", "在架", ("在架", "上架")),
    ("pending", "待审", ("待审", "待审核", "审核中")),
    ("restricted", "受限", ("受限", "限制")),
    ("delisted", "下架", ("下架",)),
)
_DELIVERY_CATEGORIES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("standard", "购买交付", ("购买交付", "买断交付", "正式交付", "购买")),
    ("trial", "体验交付", ("体验交付", "试用交付", "体验")),
    ("custom", "定制工单", ("定制工单", "定制交付", "定制")),
)


def _capability_summary(context: Context) -> str:
    """Project the live authorized tool/data-source inventory before foreground triage."""
    from app.application.capability_catalog import authorized_tool_specs

    try:
        specs = authorized_tool_specs(context, include_aiopen=True)
    except (PermissionError, *RECOVERABLE_ERRORS):
        return ""
    if not specs:
        return ""
    by_tool: dict[str, list[tuple[str, Any]]] = {}
    for (tool_id, action), spec in sorted(specs.items()):
        by_tool.setdefault(tool_id, []).append((action, spec))
    items: list[str] = []
    for tool_id, actions in by_tool.items():
        desc = next(
            (
                str(spec.description or "").split("。")[0].split("；")[0].strip()
                for _, spec in actions
                if str(spec.description or "").strip()
            ),
            "",
        )
        action_labels: list[str] = []
        for action, spec in actions[:8]:
            if (tool_id, action) == ("business_db", "read"):
                entities = (
                    (spec.input_schema or {})
                    .get("properties", {})
                    .get("entity", {})
                    .get("enum")
                )
                if isinstance(entities, list) and entities:
                    action_labels.append(f"read[{','.join(str(e) for e in entities[:10])}]")
                    continue
            action_labels.append(action)
        action_text = "/".join(action_labels)
        if len(actions) > 8:
            action_text += f"/+{len(actions) - 8}"
        entry = f"{tool_id}({action_text})"
        if desc:
            entry += f":{desc[:24]}"
        items.append(entry)
    return "；".join(items)[:1800]


def _pct(part: int, whole: int) -> str | None:
    if whole <= 0:
        return None
    formatted = f"{part * 100 / whole:.2f}".rstrip("0").rstrip(".")
    return f"{formatted}%"


def _requires_read_answer(message: str) -> bool:
    text = str(message or "")
    return bool(
        _COMPARE_DIFF_RE.search(text)
        or _RATIO_RE.search(text)
        or _EXTRA_ARITHMETIC_RE.search(text)
        or _OPEN_ANALYSIS_RE.search(text)
    )


def _format_pair_comparison(
    text: str, first: tuple[str, int], second: tuple[str, int], *, unit: str = "个"
) -> str:
    (a_label, a_val), (b_label, b_val) = first, second
    if a_val == b_val:
        return f"{a_label}与{b_label}一样多，均为 {a_val} {unit}（差值 0）。"
    (hi_label, hi_val), (lo_label, lo_val) = (
        (first, second) if a_val > b_val else (second, first)
    )
    diff = hi_val - lo_val
    if _ASK_LESS_RE.search(text) and not _ASK_MORE_RE.search(text):
        return f"{lo_label}更少，比{hi_label}少 {diff} {unit}（{hi_val} - {lo_val} = {diff}）。"
    return f"{hi_label}更多，比{lo_label}多 {diff} {unit}（{hi_val} - {lo_val} = {diff}）。"


def _derived_metrics(rows: dict[str, Any]) -> dict[str, Any]:
    derived: dict[str, Any] = {}
    market = rows.get("market")
    if isinstance(market, dict) and isinstance(market.get("counts"), dict):
        counts = market["counts"]
        total = counts.get("total")
        if type(total) is int and total >= 0:
            ratios = {
                label: _pct(counts[key], total)
                for key, label, _ in _MARKET_STATUS_CATEGORIES
                if type(counts.get(key)) is int
            }
            ranked = sorted(
                (
                    (label, counts[key])
                    for key, label, _ in _MARKET_STATUS_CATEGORIES
                    if type(counts.get(key)) is int
                ),
                key=lambda item: item[1],
                reverse=True,
            )
            market_derived: dict[str, Any] = {"ratios_of_total": ratios}
            if ranked:
                market_derived["ranking_desc"] = [{"name": n, "count": v} for n, v in ranked]
            if type(counts.get("listed")) is int and type(counts.get("delisted")) is int:
                listed, delisted = counts["listed"], counts["delisted"]
                market_derived["listed_vs_delisted"] = {
                    "listed": listed,
                    "delisted": delisted,
                    "more": (
                        "在架" if listed > delisted else ("下架" if delisted > listed else "一样多")
                    ),
                    "diff": abs(listed - delisted),
                }
            derived["market"] = market_derived
    delivery = rows.get("delivery")
    if isinstance(delivery, dict):
        totals = {
            label: delivery[key]["total"]
            for key, label, _ in _DELIVERY_CATEGORIES
            if isinstance(delivery.get(key), dict) and type(delivery[key].get("total")) is int
        }
        if totals:
            sum_total = sum(totals.values())
            ranked = sorted(totals.items(), key=lambda item: item[1], reverse=True)
            derived["delivery"] = {
                "sum_total": sum_total,
                "ratios_of_sum": {label: _pct(val, sum_total) for label, val in totals.items()},
                "ranking_desc": [{"name": n, "count": v} for n, v in ranked],
            }
    tasks = rows.get("tasks")
    if (
        isinstance(tasks, dict)
        and type(tasks.get("checked")) is int
        and isinstance(tasks.get("failed"), list)
    ):
        checked = tasks["checked"]
        failed = len(tasks["failed"])
        derived["tasks"] = {
            "checked": checked,
            "failed": failed,
            "non_failed": max(0, checked - failed),
            "failed_ratio": _pct(failed, checked),
        }
    return derived


def _deterministic_read_answer(message: str, rows: dict[str, Any]) -> str:
    """Compute exact comparison/difference/ratio answers directly from verified observations."""
    text = str(message or "").strip()
    if not text or _EXTRA_ARITHMETIC_RE.search(text):
        return ""
    wants_compare = bool(_COMPARE_DIFF_RE.search(text))
    wants_ratio = bool(_RATIO_RE.search(text))
    if not wants_compare and not wants_ratio:
        return ""
    parts: list[str] = []
    market = rows.get("market")
    if isinstance(market, dict) and isinstance(market.get("counts"), dict):
        counts = market["counts"]
        total = counts.get("total")
        matched_statuses = [
            (label, counts[key])
            for key, label, aliases in _MARKET_STATUS_CATEGORIES
            if type(counts.get(key)) is int and any(alias in text for alias in aliases)
        ]
        if wants_compare:
            compare_items = list(matched_statuses)
            if (
                len(compare_items) == 1
                and type(total) is int
                and any(alias in text for alias in ("商品总数", "总商品", "总数"))
            ):
                compare_items.insert(0, ("商品总数", total))
            if len(compare_items) == 2:
                parts.append(_format_pair_comparison(text, compare_items[0], compare_items[1]))
        if wants_ratio and matched_statuses and type(total) is int:
            if total <= 0:
                parts.append("商品总数为 0，无法计算占比。")
            else:
                ratio_clauses = [
                    f"{label} {val} 个，占商品总数 {total} 的 {_pct(val, total)}（{val} / {total}）"
                    for label, val in matched_statuses
                ]
                parts.append("；".join(ratio_clauses) + "。")
    delivery = rows.get("delivery")
    if isinstance(delivery, dict):
        matched_delivery = [
            (label, delivery[key]["total"])
            for key, label, aliases in _DELIVERY_CATEGORIES
            if isinstance(delivery.get(key), dict)
            and type(delivery[key].get("total")) is int
            and any(alias in text for alias in aliases)
        ]
        if wants_compare and len(matched_delivery) == 2:
            parts.append(
                _format_pair_comparison(text, matched_delivery[0], matched_delivery[1], unit="单")
            )
    tasks = rows.get("tasks")
    if (
        wants_ratio
        and isinstance(tasks, dict)
        and type(tasks.get("checked")) is int
        and isinstance(tasks.get("failed"), list)
        and any(word in text for word in ("失败", "任务", "成功"))
    ):
        checked = tasks["checked"]
        failed = len(tasks["failed"])
        if checked <= 0:
            parts.append("最近任务总数为 0，无法计算比例。")
        elif "成功" in text and "失败" not in text:
            non_failed = max(0, checked - failed)
            parts.append(
                f"最近 {checked} 个任务中非失败 {non_failed} 个，占比 {_pct(non_failed, checked)}（{non_failed} / {checked}）。"
            )
        else:
            parts.append(
                f"最近 {checked} 个任务中失败 {failed} 个，失败率 {_pct(failed, checked)}（{failed} / {checked}）。"
            )
    if wants_compare and not any("比" in p or "一样多" in p for p in parts):
        return ""
    if wants_ratio and not any("占" in p or "率" in p or "总数为 0" in p for p in parts):
        return ""
    return "\n".join(parts)
