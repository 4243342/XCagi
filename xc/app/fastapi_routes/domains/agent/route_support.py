"""Shared public response and ownership helpers for Agent API routers."""

from __future__ import annotations

import copy
import logging
import time
import uuid
from collections.abc import Callable
from dataclasses import replace
from typing import Any, TypeVar, cast

from fastapi import Request
from fastapi.responses import JSONResponse

from app.application.agent_orchestrator import AgentOrchestrator
from app.application.agent_orchestrator.approval_grant import issue_approval_grant
from app.application.agent_orchestrator.run_lifecycle import requires_retry_reconciliation
from app.application.agent_orchestrator.run_models import AgentRun, utc_now_iso
from app.application.agent_orchestrator.run_repository import get_agent_run_repository
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_orchestrator.task_execution_models import (
    AgentTaskExecution,
    ExecutionControlConflict,
    same_execution_run,
)
from app.application.agent_orchestrator.task_execution_repository import (
    get_task_execution_repository,
)
from app.application.agent_orchestrator.task_models import (
    AgentTask,
    attention_for_status,
    mod_id_of_run,
    tenant_id_of_run,
)
from app.application.agent_orchestrator.task_progress import fallback_task_progress_snapshot
from app.application.agent_orchestrator.unified_task import (
    run_owned_by as run_owned_by,
)
from app.application.agent_orchestrator.unified_task import (
    scoped_tasks as scoped_tasks,
)
from app.application.agent_orchestrator.unified_task import task_capabilities
from app.application.agent_orchestrator.unified_task import (
    task_scope_matches as task_scope_matches,
)
from app.application.agent_orchestrator.worker_repository import task_state_snapshot
from app.domain.task_lifecycle.adapters import canonical_execution_state, canonicalize
from app.fastapi_routes._route_helpers import require_execution_host
from app.infrastructure.auth.agent_principal import AgentPrincipal
from app.infrastructure.xiaox.binding import (
    XiaoxBindingError,
    XiaoxBindingStore,
    canonical_digest,
    prepare_xiaox_resume,
)
from app.utils.json_safe import json_safe

logger = logging.getLogger(__name__)


async def require_host_for_task_write(request: Request) -> None:
    """The desktop and native task surfaces must apply commands on the active host."""
    if request.method not in {"GET", "HEAD", "OPTIONS"}:
        require_execution_host(request)


PUBLIC_AGENT_ERROR = "Agent 执行失败，详细信息已记录"
PUBLIC_AGENT_SERVICE_ERROR = "Agent 服务暂时不可用，请稍后重试"
PUBLIC_APPROVAL_ERROR = "approval_grant 无效、过期或与当前步骤不匹配"
_XIAOX_CONTROL_MESSAGES = {
    "request_limit": "原任务已达到请求上限，请查看原任务的进度和回执",
    "feedback_content_conflict": "补充内容或文件版本与原请求不一致，请核对原文和版本",
    "artifact_version_unavailable": "原任务的该文件版本已不可用，请刷新文件回执",
    "reconciliation_required": "原任务执行结果尚需核对，暂不能恢复或重试",
    "owner_changed": "任务身份或授权已变化，请确认当前账号与原任务的业务范围",
    "identity_override": "续跑不能修改原任务的运行范围，请从原任务继续操作",
    "run_inactive": "终态任务不能恢复；重新执行业务请提交新任务",
}
_INTERNAL_ERROR_KEYS = frozenset({"error", "exception", "stack_trace", "traceback"})
_XIAOX_PUBLIC_CONTROL_CODES = {
    "artifact_version_unavailable": "artifact_version_unavailable",
    "autonomy_level_denied": "autonomy_level_denied",
    "binding_conflict": "binding_conflict",
    "binding_missing": "binding_missing",
    "budget_exceeded": "budget_exceeded",
    "call_conflict": "call_conflict",
    "call_in_progress": "call_in_progress",
    "call_limit": "call_limit",
    "call_missing": "call_missing",
    "conversation_changed": "conversation_changed",
    "durable_storage_required": "durable_storage_required",
    "evidence_mismatch": "evidence_mismatch",
    "feedback_content_conflict": "feedback_content_conflict",
    "goal_changed": "goal_changed",
    "goal_mismatch": "goal_mismatch",
    "goal_required": "goal_required",
    "identity_override": "identity_override",
    "input_not_requested": "input_not_requested",
    "invalid_call": "invalid_call",
    "invalid_config": "invalid_config",
    "invalid_cost": "invalid_cost",
    "invalid_request": "invalid_request",
    "invalid_thread": "invalid_thread",
    "invalid_ttl": "invalid_ttl",
    "owner_changed": "owner_changed",
    "reconciliation_required": "reconciliation_required",
    "request_limit": "request_limit",
    "resume_context_missing": "resume_context_missing",
    "run_inactive": "run_inactive",
    "runtime_budget_exhausted": "runtime_budget_exhausted",
    "runtime_changed": "runtime_changed",
    "scope_conflict": "scope_conflict",
    "token_expired": "token_expired",
    "token_invalid": "token_invalid",
    "waiting_user": "waiting_user",
}
_TaskResult = TypeVar("_TaskResult", AgentRun, AgentTask)


