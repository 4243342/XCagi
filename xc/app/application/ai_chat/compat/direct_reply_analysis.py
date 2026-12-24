"""Capability inventory projection and deterministic/analysis helpers for foreground direct replies."""

from __future__ import annotations

import re
from typing import Any

from app.application.agent_runtime.prompt_registry import get_prompt
from app.domain.task_lifecycle.metric_answer import (
    DELIVERY_CATEGORIES,
    MARKET_CATEGORIES,
    compute_metric_answer,
    percentage,
    requests_arithmetic,
)
from app.utils.operational_errors import RECOVERABLE_ERRORS

from .protocols import Context

_ANALYSIS_SYSTEM_PROMPT = get_prompt("direct_reader_analysis").text
_OPEN_ANALYSIS_RE = re.compile(
    r"原因|建议|方案|诊断|排查|修复|改进|优化|为什么|为何|怎么|如何|分析|解释|评估|总结|风险"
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


def _requires_read_answer(message: str) -> bool:
    return requests_arithmetic(message) or bool(_OPEN_ANALYSIS_RE.search(message or ""))


def _derived_metrics(rows: dict[str, Any]) -> dict[str, Any]:
    derived: dict[str, Any] = {}
    market = rows.get("market")
    if isinstance(market, dict) and isinstance(market.get("counts"), dict):
        counts = market["counts"]
        total = counts.get("total")
        if type(total) is int and total >= 0:
            ratios = {
                label: percentage(counts[key], total)
                for key, label, _ in MARKET_CATEGORIES
                if type(counts.get(key)) is int
            }
            ranked = sorted(
                (
                    (label, counts[key])
                    for key, label, _ in MARKET_CATEGORIES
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
            for key, label, _ in DELIVERY_CATEGORIES
            if isinstance(delivery.get(key), dict) and type(delivery[key].get("total")) is int
        }
        if totals:
            sum_total = sum(totals.values())
            ranked = sorted(totals.items(), key=lambda item: item[1], reverse=True)
            derived["delivery"] = {
                "sum_total": sum_total,
                "ratios_of_sum": {label: percentage(val, sum_total) for label, val in totals.items()},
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
            "verified": tasks.get("verified"),
            "failed_ratio": percentage(failed, checked),
        }
    return derived


def _deterministic_read_answer(message: str, rows: dict[str, Any]) -> str:
    result = compute_metric_answer(message, rows)
    return result.answer if result else ""


_TOOL_CALL_MARKUP = re.compile(
    r"<\s*/?\s*tool_call\b|<\s*function\s*=|</\s*parameter\s*>", re.IGNORECASE
)
_LOOKUP_PROMISE = re.compile(
    r"我(?:这|现在|马上|立刻|先)?(?:就)?去(?:查|核实|确认)(?![不没无])"
    r"|我(?:帮|替|给)你(?:查|核实|确认)(?![不没无])"
    r"|让我(?:先)?查(?:一下|查)?"
    r"|稍等[，,。.\s]*(?:我|一下)?(?:去)?(?:查|核实|确认)(?![不没无])"
    r"|等我查(?:完|一下)"
    r"|我查(?:一下|查)?再(?:告诉|回复|回)你"
)


def _needs_enterprise(reply: str) -> bool:
    return bool(_TOOL_CALL_MARKUP.search(reply) or _LOOKUP_PROMISE.search(reply))


_PLACEHOLDER_REPLIES = frozenset(
    {
        "...",
        "…",
        "不超过80字的一句话回复",
        "这里填写真实回复正文",
        "<填写自然回复正文>",
    }
)
_PLACEHOLDER_ONLY = re.compile(r"^[.。…·\s]+$")


def _placeholder_reply(reply: str) -> bool:
    text = reply.strip()
    return not text or text in _PLACEHOLDER_REPLIES or bool(_PLACEHOLDER_ONLY.fullmatch(text))
