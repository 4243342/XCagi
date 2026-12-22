"""企业版登录后置：市场 token 绑定、会话元数据、Mod 权益、租户绑定。"""

from __future__ import annotations

import logging
import secrets
from typing import Any

from fastapi import BackgroundTasks
from fastapi.responses import JSONResponse

from app.application.desktop_admin_gate import (
    DESKTOP_ADMIN_FORBIDDEN_CODE,
    delete_session_quiet,
    forbidden_payload,
    is_admin_account_kind,
    local_admin_request,
)
from app.application.desktop_admin_gate import (
    is_desktop_runtime as _is_desktop_runtime,
)
from app.application.enterprise_login_finalize import finalize_enterprise_login
from app.application.session_account_meta import (
    company_brand_from_user_blob as company_brand_from_user_blob,
)
from app.application.session_account_meta import (
    extract_market_user_blob,
    persist_session_account_meta,
    validate_account_kind_for_market,
)
from app.domain.auth import AccountKind
from app.utils.operational_errors import RECOVERABLE_ERRORS

logger = logging.getLogger(__name__)


def _login_client_http_status(upstream_status: int) -> int:
    """凭证/业务拒绝用 200，避免前端 fetch 在控制台刷 401/403；仅 5xx 保留 HTTP 错误态。"""
    try:
        code = int(upstream_status)
    except (TypeError, ValueError):
        code = 502
    if code >= 500:
        return code
    return 200


def market_auth_error_response(market_result: dict[str, Any]) -> JSONResponse:
    try:
        status_code = int(market_result.get("status_code") or 0)
    except (TypeError, ValueError):
        status_code = 0
    if status_code < 400:
        status_code = 502
    message = str(market_result.get("message") or "修茈市场账号验证失败").strip()
    error_code = "MARKET_AUTH_UNAVAILABLE" if status_code >= 500 else "MARKET_AUTH_FAILED"
    return JSONResponse(
        {
            "success": False,
            "message": message,
            "error": {"code": error_code, "message": message},
            "market_account": {
                "success": False,
                "market_base_url": market_result.get("market_base_url"),
                "message": message,
            },
        },
        status_code=_login_client_http_status(status_code),
    )


def resolve_market_username(market_result: dict[str, Any]) -> str:
    blob = extract_market_user_blob(market_result)
    for key in ("username", "phone", "email"):
        val = str(blob.get(key) or "").strip()
        if val:
            return val
    raw = market_result.get("raw")
    if isinstance(raw, dict):
        for key in ("username", "phone"):
            val = str(raw.get(key) or "").strip()
            if val:
                return val
    return ""


def _refresh_owner_password(username, password, market, auth):
    """Refresh the offline verifier only on direct market password authentication."""
    from app.application.surface_audit_demo_account import is_local_demo_market_token
    from app.application.tenant_rbac_policy import owner_permission_for_user
    from app.db.bootstrap.guarded import enabled
    from app.db.models.user import User
    from app.db.session import get_db
    from app.domain.app_pure.account_security import is_locked
    from app.utils.security.password_hash import check_password_hash, generate_password_hash

    token = str(market.get("token") or "").strip()
    remote_id = extract_market_user_blob(market).get("id")
    if (
        enabled() or not token or is_local_demo_market_token(token)
        or market.get("success") is not True or market.get("is_enterprise") is not True
        or market.get("is_market_admin") or type(remote_id) is not int or remote_id <= 0
        or resolve_market_username(market) != username
    ):
        return
    with get_db() as db:
        user = db.query(User).filter_by(
            username=username, market_user_id=remote_id, role="user", tier="enterprise",
            is_active=True, mfa_enabled=False,
        ).with_for_update().one_or_none()
        if (not user or is_locked(user) or not owner_permission_for_user(user)
                or check_password_hash(user.password, password)):
            return
        uid = user.id
        user.password = generate_password_hash(password)
        db.commit()
    auth.session_manager.delete_user_sessions(uid)


