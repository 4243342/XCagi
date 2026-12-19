"""Read-failure classification helpers for runtime results."""

from __future__ import annotations
import copy
import re
from typing import Any, Literal
from app.domain.task_lifecycle.agent_runtime_contract import (
    GOAL_PROTOCOL,
    canonical_digest,
    goal_answers,
    goal_evidence_snapshot,
    goal_report_coverage,
)
from app.domain.task_lifecycle.results import (
    execution_result_envelopes,
    execution_result_error,
    execution_result_outcome_unknown,
    execution_result_proven_not_executed,
    execution_result_states,
    verification_supports_business_completion,
    verified_document_navigation,
    navigation_read,
)
from app.domain.task_lifecycle.agent_runtime_result_base import (
    base_runtime_result as base_runtime_result,
)
from app.domain.task_lifecycle.agent_runtime_result_base import (
    interrupted_queue_result as interrupted_queue_result,
)
from app.domain.task_lifecycle.agent_runtime_result_base import (
    withhold_runtime_output as withhold_runtime_output,
)


READ_FAILURE_MESSAGE = "业务数据读取未完成，统计结果不完整。请重新查询。"

_READ_FAILURE_STATES = (
    "failed",
    "timed_out",
    "interrupted",
    "unknown",
    "not_started",
    "not_executed",
    "cancelled",
    "rejected",
)


from app.domain.task_lifecycle.runtime_receipts import receipt_verified


def _read_receipt_conflicts(row: dict[str, Any], receipt: dict[str, Any]) -> bool:
    # Older failed reads can lack identifiers. Never ignore an explicit mismatch.
    for key in ("run_id", "task_id"):
        if receipt.get(key) and receipt[key] != row.get("child_" + key):
            return True
    for part in execution_result_envelopes(receipt, include_execution=True):
        if (
            part.get("pending_approval")
            or part.get("committed")
            or part.get("verified")
            or part.get("reconciliation_required")
            or part.get("requires_reconciliation")
            or part.get("success") is True
            or part.get("ok") is True
            or not execution_result_states(part).issubset(_READ_FAILURE_STATES)
        ):
            return True
    return False


def read_failure_message(rows: list[dict[str, Any]]) -> str:
    """Show only allowlisted counts from verified, single-operation overview reads."""
    facts: dict[str, set[int]] = {}

    def count(label: str, value: Any) -> None:
        if type(value) is int and value >= 0:
            facts.setdefault(label, set()).add(value)

    for row in rows:
        tool = row.get("tool_id")
        if (
            tool not in ("market", "delivery")
            or row.get("action") != "overview"
            or row.get("read_only") is not True
            or not receipt_verified(row)
        ):
            continue
        calls = row["receipt"].get("tool_calls")
        if not isinstance(calls, list) or len(calls) != 1 or not isinstance(calls[0], dict):
            continue
        call = calls[0]
        if call.get("tool_id") != tool or call.get("action") != "overview":
            continue
        output = call.get("output")
        if not isinstance(output, dict) or output.get("success") is not True:
            continue
        data = output.get("data")
        if not isinstance(data, dict):
            continue
        if tool == "market":
            counts = data.get("counts")
            if data.get("source") == "market_admin_catalog" and isinstance(counts, dict):
                count("市场商品", counts.get("total"))
                count("在架", counts.get("listed"))
        else:
            standard = data.get("standard")
            if (
                isinstance(standard, dict)
                and standard.get("source") == "standard_delivery_accounts"
            ):
                summary = standard.get("summary")
                if isinstance(summary, dict):
                    count("买断交付", summary.get("purchased_accounts"))
                    count("完成", summary.get("completed"))
                    count("待安装", summary.get("pending_install"))
            count("企业客户", data.get("enterprise_customers"))
    values = [f"{label} {next(iter(nums))}" for label, nums in facts.items() if len(nums) == 1]
    dispatch_reasons = {
        "permission": "查询派发时权限不足，请核对当前账号的查询权限。",
        "transient": "查询派发时服务暂时不可用，请稍后再查。",
        "permanent": "查询派发失败，请管理员检查服务配置。",
        "programming": "查询派发时发生程序错误，请联系管理员。",
    }
    for row in reversed(rows):
        receipt = row.get("receipt") or {}
        if (
            row.get("read_only") is True
            and row.get("state") == receipt.get("status") == "failed"
            and receipt.get("error_code") == "worker_execution_failed"
            and receipt.get("failure_stage") == "dispatch"
            and receipt.get("success") is False
            and receipt.get("tool_calls") == []
            and row.get("child_run_id")
            and row["child_run_id"] == receipt.get("run_id")
            and row.get("child_task_id")
            and row["child_task_id"] == receipt.get("task_id")
            and not _read_receipt_conflicts(row, receipt)
            and isinstance(kind := receipt.get("failure_kind"), str)
            and kind in dispatch_reasons
        ):
            prefix = "已取得的统计：" + "，".join(values) + "。" if values else ""
            return prefix + "有一项查询未启动。" + dispatch_reasons[kind]
    for row in reversed(rows):
        receipt = row.get("receipt") or {}
        message = str(receipt.get("message") or "").strip()
        if (
            row.get("read_only") is True
            and row.get("state") in _READ_FAILURE_STATES
            and row.get("state") == receipt.get("status")
            and message
            and message != READ_FAILURE_MESSAGE
        ):
            prefix = "已取得的统计：" + "，".join(values) + "。" if values else ""
            if row.get("state") in {"cancelled", "rejected"}:
                message = "操作已取消，未执行。"
            return prefix + message
    return (
        "已取得的统计：" + "，".join(values) + "。其余数据未能读取，请重新查询缺失项。"
        if values
        else READ_FAILURE_MESSAGE
    )


def terminal_read_failure(rows: list[dict[str, Any]]) -> bool:
    """Every business call must be a verified read or a matching failed read."""
    failed = False
    for row in rows:
        if not isinstance(row, dict) or row.get("read_only") is not True:
            return False
        if receipt_verified(row):
            continue
        receipt = row.get("receipt")
        if (
            not isinstance(receipt, dict)
            or row.get("state") not in _READ_FAILURE_STATES
            or receipt.get("status") != row["state"]
            or receipt.get("success") is not False
            or _read_receipt_conflicts(row, receipt)
            or receipt.get("needs_user_input")
            or receipt.get("run_id") != row.get("child_run_id")
            or receipt.get("task_id") != row.get("child_task_id")
        ):
            return False
        # Only the matching outer read status is eligible for this exception.
        # A child reconciliation flag, nested uncertainty or accepted verification
        # contradicts a definitive failure and must retain the original receipt.
        report = receipt.get("verification")
        if report is not None and (
            not isinstance(report, dict)
            or report.get("accepted")
            or verification_supports_business_completion(report)
        ):
            return False
        if execution_result_outcome_unknown(
            {key: value for key, value in receipt.items() if key != "status"},
            include_execution=True,
        ):
            return False
        failed = True
    return failed

