"""Admit a management employee operation to the host's shared Xiaox dispatcher."""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from typing import Any

from app.application.agent_orchestrator.tool_spec import validate_tool_call
from app.application.agent_orchestrator.unified_task import UnifiedTaskError
from app.mod_sdk.duty_roster import all_planned_duty_employee_ids, load_duty_roster_document


def management_dispatch_target(employee_id: str | None) -> bool:
    if not isinstance(employee_id, str):
        return False
    roster = load_duty_roster_document()
    return (
        bool(roster.get("management_skill_owners"))
        and employee_id in all_planned_duty_employee_ids()
    )


def platform_employee_actor(context: dict[str, Any]) -> bool:
    from app.infrastructure.auth.agent_mod_scope import AgentModAuthorizationError, _bound_actor
    from app.infrastructure.auth.tenant_context import is_platform_admin

    try:
        actor = _bound_actor(context)
    except AgentModAuthorizationError:
        return False
    return is_platform_admin(actor) and not context.get("_mod_authorization")


def original_automation_params(run: Any) -> dict[str, Any] | None:
    """Resolve the admitted cron occurrence or verified subscription in its original SQL run."""
    from app.application.employee_runtime.scheduler_canonical import cron_task_correlation
    from app.application.workflow.workflow_types import plan_from_dict
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest

    context = run.metadata.get("runtime_context") or {}
    if len(run.steps) != 1 or not platform_employee_actor(context):
        return None
    step = run.steps[0]
    if not isinstance(step.params, dict):
        return None
    if (step.tool_id, step.action) != ("employee", "execute") or not management_dispatch_target(
        step.params.get("employee_id")
    ):
        return None
    if run.metadata.get("management_cron_dispatch") == canonical_digest(step.params):
        if cron_task_correlation(run, context, plan_from_dict(run.metadata.get("plan"))):
            return step.params
    if context.get("source") == "employee_trigger" and context.get("_employee_event_binding"):
        from app.application.employee_runtime.triggers import queued_employee_event_allowed

        if queued_employee_event_allowed(context, step.params):
            return step.params
    return None


def dispatch_automation(params: dict, context: dict) -> dict | None:
    if context.get("source") not in {
        "employee_cron",
        "employee_trigger",
    } or not management_dispatch_target(params.get("employee_id")):
        return None
    from app.application.agent_orchestrator.run_repository import get_agent_run_repository

    run = get_agent_run_repository().get(str(context.get("run_id") or ""))
    if run is None or original_automation_params(run) != params:
        if params.get(
            "employee_id"
        ) == "user-customer-service-officer" and not platform_employee_actor(context):
            return None
        return {
            "success": False,
            "execution_state": "blocked",
            "error_code": "original_automation_call_unavailable",
        }
    step = run.steps[0]
    if step.step_id != context.get("step_id") or not any(
        call.call_id == context.get("call_id")
        and call.step_id == step.step_id
        and call.params == params
        for call in run.tool_calls
    ):
        return {
            "success": False,
            "execution_state": "blocked",
            "error_code": "original_automation_call_unavailable",
        }
    receipt = dispatch_management_employee(
        params, {**context, "parent_run_id": run.run_id, "turn_id": str(context["call_id"])}
    )
    if receipt.get("error_code") or not receipt.get("run_id"):
        return {**receipt, "success": False}
    return {
        **receipt,
        "success": False,
        "agent_run_id": receipt["run_id"],
        "execution_state": receipt.get("execution_state") or "queued",
    }


def reserved_employee_child(run: Any, parent: Any) -> bool:
    """Allow a tenantless child only for its sealed platform account and reserved XiaoX call."""
    context = run.metadata.get("runtime_context") or {}
    original = parent.metadata.get("runtime_context") or {}
    if run.metadata.get("management_dispatch_sha256") and original.get("source") in {
        "employee_cron",
        "employee_trigger",
    }:
        from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest

        selected = original_automation_params(parent)
        return bool(
            selected
            and run.intent == "xiaox.runtime"
            and context.get("parent_run_id") == parent.run_id
            and context.get("_actor_authorization") == original.get("_actor_authorization")
            and (run.metadata.get("_xiaox_input_data") or {}).get("employee_call") == selected
            and run.metadata["management_dispatch_sha256"] == canonical_digest(selected)
        )
    return platform_employee_actor(context) and _matches_reservation(run, parent, context, original)


def _matches_reservation(run: Any, parent: Any, context: dict, original: dict) -> bool:
    if len(run.steps) != 1 or parent.metadata.get("runtime_type") != "xiaox":
        return False
    step = run.steps[0]
    if (step.tool_id, step.action) != ("employee", "execute") or not management_dispatch_target(
        step.params.get("employee_id")
    ):
        return False
    calls = (parent.metadata.get("xiaox_runtime") or {}).get("calls") or {}
    return (
        context.get("source") == "xiaox_runtime"
        and context.get("_actor_authorization") == original.get("_actor_authorization")
        and any(
            row.get("child_task_id") == context.get("task_id")
            and row.get("child_run_id") in (None, "", run.run_id)
            and (row.get("tool_id"), row.get("action"), row.get("params"))
            == (step.tool_id, step.action, step.params)
            for row in calls.values()
        )
    )