async def ensure_local_user_after_market(
    *,
    username: str,
    password: str | None,
    market_result: dict[str, Any],
    auth_app_service: Any,
    jit_create_fn: Any,
    market_user_email_from_raw: Any,
) -> tuple[dict[str, Any] | None, JSONResponse | None]:
    """市场已通过：确保本地用户存在并创建 session。"""
    if password:
        # 市场已验证身份，本地仅二次确认密码：不在此处强制本地 MFA（市场是认证权威）
        result = auth_app_service.login(username, password, enforce_mfa=False)
        if result.get("success"):
            return result, None

    from app.db.models.user import User
    from app.db.session import get_db

    try:
        from app.db.init_db import ensure_runtime_auth_bootstrap

        ensure_runtime_auth_bootstrap(swallow_errors=True)
        with get_db() as db:
            exists = db.query(User).filter(User.username == username).first()
    except RECOVERABLE_ERRORS:
        logger.exception("enterprise login user lookup failed")
        return None, JSONResponse(
            {
                "success": False,
                "error": {
                    "code": "DATABASE_ERROR",
                    "message": "本地用户库暂不可用",
                },
            },
            status_code=503,
        )

    if exists and password:
        return None, JSONResponse(
            {
                "success": False,
                "error": {
                    "code": "LOCAL_AUTH_MISMATCH",
                    "message": (
                        "本地账号密码与修茈市场账号不一致。"
                        "请使用与市场相同的密码，或联系管理员重置本地用户密码。"
                    ),
                },
            },
            status_code=_login_client_http_status(401),
        )

    if not exists:
        from app.db.bootstrap.guarded import enabled

        if enabled():
            return None, JSONResponse(
                {"success": False, "message": "Guarded login requires an existing account"},
                status_code=409,
            )
        email = market_user_email_from_raw(market_result.get("raw"))
        blob = extract_market_user_blob(market_result)
        if not email and blob.get("email"):
            email = str(blob.get("email") or "").strip()
        pwd = password or secrets.token_urlsafe(24)
        if not jit_create_fn(username, pwd, email):
            return None, JSONResponse(
                {
                    "success": False,
                    "error": {
                        "code": "LOCAL_USER_CREATE_FAILED",
                        "message": "无法为本机创建与企业账号绑定的本地用户",
                    },
                },
                status_code=500,
            )

    if password:
        result = auth_app_service.login(username, password, enforce_mfa=False)
    else:
        result = auth_app_service.create_session_for_username(username)
    if not result.get("success"):
        return None, JSONResponse(result, status_code=_login_client_http_status(401))
    return result, None


def bind_tenant_for_login(
    *,
    user_id: int,
    company_brand: str,
    username: str,
) -> dict[str, Any]:
    """登录后绑定/创建租户，返回 tenant_id / tenant_name。"""
    from app.db.bootstrap.guarded import enabled

    if enabled():
        from app.db.models import Tenant, User
        from app.db.session import get_host_db

        with get_host_db() as db:
            user = db.get(User, user_id)
            tenant = db.get(Tenant, user.tenant_id) if user and user.tenant_id else None
            if user is None or not user.is_active or tenant is None or not tenant.is_active:
                raise RuntimeError("guarded login requires existing tenant binding")
            return {"tenant_id": tenant.id, "tenant_name": tenant.name}
    out: dict[str, Any] = {"tenant_id": None, "tenant_name": ""}
    try:
        from app.application.tenant_subscription_app_service import (
            provision_trial_for_user,
            sync_tenant_display_name,
        )

        tid = provision_trial_for_user(
            user_id=user_id,
            username=username,
            display_name=company_brand or username,
        )
        if tid:
            out["tenant_id"] = int(tid)
        name = sync_tenant_display_name(user_id=int(user_id), company_brand=company_brand)
        if name:
            out["tenant_name"] = name
        elif company_brand:
            out["tenant_name"] = company_brand
    except RECOVERABLE_ERRORS:
        logger.exception("bind_tenant_for_login failed user_id=%s", user_id)
    return out


def _derive_and_heal_account_kind(
    *,
    user_id: Any,
    market_is_admin: bool,
    market_is_enterprise: bool,
    fallback: AccountKind,
) -> AccountKind:
    """从本地 User.tier 派生 account_kind；市场身份可向上提升并回写 User.tier（不下调）。"""
    from app.application.session_account_meta import derive_account_kind_from_user

    if user_id is None:
        return derive_account_kind_from_user(
            tier=fallback,
            market_is_admin=market_is_admin,
            market_is_enterprise=market_is_enterprise,
        )
    try:
        from app.db.models.user import User
        from app.db.session import get_db

        with get_db() as db:
            user = db.get(User, int(user_id))
            tier = str(getattr(user, "tier", "") or "").strip() if user else ""
            kind = derive_account_kind_from_user(
                tier=tier,
                market_is_admin=market_is_admin,
                market_is_enterprise=market_is_enterprise,
            )
            if user is not None and kind in ("admin", "enterprise") and tier in ("", "personal"):
                user.tier = kind
                db.commit()
            return kind
    except RECOVERABLE_ERRORS:
        logger.exception("_derive_and_heal_account_kind failed user_id=%s", user_id)
        return derive_account_kind_from_user(
            tier=fallback,
            market_is_admin=market_is_admin,
            market_is_enterprise=market_is_enterprise,
        )


