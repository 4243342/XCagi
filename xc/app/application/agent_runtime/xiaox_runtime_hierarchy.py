"""Decomposition recall and hierarchy/compensation feedback helpers for Xiaox runtime."""

from __future__ import annotations

import json
import logging
import time
from typing import Any

from app.application.agent_runtime.goal_verification_task import compensable_verification
from app.application.agent_runtime.verification_budget import JOB_KEY, verification_reserve
from app.domain.task_lifecycle.agent_runtime_results import (
    hierarchy_goal_feedback,
    hierarchy_review_state,
)
from app.domain.task_lifecycle.agent_runtime_results import (
    receipt_verified as _receipt_verified,
)
from app.infrastructure.experience_readback import EXPERIENCE_SLOTS as _EXPERIENCE_SLOTS
from app.infrastructure.xiaox.binding import XiaoxBindingError

logger = logging.getLogger(__name__)


async def _recall_decomposition_context(
    binding: Any,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Share bounded optional SQL admission with native hierarchy readback."""
    from app.infrastructure.experience_readback import blocked, readback_async

    contract = binding.run.metadata.get("decomposition_quality_contract")
    rule_set = contract.get("rule_set_sha256") if isinstance(contract, dict) else None
    if not rule_set:
        return blocked("frozen_quality_rules_unavailable")

    def read(deadline: float):
        from app.application.agent_orchestrator.task_models import mod_id_of_run, tenant_id_of_run
        from app.application.neuro_learning import recall_decomposition_experiences
        from app.infrastructure.xiaox.tools import XiaoxToolBridge

        actions = set()
        for spec in XiaoxToolBridge.visible_actions(binding, []):
            if time.monotonic() >= deadline:
                return []
            actions.add((spec.tool_id, spec.action))
        if time.monotonic() >= deadline:
            return []
        return recall_decomposition_experiences(
            identity={
                "user_id": binding.run.user_id,
                "tenant_id": tenant_id_of_run(binding.run),
                "mod_id": mod_id_of_run(binding.run),
            },
            intent=binding.run.intent,
            available_actions=actions,
            rule_set_sha256=rule_set,
            limit=3,
        )

    return await readback_async(
        read,
        remaining_seconds=float(binding.metadata["deadline_at"]) - time.time(),
        slots=_EXPERIENCE_SLOTS,
        logger=logger,
        label="decomposition",
    )


def _hierarchy_feedback(binding: Any, rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Return host tree facts, not a synthesized independent review judgment."""
    hierarchy = hierarchy_review_state(binding.run.metadata, rows)
    if hierarchy is None or hierarchy.get("all_business_verified") is True:
        return None
    if hierarchy.get("error_code"):
        raise XiaoxBindingError("hierarchy_invalid", "原任务层级证据无法核对")
    return hierarchy_goal_feedback(hierarchy)


def _compensation_feedback(binding: Any, rows: list[dict[str, Any]]) -> str | None:
    """Reload the original missing goals; old review data cannot grant a new action."""
    job = binding.run.metadata.get(JOB_KEY) or {}
    if job.get("state") != "needs_work":
        return None
    if verification_reserve(binding.metadata)[0] < 1:
        raise XiaoxBindingError(
            "goal_verification_budget_exhausted", "原任务没有可供补偿后复检的核验预算"
        )
    if not compensable_verification(binding.run, rows):
        raise XiaoxBindingError(
            "goal_verification_invalid_gap", "原核验缺口来源、证据或执行条件尚不满足补偿要求"
        )
    report = binding.run.metadata["runtime_goal_verification"]
    assessed = report.get("review") or {}
    goals = assessed.get("goals") or []
    if any(row.get("read_only") is False and _receipt_verified(row) for row in rows):
        completed_sources = {
            (goal["source_id"], goal["source"])
            for goal in goals
            if goal.get("kind") == "write" and goal.get("status") == "satisfied"
        }
        if (
            assessed.get("violations")
            or assessed.get("uncovered_sources")
            or any(
                goal.get("kind") == "write"
                and goal.get("status") == "unmet"
                and (goal["source_id"], goal["source"]) in completed_sources
                for goal in goals
            )
        ):
            raise XiaoxBindingError(
                "goal_verification_invalid_gap", "已完成写入与待补缺口尚未形成可分离的原目标"
            )
    from app.application.agent_orchestrator.decomposition_quality import decomposition_feedback

    return json.dumps(
        {
            "feedback": report.get("feedback") or "请仅补齐原目标的未完成事项。",
            "verification_job_id": job["job_id"],
            "remaining_goals": [goal for goal in goals if goal.get("status") == "unmet"],
            "completed_goal_ids": [
                goal["goal_id"]
                for goal in goals
                if goal.get("status") in {"satisfied", "not_applicable"}
            ],
            "violations": assessed.get("violations") or [],
            "uncovered_sources": assessed.get("uncovered_sources") or [],
            "decomposition_quality": decomposition_feedback(binding.run),
            "constraints": "保留已完成回执；仅补齐缺口，不重做成功或未知写入；原权限、审批、预算继续生效。",
        },
        ensure_ascii=False,
    )
