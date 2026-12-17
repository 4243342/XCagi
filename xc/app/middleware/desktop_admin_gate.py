"""仅允许签名的本机管理视图访问交付中心的四项查询。"""

from __future__ import annotations

import hmac

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse

_DELIVERY_READS = {
    "/api/xcmax/admin/market/users": "/api/admin/users",
    "/api/xcmax/admin/customer-deliveries/standard": "/api/admin/customer-deliveries/standard",
    "/api/xcmax/admin/customer-deliveries/trial": "/api/admin/customer-deliveries/trial",
    "/api/xcmax/market-proxy/customer-service/custom-deliveries": "/api/customer-service/custom-deliveries",
}


class DesktopAdminForbiddenMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        from app.application.desktop_admin_gate import (
            forbidden_payload,
            is_desktop_admin_api_path,
            is_desktop_runtime,
            local_admin_request,
        )

        if not is_desktop_runtime():
            return await call_next(request)
        proof = request.headers.get("x-xcagi-local-admin")
        target = _DELIVERY_READS.get(request.url.path) if request.method == "GET" else None
        if target == "/api/admin/users" and request.query_params.getlist("is_enterprise") != ["true"]:
            target = None
        if is_desktop_admin_api_path(request.url.path) and not (proof and target):
            return JSONResponse(forbidden_payload(), status_code=403)
        if not proof:
            return await call_next(request)
        from app.application.desktop_consent import _host_key

        key = _host_key()
        payload = b"xcagi-admin-v1:" + request.method.encode() + b":" + request.scope.get("raw_path", b"")
        if (
            len(key) != 64
            or not request.client
            or request.client.host != "127.0.0.1"
            or request.url.hostname != "127.0.0.1"
            or not hmac.compare_digest(hmac.digest(key, payload, "sha256").hex().encode(), proof.encode())
        ):
            return JSONResponse(forbidden_payload(), status_code=403)
        request.state.local_delivery_target = target
        token = local_admin_request.set(True)
        try:
            return await call_next(request)
        finally:
            local_admin_request.reset(token)
