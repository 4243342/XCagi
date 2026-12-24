"""Private run-authenticated MCP endpoint backed by the official MCP SDK."""

from __future__ import annotations

import json
import re
import secrets
from contextlib import asynccontextmanager
from functools import partial
from typing import Any

import anyio
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response
from starlette.requests import ClientDisconnect

from app.infrastructure.xiaox.binding import XiaoxBindingError
from app.infrastructure.xiaox.tools import (
    XiaoxToolBridge,
    coerce_schema_scalars,
    mcp_tool_definitions,
    schema_violation,
)

MCP_PATH = "/api/agent-runtime/xiaox/mcp"
@asynccontextmanager
async def mcp_session_lifespan(server: Any):
    """The SDK owns one stateful manager for the private ASGI application."""
    from mcp.server.streamable_http_manager import StreamableHTTPSessionManager

    manager = StreamableHTTPSessionManager(server, stateless=False, json_response=True)
    async with manager.run():
        yield manager


class McpSessionResponse(Response):
    def __init__(self, manager: Any) -> None:
        super().__init__(content=None)
        self.manager = manager

    async def __call__(self, scope, receive, send) -> None:
        try:
            await self.manager.handle_request(scope, receive, send)
        except* ClientDisconnect:
            # One HTTP connection ended. The application-owned session manager
            # and original SQL receipts remain alive for the scoped client.
            pass


def _assessment_numbers(arguments: dict[str, Any]) -> dict[str, Any]:
    """Normalize SDK literals on assessment fields only, before both strict validators."""
    from app.domain.task_lifecycle.task_complexity import DIMENSIONS

    report = arguments.get("assessment")
    if not isinstance(report, dict):
        return arguments

    def normalize(row, *, flag=None, evidence=False):
        result = dict(row)
        raw = row.get("confidence")
        if isinstance(raw, str) and re.fullmatch(r"(?:0(?:[.][0-9]{1,12})?|1(?:[.]0{1,12})?)", raw):
            result["confidence"] = float(raw)
        if flag and row.get(flag) in ("true", "false"):
            result[flag] = row[flag] == "true"
        quote = row.get("evidence")
        if evidence and isinstance(quote, str) and quote.strip():
            if quote.lstrip().startswith("["):
                try:
                    result["evidence"] = json.loads(quote)
                except (ValueError, RecursionError):
                    pass
            elif not quote.lstrip().startswith("{"):
                result["evidence"] = [quote]
        return result

    assessment = normalize(report)
    for key, flag in (("persistent_goal", "requested"), ("resources", None), ("collaboration", "needed")):
        if isinstance(report.get(key), dict):
            assessment[key] = normalize(report[key], flag=flag, evidence=key != "collaboration")
    collaboration = assessment.get("collaboration")
    if isinstance(collaboration, dict):
        for key in ("benefit", "cost"):
            if key in collaboration:
                collaboration[key] = coerce_schema_scalars({"type": "number"}, collaboration[key])
    dimensions = assessment.get("dimensions")
    if isinstance(dimensions, dict):
        normalized = dict(dimensions)
        for key in DIMENSIONS:
            row = dimensions.get(key)
            if not isinstance(row, dict):
                continue
            score = row.get("score")
            normalized[key] = normalize(row, evidence=True)
            if isinstance(score, str) and re.fullmatch("[0-5]", score):
                normalized[key] = {**normalized[key], "score": int(score)}
        assessment["dimensions"] = normalized
    return {**arguments, "assessment": assessment}


