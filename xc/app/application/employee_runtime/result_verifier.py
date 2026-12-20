"""AI 员工结果包兼容检查；通过不代表已独立核验业务事实。"""

from __future__ import annotations

from typing import Any

from app.domain.task_lifecycle.results import (
    execution_result_awaits_approval as execution_result_awaits_approval,
)
from app.domain.task_lifecycle.results import (
    execution_result_envelopes,
    execution_result_error,
    execution_result_pending_state,
)
from app.domain.task_lifecycle.results import (
    execution_result_requires_reconciliation as execution_result_requires_reconciliation,
)


def pending_employee_result(data: dict[str, Any]) -> dict[str, Any]:
    """Preserve the original execution identity when a child has not finished."""
    state = execution_result_pending_state(data)
    if not state:
        return {}
    result: dict[str, Any] = {"execution_state": state, "retryable": False}
    if state == "unknown":
        result["reconciliation_required"] = True
    elif state == "waiting_approval":
        result["pending_approval"] = True
    elif state == "waiting_input":
        result["needs_user_input"] = True
    elif state == "waiting_auth":
        result["requires_token"] = True
    for receipt in execution_result_envelopes(data):
        run_id = receipt.get("agent_run_id") or receipt.get("run_id")
        if run_id and "agent_run_id" not in result:
            result.update(agent_run_id=str(run_id), run_id=str(run_id))
        for key in ("task_id", "turn_id", "plan_id", "approval_request_id", "approval_request_ids"):
            if receipt.get(key) and key not in result:
                result[key] = receipt[key]
    return result


def context_setup_refusal(data: dict[str, Any], employee_id: str, task: str) -> dict | None:
    """Project a refused, tool-free context request as a failed call, retaining the runtime state."""
    from app.application.agent_runtime.runtime_error_surface import runtime_explicitly_not_started
    from app.domain.task_lifecycle.actionable_errors import resolve_actionable_error
    from app.domain.task_lifecycle.results import execution_result_outcome_unknown

    match data:
        case {
            "source": "employee_runtime.local", "success": False, "execution_state": "blocked",
            "collaboration_upstream": None, "employee_id": owner, "run_id": str() as run_id,
            "retryable": False,
            "result": {"task": original, "outputs": [{
                "handler": "collaboration_context", "runtime": "xiaox",
                "error_code": "verification_budget_insufficient", "failure_stage": "runtime_setup",
                "execution_state": "blocked", "resume_required": False, "retryable": False,
                "business_completed": False, "verified_operations": False,
                "rounds": 0, "trajectory": [], "run_events": [], "tool_calls": [],
            } as receipt]} as result,
        } if (
            (owner, original) == (employee_id, task) and run_id and type(receipt["rounds"]) is int
            and run_id == receipt.get("run_id") == data.get("agent_run_id")
            and receipt.get("exit_status") == receipt["error_code"]
            and not any(receipt.get(k) for k in ("execution", "committed", "usage", "model_requests"))
            and runtime_explicitly_not_started(
                receipt, state="blocked",
                reconciling=execution_result_outcome_unknown(data, include_execution=True),
            )
        ):
            error = resolve_actionable_error(receipt["error_code"])
            handler = {**receipt, "runtime_execution_state": "blocked", "execution_state": "failed"}
            return {
                "success": False, "execution_started": False, "execution_state": "failed",
                "message": error.user_reason, "error_code": error.error_code, "retryable": False,
                "agent_run_id": run_id, "run_id": run_id, "employee_id": owner, "artifacts": [],
                "data": {**data, "execution_state": "failed", "result": {**result, "outputs": [handler]}},
            }
    return None


def pending_employee_message(data: dict[str, Any], state: str) -> str:
    """Use fixed public messages. An unfinished receipt alone does not confirm admission."""
    if state == "blocked" and any(
        row.get("runtime") == "xiaox"
        and row.get("handler") == "agent"
        and row.get("ok") is False
        and row.get("execution_state") == "blocked"
        and row.get("failure_stage") == "runtime_setup"
        and row.get("error_code") == "runtime_policy_blocked"
        for row in execution_result_envelopes(data)
    ):
        from app.application.agent_runtime.runtime_error_surface import RUNTIME_SETUP_BLOCKED

        return RUNTIME_SETUP_BLOCKED
    return {
        "blocked": "员工任务受阻，请查看原任务详情，勿重复提交。",
        "unknown": "员工任务结果尚未确认，请核对原任务，勿重复提交。",
        "waiting_approval": "员工任务等待审批，请在原任务中核对审批请求。",
        "waiting_auth": "员工任务等待授权，请恢复授权后继续原任务。",
        "waiting_input": "员工任务等待补充信息，请在原任务中回复。",
        "paused": "员工任务已暂停，可在原任务中查看进度。",
        "queued": "员工任务正在排队。",
        "planning": "员工正在制定任务计划。",
        "running": "员工任务执行中。",
        "processing": "员工任务处理中。",
        "retrying": "员工任务正在重试，勿重复提交。",
        "accepted": "员工任务已接收，尚待原任务完成。",
    }.get(state, "员工任务尚未完成，请查看原任务进度。")


def verify_employee_run_result(
    employee_id: str,
    output: dict[str, Any] | None,
    *,
    require_non_empty: bool = True,
) -> tuple[bool, str]:
    data = output if isinstance(output, dict) else {}
    error = execution_result_error(data)
    if error:
        return False, error
    nested = data.get("result")
    payload = nested if isinstance(nested, dict) else data
    for envelope in (data, payload):
        if (
            "employee_id" in envelope
            and str(envelope["employee_id"]).strip() != employee_id.strip()
        ):
            return False, "员工输出身份与执行员工不一致"
    outputs = payload.get("outputs")
    if require_non_empty:
        if not payload and not payload.get("items") and not payload.get("summary"):
            return False, "员工输出为空"
    summary = str(payload.get("summary") or "").strip()
    if (
        require_non_empty
        and not summary
        and not payload.get("items")
        and not payload.get("sheets")
        and not outputs
    ):
        return False, "缺少 summary/items/sheets"
    return True, "ok"
