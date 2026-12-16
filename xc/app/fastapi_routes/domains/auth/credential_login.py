"""Password and phone-code entry points into the verified market-first flow."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from logging import Logger

from fastapi import BackgroundTasks, Request
from fastapi.responses import JSONResponse

from app.domain.app_pure.market_auth_payloads import sms_auth_unavailable
from app.domain.auth import AccountKind
from app.domain.auth.ports import (
    AttachCookie,
    ErrorTypes,
    JitCreate,
    JsonObject,
    LoginBackend,
    MarketFirstLogin,
    MarketPasswordLogin,
    OfflineLogin,
    RouteResult,
)
from app.http.error_codes import (
    INVALID_INPUT,
    error_envelope,
)


@dataclass(frozen=True)
class CredentialLogin:
    backend: Callable[[], LoginBackend]
    product_sku: Callable[[], str | None]
    normalize_kind: Callable[[object, str], AccountKind]
    run_login: MarketFirstLogin
    run_offline: OfflineLogin
    login_market: MarketPasswordLogin
    jit_create: JitCreate
    market_email: Callable[[object], str]
    issue_tokens: Callable[[int, str, str, str], JsonObject]
    attach_cookie: AttachCookie
    clock: Callable[[], float]
    observe_login: Callable[[str, float], None]
    infra_errors: ErrorTypes
    logger: Logger

    async def password(
        self, request: Request, body: JsonObject, background_tasks: BackgroundTasks | None
    ) -> RouteResult:
        login_start = self.clock()
        username = (body.get("username") or "").strip()
        password = body.get("password", "")
        if not username or not password:
            self.observe_login("password", self.clock() - login_start)
            return JSONResponse(
                error_envelope(INVALID_INPUT, "用户名和密码不能为空"), status_code=200
            )
        auth_app_service = self.backend()
        sku = self.product_sku() or "personal"
        account_kind = self.normalize_kind(
            body.get("account_kind"), "enterprise" if sku == "enterprise" else "personal"
        )
        result, err = await self.run_login(
            username=username,
            password=password,
            account_kind=account_kind,
            market_result=None,
            auth_app_service=auth_app_service,
            sku=sku,
            jit_create_fn=self.jit_create,
            market_user_email_from_raw=self.market_email,
            login_market_fn=self.login_market,
            background_tasks=background_tasks,
            totp_code=str(body.get("totp_code") or "").strip() or None,
            invitation_code=str(body.get("invitation_code") or "").strip(),
        )
        if err:
            self.observe_login("password", self.clock() - login_start)
            return err
        self._issue_web_tokens(result)
        resp = self.attach_cookie(JSONResponse(result or {}), (result or {}).get("session_id"), request)
        self.observe_login("password", self.clock() - login_start)
        return resp

    async def offline(
        self, request: Request, body: JsonObject, background_tasks: BackgroundTasks | None
    ) -> RouteResult:
        """桌面离线登录：只校验本机账号密码。"""
        login_start = self.clock()
        username = (body.get("username") or "").strip()
        password = body.get("password", "")
        if not username or not password:
            self.observe_login("offline", self.clock() - login_start)
            return JSONResponse(
                error_envelope(INVALID_INPUT, "用户名和密码不能为空"), status_code=200
            )
        result, err = await self.run_offline(
            username=username,
            password=password,
            auth_app_service=self.backend(),
            sku=self.product_sku() or "enterprise",
            background_tasks=background_tasks,
        )
        if err:
            self.observe_login("offline", self.clock() - login_start)
            return err
        self._issue_web_tokens(result)
        resp = self.attach_cookie(JSONResponse(result or {}), (result or {}).get("session_id"), request)
        self.observe_login("offline", self.clock() - login_start)
        return resp

    def _issue_web_tokens(self, result: JsonObject | None) -> None:
        if not (result and result.get("success")):
            return
        user = result.get("user") or {}
        if user.get("id") is None:
            return
        try:
            result["web_tokens"] = self.issue_tokens(
                int(user["id"]),
                str(user.get("username") or ""),
                str(result.get("account_kind") or "enterprise"),
                str(result.get("session_id") or ""),
            )
        except self.infra_errors():
            self.logger.exception("issue web tokens failed")

    async def phone_code(
        self, request: Request, body: JsonObject, background_tasks: BackgroundTasks | None
    ) -> RouteResult:
        login_start = self.clock()
        phone = str(body.get("phone") or "").strip()
        code = str(body.get("code") or "").strip()
        if not phone or not code:
            self.observe_login("phone_code", self.clock() - login_start)
            return JSONResponse(
                error_envelope(INVALID_INPUT, "手机号和验证码不能为空"), status_code=400
            )
        self.observe_login("phone_code", self.clock() - login_start)
        return JSONResponse(sms_auth_unavailable(), status_code=501)