async def run_offline_login(
    *,
    username: str,
    password: str,
    auth_app_service: Any,
    sku: str,
    background_tasks: BackgroundTasks | None = None,
) -> tuple[dict[str, Any] | None, JSONResponse | None]:
    """桌面离线登录：已有成功登录证据后重新验密码，不请求市场或 MFA。"""
    if not _is_desktop_runtime():
        message = "离线登录仅在桌面端可用"
        return None, JSONResponse(
            {
                "success": False,
                "message": message,
                "error": {"code": "OFFLINE_LOGIN_UNAVAILABLE", "message": message},
            },
            status_code=403,
        )
    result = auth_app_service.login(username, password, enforce_mfa=False, offline=True)
    if (result.get("error") or {}).get(
        "code"
    ) == DESKTOP_ADMIN_FORBIDDEN_CODE or is_admin_account_kind(
        (result.get("user") or {}).get("role")
    ):
        delete_session_quiet(result.get("session_id"))
        return None, JSONResponse(forbidden_payload(), status_code=_login_client_http_status(403))
    if not result.get("success"):
        message = "账号或密码不正确，或该账号尚未在本机登录过"
        return None, JSONResponse(
            {
                "success": False,
                "message": message,
                "error": {"code": "OFFLINE_AUTH_FAILED", "message": message},
            },
            status_code=_login_client_http_status(401),
        )
    session_id = result.get("session_id")
    result = await finalize_enterprise_login(
        result=result,
        session_id=str(session_id) if session_id else None,
        market_result=None,
        account_kind="enterprise" if sku == "enterprise" else "personal",
        username=username,
        sku=sku,
        skip_market_sync=True,
        background_tasks=background_tasks,
    )
    return result, None