def dispatch_management_employee(
    params: dict[str, Any], context: dict[str, Any], *, task_id: str | None = None
) -> dict[str, Any]:
    from app.application.agent_orchestrator.tool_permission import actor_tool_denial, redact
    from app.application.agent_runtime.gateway import run_runtime_task
    from app.application.employee_runtime.tool_scope import host_employee_denial
    from app.mod_sdk.product_plane import employee_execution_block_reason

    employee_id = params.get("employee_id")
    payload = params.get("input", {})
    if (
        not isinstance(employee_id, str)
        or not management_dispatch_target(employee_id)
        or not isinstance(payload, dict)
        or set(params) - {"employee_id", "task", "input"}
    ):
        raise UnifiedTaskError("管理端派工需要正式员工、任务和业务输入")
    if redact(params) != params:
        raise UnifiedTaskError("管理端技能输入包含凭据，请使用宿主凭据引用")
    if {
        "assignments",
        "write_token",
        "approval_token",
        "approved_write",
        "allow_write",
    } & payload.keys():
        raise UnifiedTaskError("管理端派工不接受嵌套派工或通过业务输入批准写入")
    skill = payload.get("management_skill_id")
    if skill is not None and (
        not isinstance(skill, str)
        or load_duty_roster_document()["management_skill_owners"].get(skill) != employee_id
    ):
        raise UnifiedTaskError("技能未登记在指定正式员工名下")
    validation = validate_tool_call("employee", "execute", params)
    if not validation.ok:
        raise UnifiedTaskError(validation.message or "员工派工参数无效")
    from app.application.admin_control.cron_authority import scoped_occurrence

    if not platform_employee_actor(context) and not scoped_occurrence(employee_id, context, params=params):
        return {
            "ok": False,
            "error_code": "employee_host_admin_required",
            "error": "管理端派工需要有效的平台管理员身份",
            "execution_state": "blocked",
        }
    if blocked := employee_execution_block_reason(employee_id, context=context):
        return {
            "ok": False,
            "error_code": "employee_product_plane_blocked",
            "error": blocked,
            "execution_state": "blocked",
        }
    denial = host_employee_denial([employee_id], payload, context) or actor_tool_denial(
        "employee", "execute", context, params
    )
    if denial:
        return {**denial, "ok": False, "execution_state": "blocked"}
    return run_runtime_task(
        task=params["task"],
        system_prompt=(
            '员工与输入已定。先无参 assess_task 读取版本与摘要。评估原任务用 source_id="request"，source_excerpt 从任务逐字摘录。'
            "前置条件引用 explicit_goals 已有的 goal_id。非持久任务的 persistent_goal 填 requested=false、evidence=[]。"
            "评分、置信度、collaboration.benefit 和 cost 用 JSON 数字，文字说明放在 reason。所需能力为 employee.execute。"
            '用 execute_action 提交 {"tool_id":"employee","action":"execute","params":{"employee_call":"original"}}。'
            "按原任务处理审批和恢复，依据员工回执和独立验收报告结果。"
        ),
        runtime_context=context,
        input_data={"employee_call": params},
        allowed_actions=["employee.execute"],
        completion_mode="business",
        start_queued=True,
        _task_id=task_id,
        _management_dispatch=True,
    )


def _completed_run(record: Any, user_id: str) -> Any:
    """The searchable SQL columns and the serialized original must agree."""
    from app.application.agent_orchestrator.run_record_mapping import _record_to_run

    if record is None or record.status != "completed" or record.user_id != user_id:
        return None
    run = _record_to_run(record, require_object_metadata=True)
    fields = ("status", "user_id", "intent", "updated_at")
    if run is None or any(getattr(run, key) != getattr(record, key) for key in fields):
        return None
    return run