def _production_server(app: Any):
    bridge: XiaoxToolBridge = app.state.xiaox_tool_bridge

    def token() -> str:
        value = app.state.xiaox_mcp_token
        if not isinstance(value, str) or not value:
            raise XiaoxBindingError("token_required", "MCP 会话尚未授权")
        return value

    from jsonschema import Draft202012Validator
    from mcp.server import ServerRequestContext
    from mcp.server.lowlevel import Server
    from mcp.types import (
        CallToolRequestParams,
        CallToolResult,
        ListToolsResult,
        PaginatedRequestParams,
        TextContent,
    )

    # Static protocol schemas are built once; calls still resolve the exact
    # pair against live authority rather than a snapshot sent to the model.
    definitions = mcp_tool_definitions()
    input_validators = {
        tool.name: Draft202012Validator(tool.input_schema) for tool in definitions
    }

    async def list_tools(
        _ctx: ServerRequestContext, _params: PaginatedRequestParams | None
    ) -> ListToolsResult:
        tools = await anyio.to_thread.run_sync(bridge.list_tool_definitions, token())
        return ListToolsResult(tools=tools)

    async def call_tool(
        _ctx: ServerRequestContext, params: CallToolRequestParams
    ) -> CallToolResult:
        try:
            arguments = params.arguments or {}
            if params.name == "assess_task":
                arguments = _assessment_numbers(arguments)
            elif params.name == "capability_describe":
                arguments = dict(arguments)
                raw_tool = str(arguments.get("tool_id") or arguments.get("identity") or "").strip()
                action = str(arguments.get("action") or "").strip()
                if not action and "." in raw_tool:
                    raw_tool, action = (part.strip() for part in raw_tool.split(".", 1))
                if raw_tool:
                    arguments["tool_id"] = raw_tool
                if action:
                    arguments["action"] = action
            validator = input_validators.get(params.name)
            if (
                validator
                and (error := next(validator.iter_errors(arguments), None)) is not None
            ):
                result = {
                    "success": False,
                    "verified": False,
                    "status": "not_started",
                    "error_code": "invalid_arguments",
                    "message": "工具参数不满足已发布的能力契约",
                    "schema_violation": schema_violation(error),
                }
                if params.name == "execute_action":
                    result["message"] = (
                        "未执行。请按已查到的契约传入 tool_id、action 和 params 对象，"
                        "将业务必填字段放在 params 内，不要重复提交空对象。没有回执不得声称已生成或待审批。"
                    )
                if params.name == "execute_read":
                    result["message"] = (
                        "execute_read 必填 tool_id、action、params 对象，不传 schema_digest。"
                        "检索或描述得到的契约用 execute_action，保留原参数和调用标识，不重复检索。"
                    )
                if params.name == "assess_task" and result["schema_violation"]["path"].endswith(".evidence"):
                    result["message"] = '所有维度的 evidence 都须为原文字符串数组，如 ["用户原话"]。请一并修正后提交。'
                elif params.name == "assess_task":
                    result["message"] = (
                        f"assessment 参数不符合契约（字段 {result['schema_violation']['path']}，"
                        f"约束 {result['schema_violation']['validator']}）。"
                        "required_tools 填企业工具 tool_id.action（如 employee.execute），source_excerpt/evidence 填当前请求原文片段。"
                    )
                if params.name == "capability_describe":
                    result["message"] = (
                        '请按 tool_id、action 两个字段传入，例如 {"tool_id":"employee","action":"execute"}。'
                    )
                result = await anyio.to_thread.run_sync(
                    bridge.reject_invalid_schema, token(), params.name, result
                )
            else:
                invoke = bridge.invoke
                if params.name in {"execute_action", "execute_read"}:
                    invoke = partial(invoke, model_view=True)
                result = await anyio.to_thread.run_sync(invoke, token(), params.name, arguments)
        except XiaoxBindingError as exc:
            result = {
                "success": False,
                "verified": False,
                "error_code": exc.code,
                "message": str(exc),
            }
            if params.name in {"capability_search", "capability_describe"}:
                result["status"] = "not_started"
                result["retryable"] = exc.code == "capability_catalog_unavailable"
                # A permanent denial is not a discovery retry. Do not instruct
                # the model to repeat a search after a known authorization failure.
                if params.name == "capability_describe" and exc.code == "capability_not_found":
                    result["message"] = (
                        "工具和动作组合未注册，本次未执行。若 execute_read 已列出所需契约，"
                        "请分别照填 tool_id 和 action 直接读取。缺少契约时再检索一次。"
                    )
            elif exc.before_dispatch:
                # The current request was rejected before claiming a business
                # child. This does not establish an earlier call_id's outcome.
                # Do not invite a replay of an original operation.
                result.update(status="not_started", retryable=False)
            elif exc.code in {"capability_not_found", "capability_not_projected", "permission_denied", "schema_changed", "capability_catalog_unavailable"}:
                # Unlike discovery, an execution error can arise after dispatch.
                # Do not assert not_started without its durable receipt.
                result["retryable"] = False
                result["recovery"] = "reconcile_original_receipt_if_claimed"
            elif exc.code == "reconciliation_required":
                result.update(status="unknown", reconciliation_required=True, retryable=False)
        return CallToolResult(
            content=[TextContent(type="text", text=json.dumps(result, ensure_ascii=False))],
            structured_content=result,
            is_error=result.get("success") is False,
        )

    # MCP SDK 2.x registers lowlevel handlers at construction, not via decorators.
    server = Server(
        "xcmax-controlled-business-tools",
        version="1",
        on_list_tools=list_tools,
        on_call_tool=call_tool,
    )

    return server


@asynccontextmanager
async def _lifespan(app: Any):
    app.state.xiaox_mcp_token = None
    try:
        async with mcp_session_lifespan(_production_server(app)) as manager:
            app.state.xiaox_mcp_manager = manager
            yield
    finally:
        app.state.xiaox_mcp_manager = None
        app.state.xiaox_mcp_token = None


router = APIRouter(tags=["xiaox-runtime"], lifespan=_lifespan)


@router.api_route(MCP_PATH, methods=["GET", "POST", "DELETE"])
async def xiaox_mcp(request: Request):
    header = request.headers.get("authorization", "")
    scheme, separator, token = header.partition(" ")
    if not separator or scheme.lower() != "bearer":
        return JSONResponse({"success": False, "error_code": "token_required"}, status_code=401)
    store = getattr(request.app.state, "xiaox_binding_store", None)
    bridge = getattr(request.app.state, "xiaox_tool_bridge", None)
    run_id = getattr(request.app.state, "xiaox_run_id", None)
    if (
        not store
        or not bridge
        or not isinstance(run_id, str)
        or not run_id
        or bridge.run_id != run_id
    ):
        return JSONResponse(
            {"success": False, "error_code": "runtime_scope_missing"}, status_code=503
        )
    try:
        binding = await anyio.to_thread.run_sync(store.authenticate, token, "mcp")
        if binding.run_id != run_id:
            raise XiaoxBindingError("scope_conflict", "运行凭据不属于此工具入口")
    except XiaoxBindingError as exc:
        return JSONResponse({"success": False, "error_code": exc.code}, status_code=403)
    manager = getattr(request.app.state, "xiaox_mcp_manager", None)
    if manager is None:
        return JSONResponse({"success": False, "error_code": "mcp_session_unavailable"}, status_code=503)
    # This loopback app belongs to one original runtime invocation. Do not let
    # another grant reuse the existing protocol session, even for the same run.
    bound_token = request.app.state.xiaox_mcp_token
    if bound_token is None:
        request.app.state.xiaox_mcp_token = token
    elif not secrets.compare_digest(bound_token, token):
        return JSONResponse({"success": False, "error_code": "scope_conflict"}, status_code=403)
    return McpSessionResponse(manager)
