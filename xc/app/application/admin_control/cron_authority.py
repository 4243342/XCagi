"""Narrow company-host admission for a verified market occurrence, never a role change."""

from __future__ import annotations

import os
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from app.utils.path_io.json_records import canonical_digest


class VerifiedOccurrence(dict):
    """Only the host admission dependency constructs this type."""


_admission: ContextVar[VerifiedOccurrence | None] = ContextVar("cron_admission", default=None)


@contextmanager
def occurrence_scope(body: dict):
    token = _admission.set(body if isinstance(body, VerifiedOccurrence) else None)
    try:
        yield
    finally:
        _admission.reset(token)


def designated_operator(context: dict[str, Any]) -> bool:
    return company_operator(context, os.environ.get("XCAGI_COMPANY_CRON_OPERATOR"))


def company_operator(context: dict[str, Any], designation: str | None) -> bool:
    from app.infrastructure.auth.agent_mod_scope import (
        AgentModAuthorizationError,
        _bound_actor,
        company_control_session,
    )
    from app.mod_sdk.product_plane import is_enterprise_client_plane
    from app.node_role import company_platform_host, passive_node_enabled

    tenant = context.get("tenant_id")
    user = context.get("user_id")
    if (
        not tenant
        or not user
        or not is_enterprise_client_plane()
        or not company_platform_host()
        or passive_node_enabled()
        or designation != f"{tenant}:{user}"
        or context.get("_mod_authorization")
        or context.get("_credential_authorization")
        or context.get("mod_id")
        or context.get("active_mod_id")
    ):
        return False
    try:
        actor = _bound_actor(context)
    except AgentModAuthorizationError:
        return False
    return (
        actor.role == actor.tier == "admin"
        and str(actor.id) == user
        and str(actor.tenant_id) == tenant
        and company_control_session(context["_actor_authorization"])
    )


def rehearsal_operator(context: dict) -> bool:
    return designated_operator(context) and company_operator(
        context, os.environ.get("XCAGI_COMPANY_DUTY_OPERATOR")
    )


def occurrence_fingerprint(order: dict, user: str, tenant: str) -> str:
    # Keep the legacy platform fingerprint and the single global uniqueness key.
    return canonical_digest([user, tenant, order] if tenant else [user, order])


def _original(context: dict) -> dict | None:
    from app.application.agent_orchestrator.run_repository import get_agent_run_repository
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest as runtime_digest

    admitted = _admission.get()
    if admitted is not None and context.get("source") == "admin_employee_workspace":
        return admitted
    if context.get("source") != "xiaox_runtime" or not context.get("parent_run_id"):
        return None
    repo = get_agent_run_repository()
    if not isinstance(repo, SQLAlchemyAgentRunRepository):
        return None
    parent = repo.get(str(context["parent_run_id"]))
    if not parent or parent.intent != "xiaox.runtime" or str(parent.user_id) != context["user_id"]:
        return None
    metadata = parent.metadata
    original = metadata.get("runtime_context") or {}
    params = (metadata.get("_xiaox_input_data") or {}).get("employee_call")
    task_id = metadata.get("runtime_task_id")
    if not isinstance(params, dict):
        return None
    try:
        params_digest = runtime_digest(params)
    except (TypeError, ValueError, OverflowError, RecursionError):
        return None
    if (
        not task_id
        or original.get("source") != "xiaox_runtime"
        or original.get("tenant_id") != context["tenant_id"]
        or original.get("_actor_authorization") != context["_actor_authorization"]
        or metadata.get("runtime_type") != "xiaox"
        or metadata.get("runtime_allowed_actions") != ["employee.execute"]
        or metadata.get("management_dispatch_sha256") != params_digest
        or context.get("parent_task_id") != task_id
        or not context.get("task_id")
        or not any(
            row.get("child_task_id") == context["task_id"]
            and row.get("child_run_id") in (None, "", context.get("run_id"))
            and (row.get("tool_id"), row.get("action"), row.get("params"))
            == ("employee", "execute", params)
            for row in ((metadata.get("xiaox_runtime") or {}).get("calls") or {}).values()
        )
    ):
        return None
    return {
        "task_id": task_id,
        "tool_id": "employee",
        "action": "execute",
        "params": params,
        "runtime_context": {"source": "admin_employee_workspace"},
    }


def scoped_occurrence(
    employee: str, context: dict, *, params=None, payload=None, skill=None
) -> bool:
    if not context.get("tenant_id") or not designated_operator(context):
        return False
    order = _original(context)
    if not order:
        return False
    saved = order["params"]
    inputs = saved.get("input") or {}
    source = inputs.get("management_source_ref")
    if not isinstance(source, dict):
        return False
    if source.get("kind") == "duty_burn_in":
        from app.application.admin_control.cron_handoff import duty_rehearsal

        if not rehearsal_operator(context):
            return False
        try:
            if canonical_digest(duty_rehearsal(employee, source["day"])) != canonical_digest(order):
                return False
        except (KeyError, TypeError, ValueError, OverflowError, RecursionError, OSError):
            return False
    elif source.get("kind") != "cron":
        return False
    if payload is not None and context.get("source") == "xiaox_runtime":
        # The workflow adapter projects these two transport fields after SQL admission.
        payload = {k: v for k, v in payload.items() if k not in {"source", "user_message"}}
    try:
        if (
            saved.get("employee_id") != employee
            or (params is not None and canonical_digest(params) != canonical_digest(saved))
            or (payload is not None and canonical_digest(payload) != canonical_digest(inputs))
            or (skill is not None and skill != inputs.get("management_skill_id"))
        ):
            return False
        fingerprint = occurrence_fingerprint(order, context["user_id"], context["tenant_id"])
    except (TypeError, ValueError, OverflowError, RecursionError):
        # Invalid evidence is not authority to execute or verify the occurrence.
        return False
    from app.db import HostSessionLocal
    from app.db.models.task_lifecycle import TaskLifecycleIdempotency

    with HostSessionLocal() as db:
        row = db.get(TaskLifecycleIdempotency, ("management_cron", "", order["task_id"]))
        return bool(
            row
            and row.task_id == order["task_id"]
            and row.fingerprint == fingerprint
        )