def _verified_management_employee(
    parent: Any, context: dict[str, Any], db: Any, now: datetime
) -> str | None:
    """Recheck one sealed dispatch, its actual employee effect and the original goal."""
    from app.application.admin_control.cron_authority import scoped_occurrence
    from app.application.agent_orchestrator.result_verification import verified_effect_receipt
    from app.application.agent_orchestrator.subtask_contracts import native_child_result_verified
    from app.application.agent_orchestrator.task_models import run_outcome_uncertain
    from app.db.models.agent import AgentRunRecord
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest
    from app.domain.task_lifecycle.agent_runtime_results import receipt_verified

    original = parent.metadata.get("runtime_context") or {}
    if (
        parent.intent != "xiaox.runtime"
        or parent.status != "completed"
        or parent.user_id != str(context["user_id"])
        or original.get("_actor_authorization") != context["_actor_authorization"]
        or (original.get("tenant_id") or "") != (context.get("tenant_id") or "")
        or original.get("_mod_authorization")
        or run_outcome_uncertain(parent)
    ):
        return None
    params = parent.metadata["_xiaox_input_data"]["employee_call"]
    employee = params["employee_id"]
    outcome = parent.final_output["xiaox_result"]
    calls = parent.metadata["xiaox_runtime"]["calls"]
    if (
        not isinstance(employee, str)
        or not management_dispatch_target(employee)
        or canonical_digest(params) != parent.metadata["management_dispatch_sha256"]
        or outcome.get("run_id") != parent.run_id
        or outcome.get("ok") is not True
        or outcome.get("exit_status") != "completed"
        or outcome.get("error")
        or outcome.get("reconciliation_required")
        or outcome.get("business_completed") is not True
        or outcome.get("verified_operations") is not True
        or outcome.get("execution_state") != "completed"
        or len(calls) != 1
    ):
        return None
    row = next(iter(calls.values()))
    if (
        (row.get("tool_id"), row.get("action")) != ("employee", "execute")
        or canonical_digest(row.get("params")) != parent.metadata["management_dispatch_sha256"]
        or not receipt_verified(row)
    ):
        return None
    child_id = row["child_run_id"]
    if not isinstance(child_id, str) or not child_id or child_id == parent.run_id:
        return None
    child = _completed_run(db.get(AgentRunRecord, child_id), parent.user_id)
    if child is None:
        return None
    bound = child.metadata["runtime_context"]
    if (
        (bound.get("tenant_id") or "") != (context.get("tenant_id") or "")
        or bound.get("_mod_authorization")
        or str(bound.get("user_id")) != parent.user_id
        or bound.get("parent_run_id") != parent.run_id
        or child.metadata["task_context"].get("task_id") != row["child_task_id"]
        or not _matches_reservation(child, parent, bound, original)
        or canonical_digest(child.steps[0].params) != parent.metadata["management_dispatch_sha256"]
        or len(child.tool_calls) != 1
        or not verified_effect_receipt(child, child.steps[0])
        or run_outcome_uncertain(child)
    ):
        return None
    if context.get("tenant_id") and not scoped_occurrence(
        employee, {**bound, "run_id": child_id}, params=params
    ):
        return None
    finished = datetime.fromisoformat(child.tool_calls[0].finished_at)
    if not now - timedelta(hours=24) <= finished <= now:
        return None
    # Both verifiers must see the same child. Do not follow a second binding or refresh state.
    if not native_child_result_verified(parent, {child_id: child}.get):
        return None
    return employee


def management_execution_coverage(context: dict[str, Any]) -> dict[str, Any]:
    """Bounded read of the current platform operator's dispatches, separate from store metrics."""
    from app.application.admin_control.cron_authority import designated_operator
    from app.application.agent_orchestrator.run_repository import get_agent_run_repository
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.db.models.agent import AgentRunRecord

    allowed = designated_operator if context.get("tenant_id") else platform_employee_actor
    if not allowed(context):
        raise PermissionError("管理端派工核验需要平台管理员身份")
    repository = get_agent_run_repository()
    planned = all_planned_duty_employee_ids()
    if not isinstance(repository, SQLAlchemyAgentRunRepository) or not planned:
        return {"success": False, "error_code": "management_evidence_unavailable"}
    now = datetime.now(UTC)
    deadline = time.monotonic() + 8
    verified: set[str] = set()
    partial = False
    user_id = str(context["user_id"])
    # Count raw rows before decoding, so a corrupt parent cannot conceal a truncated scan.
    with repository.transaction(read_only=True) as db:
        recent = (
            db.query(AgentRunRecord)
            .filter_by(user_id=user_id, status="completed", intent="xiaox.runtime")
            .filter(AgentRunRecord.updated_at >= (now - timedelta(hours=24)).isoformat())
            .order_by(AgentRunRecord.updated_at.desc(), AgentRunRecord.run_id)
            .limit(201)
        )
        for index, record in enumerate(recent):
            if index == 200 or time.monotonic() >= deadline:
                partial = True
                break
            try:
                run = _completed_run(record, user_id)
                if run is None or datetime.fromisoformat(run.updated_at) > now:
                    partial = True
                    continue
                if "management_dispatch_sha256" not in run.metadata and "employee_call" not in (
                    run.metadata.get("_xiaox_input_data") or {}
                ):
                    continue
                employee = _verified_management_employee(run, context, db, now)
                if employee and employee in planned:
                    verified.add(employee)
                else:
                    partial = True
            except (KeyError, TypeError, AttributeError, ValueError, OverflowError, RecursionError):
                # Isolate damaged evidence without hiding a verified sibling or dispatching again.
                partial = True
    return {
        "success": True,
        "source": "management_sql",
        "window_hours": 24,
        "planned_employee_ids": sorted(planned),
        "verified_employee_ids": sorted(verified),
        "unverified_employee_ids": sorted(planned - verified),
        "partial": partial,
    }