def execution_for_run(
    run: AgentRun | None, execution: AgentTaskExecution | None
) -> AgentTaskExecution | None:
    """Only the original scoped queue row can supply state or a public receipt."""
    return execution if execution is not None and same_execution_run(run, execution) else None


def execution_stop_state(result: AgentRun | AgentTask, execution: AgentTaskExecution | None) -> str:
    if execution is None or result.status not in {"queued", "planning", "running", "retrying"}:
        return ""
    state = canonical_execution_state(execution.state)
    return state if state in {"failed", "unknown"} else ""


def project_execution_failure(
    result: _TaskResult,
    execution: AgentTaskExecution | None,
    *,
    current_run: AgentRun | None = None,
) -> _TaskResult:
    """Expose a stopped lease without rewriting business receipts or stored state."""
    if (
        execution is not None
        and result.status == "cancelled"
        and canonical_execution_state(execution.state) == "unknown"
    ):
        # The local stop is effective while already-started business effects await readback.
        return replace(result, metadata={**result.metadata, "reconciliation_required": True})
    state = execution_stop_state(result, execution)
    if execution is None or not state:
        return result
    code = "needs_verification" if state == "unknown" else execution.last_error_code
    uncertain = state == "unknown" or code == "needs_verification"
    status = (
        "unknown" if state == "unknown" else "blocked" if code == "needs_verification" else "failed"
    )
    metadata = dict(result.metadata)
    if uncertain or code == "retries_exhausted":
        metadata["non_retryable"] = True
    if uncertain:
        recovery = metadata.get("recovery")
        metadata["recovery"] = {
            **(recovery if isinstance(recovery, dict) else {}),
            "state": "manual_reconciliation_required",
            "error_code": code or "needs_verification",
        }
    updated_at = execution.finished_at or execution.updated_at or result.updated_at
    changes: dict[str, Any] = {
        "status": status,
        "metadata": metadata,
        "updated_at": updated_at,
    }
    if isinstance(result, AgentTask):
        if current_run is not None:
            from app.application.agent_orchestrator.run_state_dimensions import run_state_dimensions

            metadata["state_dimensions"] = run_state_dimensions(current_run)
        progress = result.to_dict()["progress"]
        stage = fallback_task_progress_snapshot(
            status=status, attempt=result.attempt, updated_at=updated_at
        )["stage"]
        metadata["progress"] = {
            **progress,
            "status": status,
            "stage": "执行结果待人工核对" if uncertain else stage,
            "updated_at": updated_at,
        }
        changes["attention_state"] = attention_for_status(status)
    return replace(result, **changes)


def authenticated_runtime_context(raw: dict[str, Any], principal: AgentPrincipal) -> dict[str, Any]:
    from app.application.agent_orchestrator.runtime_context import without_runtime_identity
    from app.infrastructure.workspace import workspace_root

    context = without_runtime_identity(raw)
    context["workspace_root"] = str(workspace_root())
    if context.get("source") == "admin_employee_workspace":
        if not principal.is_admin:
            from fastapi import HTTPException

            raise HTTPException(status_code=403, detail="员工管理工作空间仅限管理员")
        # This surface reports the actual host workspace, never a caller-supplied
        # display path masquerading as an isolated checkout or cloud machine.
        for key in ("worktree_path", "cwd", "workspace_path", "workspace_isolation"):
            context.pop(key, None)
        context["workspace_path"] = context["workspace_root"]
        context["workspace_isolation"] = "host_workspace"
    context.update(user_id=principal.user_id, actor_id=principal.user_id)
    if principal.tenant_id:
        context["tenant_id"] = principal.tenant_id
    if principal.mod_authorization:
        context["_mod_authorization"] = dict(principal.mod_authorization)
        context["mod_id"] = str(principal.mod_authorization["mod_id"])
    if principal.actor_authorization:
        context["_actor_authorization"] = dict(principal.actor_authorization)
    return context


