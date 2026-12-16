"""桌面进程拒绝管理端 API 路径前缀。"""

from __future__ import annotations

import hmac

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse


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
        if is_desktop_admin_api_path(request.url.path):
            return JSONResponse(forbidden_payload(), status_code=403)
        proof = request.headers.get("x-xcagi-local-admin")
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
        token = local_admin_request.set(True)
        try:
            return await call_next(request)
        finally:
            local_admin_request.reset(token)
