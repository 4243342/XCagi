"""Initial verification budget envelope freezing and interactive admission constants."""

from __future__ import annotations

import math
from typing import Any

JOB_KEY = "runtime_goal_verification_task"
JOB_HEADER = "x-xcagi-verification-job"

# Host-owned interactive admission policy, frozen with the original SQL run.
INTERACTIVE_BUDGET_KEY = "runtime_interactive_budget"
INTERACTIVE_TOOL_CALLS = 12
INTERACTIVE_MODEL_CALLS = 12
INTERACTIVE_ACTIVE_SECONDS = 120
INTERACTIVE_CONTEXT_COST_MULTIPLIER = 6


def interactive_query_budget(context_window: int) -> dict[str, int]:
    """Use the same conservative cost units as model_gateway reservations."""
    from app.infrastructure.billing.model_usage import estimate_llm_cost_units

    return {
        "tool_calls": INTERACTIVE_TOOL_CALLS,
        "model_calls": INTERACTIVE_MODEL_CALLS,
        "active_seconds": INTERACTIVE_ACTIVE_SECONDS,
        "cost_units": INTERACTIVE_CONTEXT_COST_MULTIPLIER
        * estimate_llm_cost_units(total_tokens=context_window),
    }


def verification_time_seconds(total_seconds: float) -> float:
    """The original time earmark, shared by foreground and approved child work."""
    return min(90.0, float(total_seconds) / 4)


def initialize_verification_budget(
    run: Any,
    metadata: dict[str, Any],
    *,
    context_window: int,
    max_model_calls: int,
    total_seconds: float,
) -> dict[str, Any]:
    """Freeze an envelope once; a retry cannot replenish it or raise total limits."""
    from app.domain.task_lifecycle.agent_runtime_contract import build_goal_contract, goal_answers
    from app.domain.task_lifecycle.goal_review_models import (
        GOAL_REVIEW_BATCH_SIZE,
        goal_review_spans,
    )
    from app.infrastructure.billing.model_usage import estimate_llm_cost_units
    from app.infrastructure.xiaox.binding import XiaoxBindingError

    if "verification_budget" in metadata:
        return dict(metadata["verification_budget"])
    if (
        type(max_model_calls) is not int
        or max_model_calls < 2
        or type(context_window) is not int
        or context_window <= 0
        or not math.isfinite(total_seconds)
        or total_seconds <= 0
    ):
        raise XiaoxBindingError(
            "verification_budget_insufficient", "原任务预算不足以同时执行和独立核验"
        )
    remaining_calls = max_model_calls - len(metadata.get("model_requests") or {})
    if remaining_calls < 2:
        raise XiaoxBindingError(
            "verification_budget_insufficient", "原任务剩余调用次数不足以同时执行和独立核验"
        )
    contract = run.metadata.get("runtime_goal_contract") or build_goal_contract(run)
    batches = math.ceil(
        len(goal_review_spans(contract, goal_answers(run))) / GOAL_REVIEW_BATCH_SIZE
    )
    calls = min(3, max(1, max_model_calls // 4), remaining_calls - 1)
    call_limit = min(3, remaining_calls - 1)
    if batches > 1:
        if remaining_calls <= batches:
            raise XiaoxBindingError(
                "verification_budget_insufficient", "原任务调用预算不足以覆盖全部核验批次和执行"
            )
        calls = batches
        call_limit = min(batches + 1, remaining_calls - 1)
    per_call = estimate_llm_cost_units(total_tokens=context_window)
    if (cost_limit := run.metadata.get("ai_cost_budget_units")) is not None:
        remaining = max(
            0,
            int(cost_limit)
            - int(run.metadata.get("ai_cost_units_total") or 0)
            - int(run.metadata.get("reserved_cost_units") or 0),
        )
        # Reserve at most a quarter, except when needed for one complete request.
        if remaining < 2 * per_call:
            raise XiaoxBindingError(
                "verification_budget_insufficient", "原任务剩余费用不足以同时执行和独立核验"
            )
        calls = min(calls, max(1, remaining // (4 * per_call)))
        call_limit = min(call_limit, remaining // per_call - 1)
        if batches > 1:
            if remaining < (batches + 1) * per_call:
                raise XiaoxBindingError(
                    "verification_budget_insufficient", "原任务费用预算不足以覆盖全部核验批次和执行"
                )
            calls = batches
    budget = {
        "version": 1,
        "model_calls": calls,
        "max_model_calls": call_limit,
        "per_call_cost_units": per_call,
        "cost_units": calls * per_call,
        "seconds": verification_time_seconds(total_seconds),
    }
    if batches > 1:
        budget.update(
            source_batches=batches,
            seconds=min(float(total_seconds) * 0.75, max(90.0, batches * 15.0)),
        )
    # Resumes retain the original reserve.
    frozen_seconds = (metadata.get("active_budget") or {}).get("verification_seconds")
    if frozen_seconds is not None:
        budget["seconds"] = float(frozen_seconds)
    metadata["verification_budget"] = budget
    return dict(budget)