def request_runtime_context(request: Any, raw: dict[str, Any] | None = None) -> dict[str, Any]:
    from app.infrastructure.auth.agent_principal import require_agent_principal

    return authenticated_runtime_context(
        dict(raw or {}), require_agent_principal(request, x_user_id=None)
    )


def success(data: Any, **extra: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {"success": True, "data": json_safe(data)}
    payload.update(extra)
    return payload


def redact_internal_errors(value: Any) -> Any:
    """Remove persisted exception details before crossing the public API boundary."""
    if isinstance(value, dict):
        return {
            key: (
                PUBLIC_AGENT_ERROR
                if str(key).lower() in _INTERNAL_ERROR_KEYS and child
                else redact_internal_errors(child)
            )
            for key, child in value.items()
            if key != "_credential_authorization"
        }
    if isinstance(value, list):
        return [redact_internal_errors(item) for item in value]
    if isinstance(value, tuple):
        return [redact_internal_errors(item) for item in value]
    return value


def public_run_dict(
    run: Any,
    *,
    read_run: Callable[[str], Any] | None = None,
    principal: AgentPrincipal | None = None,
    compact: bool = False,
) -> dict[str, Any]:
    from app.application.agent_orchestrator.run_model_support import read_result_history
    from app.application.agent_orchestrator.run_state_dimensions import run_requires_input
    from app.application.agent_orchestrator.task_models import (
        attention_for_status,
        run_outcome_uncertain,
    )
    from app.application.agent_orchestrator.trace_payloads import project_call_receipts

    # to_dict shares metadata with the stored run: redact only the recursive copy.
    raw = run.to_dict()
    if compact:
        # Task polling needs the complete receipt, steps and chat events. Keep
        # large model request journals and planning diagnostics on detail reads.
        # Derive status and capacity from the unmodified authoritative run below.
        raw = {
            **raw,
            "metadata": {
                key: value
                for key, value in (raw.get("metadata") or {}).items()
                if key
                not in {
                    "runtime_requests",
                    "xiaox_runtime",
                    "runtime_planning_policy",
                    "_xiaox_system_prompt",
                    "_xiaox_developer_instructions",
                    "trace_quality",
                    "runtime_goal_verification_task",
                    "decomposition_plan_history",
                }
            },
        }
    data = cast("dict[str, Any]", redact_internal_errors(raw))
    readable = read_result_history(run) is not None
    if not readable:
        data.update(final_output={}, artifacts=[], requires_reconciliation=True, retryable=False)
    elif run.status == "completed" and run.metadata.get("cross_module_dispatch") == "approved":
        from app.application.agent_orchestrator.cross_module_execution import settled_import_status

        phase = settled_import_status(run)
        if phase is not None:
            data.update(execution_status=phase, approval_status="approved")
    data["attention_state"] = attention_for_status(
        run.status,
        approval_status=data.get("approval_status", ""),
        input_required=run_requires_input(run),
    )
    data["outcome_uncertain"] = run_outcome_uncertain(run)
    data["call_receipts"] = project_call_receipts(run) if readable else []
    metadata = data.get("metadata") or {}
    native_runtime = (
        metadata.get("runtime_type") == "xiaox"
        or (metadata.get("runtime_context") or {}).get("source") == "xiaox_runtime"
    )
    if native_runtime and readable:
        from app.infrastructure.xiaox.receipts import intermediate_artifacts, published_drafts
        # The original download endpoint rechecks authorization and file bytes.
        data["intermediate_artifacts"] = intermediate_artifacts(
            run, read_run or get_agent_run_repository().get
        )
        data["draft_artifacts"] = published_drafts(run, read_run or get_agent_run_repository().get)
    if isinstance(data.get("metadata"), dict):
        data["metadata"].pop("_tool_approval_grants", None)
        context = data["metadata"].get("runtime_context")
        if isinstance(context, dict):
            for key in ("_actor_authorization", "_mod_authorization", "_credential_authorization"):
                context.pop(key, None)
        if data["metadata"].get("child_results"):
            from app.application.agent_orchestrator.run_audit_scope import project_child_results
            data["metadata"]["child_results"] = redact_internal_errors(
                project_child_results(
                    run, read_run or (lambda run_id: get_agent_run_repository().get(run_id))
                )
            )
    if native_runtime:
        from app.application.agent_orchestrator.trace_payloads import runtime_model_observation
        from app.application.agent_runtime.gateway import public_runtime_result

        if readable and (run.metadata.get("xiaox_runtime") or {}).get("model_requests"):
            data["context_capacity"] = runtime_model_observation(run)["context_capacity"]
        # Apply the public boundary after all fresh child and artifact readbacks.
        data = public_runtime_result(data)
        if readable and principal is not None and run.status == "waiting_user":
            from app.infrastructure.xiaox.office_drafts import pending_approval_preview

            review = pending_approval_preview(
                run, principal, read_run or get_agent_run_repository().get
            )
            if review is not None:
                for step in data.get("steps") or []:
                    if step.get("step_id") == review[0]:
                        step["description"] = review[1]
    return data


def public_event_dict(event: Any) -> dict[str, Any]:
    data = cast("dict[str, Any]", redact_internal_errors(event.to_dict()))
    if event.event_type.startswith("runtime."):
        from app.application.agent_runtime.gateway import public_runtime_result

        return cast("dict[str, Any]", public_runtime_result(data))
    return data


def internal_error_response(operation: str) -> JSONResponse:
    logger.exception("%s failed", operation)
    return JSONResponse(
        {"success": False, "message": PUBLIC_AGENT_SERVICE_ERROR},
        status_code=500,
    )


def _feedback_target(run: Any) -> dict[str, str] | None:
    """Advertise only the original root conversation eligible for scoped feedback."""
    context = run.metadata.get("runtime_context")
    pending = run.metadata.get("_xiaox_queued_request")
    requests = run.metadata.get("runtime_requests")
    if (
        run.metadata.get("runtime_type") != "xiaox"
        or run.status not in {"queued", "running"}
        or not isinstance(context, dict)
        or context.get("parent_run_id")
        or run.metadata.get("subtask_contract")
        or not isinstance(pending, dict)
        or pending.get("state") != "queued"
        or not isinstance(requests, dict)
    ):
        return None
    from app.infrastructure.xiaox.queue_feedback import matches_feedback_source

    key = pending.get("request_key")
    if (
        not isinstance(key, str)
        or key != run.metadata.get("runtime_current_request_key")
        or not matches_feedback_source(requests, key, run)
    ):
        return None
    source = requests[key]
    session = context.get("session_id") or context.get("conversation_id")
    if (
        source.get("state") == "queued"
        and len(source["turn_id"]) <= 160
        and isinstance(session, str)
        and session.strip()
        and context.get("conversation_id") in (None, "", session)
    ):
        return {"turn_id": source["turn_id"], "session_id": session}
    return None


def run_response(
    run: Any,
    *,
    principal: AgentPrincipal,
    read_run: Callable[[str], Any] | None = None,
    feedback_request_id: str | None = None,
) -> dict[str, Any]:
    if run_owned_by(run, principal):
        from app.infrastructure.xiaox.receipt_projection import refresh_xiaox_receipts

        parent = run if run.metadata.get("runtime_type") == "xiaox" else None
        context = run.metadata.get("runtime_context") or {}
        if (
            parent is None
            and context.get("source") == "xiaox_runtime"
            and context.get("parent_run_id")
        ):
            parent = get_agent_run_repository().get(str(context["parent_run_id"]))
        if parent is not None and run_owned_by(parent, principal):
            refreshed = refresh_xiaox_receipts(parent)
            if parent.run_id == run.run_id:
                run = refreshed
    with task_state_snapshot(get_agent_run_repository(), get_task_execution_repository()) as (
        repository,
        queue,
    ):
        if isinstance(repository, SQLAlchemyAgentRunRepository):
            run = repository.get(run.run_id)
            if run is None:
                raise LookupError("原任务的 SQL 状态不可读")
            if not run_owned_by(run, principal):
                raise PermissionError("原任务的主体或授权范围已变化")
            read_run = repository.get
        execution = execution_for_run(run, queue.get(run.run_id))
        run = project_execution_failure(run, execution)
        from app.application.agent_orchestrator.approval_grant import waiting_step
        from app.domain.office_draft import DRAFT, OFFICE_ACTION

        data = public_run_dict(run, read_run=read_run, principal=principal)
        waiting = waiting_step(run)
        draft_wait = (
            waiting
            and (waiting.tool_id, waiting.action) == OFFICE_ACTION
            and DRAFT in waiting.params
        )
        review_visible = waiting is None or not draft_wait or any(
            step.get("step_id") == waiting.step_id and step.get("description")
            for step in data.get("steps", [])
        )
        approval = (
            issue_approval_grant(run, principal_id=principal.user_id)
            if review_visible
            else None
        )
        extra: dict[str, Any] = {"capabilities": task_capabilities(run)}
        if run.status == "cancelled" and run.metadata.get("reconciliation_required") is True:
            extra["reconciliation_required"] = True
        if target := _feedback_target(run):
            extra["feedback_target"] = target
            if feedback_request_id:
                from app.infrastructure.xiaox.queue_feedback import (
                    has_queue_feedback_evidence,
                    read_queue_feedback_receipt,
                )

                if receipt := read_queue_feedback_receipt(run, feedback_request_id):
                    extra["feedback_receipt"] = receipt
                elif has_queue_feedback_evidence(run, feedback_request_id):
                    extra.pop("feedback_target")
                    extra["feedback_reconciliation_required"] = True
        command = repository.latest_task_control(run.run_id)
        if command is not None:
            extra["control_command"] = command.to_dict()
        if approval:
            extra["approval"] = approval
        if execution is not None:
            extra["execution"] = execution.to_dict()
        return success(data, **extra)


def run_reference_response(run: Any) -> dict[str, Any]:
    task_context = run.metadata.get("task_context")
    task_id = str(task_context.get("task_id") or "") if isinstance(task_context, dict) else ""
    return success({"run_id": str(run.run_id), "status": str(run.status), "task_id": task_id})


def owned_run(
    orchestrator: AgentOrchestrator,
    run_id: str,
    principal: AgentPrincipal,
) -> tuple[Any | None, JSONResponse | None]:
    run = orchestrator.get_run(run_id)
    if run is None:
        return None, JSONResponse(
            {"success": False, "message": "agent run 不存在"}, status_code=404
        )
    if not run_owned_by(run, principal):
        return None, JSONResponse(
            {"success": False, "message": "无权访问该 agent run"}, status_code=403
        )
    return run, None


def _children(store: XiaoxBindingStore, run: Any) -> list[Any]:
    children = {}
    for call in (run.metadata.get("xiaox_runtime") or {}).get("calls", {}).values():
        child = store.repository.get(str(call.get("child_run_id") or ""))
        if child is None:
            task = store.repository.get_task(
                user_id=run.user_id, task_id=call["child_task_id"], tenant_id=tenant_id_of_run(run)
            )
            child = store.repository.get(task.active_run_id) if task else None
        if child is None:
            continue
        if (
            child.user_id != run.user_id
            or tenant_id_of_run(child) != tenant_id_of_run(run)
            or mod_id_of_run(child) != mod_id_of_run(run)
            or (child.metadata.get("runtime_context") or {}).get("parent_run_id") != run.run_id
        ):
            raise XiaoxBindingError("owner_changed", "原子任务归属已变化")
        children[child.run_id] = child
    return list(children.values())


def guard_xiaox_child_control(
    run: Any,
    *,
    action: str,
    principal: Any,
    orchestrator: Any,
    parent_control: tuple[str, int] | None = None,
) -> JSONResponse | None:
    context = run.metadata.get("runtime_context") or {}
    parent_id = str(context.get("parent_run_id") or "")
    if context.get("source") != "xiaox_runtime" or not parent_id:
        return None
    code = "xiaox_child_retry_forbidden" if action == "retry" else "xiaox_parent_control_required"
    message = (
        "请先核对原父任务；不能绕过父任务预算重新执行子任务"
        if action == "retry"
        else "请从原父任务恢复，原子任务授权或预算不能单独重建"
    )
    try:
        if action == "retry":
            raise XiaoxBindingError(code, message)
        store = XiaoxBindingStore(orchestrator._repo)
        binding = store.get(parent_id)
        parent, metadata = binding.run, binding.metadata
        store._validate_authority(parent, metadata)
        store._validate_control(parent)
        commands = store.repository.latest_task_control(parent_id)
        managed = (
            parent_control == (parent_id, metadata.get("generation"))
            and commands is not None
            and commands.action == "resume"
            and commands.requested_by == principal.user_id
        )
        held = any(
            call.get("child_run_id") == run.run_id and call.get("reservation_state") == "held"
            for call in metadata.get("calls", {}).values()
        )
        if (
            parent.user_id != run.user_id
            or tenant_id_of_run(parent) != tenant_id_of_run(run)
            or mod_id_of_run(parent) != mod_id_of_run(run)
            or parent.status not in {"queued", "planning", "running", "retrying", "waiting_user"}
            or (
                (metadata.get("revoked") or float(metadata.get("expires_at", 0)) <= time.time())
                and not managed
            )
            or not held
            or requires_retry_reconciliation(parent)
            or metadata.get("model_reconciliation_required")
        ):
            raise XiaoxBindingError(code, message)
    except XiaoxBindingError:
        logger.warning(
            "Xiaox child control denied: action=%s run_id=%s parent_run_id=%s",
            action,
            run.run_id,
            parent_id,
            exc_info=True,
        )
        return JSONResponse(
            {"success": False, "error_code": code, "parent_run_id": parent_id, "message": message},
            status_code=409,
        )
    return None


def control_xiaox_run(
    run: Any,
    *,
    action: str,
    principal: Any,
    orchestrator: Any,
    body: dict[str, Any] | None = None,
) -> JSONResponse:
    """Called only after the normal route's authenticated ownership check."""
    from app.application.agent_runtime.gateway import run_runtime_task

    store = XiaoxBindingStore(orchestrator._repo)
    data = body or {}
    try:
        if action in {"pause", "cancel"}:
            # Existing durable control commands fence callbacks immediately;
            # revoke the grant before stopping any already-published child.
            method = orchestrator.pause_run if action == "pause" else orchestrator.cancel_run
            controlled = method(run.run_id, requested_by=principal.user_id)
            store.close(run.run_id, "paused" if action == "pause" else "cancelled")
            for child in _children(store, store.repository.get(run.run_id)):
                method(child.run_id, requested_by=principal.user_id)
            if (controlled.metadata.get("xiaox_runtime") or {}).get("calls"):
                store.receipt_snapshot(run.run_id)
            return JSONResponse(run_response(store.repository.get(run.run_id), principal=principal))

        binding = store.get(run.run_id)
        context = binding.context
        if principal.actor_authorization != context.get("_actor_authorization") or (
            principal.mod_authorization or None
        ) != (context.get("_mod_authorization") or None):
            raise XiaoxBindingError("owner_changed", "恢复需要原任务的可信登录与业务范围")
        store._validate_authority(run, binding.metadata)
        feedback_context = data.get("runtime_context")
        scoped_feedback = (
            action == "resume"
            and isinstance(feedback_context, dict)
            and bool({"queued_feedback_for_turn", "artifact_version"} & feedback_context.keys())
        )
        if not scoped_feedback:
            # A resume can start execution. An explicitly scoped correction only
            # records input and validates its original queue/phase under the SQL lock.
            if run.status in {"completed", "cancelled", "rejected"}:
                raise XiaoxBindingError("run_inactive", "终态任务不能恢复；重新执行业务请提交新任务")
            if (
                requires_retry_reconciliation(run)
                or binding.metadata.get("model_reconciliation_required")
                or any(
                    call.get("state") in {"reserved", "unknown"}
                    for call in (binding.metadata.get("model_requests") or {}).values()
                )
            ):
                raise XiaoxBindingError("reconciliation_required", "原任务结果尚需核对，不能续跑")
            rows = store.receipt_snapshot(run.run_id)
            if any(row.get("state") in {"unknown", "claimed"} for row in rows):
                raise XiaoxBindingError("reconciliation_required", "原调用结果尚未确定，不能重放")
        prompt = run.metadata.get("_xiaox_system_prompt")
        if not isinstance(prompt, str):
            raise XiaoxBindingError(
                "resume_context_missing", "原任务缺少服务端运行指令，请重新发起任务"
            )
        actions = run.metadata.get("runtime_allowed_actions")
        gate = None
        original_input = copy.deepcopy(run.metadata.get("_xiaox_input_data"))
        if run.metadata.get("runtime_gate_required"):
            from app.application.employee_runtime.agent import restore_xiaox_employee_gate

            restored_actions, gate = restore_xiaox_employee_gate(
                str(context.get("employee_id") or ""),
                context,
                input_data=original_input,
            )
            if sorted(restored_actions) != sorted(actions or []):
                raise XiaoxBindingError("owner_changed", "原员工能力目录已变化，请重新发起任务")
        raw_context = data.get("runtime_context") or {}
        context_fields = (
            {"turn_id", "queued_feedback_for_turn", "artifact_version"} if action == "resume" else {"turn_id"}
        )
        if not isinstance(raw_context, dict) or set(raw_context) - context_fields:
            raise XiaoxBindingError("identity_override", "续跑不能修改原任务的运行范围")
        request_id = (
            data.get("request_id") or raw_context.get("turn_id") or f"control_{uuid.uuid4().hex}"
        )
        if not isinstance(request_id, str) or not request_id.strip() or len(request_id) > 160:
            raise XiaoxBindingError("invalid_request", "续跑请求标识无效")
        context["turn_id"] = request_id
        message = data.get("message")
        if message is not None and (
            not isinstance(message, str) or not message.strip() or len(message) > 16000
        ):
            raise XiaoxBindingError("invalid_request", "补充信息无效")
        turn_input = original_input
        if "attachment_upload_ids" in data:
            if not binding.metadata.get("waiting_input") or not message:
                raise XiaoxBindingError("input_not_requested", "只有原任务等待补充时可以提交新附件")
            upload_ids = data["attachment_upload_ids"]
            if (
                not isinstance(upload_ids, list)
                or not 1 <= len(upload_ids) <= 16
                or any(
                    not isinstance(item, str) or not item or len(item) > 80 for item in upload_ids
                )
                or len(set(upload_ids)) != len(upload_ids)
            ):
                raise XiaoxBindingError("invalid_request", "附件引用格式无效")
            # References are untrusted turn data. The compiler must resolve
            # current ownership, expiry and bytes again before any model request.
            turn_input = {**(original_input or {}), "attachment_upload_ids": upload_ids}
        request_key = canonical_digest({"turn_id": request_id, "owner": run.user_id})
        requests = run.metadata.get("runtime_requests", {})
        if not isinstance(requests, dict) or not isinstance(requests.get(request_key, {}), dict):
            raise XiaoxBindingError("reconciliation_required", "原请求记录需要核对")
        duplicate = request_key in requests
        existing = requests.get(request_key, {})
        if action == "resume" and (
            scoped_feedback
            or (
                message
                and (
                    (
                        not duplicate
                        and run.status == "queued"
                        and binding.metadata.get("generation") == 0
                    )
                    or existing.get("feedback_event_id")
                )
            )
        ):
            from app.infrastructure.xiaox.queue_feedback import accept_queue_feedback

            if not (data.get("request_id") or raw_context.get("turn_id")):
                raise XiaoxBindingError("invalid_request", "排队反馈需要可重试的请求标识")
            source_turn = raw_context.get("queued_feedback_for_turn")
            if not message or (
                scoped_feedback
                and (not isinstance(source_turn, str) or not source_turn.strip() or len(source_turn) > 160)
            ):
                raise XiaoxBindingError("invalid_request", "原排队轮次或文字反馈无效")
            version = raw_context.get("artifact_version")
            if "artifact_version" in raw_context and not isinstance(version, dict):
                raise XiaoxBindingError("invalid_request", "文件版本引用无效")
            event_id = accept_queue_feedback(
                store, run, request_id=request_id, message=message, source_turn=source_turn,
                artifact_version=version,
            )
            response = run_response(run, principal=principal)
            response["feedback_receipt"] = {"event_id": event_id, "request_id": request_id}
            if version is not None:
                response["feedback_receipt"]["artifact_version"] = version
            return JSONResponse(response, status_code=202)
        if not duplicate:
            if (
                binding.metadata.get("coordinator_active")
                and not binding.metadata.get("revoked")
                and float(binding.metadata.get("expires_at", 0)) > time.time()
            ):
                raise XiaoxBindingError("binding_conflict", "原任务仍有活动执行者")
            try:
                command = store.repository.request_task_control(
                    run.run_id, "resume", requested_by=principal.user_id
                )
            except ExecutionControlConflict:
                from app.application.agent_runtime.public_result import _failure

                message = "原任务已在排队，请查看当前进度，勿重复提交。"
                response = run_response(run, principal=principal)
                response.update(
                    success=False,
                    message=message,
                    error_code="binding_conflict",
                    runtime_result=_failure("binding_conflict", message, run_id=run.run_id),
                )
                return JSONResponse(response, status_code=409)
            generation = binding.metadata.get("generation")
            if not isinstance(generation, int) or isinstance(generation, bool):
                raise XiaoxBindingError("binding_missing", "原运行授权版本无效")

            def resume(parent, metadata):
                if metadata.get("generation") != generation or parent.status in {
                    "completed",
                    "cancelled",
                    "rejected",
                }:
                    raise XiaoxBindingError("binding_conflict", "原任务状态已变化")
                previous_status = parent.status
                prepare_xiaox_resume(
                    parent, requested_by=principal.user_id, command_id=command.command_id
                )
                if canonicalize("agent", previous_status) == "running":
                    # Record intent only: enqueue_resume must verify the yielded
                    # execution and persist its wait before requeueing this run.
                    parent.status = previous_status

            try:
                store.update(
                    run.run_id,
                    resume,
                    retry_failed=action == "retry" and run.status == "failed",
                )
            except (XiaoxBindingError, ValueError):
                store.repository.mark_task_control(
                    command.command_id, "rejected", applied_at=utc_now_iso()
                )
                raise
            # The parent command is the authority to resume its still-reserved
            # paused child through the original frozen-plan transaction.
            from app.fastapi_routes.domains.agent.agent_routes import _control_agent_run

            for child in _children(store, run):
                if child.status == "paused":
                    child_response = _control_agent_run(
                        child.run_id,
                        action="resume",
                        principal=principal,
                        parent_control=(run.run_id, generation),
                    )
                    if isinstance(child_response, JSONResponse) and child_response.status_code >= 400:
                        store.repository.mark_task_control(
                            command.command_id, "rejected", applied_at=utc_now_iso()
                        )
                        store.update(
                            run.run_id, lambda parent, metadata: setattr(parent, "status", "paused")
                        )
                        return child_response
            store.repository.mark_task_control(
                command.command_id, "applied", applied_at=utc_now_iso()
            )
        result = run_runtime_task(
            run_id=run.run_id,
            task=message or run.message,
            system_prompt=prompt,
            runtime_context=context,
            input_data=turn_input,
            allowed_actions=actions,
            gate=gate,
            completion_mode=run.metadata.get("runtime_completion_mode", "business"),
            start_queued=True,
            # An explicitly supplied correction must reach the same goal evidence
            # even when a safe resume did not originate from request_input.
            # Keep this stable across retries after a question has been consumed.
            answer_to_waiting_input=bool(message),
        )
        response = run_response(store.repository.get(run.run_id), principal=principal)
        response["runtime_result"] = result
        code = (
            202
            if result.get("execution_state") in {"queued", "running", "waiting_user"}
            else 200
            if result.get("ok")
            else 409
        )
        return JSONResponse(response, status_code=code)
    except (XiaoxBindingError, ValueError) as exc:
        logger.warning(
            "Xiaox run control denied: action=%s run_id=%s", action, run.run_id, exc_info=True
        )
        # Exception attributes can contain internal details; only static public codes cross HTTP.
        raw_error_code = getattr(exc, "code", None)
        error_code = _XIAOX_PUBLIC_CONTROL_CODES.get(
            raw_error_code if isinstance(raw_error_code, str) else "", "runtime_control_denied"
        )
        return JSONResponse(
            {
                "success": False,
                "error_code": error_code,
                "message": _XIAOX_CONTROL_MESSAGES.get(
                    error_code, "任务操作未完成，请刷新原任务并核对状态、授权和执行结果"
                ),
            },
            status_code=409,
        )


__all__ = [
    "PUBLIC_APPROVAL_ERROR",
    "control_xiaox_run",
    "execution_for_run",
    "guard_xiaox_child_control",
    "internal_error_response",
    "owned_run",
    "project_execution_failure",
    "public_event_dict",
    "public_run_dict",
    "run_reference_response",
    "run_response",
    "success",
]
