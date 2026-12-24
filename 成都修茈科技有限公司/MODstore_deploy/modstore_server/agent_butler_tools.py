"""Server-side Butler tool partitioning for admin capabilities and enterprise delegation."""

from __future__ import annotations

import importlib
from typing import Any


def _facade():
    return importlib.import_module("modstore_server.agent_butler_api")


async def _butler_tools_with_capabilities(
    user: Any,
    messages: list[Any] | None = None,
    *,
    db: Any = None,
) -> list[dict[str, Any]]:
    tools: list[dict[str, Any]] = list(_facade()._butler_tools_for_user(user, messages))
    if (
        tools
        and user is not None
        and getattr(user, "is_admin", False) is True
        and getattr(user, "deleted_at", None) is None
    ):
        from modstore_server.xiaoc_admin_context import capability_tools_for_user

        return tools + await capability_tools_for_user(user)
    if tools and user is not None and getattr(user, "deleted_at", None) is None:
        from modstore_server.xiaoc_employee_delegate import employee_delegate_tools_for_user

        employee_tools = await employee_delegate_tools_for_user(user, db)
        if employee_tools:
            return tools + employee_tools
    return tools


async def _partition_with_capabilities(
    tool_calls: list[dict[str, Any]],
    *,
    user: Any,
    db: Any,
    request_id: str = "",
    receipts: list[dict] | None = None,
) -> tuple[list[dict[str, Any]], str]:
    """Server capabilities stay on the authenticated chain, never forwarded to the page."""
    from modstore_server.xiaoc_admin_context import (
        CAPABILITY_TOOL_OPERATIONS,
        admin_capability_receipt,
    )
    from modstore_server.xiaoc_employee_delegate import (
        EMPLOYEE_TOOL_NAME,
        employee_delegate_receipt,
        format_employee_receipt_brief,
    )

    is_admin = getattr(user, "is_admin", False) is True
    if is_admin and tool_calls:
        from modstore_server.xiaoc_life_store import read_state

        state = read_state()
        if state["level"] < 2 or state["level"] == 2 and len(tool_calls) > 1:
            fallback: tuple[list[dict[str, Any]], str] = _facade()._partition_butler_tool_calls(
                tool_calls, user=user, db=db
            )
            return fallback
    page_calls: list[dict[str, Any]] = []
    briefs: list[str] = []
    delegated = 0
    for index, tc in enumerate(tool_calls or []):
        name = str((tc or {}).get("name") or "").strip()
        if name == EMPLOYEE_TOOL_NAME:
            if is_admin:
                result = {
                    "request_id": f"employee-butler:{request_id or 'local'}:{index}",
                    "success": False,
                    "execution_state": "rejected",
                    "employee_id": "",
                    "employee_name": "",
                    "message": "当前账号不支持企业 AI 员工委派。",
                }
            elif delegated:
                result = {
                    "request_id": f"employee-butler:{request_id or 'local'}:{index}",
                    "success": False,
                    "execution_state": "rejected",
                    "employee_id": "",
                    "employee_name": "",
                    "message": "每轮只执行一个 AI 员工任务，请分轮发送。",
                }
            else:
                result = await employee_delegate_receipt(
                    user, db, name, tc.get("args"), request_id=request_id, index=index
                )
                delegated += 1
            briefs.append(format_employee_receipt_brief(result))
            if receipts is not None:
                receipts.append({"tool_call_id": tc.get("id", ""), "name": name, "result": result})
            if result.get("success") is not True:
                if page_calls or index + 1 < len(tool_calls):
                    briefs.append("本轮剩余操作未执行，请先核对原任务状态。")
                page_calls.clear()
                break
        elif name in CAPABILITY_TOOL_OPERATIONS:
            result = await admin_capability_receipt(
                user, name, tc.get("args"), request_id=request_id, index=index
            )
            briefs.append(_facade().json.dumps(result, ensure_ascii=False))
            if receipts is not None:
                receipts.append({"tool_call_id": tc.get("id", ""), "name": name, "result": result})
            if name == "execute_capability" and result.get("success") is not True:
                # The remaining calls may depend on a write awaiting approval
                # or reconciliation. Do not send deferred page actions either.
                if page_calls or index + 1 < len(tool_calls):
                    briefs.append("本轮剩余操作未执行，请先核对原任务状态。")
                page_calls.clear()
                break
        else:
            page, brief = _facade()._partition_butler_tool_calls([tc], user=user, db=db)
            page_calls.extend(page)
            if brief:
                briefs.append(brief)
    brief = ""
    if briefs:
        brief = "\n\n".join(briefs)
    return (page_calls, brief)
