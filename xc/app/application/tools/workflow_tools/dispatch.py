"""Ordered dispatch with explicit extension and built-in dependencies."""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass

from app.application.tools.workflow_tools.contracts import (
    ExtensionHandler,
    Payload,
    ToolCall,
    ToolHandler,
)
from app.utils.operational_errors import RECOVERABLE_ERRORS


def parse_arguments(args: Payload | str) -> Payload:
    if isinstance(args, str):
        try:
            args = json.loads(args or "{}")
        except RECOVERABLE_ERRORS:
            return {}
    return args if isinstance(args, dict) else {}


@dataclass(frozen=True)
class WorkflowToolDispatcher:
    capability_name: str
    capability: ToolHandler
    employee: ExtensionHandler
    native: ExtensionHandler
    template: ToolHandler
    builtins: Mapping[str, ToolHandler]
    logger: logging.Logger

    def execute(self, call: ToolCall) -> str:
        if call.name == self.capability_name:
            return self.capability(call)
        for label, handler in (
            ("employee", self.employee),
            ("planner native", self.native),
        ):
            result = self._extension(label, handler, call)
            if result is not None:
                return result
        if call.name == "template_preview":
            return self.template(call)
        builtin = self.builtins.get(call.name)
        if builtin is not None:
            return builtin(call)
        return json.dumps(
            {
                "success": False,
                "error": "unknown_tool",
                "error_code": "unknown_tool",
                "execution_status": "not_started",
                "execution_state": "not_started",
                "retryable": False,
                "tool": call.name,
            },
            ensure_ascii=False,
        )

    def _extension(self, label: str, handler: ExtensionHandler, call: ToolCall) -> str | None:
        try:
            return handler(call)
        except RECOVERABLE_ERRORS:
            # Only an explicit None means this adapter does not own the tool.
            # Exceptions can follow an external effect; never dispatch again.
            self.logger.exception("%s tool receipt unavailable; dispatch stopped", label)
            return json.dumps(
                {
                    "success": False,
                    "error": "tool_receipt_unavailable",
                    "error_code": "tool_execution_interrupted",
                    "outcome": "unknown",
                    "retryable": False,
                    "reconciliation_required": True,
                    "tool": call.name,
                    "message": "工具结果待核对，未继续调用其他实现",
                },
                ensure_ascii=False,
            )


def _resolve_user_message(runtime_context: dict, params: dict) -> str:
    """审批恢复执行时运行上下文可能没带原始请求；退回计划节点里的问题描述。

    问题上报类工具用这条消息做前置判断，空字符串会把合法请求误判为
    “未明确提出产品问题”，因此必须按「原始消息 → 计划参数」的顺序兜底。
    """
    for key in ("message", "user_message", "user_request"):
        text = str(runtime_context.get(key) or "").strip()
        if text:
            return text
    for key in ("request", "message", "description", "task"):
        text = str(params.get(key) or "").strip()
        if text:
            return text
    return ""


def execute_registered_workflow_tool(tool_id: str, action: str, params: dict | None = None) -> dict:
    """Authorize and execute registered tools at the application composition boundary."""
    from app.application.workflow.tool_profile import resolve_tool_execution_profile
    from app.domain.shared_services.tools_workflow_common import (
        _normalize_business_db_entity,
        _remember_business_db_target,
    )
    from app.domain.shared_services.tools_workflow_dispatch import (
        _REGISTERED_WORKFLOW_ROUTERS,
    )

    params = dict(params or {})
    runtime_context = dict(params.pop("_runtime_context", None) or {})
    if (tool_id, action) == ("dataset_rag", "review_local_file"):
        from app.application.employee_runtime.file_review import review_local_file

        return review_local_file(runtime_context, params)
    if tool_id in {"market", "delivery"}:
        from app.application.tools.platform_read import execute_platform_read
        from app.domain.shared_services.tools_workflow_dispatch import _run_awaitable

        return _run_awaitable(execute_platform_read(tool_id, action, params, runtime_context))
    if tool_id == "enterprise_cognition":
        from app.application.tools.enterprise_cognition import execute_enterprise_cognition

        return execute_enterprise_cognition(action, params, runtime_context)
    customer_scope: AbstractContextManager[object] = nullcontext()
    customer_tenant = None
    if tool_id == "customers" and action == "ensure_exists":
        from fastapi import HTTPException

        from app.infrastructure.auth.agent_mod_scope import (
            AgentModAuthorizationError,
            _bound_actor,
            agent_mod_execution_scope,
        )
        from app.infrastructure.auth.business_scope_gate import (
            check_owned_business_permission,
        )

        try:
            actor = _bound_actor(runtime_context)
            customer_tenant = check_owned_business_permission(actor, "customer.edit")
            if str(runtime_context.get("tenant_id")) != str(customer_tenant):
                raise AgentModAuthorizationError("企业范围与登录账号不一致")
            if set(params) - {"unit_name", "customer_name", "name"}:
                raise AgentModAuthorizationError("客户确认操作不接受身份或对象 ID 覆盖")
            for hint in ("service_source", "route_module"):
                runtime_context.pop(hint, None)
            customer_scope = agent_mod_execution_scope(runtime_context.get("_mod_authorization"))
        except (AgentModAuthorizationError, HTTPException):
            return {
                "success": False,
                "error_code": "customer_action_not_authorized",
                "message": "当前登录身份无权在此客户数据范围执行操作",
            }
    profile = resolve_tool_execution_profile(runtime_context)
    user_message = _resolve_user_message(runtime_context, params)
    if tool_id == "browser":
        from app.application.tools.browser import execute_browser

        return execute_browser(action, params, runtime_context)
    if tool_id == "aiopen":
        from app.application.aiopen.agent_bridge import execute_aiopen_step

        return execute_aiopen_step(action, params, runtime_context)
    router = _REGISTERED_WORKFLOW_ROUTERS.get(tool_id)
    if router is not None:
        from app.infrastructure.tenant_scope import owned_tenant_scope

        with (
            customer_scope,
            owned_tenant_scope(customer_tenant) if customer_tenant is not None else nullcontext(),
        ):
            result = router(action, params, runtime_context, profile, user_message)
        if tool_id == "business_db" and action == "write" and isinstance(result, dict):
            payload = params.get("payload")
            if isinstance(payload, dict):
                result = _remember_business_db_target(
                    runtime_context,
                    _normalize_business_db_entity(params.get("entity"), user_message),
                    str(params.get("operation") or params.get("op") or "create").strip().lower(),
                    result,
                )
        return result
    try:
        from app.mod_sdk.employee_tool_registry import (
            execute_employee_tool,
            is_employee_tool,
        )

        if is_employee_tool(tool_id):
            workspace_root = runtime_context.get("workspace_root")
            raw = execute_employee_tool(
                tool_id,
                {**params, "task": params.get("task") or user_message},
                str(workspace_root) if workspace_root else None,
                runtime_context=runtime_context,
            )
            import json

            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {"success": False, "message": raw}
    except RECOVERABLE_ERRORS:
        logging.getLogger(__name__).exception(
            "employee tool direct receipt unavailable tool=%s", tool_id
        )
        return {
            "success": False,
            "message": "员工执行回执不可用，请核对原任务",
            "execution_state": "unknown",
            "retryable": False,
            "reconciliation_required": True,
        }
    return {"success": False, "message": f"未注册的工具动作: {tool_id}.{action}"}
