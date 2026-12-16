"""Mod SDK：Planner 对话门面（3d）。Mod ``xcagi-planner-bridge`` 经此调用宿主 Planner。"""

from __future__ import annotations

from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse

from app.application.ai_chat.compat.helpers import (
    XcagiCompatChatBatchBody,
    XcagiCompatChatBody,
)
from app.utils.operational_errors import RECOVERABLE_ERRORS

PLANNER_FACADE_MOD_ID = "xcagi-planner-bridge"


async def chat(request: Request, body: dict[str, Any] | None) -> dict[str, Any]:
    model = XcagiCompatChatBody.model_validate(body or {})
    from app.fastapi_routes.domains.conversation.chat_routes import ai_chat_unified_compat

    return await ai_chat_unified_compat(request, model)


async def chat_batch(request: Request, body: dict[str, Any] | None) -> dict[str, Any]:
    model = XcagiCompatChatBatchBody.model_validate(body or {})
    from app.fastapi_routes.domains.conversation.chat_routes import ai_chat_batch_compat

    return await ai_chat_batch_compat(request, model)


async def chat_stream(request: Request, body: dict[str, Any] | None):
    """Compatibility HTTP adapter; admission, replay and receipts belong to the host."""
    from app.fastapi_routes.domains.conversation.chat_routes import ai_unified_chat_stream

    model = XcagiCompatChatBody.model_validate(body or {})
    return await ai_unified_chat_stream(request, model)


def intent_test(body: dict[str, Any] | None) -> dict[str, Any] | JSONResponse:
    from app.domain.app_pure.ai_chat_helpers import recognize_intents

    message = str((body or {}).get("message") or "").strip()
    if not message:
        return JSONResponse({"success": False, "message": "消息内容不能为空"}, status_code=400)
    try:
        return {"success": True, "data": recognize_intents(message)}
    except RECOVERABLE_ERRORS:
        return JSONResponse(
            {"success": False, "message": "意图识别失败，请稍后重试"},
            status_code=500,
        )


def list_planner_tools_registry(request: Request) -> dict[str, Any]:
    from app.fastapi_routes.domains.agent.route_support import request_runtime_context
    from app.mod_sdk.planner_tools import list_planner_tools_registry_detail

    return list_planner_tools_registry_detail(request_runtime_context(request))


def run_planner_tool_agent(
    *, request: Request, body: dict[str, Any], route_path: str
) -> tuple[dict[str, Any], int]:
    """Stable Mod SDK entry into the host tools/execute authorization chain."""
    from app.fastapi_routes.tools_execute import run_tools_execute_agent

    return run_tools_execute_agent(request=request, body=body, route_path=route_path)


def execute_planner_tool_for_request(
    request: Request, body: dict[str, Any] | None
) -> tuple[dict[str, Any], int]:
    """Carry the authenticated Mod request into the host's canonical tool entry."""
    return run_planner_tool_agent(
        request=request, body=body or {}, route_path=str(request.url.path)
    )


__all__ = [
    "PLANNER_FACADE_MOD_ID",
    "chat",
    "chat_batch",
    "chat_stream",
    "intent_test",
    "list_planner_tools_registry",
    "execute_planner_tool_for_request",
    "run_planner_tool_agent",
]