async def run_market_first_login(
    *,
    username: str,
    password: str | None,
    account_kind: AccountKind,
    market_result: dict[str, Any] | None,
    auth_app_service: Any,
    sku: str,
    jit_create_fn: Any,
    market_user_email_from_raw: Any,
    login_market_fn: Any | None = None,
    totp_code: str | None = None,
    invitation_code: str = "",
    background_tasks: BackgroundTasks | None = None,
) -> tuple[dict[str, Any] | None, JSONResponse | None]:
    """企业 SKU：市场先行，再本地 session + finalize。"""
    desktop_admin = is_admin_account_kind(account_kind) and _is_desktop_runtime()
    if desktop_admin and (
        not local_admin_request.get() or sku != "enterprise" or not password
        or market_result is not None or not login_market_fn or invitation_code
    ):
        return forbidden_payload(), None

    login_username = username
    if sku == "enterprise":
        if market_result is None and login_market_fn and password:
            logger.info("enterprise market-first login started")
            market_result = await login_market_fn(username, password)
            if account_kind == "enterprise" and market_result:
                _refresh_owner_password(username, password, market_result, auth_app_service)
            logger.info("enterprise market-first login completed")
        if not (market_result or {}).get("success"):
            if account_kind == "admin" and password and not desktop_admin:
                # 市场不可达的本地管理员应急登录：不阻断于本地 MFA
                local_admin = auth_app_service.login(username, password, enforce_mfa=False)
                user_role = str((local_admin.get("user") or {}).get("role") or "")
                if local_admin.get("success") and user_role == "admin":
                    session_id = local_admin.get("session_id")
                    if session_id:
                        # 复用 finalize 补充租户绑定 + 本地 mod 权益 fallback
                        local_admin = await finalize_enterprise_login(
                            result=local_admin,
                            session_id=str(session_id),
                            market_result=market_result,
                            account_kind=account_kind,
                            username=login_username,
                            sku=sku,
                            skip_market_sync=True,
                            background_tasks=background_tasks,
                        )
                        # finalize skip_market_sync 分支不写 market_is_admin/market_is_enterprise，此处补充
                        # enterprise SKU 管理员默认拥有企业版权益（市场不可达时）
                        persist_session_account_meta(
                            str(session_id),
                            account_kind="admin",
                            company_brand=str(local_admin.get("company_brand") or ""),
                            market_user_id=None,
                            market_is_admin=True,
                            market_is_enterprise=True,
                            tenant_id=(
                                int(local_admin["tenant_id"])
                                if local_admin.get("tenant_id")
                                else None
                            ),
                        )
                    local_admin["account_kind"] = "admin"
                    local_admin["market_is_admin"] = True
                    local_admin["market_is_enterprise"] = True
                    local_admin["market_account"] = {
                        "success": False,
                        "market_base_url": (market_result or {}).get("market_base_url"),
                        "message": str(
                            (market_result or {}).get("message")
                            or "市场不可达，已使用本地管理员会话"
                        ),
                    }
                    return local_admin, None
            return None, market_auth_error_response(market_result or {})
        if desktop_admin:
            from app.application.surface_audit_demo_account import is_local_demo_market_token

            token = str(market_result.get("token") or "").strip()
            if (
                market_result.get("is_market_admin") is not True
                or not token or is_local_demo_market_token(token)
                or not extract_market_user_blob(market_result).get("id")
            ):
                return forbidden_payload(), None
        kind_err = validate_account_kind_for_market(
            account_kind,
            is_enterprise=bool((market_result or {}).get("is_enterprise")),
            is_market_admin=bool((market_result or {}).get("is_market_admin")),
        )
        if kind_err:
            logger.warning(
                "enterprise market-first account kind rejected username=%s account_kind=%s is_enterprise=%s is_market_admin=%s message=%s",
                username,
                account_kind,
                bool((market_result or {}).get("is_enterprise")),
                bool((market_result or {}).get("is_market_admin")),
                kind_err,
            )
            return None, JSONResponse(
                {
                    "success": False,
                    "message": kind_err,
                    "error": {
                        "code": "ACCOUNT_KIND_MISMATCH",
                        "message": kind_err,
                    },
                    "market_account": {
                        "success": True,
                        "market_base_url": (market_result or {}).get("market_base_url"),
                        "is_enterprise": bool((market_result or {}).get("is_enterprise")),
                        "is_market_admin": bool((market_result or {}).get("is_market_admin")),
                    },
                },
                status_code=_login_client_http_status(403),
            )
        login_username = resolve_market_username(market_result or {}) or username
        if not login_username:
            return None, JSONResponse(
                {
                    "success": False,
                    "error": {"code": "INVALID_INPUT", "message": "市场未返回可用用户名"},
                },
                status_code=502,
            )
        result, err = await ensure_local_user_after_market(
            username=login_username,
            password=password,
            market_result=market_result or {},
            auth_app_service=auth_app_service,
            jit_create_fn=jit_create_fn,
            market_user_email_from_raw=market_user_email_from_raw,
        )
        if err:
            return None, err
    else:
        if not password:
            return None, JSONResponse(
                {"success": False, "error": {"code": "INVALID_INPUT", "message": "密码不能为空"}},
                status_code=_login_client_http_status(400),
            )
        # 通用 SKU 本地直登：强制 MFA（用户开启时），透传 TOTP
        result = auth_app_service.login(username, password, totp_code=totp_code)
        if not result.get("success"):
            return None, JSONResponse(result, status_code=_login_client_http_status(401))
        if market_result is None and login_market_fn:
            market_result = await login_market_fn(username, password)

    session_id = result.get("session_id") if result else None
    if result:
        result = await finalize_enterprise_login(
            result=result,
            session_id=str(session_id) if session_id else None,
            market_result=market_result,
            account_kind=account_kind,
            username=login_username,
            sku=sku,
            invitation_code=invitation_code,
            background_tasks=background_tasks,
        )
    return result, None


async def finalize_auth_after_oidc(
    *,
    auth_result: dict[str, Any],
    oidc_profile: dict[str, Any],
    oidc_access_token: str = "",
    account_kind: AccountKind,
    sku: str,
    background_tasks: BackgroundTasks | None = None,
) -> dict[str, Any]:
    """OIDC 本地会话创建后，自动桥接 MODstore JWT 并走统一 finalize。"""
    from app.application.market_account import login_market_for_oidc_profile

    username = str((auth_result.get("user") or {}).get("username") or "")
    session_id = auth_result.get("session_id")
    market_result = await login_market_for_oidc_profile(
        oidc_profile,
        oidc_access_token=oidc_access_token,
    )
    if sku == "enterprise" and market_result.get("success"):
        kind_err = validate_account_kind_for_market(
            account_kind,
            is_enterprise=bool(market_result.get("is_enterprise")),
            is_market_admin=bool(market_result.get("is_market_admin")),
        )
        if kind_err:
            market_result = {
                "success": False,
                "message": kind_err,
                "market_base_url": market_result.get("market_base_url"),
            }
    return await finalize_enterprise_login(
        result=auth_result,
        session_id=str(session_id) if session_id else None,
        market_result=market_result,
        account_kind=account_kind,
        username=username,
        sku=sku,
        skip_market_sync=not bool(market_result.get("success")),
        background_tasks=background_tasks,
    )
