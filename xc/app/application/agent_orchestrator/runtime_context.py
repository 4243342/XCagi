"""Merge continuation options without changing persisted data ownership."""

from typing import Any

from app.application.agent_orchestrator.run_models import AgentRun
from app.domain.workbook_write_contract import WORKBOOK_WRITE_REVIEW
from app.infrastructure.auth.agent_principal import AgentPrincipal

# These are issued by the employee runtime, never by a model or HTTP caller.
EMPLOYEE_AUTHORITY_FIELDS = (
    "employee_id",
    "employee_tool_allowlist",
    "_employee_gate_contract",
)


# Runtime approval is issued for one action after a host-verified human decision.
_HUMAN_APPROVAL_FIELDS = ("human_approved", "approved_by", "approver")


def without_human_approval(context: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in context.items() if key not in _HUMAN_APPROVAL_FIELDS}


def without_runtime_identity(raw: dict[str, Any]) -> dict[str, Any]:
    """Discard caller identity fields before resolving any server principal."""
    context = without_human_approval(raw)
    for key in (
        *EMPLOYEE_AUTHORITY_FIELDS,
        "workspace_root",
        "node_outputs",
        "active_skills",
        "tenant_id",
        "execution_autonomy_level",
        "user_id",
        "actor_id",
        "local_user_id",
        "authenticated_local_user_id",
        "_mod_authorization",
        "_actor_authorization",
        "_credential_authorization",
        "_local_admin_request",
        "_tool_approval_scope",
        "_employee_event_binding",
        "_inventory_review_duty",
        "_file_review_duty",
        "_workbook_write_review",
        "_clarification_workbook_digests",
        "_bulk_preview_scope",
        "_bulk_preview_scopes",
        "mutation_policy",
        "service_source",
        "template_base_dir",
        "route_module",
        "mod_id",
        "active_mod_id",
        "authenticated_username",
        "authenticated_display_name",
        "_dataset_access_context_trusted",
        "dataset_access_context",
    ):
        context.pop(key, None)
    return context


class RuntimeContextOwnershipError(ValueError):
    """A continuation attempted to change the task's authenticated data scope."""


CONVERSATION_CONTEXT_FIELDS = (
    "conversation_id",
    "session_id",
    "_conversation_revision",
    "local_user_id",
    "workspace_id",
)


def validate_conversation_context(stored: dict[str, Any], incoming: dict[str, Any]) -> None:
    for key in (*CONVERSATION_CONTEXT_FIELDS, "enterprise_cognition"):
        if key in incoming and stored.get(key) != incoming[key]:
            raise RuntimeContextOwnershipError(
                "不能更改任务绑定的会话、历史版本、持久用户或经营目标证据"
            )


def merge_runtime_context(run: AgentRun, updates: dict[str, Any] | None) -> dict[str, Any]:
    context = without_human_approval(run.metadata.get("runtime_context") or {})
    updates = without_human_approval(updates or {})
    validate_conversation_context(context, updates)
    if (
        context.get("_clarification_workbook_digests") and "attachment_upload_ids" in updates
        and updates["attachment_upload_ids"] != context.get("attachment_upload_ids")
    ):
        raise RuntimeContextOwnershipError("不能更改原任务已确认的工作簿附件集合")
    for key in EMPLOYEE_AUTHORITY_FIELDS:
        if key in updates and context.get(key) != updates.pop(key):
            raise RuntimeContextOwnershipError("不能更改任务绑定的员工身份或工具授权")
    for key in (
        *CONVERSATION_CONTEXT_FIELDS,
        "_mod_authorization",
        "_actor_authorization",
        "_credential_authorization",
        "_local_admin_request",
        "_tool_approval_scope",
        "_employee_event_binding",
        "_inventory_review_duty",
        "_file_review_duty",
        WORKBOOK_WRITE_REVIEW,
        "_clarification_workbook_digests",
        "_bulk_preview_scope",
        "_bulk_preview_scopes",
        "mutation_policy",
        "service_source",
        "template_base_dir",
        "route_module",
        "mod_id",
        "active_mod_id",
        "user_id",
        "actor_id",
        "tenant_id",
        "business_action_id",
        "task_id",
    ):
        if key not in updates:
            continue
        original, requested = context.get(key), updates.pop(key)
        matches = (
            original == requested
            if key.startswith("_")
            else str(original or "") == str(requested or "")
        )
        if not matches:
            raise RuntimeContextOwnershipError("不能更改任务的身份、租户或 Mod 授权范围")
    return {**context, **updates}


def authenticated_runtime_context(raw: dict[str, Any], principal: AgentPrincipal) -> dict[str, Any]:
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
    from app.application.desktop_admin_gate import local_admin_request

    if local_admin_request.get():
        # Host-issued provenance for the local desktop admin console; required by
        # background runtime tasks that no longer run in the request contextvar.
        context["_local_admin_request"] = True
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
