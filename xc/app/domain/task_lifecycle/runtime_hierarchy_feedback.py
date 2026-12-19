"""Hierarchy feedback helpers for runtime results."""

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


from app.domain.task_lifecycle.runtime_receipts import (
    receipt_settled_failure,
    receipt_state,
    receipt_verified,
)


def hierarchy_incomplete_update(hierarchy: dict[str, Any]) -> dict[str, Any]:
    return {
        "error_code": hierarchy.get("error_code") or "hierarchy_incomplete",
        "feedback": "层级任务仍有未核验目标；请继续原任务分解或执行，不能报告整体完成。",
        "pending_goal_node_ids": [
            key
            for key, node in hierarchy.get("nodes", {}).items()
            if not node.get("child_node_ids") and node.get("state") != "verified"
        ],
    }


def hierarchy_review_payload(
    hierarchy: dict[str, Any], rows: list[dict[str, Any]]
) -> tuple[dict[str, Any], str]:
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest

    task_hierarchy = {
        **{
            key: hierarchy[key]
            for key in ("version", "hierarchy_digest", "root_node_id", "all_business_verified")
        },
        "dependency_digest": canonical_digest(hierarchy["execution_dependencies"]),
        "nodes": {
            key: {
                **{field: node[field] for field in ("parent_node_id", "kind", "state")},
                "evidence_ids": sorted(
                    {row["child_run_id"] for row in rows if row.get("goal_node_id") == key}
                ),
            }
            for key, node in hierarchy["nodes"].items()
        },
    }
    rule = (
        "任务树是执行者提交的目标组织方式，不定义验收范围。逐层对照独立业务回执核验，"
        "再独立检查全部原始请求与约束；已核验子节点不能替代原始目标完整性判断。"
    )
    return task_hierarchy, rule


def revised_reader_calls(
    row: dict[str, Any],
    calls: list[Any],
    params: dict[str, Any],
    input_data: Any,
    revision: dict[str, Any],
    verified_files: set[Any],
) -> list[dict[str, Any]]:
    """Keep only current, independently checked reader calls for a revised child."""
    active = {
        (item.get("node_id"), item.get("tool_id"), item.get("action"))
        for item in revision.get("active_operations") or []
        if isinstance(item, dict)
    }
    excluded = revision.get("superseded_step_ids") or []
    original = (row.get("tool_id"), row.get("action"))
    return [
        call
        for call in calls
        if isinstance(call, dict)
        and original == ("employee", "execute")
        and params.get("employee_id") == "excel-full-read-employee"
        and isinstance(input_data, dict)
        and isinstance(input_data.get("file_path"), str)
        and input_data.get("file_path") in verified_files
        and call.get("status") == "completed"
        and call.get("step_id")
        and call["step_id"] not in excluded
        and (call.get("node_id"), call.get("tool_id"), call.get("action")) in active
        and (call.get("tool_id"), call.get("action")) == original
        and isinstance(call.get("params"), dict)
        and (call.get("params") or {}).get("employee_id") == params["employee_id"]
        and isinstance(call["params"].get("input"), dict)
        and ((call.get("params") or {}).get("input") or {}).get("file_path")
        == input_data["file_path"]
        and ((call.get("metadata") or {}).get("verification") or {}).get("status") == "verified"
    ]


def runtime_budget_stop_reason(metadata: dict[str, Any]) -> str:
    """Keep durable planning stops distinct from business verification failures."""
    for key in ("tool_call_limit", "model_call_limit"):
        reason = ((metadata or {}).get(key) or {}).get("reason")
        if reason in {
            "model_call_budget_exhausted",
            "tool_call_budget_exhausted",
            "tool_loop_detected",
        }:
            return str(reason)
    return ""


def write_goal_unmet(review: dict[str, Any]) -> bool:
    goals = ((review.get("review") or {}).get("goals")) or []
    return any(
        isinstance(goal, dict)
        and goal.get("kind") == "write"
        and goal.get("status") not in {"satisfied", "not_applicable"}
        for goal in goals
    )


def has_blocking_receipt(
    rows: list[dict[str, Any]],
    *,
    allow_verified_writes: bool = False,
) -> bool:
    # Settled no-effect failures and verified reads leave room for correction.
    # Verified writes require a distinct missing goal bound to the current review.
    return any(
        receipt_state(row) not in {"missing", "skipped"}
        and not receipt_settled_failure(row)
        and not (
            (
                row.get("read_only") is True
                or (allow_verified_writes and row.get("read_only") is False)
            )
            and receipt_verified(row)
        )
        for row in rows
    )


def hierarchy_goal_feedback(hierarchy: dict[str, Any]) -> dict[str, Any]:
    """Project pending goals from the original hierarchy facts."""
    from app.domain.task_lifecycle.hierarchy import hierarchy_view

    page = hierarchy_view(hierarchy, limit=8)
    pending = [
        key
        for key, node in hierarchy["nodes"].items()
        if not node["child_node_ids"]
        and node["state"] != "verified"
        and not node.get("replacement_node_id")
    ]
    return {
        "feedback": "原任务层级尚未完成。调用 task_plan_read 和 task_plan_revise 按需细化或修订未执行目标，"
        "已证实没有业务效果的失败可保留原节点并用 replacements 关联替代节点；"
        "用 pending_goal_node_ids 按节点读取完整目标，按 next_offset 翻页；"
        "通过原工具入口执行就绪原子目标，仅在全部回执核验后提交完整结果。",
        "hierarchy_digest": hierarchy["hierarchy_digest"],
        "hierarchy_version": hierarchy["version"],
        "pending_goal_node_ids": pending,
        "pending_goal_count": len(pending),
        "hierarchy_page": {
            **{key: page[key] for key in ("total_nodes", "offset", "next_offset", "truncated")},
            "nodes": {
                key: {field: node[field] for field in ("parent_node_id", "kind", "state")}
                for key, node in page["nodes"].items()
            },
        },
        "completed_goal_node_ids": [
            key for key, node in hierarchy["nodes"].items() if node["state"] == "verified"
        ],
        "constraints": "保留已执行任务及原回执；不重做已完成或未知写入。"
        "原始目标、权限、审批、全局预算及递归限制继续生效，达到限制保持未完成。",
        "required_channel": "host_tools",
    }

