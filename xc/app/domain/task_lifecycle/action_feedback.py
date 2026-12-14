"""Bounded diagnostics and recovery choices for an existing host call."""

from typing import Any

from app.domain.task_lifecycle.agent_runtime_results import (
    ACTIVE_STATES,
    WAITING_STATES,
    receipt_settled_failure,
    receipt_state,
    receipt_verified,
)


def failure_classification(kind: object) -> dict[str, str]:
    if isinstance(kind, str) and kind in {"transient", "permission", "permanent", "programming"}:
        return {"failure_kind": kind}
    return {}


def _empty_or_failed_projection(child: Any) -> bool:
    # SQL publishes a terminal summary even when dispatch never reached a tool.
    output = child.final_output
    if not output:
        return True
    if not isinstance(output, dict) or set(output) != {"business_result"}:
        return False
    summary = output["business_result"]
    if not isinstance(summary, dict):
        return False
    evidence = summary.get("evidence")
    return (
        summary.get("status") == "failed"
        and summary.get("success") is False
        and summary.get("run_id") == child.run_id
        and isinstance(evidence, dict)
        and evidence.get("completed_tool_count") == 0
        and evidence.get("pending_approval") is False
    )


def worker_failure(child: Any, call: dict[str, Any]) -> dict[str, str]:
    """Only a matching terminal event can attest to where dispatch stopped."""
    code = "worker_execution_failed"
    if child.error != code or not child.events or child.run_id != call.get("child_run_id"):
        return {}
    # SQL appends run.state_changed after the worker event, including on reload.
    failure_id = child.metadata.get("worker_failure_event_id")
    if not failure_id:
        return {}
    event = next((e for e in reversed(child.events) if e.event_type == "task.worker_failed"), None)
    if event is None or event.event_id != failure_id:
        return {}
    if (
        event.run_id != child.run_id
        or not isinstance(event.data, dict)
        or event.data.get("error_code") != code
    ):
        return {}
    kind = failure_classification(event.data.get("failure_kind"))
    if not kind:
        return {}
    if child.status == "blocked" and event.data.get("execution_state") == "unknown":
        stage = "execution_unknown"
    elif (
        child.status == "failed"
        and event.data.get("execution_state") == "failed"
        and call.get("read_only") is True
        and not child.tool_calls
        and child.steps
        and not child.artifacts
        and _empty_or_failed_projection(child)
        and all(
            step.status == "pending" and not (step.started_at or step.attempt_count or step.output)
            for step in child.steps
        )
    ):
        stage = "dispatch"
    else:
        return {}
    return {"error_code": code, "failure_stage": stage, **kind}


def recovery_choices(call: dict[str, Any]) -> dict[str, Any]:
    receipt = call.get("receipt") or {}
    state = receipt_state(call)
    actions = ["task_evidence"]
    disposition = "reconcile_original"
    if receipt_verified(call):
        disposition = "continue_remaining_plan"
        # This receipt is already independently verified. Do not suggest a
        # redundant evidence lookup; the original read-only tool remains
        # available if new facts or a changed result actually need checking.
        actions = ["capability_search", "execute_action"]
    elif state in WAITING_STATES:
        disposition = (
            "renew_authorization"
            if state == "waiting_auth"
            else "await_user_input"
            if receipt.get("needs_user_input")
            else "await_approval"
        )
    elif state in ACTIVE_STATES or receipt.get("status") == "claimed":
        disposition = "await_original_result"
    elif receipt_settled_failure(call):
        disposition = "replan_remaining"
        actions.extend(("capability_search", "execute_action"))
    records = receipt.get("tool_calls") or []
    latest = records[-1] if records and isinstance(records[-1], dict) else {}
    details = latest.get("metadata") or {}
    stage = receipt.get("failure_stage")
    diagnostic = {}
    if stage in ("dispatch", "execution_unknown", "receipt_readback"):
        diagnostic = {"failure_stage": stage, **failure_classification(receipt.get("failure_kind"))}
    return {
        **diagnostic,
        "result_state": state,
        "disposition": disposition,
        "reason": str(receipt.get("message") or latest.get("error") or "")[:1000],
        "error_code": str(details.get("error_code") or receipt.get("error_code") or "")[:128],
        "error_type": str(details.get("error_type") or "")[:128],
        "allowed_actions": actions,
        "replay_original_call": False,
        "preserve_completed_steps": True,
        "authority_recheck_required": True,
    }
