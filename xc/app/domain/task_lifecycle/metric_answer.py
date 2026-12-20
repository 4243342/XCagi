"""Pure capability-manifest triage and deterministic comparison/ratio answers.

Zero I/O and zero LLM calls: arithmetic answers (more/less/diff/ratio) are
computed exactly from verified observations so the user never receives raw
numbers without the final conclusion.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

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
MARKET_CATEGORIES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("listed", "在架", ("在架", "上架")),
    ("pending", "待审", ("待审", "待审核", "审核中")),
    ("restricted", "受限", ("受限", "限制")),
    ("delisted", "下架", ("下架",)),
)
DELIVERY_CATEGORIES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("standard", "购买交付", ("购买交付", "买断交付", "正式交付", "购买")),
    ("trial", "体验交付", ("体验交付", "试用交付", "体验")),
    ("custom", "定制工单", ("定制工单", "定制交付", "定制")),
)
_UNSUPPORTED_SOURCE_HINTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("complaint", ("投诉", "客诉", "差评记录")),
    ("refund_ticket", ("退款申诉", "售后工单", "维权记录")),
    ("payroll", ("工资条", "薪资明细", "发薪记录")),
)


@dataclass(frozen=True, slots=True)
class MetricAnswer:
    kind: str  # "compare" | "ratio" | "combined"
    answer: str
    formulas: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class CapabilityManifest:
    sources: frozenset[str]

    def has_source(self, source: str) -> bool:
        return source in self.sources

    def detect_unsupported_source(self, message: str) -> str | None:
        """Return a clear refusal when a read question targets a source absent from the manifest."""
        text = str(message or "").strip()
        if not text:
            return None
        for source_key, keywords in _UNSUPPORTED_SOURCE_HINTS:
            if not self.has_source(source_key) and any(kw in text for kw in keywords):
                label = keywords[0]
                return f"当前未接入「{label}」数据源，无法查询相关记录。"
        return None


def requests_arithmetic(text: str) -> bool:
    return any(pattern.search(text or "") for pattern in (_COMPARE_DIFF_RE, _RATIO_RE, _EXTRA_ARITHMETIC_RE))


def percentage(part: int, whole: int) -> str | None:
    if whole <= 0:
        return None
    formatted = f"{part * 100 / whole:.2f}".rstrip("0").rstrip(".")
    return f"{formatted}%"


def _pair_comparison(
    text: str, first: tuple[str, int], second: tuple[str, int], *, unit: str = "个"
) -> tuple[str, str]:
    (a_label, a_val), (b_label, b_val) = first, second
    if a_val == b_val:
        return (
            f"{a_label}与{b_label}一样多，均为 {a_val} {unit}（差值 0）。",
            f"{a_val} - {b_val} = 0",
        )
    (hi_label, hi_val), (lo_label, lo_val) = (first, second) if a_val > b_val else (second, first)
    diff = hi_val - lo_val
    formula = f"{hi_val} - {lo_val} = {diff}"
    if _ASK_LESS_RE.search(text) and not _ASK_MORE_RE.search(text):
        return f"{lo_label}更少，比{hi_label}少 {diff} {unit}（{formula}）。", formula
    return f"{hi_label}更多，比{lo_label}多 {diff} {unit}（{formula}）。", formula


_STATUS = {alias: (key, label) for key, label, aliases in MARKET_CATEGORIES for alias in aliases}
_STATUS_RE = re.compile("|".join(sorted(_STATUS, key=len, reverse=True)))


def _market_ratio(text: str, counts: dict[str, Any]) -> MetricAnswer | None:
    """Bind the denominator by the order of operands, never by catalog order."""
    mentions = list(_STATUS_RE.finditer(text))
    if not mentions:
        return None
    operands = [_STATUS[m.group()] for m in mentions]
    if any(type(counts.get(key)) is not int or counts[key] < 0 for key, _ in operands):
        return None
    denominator, name = "total", "商品总数"
    if len(mentions) == 2:
        between = text[mentions[0].end():mentions[1].start()]
        if re.fullmatch(r"的?(?:商品)?(?:数量|个数|数)?(?:是|为|占[到了]?)(?:全部)?", "".join(between.split())):
            denominator, name = operands.pop()
        elif any(op in between for op in ("比", "占", "是", "为")):
            return None
    elif len(mentions) > 2 and "分别" not in text:
        return None
    whole = counts.get(denominator)
    if type(whole) is not int or whole < 0:
        return None
    if not whole:
        return MetricAnswer("ratio", f"{name}为 0，无法计算占比。")
    clauses, formulas = [], []
    for key, label in operands:
        value = counts[key]
        pct = percentage(value, whole)
        clauses.append(f"{label} {value} 个，占{name} {whole} 的 {pct}（{value} / {whole}）")
        formulas.append(f"{value} / {whole} = {pct}")
    return MetricAnswer("ratio", "；".join(clauses) + "。", tuple(formulas))


def compute_metric_answer(message: str, observations: dict[str, Any]) -> MetricAnswer | None:
    """Compute exact comparison, difference, or ratio answers from verified platform observations."""
    text = str(message or "").strip()
    if not text or _EXTRA_ARITHMETIC_RE.search(text):
        return None
    wants_compare = bool(_COMPARE_DIFF_RE.search(text))
    wants_ratio = bool(_RATIO_RE.search(text))
    if not wants_compare and not wants_ratio:
        return None

    parts: list[str] = []
    formulas: list[str] = []
    matched_kinds: set[str] = set()

    market = observations.get("market")
    if isinstance(market, dict) and isinstance(market.get("counts"), dict):
        counts = market["counts"]
        total = counts.get("total")
        if wants_compare:
            items = [
                (label, counts[key])
                for key, label, aliases in MARKET_CATEGORIES
                if type(counts.get(key)) is int and any(alias in text for alias in aliases)
            ]
            if (
                len(items) == 1
                and type(total) is int
                and any(alias in text for alias in ("商品总数", "总商品", "总数"))
            ):
                items.insert(0, ("商品总数", total))
            if len(items) == 2:
                sentence, formula = _pair_comparison(text, items[0], items[1], unit="个")
                parts.append(sentence)
                formulas.append(formula)
                matched_kinds.add("compare")
        if wants_ratio and (ratio := _market_ratio(text, counts)):
            parts.append(ratio.answer)
            formulas.extend(ratio.formulas)
            matched_kinds.add("ratio")

    delivery = observations.get("delivery")
    if wants_compare and isinstance(delivery, dict):
        matched_d = [
            (label, delivery[key]["total"])
            for key, label, aliases in DELIVERY_CATEGORIES
            if isinstance(delivery.get(key), dict)
            and type(delivery[key].get("total")) is int
            and any(alias in text for alias in aliases)
        ]
        if len(matched_d) == 2:
            sentence, formula = _pair_comparison(text, matched_d[0], matched_d[1], unit="单")
            parts.append(sentence)
            formulas.append(formula)
            matched_kinds.add("compare")

    tasks = observations.get("tasks")
    if (
        wants_ratio
        and isinstance(tasks, dict)
        and type(tasks.get("checked")) is int
        and isinstance(tasks.get("failed"), list)
        and any(word in text for word in ("失败", "任务", "成功"))
    ):
        checked = tasks["checked"]
        failed = len(tasks["failed"])
        if checked < failed:
            return None
        if checked == 0:
            parts.append("最近任务总数为 0，无法计算比例。")
        elif "成功" in text:
            verified = tasks.get("verified")
            if type(verified) is int and 0 <= verified <= checked - failed:
                pct = percentage(verified, checked)
                parts.append(f"最近 {checked} 个任务中已核验成功率 {pct}（{verified} / {checked}）。")
                formulas.append(f"{verified} / {checked} = {pct}")
            else:
                other = checked - failed
                parts.append(f"缺少核验结果，成功率未知。非失败 {other} 个，占比 {percentage(other, checked)}。")
        if checked and ("失败" in text or "成功" not in text):
            pct = percentage(failed, checked)
            parts.append(f"最近 {checked} 个任务中失败 {failed} 个，失败率 {pct}（{failed} / {checked}）。")
            formulas.append(f"{failed} / {checked} = {pct}")
        matched_kinds.add("ratio")

    if not parts:
        return None
    if wants_compare and "compare" not in matched_kinds:
        return None
    if wants_ratio and "ratio" not in matched_kinds:
        return None
    kind = "combined" if len(matched_kinds) > 1 else next(iter(matched_kinds))
    return MetricAnswer(kind=kind, answer="\n".join(parts), formulas=tuple(formulas))
