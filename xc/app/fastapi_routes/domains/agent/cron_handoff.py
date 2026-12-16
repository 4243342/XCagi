"""Bind original scheduled dispatch to both active admin sessions."""

import asyncio
import re
from typing import Any

from fastapi import Body, Depends, HTTPException, Request
from fastapi.responses import JSONResponse

from app.application.admin_control.cron_handoff import claim_occurrence, original_cron_order
from app.fastapi_routes.domains.agent.route_support import authenticated_runtime_context
from app.infrastructure.auth.agent_principal import AgentPrincipal, require_agent_principal
from app.mod_sdk.product_plane import company_duty_session
from app.utils.path_io.json_records import canonical_digest


def cron_authorized(owner: str, principal: AgentPrincipal) -> bool:
    if not principal.is_admin:
        return False
    context = authenticated_runtime_context({"source": "admin_employee_workspace"}, principal)
    from app.application.admin_control.cron_authority import designated_operator

    return company_duty_session(owner, context) or designated_operator(context)


def preview_authorized(request: Request, order: dict[str, Any]) -> bool:
    """Preview is informational. A POST must independently check the current operator."""
    try:
        principal = require_agent_principal(request, x_user_id=None)
        return cron_authorized(order["params"]["employee_id"], principal)
    except HTTPException:
        return False


async def admitted_task_body(
    request: Request,
    body: dict[str, Any] = Body(default_factory=dict),
    principal: AgentPrincipal = Depends(require_agent_principal),
) -> dict[str, Any]:
    if "duty_burn_in" in body:
        from datetime import UTC, datetime

        from app.application.admin_control.cron_authority import (
            VerifiedOccurrence,
            rehearsal_operator,
        )
        from app.application.admin_control.cron_handoff import duty_rehearsal

        owner = body["duty_burn_in"]
        if len(body) != 1 or not isinstance(owner, str):
            raise HTTPException(422, "演练只接受岗位标识")
        context = authenticated_runtime_context({"source": "admin_employee_workspace"}, principal)
        if not principal.is_admin or not await asyncio.to_thread(rehearsal_operator, context):
            raise HTTPException(403, "需要已授权的管理端演练操作员")
        try:
            order = await asyncio.to_thread(
                duty_rehearsal, owner, datetime.now(UTC).date().isoformat()
            )
        except (KeyError, ValueError, TypeError, OSError):
            raise HTTPException(409, "当前岗位没有可用的只读演练合同") from None
        if not await asyncio.to_thread(
            claim_occurrence, order, principal.user_id, principal.tenant_id
        ):
            raise HTTPException(409, "请核对原岗位演练回执")
        return VerifiedOccurrence(order)
    params = body.get("params")
    inputs = params.get("input") if isinstance(params, dict) else None
    source = inputs.get("management_source_ref") if isinstance(inputs, dict) else None
    if str(body.get("task_id") or "").strip().startswith("duty-proof-") or (
        isinstance(source, dict) and source.get("kind") == "duty_burn_in"
    ):
        raise HTTPException(409, "岗位演练请求由管理主机生成")
    if not isinstance(params, dict) or not isinstance(source, dict) or source.get("kind") != "cron":
        task_id = str(body.get("task_id", "")).strip()
        if (
            body.get("tool_id") == "employee"
            and len(task_id) <= 160
            and re.fullmatch(r"cron-.+-.+-[0-9]+", task_id)
        ):
            raise HTTPException(409, "定时任务缺少原始回执")
        return body

    from app.fastapi_routes.xcmax_admin import _market_admin_proxy

    record_id = source.get("job_run_id")
    owner = params.get("employee_id")
    if type(record_id) is not int or not 0 < record_id < 2**63 or not isinstance(owner, str):
        raise HTTPException(422, "无效的定时回执")
    if not await asyncio.to_thread(cron_authorized, owner, principal):
        raise HTTPException(403, "需要管理主机上的有效平台管理员")
    detail = await _market_admin_proxy(
        request, "GET", f"/api/admin/duty-graph/handoffs/cron/{record_id}"
    )
    if isinstance(detail, JSONResponse):
        raise HTTPException(
            detail.status_code if detail.status_code >= 400 else 502, "无法读取定时任务原始回执"
        )
    order = original_cron_order(detail, record_id)
    try:
        body_digest = canonical_digest(body)
    except (ValueError, TypeError, OverflowError, RecursionError):
        raise HTTPException(422, "无效的定时任务请求") from None
    if not order or canonical_digest(order) != body_digest:
        raise HTTPException(409, "定时任务已变更或需要人工核对")
    if not await asyncio.to_thread(claim_occurrence, order, principal.user_id, principal.tenant_id):
        raise HTTPException(409, "该时段已有接单记录，请核对原任务")
    from app.application.admin_control.cron_authority import VerifiedOccurrence

    return VerifiedOccurrence(order)
