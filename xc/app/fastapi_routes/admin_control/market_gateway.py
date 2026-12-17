"""Admin-session market transport and dispatch, with explicit caller authorization."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable
from typing import Any
from urllib.parse import urlencode

from fastapi import Request
from fastapi.responses import JSONResponse

from app.application.admin_control.protocols import (
    AdminGate,
    ErrorPolicy,
    LocalProxy,
    MarketProxy,
    MarketTransport,
)
from app.fastapi_routes.xcmax_admin_auth import require_live_market_admin_session

from .backends import bound_market_authorization
from .common import read_json_object

_DASHBOARD_MARKET_PATHS = {
    "/api/admin/production-line/operations-health",
    "/api/admin/production-line/webhook-outbox/process",
}

# Keep the host's complete read below the view's 12-second deadline. Only
# these GET routes accept the corresponding MODstore filter parameters.
_AUTONOMY_READ_SECONDS = 10.0
_HANDOFFS = "/api/admin/duty-graph/handoffs"
_AUTONOMY_READ_FILTERS = {
    _HANDOFFS: {"kind", "before_id", "limit", "employee_id"},
    "/api/scheduler/runtime": {"stale_after_seconds"},
    "/api/admin/employee-autonomy/execution-coverage": {"window_hours", "production_window_hours"},
    "/api/admin/employee-autonomy/suggestions": {"status", "risk_level", "limit", "offset"},
    "/api/admin/employee-autonomy/questions": {"include_history", "limit"},
    "/api/admin/employee-autonomy/scorecard": {"days", "sort_by", "top_n"},
}


def _platform_config_path(path: str) -> bool:
    base = "/api/llm/admin/platform-model-config"
    return path == base or path.startswith(base + "/")


def _platform_config_response(payload: Any, status: int = 200) -> JSONResponse:
    """Never relay raw transport/upstream errors on a credential-bearing endpoint."""
    if isinstance(payload, JSONResponse):
        status = payload.status_code
        if status < 400:
            payload.headers.update({"Cache-Control": "no-store", "Pragma": "no-cache"})
            return payload
    elif isinstance(payload, dict) and payload.get("__proxy_error__"):
        status = int(payload.get("status_code") or 502)
    if status >= 400:
        message = {
            400: "平台模型配置校验失败，请检查 API 地址、模型和密钥",
            401: "管理员登录或市场绑定已失效，请重新登录",
            403: "当前账号无权管理平台模型配置",
            404: "平台模型配置接口尚未就绪，请检查服务端版本",
            409: "配置已被其他管理员更新，请重新加载后再保存",
            422: "平台模型配置格式不正确，请检查输入",
            429: "请求过于频繁，请稍后重试",
            503: "平台模型配置服务不可用，请检查服务端加密配置或稍后重试",
        }.get(status, "平台模型配置请求失败，请稍后重试")
        payload = {"success": False, "message": message}
    return JSONResponse(
        payload,
        status_code=status,
        headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
    )


class MarketGateway:
    def __init__(
        self,
        *,
        errors: ErrorPolicy,
        gate: AdminGate,
        proxy: MarketProxy,
        maintenance: LocalProxy,
        transport: Callable[[], MarketTransport],
    ) -> None:
        self._errors = errors
        self._transport = transport
        self._gate = gate
        self._proxy = proxy
        self._maintenance = maintenance

    async def _market_admin_proxy(
        self,
        request: Request,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        require_admin_session: bool = True,
        authorization_override: str = "",
    ):
        """Proxy server-function calls through the market token bound to the local session."""
        sensitive = _platform_config_path(path)
        dashboard_market = path.partition("?")[0] in _DASHBOARD_MARKET_PATHS
        autonomy_read = (
            require_admin_session
            and method.upper() == "GET"
            and path.partition("?")[0] in _AUTONOMY_READ_FILTERS
        )
        # Commands may charge the account or perform work before a response is lost.
        route = path.partition("?")[0].rstrip("/")
        duty_command = method.upper() == "POST" and (
            route in {"/api/agent/butler/chat/analysis", "/api/admin/duty-graph/runs"}
            or re.fullmatch(r"/api/employees/[^/]+/execute", route) is not None
        )
        duty_read = method.upper() == "GET" and (
            route == _HANDOFFS
            or re.fullmatch(
                r"/api/admin/duty-graph/(?:runs|handoffs/(?:cron|incident))/[0-9]+", route
            )
            is not None
        )
        from app.application.desktop_admin_gate import verified_console_read, verified_local_admin

        local_read = verified_console_read(request)
        if local_read:
            prefix = "/api/xcmax/market-proxy/"
            source = request.url.path
            if method != "GET" or (
                source.startswith(prefix) and path.partition("?")[0] != "/api/" + source.removeprefix(prefix)
            ):
                return JSONResponse({"success": False, "message": "查询与授权目标不一致"}, status_code=403)
        local_level = False
        if path == "/api/agent/butler/life/intelligence" and method in {"GET", "PUT"}:
            from app.infrastructure.auth.dependencies import session_id_from_request

            local_level = await asyncio.to_thread(verified_local_admin, session_id_from_request(request))
        session_bound = (
            local_level
            or local_read
            or duty_command
            or duty_read
            or sensitive
            or dashboard_market
            or path.partition("?")[0] == "/api/admin/mac-control/task-requests"
        )
        if local_level:
            from app.fastapi_routes.xcmax_admin_auth import require_admin_account_session

            gate = await asyncio.to_thread(require_admin_account_session, request)
            if gate is not None:
                return gate
        elif session_bound and (not local_read or sensitive or duty_read):
            gate = require_live_market_admin_session(request)
            if gate is not None:
                return _platform_config_response(gate) if sensitive else gate
        elif require_admin_session and not local_read:
            # The gate reads the live local session from the database.
            gate = (
                await asyncio.to_thread(self._gate, request)
                if autonomy_read
                else self._gate(request)
            )
            if gate is not None:
                return gate
        if path in {"/api/admin/yuangon-onboard/status", "/api/admin/yuangon-onboard/run"}:
            from app.application.modstore_local_client import prefer_local_modstore

            if prefer_local_modstore():
                from app.application import self_maintenance_app_service as sm_svc

                try:
                    if method.upper() == "GET":
                        return await sm_svc.get_yuangon_onboard_status_local()
                    if method.upper() == "POST":
                        return await sm_svc.run_yuangon_onboard_local(json_body or {})
                except self._errors.recoverable() as exc:
                    self._errors.logger.warning(
                        "local yuangon onboarding failed path=%s: %s", path, exc
                    )
                    return JSONResponse(
                        {"success": False, "message": "本地元工登记服务不可用"},
                        status_code=502,
                    )
        try:
            transport = self._transport()
        except self._errors.recoverable() as exc:
            self._errors.logger.warning("market account proxy unavailable: %s", exc)
            if sensitive:
                return _platform_config_response(None, 503)
            return JSONResponse(
                {"success": False, "message": "市场账号代理不可用"}, status_code=500
            )
        if session_bound:
            try:
                authorization = await bound_market_authorization(request)
            except self._errors.recoverable():
                if sensitive:
                    return _platform_config_response(None, 503)
                return JSONResponse(
                    {"success": False, "message": "市场会话暂时不可用"}, status_code=503
                )
        else:
            body_for_auth = json_body if isinstance(json_body, dict) else {}
            authorization = transport.authorization_header(authorization_override)
            if not authorization:
                resolver = transport.resolve_authorization
                if autonomy_read and transport.resolve_read_authorization is not None:
                    resolver = transport.resolve_read_authorization
                authorization = await resolver(request, body_for_auth)
        # The monitor endpoint is read-only on MODstore. A verified local admin can
        # inspect it without a separate market login; commands still require binding.
        monitor_read = (
            method.upper() == "GET" and path.split("?", 1)[0] == "/api/ops/self-maintenance/status"
        )
        if not authorization and (local_read or not monitor_read):
            if sensitive:
                return _platform_config_response(None, 401)
            return JSONResponse(
                {
                    "success": False,
                    "message": "管理端登录有效，但尚未连接远端运营服务；请检查市场账号绑定。",
                    "code": "upstream_auth_unavailable",
                },
                status_code=409 if require_admin_session else 401,
            )
        if sensitive:
            try:
                payload = await transport.request(
                    method,
                    path,
                    json_body=json_body,
                    authorization=authorization,
                    return_error_payload=True,
                    sensitive=True,
                    retries=1,
                )
            except self._errors.recoverable():
                return _platform_config_response(None, 502)
            return _platform_config_response(payload)
        # The generic 20-second read budget cuts off synchronous model work.
        # Leave time for the response to reach the desktop before its deadline.
        options: dict[str, Any] = {}
        if duty_command or duty_read:
            seconds = 180 if route == "/api/agent/butler/chat/analysis" else 870
            options["timeout"] = 10 if duty_read else seconds
        single_attempt = (
            duty_command
            or duty_read
            or autonomy_read
            or (
                method.upper() == "POST"
                and (path.startswith("/api/ops/self-maintenance/") or dashboard_market)
            )
        )
        if single_attempt:
            options["retries"] = 1
        payload = await transport.request(
            method,
            path,
            json_body=json_body,
            authorization=authorization,
            return_error_payload=True,
            **options,
        )
        if isinstance(payload, JSONResponse):
            if require_admin_session and payload.status_code == 401:
                return JSONResponse(
                    {
                        "success": False,
                        "code": "upstream_auth_unavailable",
                        "message": "远端运营服务认证失败，当前管理端登录仍然有效。",
                    },
                    status_code=502,
                )
            return payload
        if isinstance(payload, dict) and payload.get("__proxy_error__"):
            status_code = int(payload.get("status_code") or 502)
            if require_admin_session and status_code == 401:
                return JSONResponse(
                    {
                        "success": False,
                        "code": "upstream_auth_unavailable",
                        "message": "远端运营服务认证失败，当前管理端登录仍然有效。",
                    },
                    status_code=502,
                )
            raw_error = payload.get("payload")
            return JSONResponse(
                {
                    "success": False,
                    "message": transport.error_message(raw_error, status_code),
                    "data": raw_error,
                },
                status_code=status_code,
            )
        if local_level and method == "PUT":
            from app.application.desktop_consent import revoke_on_downgrade

            await asyncio.to_thread(revoke_on_downgrade, request, payload, platform=True)
        return payload

    async def _xcmax_market_proxy_impl(self, request: Request, subpath: str):
        """编制图 LLM / 员工执行等：经会话市场 token 转发至 MODstore ``/api/...``。"""
        if (
            any(part in {".", ".."} for part in subpath.split("/"))
            or any(char in subpath for char in "\\%?#")
            or "//" in subpath
        ):
            # Match authorization against exactly the path sent upstream. No
            # second decoding or dot-segment normalization may change the target.
            return _platform_config_response(None, 400)
        api_path = f"/api/{str(subpath or '').lstrip('/')}"
        if _platform_config_path(api_path):
            gate = require_live_market_admin_session(request)
            if gate is not None:
                return _platform_config_response(gate)
        method = request.method.upper()
        json_body: dict[str, Any] | None = None
        if method in {"POST", "PUT", "PATCH"}:
            json_body = await read_json_object(request, self._errors)
        if api_path.startswith("/api/ops/self-maintenance/"):
            if request.url.query:
                api_path += "?" + request.url.query
            return await self._maintenance(request, method, api_path, json_body=json_body)
        if method == "GET" and api_path in _AUTONOMY_READ_FILTERS:
            allowed = _AUTONOMY_READ_FILTERS[api_path]
            query = urlencode(
                [(k, v) for k, v in request.query_params.multi_items() if k in allowed]
            )
            if query:
                api_path += "?" + query
            try:
                async with asyncio.timeout(_AUTONOMY_READ_SECONDS):
                    return await self._proxy(request, method, api_path, json_body=None)
            except TimeoutError:
                return JSONResponse(
                    {"success": False, "message": "员工自治服务读取超时，请重试"},
                    status_code=504,
                )
        if method == "GET" and api_path == "/api/customer-service/custom-deliveries" and "limit" in request.query_params:
            api_path += "?" + urlencode({"limit": request.query_params["limit"]})
        elif request.url.query and (
            api_path == "/api/admin/catalog" or api_path in _DASHBOARD_MARKET_PATHS
        ):
            api_path += "?" + request.url.query
        payload = await self._proxy(request, method, api_path, json_body=json_body)
        match = re.fullmatch(r"/api/admin/duty-graph/handoffs/cron/([0-9]{1,19})", api_path)
        if method == "GET" and match and isinstance(payload, dict):
            from app.application.admin_control.cron_handoff import original_cron_order
            from app.fastapi_routes.domains.agent.cron_handoff import preview_authorized

            order = original_cron_order(payload, int(match[1]))
            can_accept = order is not None and await asyncio.to_thread(
                preview_authorized, request, order
            )
            return {**payload, "original_order": order, "can_accept": can_accept}
        return payload
