"""仅允许签名的本机管理视图访问已授权的管理页查询。"""

from __future__ import annotations

import asyncio
import hmac

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse


class DesktopAdminForbiddenMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        from app.application.desktop_admin_gate import (
            console_read,
            forbidden_payload,
            is_desktop_admin_api_path,
            is_desktop_runtime,
            local_admin_request,
            verified_local_admin,
        )

        if not is_desktop_runtime():
            return await call_next(request)
        proof = request.headers.get("x-xcagi-local-admin")
        read = bool(proof) and console_read(request)
        if is_desktop_admin_api_path(request.url.path) and not read:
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
        token = local_admin_request.set(True)
        try:
            if read:
                from app.infrastructure.auth.dependencies import session_id_from_request

                if not await asyncio.to_thread(verified_local_admin, session_id_from_request(request)):
                    return JSONResponse(
                        {"success": False, "message": "需要有效的管理员本人会话，请退出代管或重新登录。"},
                        status_code=403,
                    )
                request.state.verified_console_path = request.url.path
            return await call_next(request)
        finally:
            local_admin_request.reset(token)
