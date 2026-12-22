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
    r"占比|百分比|百分之|百分点|比例|比率|占几成|几成|占多少|占总|率是多少|在架率|下架率|成功率|失败率"
)
_SUM_RE = re.compile(r"合计|合起来|总和|相加|求和|一共")
_EXTRA_ARITHMETIC_RE = re.compile(
    r"几倍|倍数|相减|平均|排序|排名|最多|最少|最高|最低|是否超过|超过|有没有"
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
    return any(pattern.search(text or "") for pattern in (_COMPARE_DIFF_RE, _RATIO_RE, _SUM_RE, _EXTRA_ARITHMETIC_RE))


def percentage(part: int, whole: int) -> str | None:
    return f"{_percent_value(part, whole)}%" if whole > 0 else None


def _percent_value(part: int, whole: int) -> str:
    return f"{part * 100 / whole:.2f}".rstrip("0").rstrip(".")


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
_STATUS.update({"成功": ("verified", "已核验成功"), "失败": ("failed", "失败")})
_STATUS_RE = re.compile("|".join(sorted(_STATUS, key=len, reverse=True)))
_DENOMINATOR = re.compile(r"的?(?:商品|任务)?(?:数量|个数|数)?(?:是|为|占[到了]?)(?:全部|已核验)?")


def _ratio(text: str, observations: dict[str, Any]) -> MetricAnswer | None:
    """Resolve the operation and its ordered operands before doing arithmetic."""
    mentions = list(_STATUS_RE.finditer(text))
    operands = [_STATUS[m.group()] for m in mentions]
    if not operands or len(set(operands)) != len(operands):
        return None
    between = text[mentions[0].end():mentions[-1].start()]
    relative = len(mentions) == 2 and bool(_DENOMINATOR.fullmatch(between))
    combined, points = bool(_SUM_RE.search(text)), "百分点" in text
    complement = text[:mentions[0].start()].endswith("非")
    if sum((relative, combined, points, complement)) > 1:
        return None
    if complement and len(mentions) != 1:
        return None
    if points and (len(mentions) != 2 or not re.fullmatch(
        r"(?:商品|任务)?的?(?:占比|率)?(?:相?差|高|低|多|少)(?:多少|几)?个?百分点[？?。]?",
        text[mentions[-1].end():],
    )):
        return None
    if len(mentions) > 1 and not relative:
        if any(not re.fullmatch(r"(?:商品|任务)?(?:率|占比)?[和与及、，,比]", text[a.end():b.start()])
               for a, b in zip(mentions, mentions[1:])):
            return None
        if not (combined or points or "分别" in text or "各占" in text or "率" in between or "占比" in between):
            return None
    counts: dict[str, Any]
    task_rate = operands[0][0] in {"verified", "failed"}
    if task_rate:
        tasks = observations.get("tasks")
        if not isinstance(tasks, dict) or not isinstance(tasks.get("failed"), list):
            return None
        failed, verified = len(tasks["failed"]), tasks.get("verified")
        whole, name = tasks.get("checked"), "最近任务总数"
        if type(whole) is not int or failed > whole:
            return None
        if "成功" in text and not (type(verified) is int and 0 <= verified <= whole - failed):
            if len(operands) != 1 or complement:
                return None
            if not whole:
                return MetricAnswer("ratio", "最近任务总数为 0，无法计算比例。")
            other = whole - failed
            return MetricAnswer("ratio", f"缺少核验结果，成功率未知。非失败 {other} 个，占比 {percentage(other, whole)}。")
        counts = {"verified": verified, "failed": failed}
    else:
        market = observations.get("market")
        if not isinstance(market, dict) or not isinstance(market.get("counts"), dict):
            return None
        counts = market["counts"]
        whole, name = counts.get("total"), "商品总数"
    if any(type(counts.get(k)) is not int or counts[k] < 0 for k, _ in operands):
        return None
    values = [(label, counts[k]) for k, label in operands]
    total = sum(v for _, v in values)
    if not (relative and whole is None) and (type(whole) is not int or total > whole):
        return None
    if relative:
        name, whole = values.pop()
        if task_rate:
            name += "任务"
    if not whole:
        return MetricAnswer("ratio", f"{name}为 0，无法计算占比。")
    if points:
        (a, x), (b, y) = values
        gap = _percent_value(abs(x - y), whole)
        formula = f"|{x} - {y}| / {whole} × 100 = {gap}"
        return MetricAnswer("ratio", f"{a}与{b}占比相差 {gap} 个百分点（{formula}）。", (formula,))
    if complement:
        label, v = values[0]
        values = [(f"非{label}", whole - v)]
    if combined:
        values = [("和".join(label for label, _ in values) + "合计", total)]
    clauses, formulas = [], []
    for label, value in values:
        pct = percentage(value, whole)
        if task_rate and not (relative or complement or combined):
            rate = f"失败 {value} 个，失败率" if label == "失败" else f"{label}率"
            prefix = f"最近 {whole} 个任务中{rate}"
        else:
            prefix = f"{label} {value} 个，占{name} {whole} 的"
        clauses.append(f"{prefix} {pct}（{value} / {whole}）")
        formulas.append(f"{value} / {whole} = {pct}")
    return MetricAnswer("ratio", "；".join(clauses) + "。", tuple(formulas))


def compute_metric_answer(message: str, observations: dict[str, Any]) -> MetricAnswer | None:
    """Answer only when the complete requested calculation is supported."""
    text = "".join(str(message or "").split())
    wants_ratio = _RATIO_RE.search(text)
    if _EXTRA_ARITHMETIC_RE.search(text) or (_SUM_RE.search(text) and not wants_ratio):
        return None
    ratio = _ratio(text, observations) if wants_ratio else None
    if wants_ratio and not ratio:
        return None
    if "百分点" in text or not _COMPARE_DIFF_RE.search(text):
        return ratio

    if "非" in text:
        return None
    comparisons = []
    for source, categories, unit in (("market", MARKET_CATEGORIES, "个"), ("delivery", DELIVERY_CATEGORIES, "单")):
        data = observations.get(source)
        if not isinstance(data, dict):
            continue
        counts = data.get("counts") if source == "market" else {
            k: v.get("total") for k, v in data.items() if isinstance(v, dict)
        }
        selected = [(k, label) for k, label, aliases in categories if any(a in text for a in aliases)]
        if source == "market" and len(selected) == 1 and ("总数" in text or "总商品" in text):
            selected.insert(0, ("total", "商品总数"))
        if len(selected) == 2 and isinstance(counts, dict) and all(
            type(counts.get(k)) is int and counts[k] >= 0 for k, _ in selected
        ):
            comparisons.append(_pair_comparison(text, *((label, counts[k]) for k, label in selected), unit=unit))
    if not comparisons:
        return None
    sentences, formulas = zip(*comparisons)
    if ratio:
        return MetricAnswer("combined", "\n".join((*sentences, ratio.answer)), (*formulas, *ratio.formulas))
    return MetricAnswer("compare", "\n".join(sentences), formulas)
