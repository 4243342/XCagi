"""Market token, tenant, and entitlement finalization for enterprise login."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any, NoReturn, cast

from fastapi import BackgroundTasks, HTTPException

from app.application.desktop_admin_gate import reject_admin_on_desktop
from app.application.tenant_rbac_app_service import TenantIdentityError
from app.domain.auth import AccountKind
from app.infrastructure.billing.saas_plans import PERSONAL_PLAN_ID
from app.utils.operational_errors import RECOVERABLE_ERRORS

_DELIVERY_ERRORS: tuple[type[Exception], ...] = RECOVERABLE_ERRORS + (HTTPException,)

logger = logging.getLogger(__name__)


def _login_flow_module():
    # Lazy facade lookup keeps established patch points on enterprise_login_flow.
    from app.application import enterprise_login_flow

    return enterprise_login_flow


async def finalize_enterprise_login(
    *,
    result: dict[str, Any],
    session_id: str | None,
    market_result: dict[str, Any] | None,
    account_kind: AccountKind,
    username: str,
    sku: str,
    skip_market_sync: bool = False,
    invitation_code: str = "",
    background_tasks: BackgroundTasks | None = None,
) -> dict[str, Any]:
    """Bind market tokens, account metadata, MOD entitlements, and tenant state."""
    from app.application.market_account import (
        fetch_market_membership_tier,
        save_session_market_token,
    )

    if not session_id:
        return result
    from app.db.bootstrap.guarded import enabled

    if enabled():
        return _existing_guarded_login(
            result, session_id, market_result, account_kind, username, invitation_code
        )
    from app.application.enterprise_solution_handoff import SOLUTION_INVITATION

    solution_code = SOLUTION_INVITATION.fullmatch(invitation_code) is not None
    flow = _login_flow_module()
    market_token = ""
    local_demo_market = False
    membership_sync: Callable[[], Awaitable[None]] | None = None
    try:
        if skip_market_sync or (market_result is None and sku == "enterprise"):
            market_result = market_result or {"success": False}

        market_token = str((market_result or {}).get("token") or "").strip()
        market_refresh = str((market_result or {}).get("refresh_token") or "").strip()
        from app.application.surface_audit_demo_account import (
            is_local_demo_market_token,
        )

        local_demo_market = bool(market_token and is_local_demo_market_token(market_token))
        if solution_code and (
            sku != "enterprise" or account_kind != "enterprise" or not flow._is_desktop_runtime()
        ):
            raise TenantIdentityError("请在桌面端使用已获授权的市场企业账号核销方案邀请码。")
        if market_result and market_result.get("success") and market_token:
            save_session_market_token(str(session_id), market_token, market_refresh or None)
            result["market_access_token"] = market_token
            if market_refresh:
                result["market_refresh_token"] = market_refresh

        if market_result and market_result.get("success"):
            user_blob = flow.extract_market_user_blob(market_result)
            market_user_id: int | None = None
            if user_blob.get("id") is not None:
                market_user_id = int(user_blob["id"])
            company_brand = flow.company_brand_from_user_blob(user_blob)
            tenant_id: int | None = None
            tenant_name = company_brand
            personal_plan = market_result.get("active_plan_id") == PERSONAL_PLAN_ID
            market_is_admin = bool(market_result.get("is_market_admin"))
            market_is_enterprise = bool(market_result.get("is_enterprise"))
            user_id = (result.get("user") or {}).get("id")
            if user_id is not None:
                from app.application.tenant_rbac_app_service import (
                    accept_verified_tenant_invitation,
                    bind_verified_market_identity,
                )

                verified_username = flow.resolve_market_username(market_result) or username
                if (
                    (not invitation_code or solution_code)
                    and market_token
                    and not local_demo_market
                ):
                    bind_verified_market_identity(
                        user_id=int(user_id),
                        market_user_id=market_user_id,
                        market_username=verified_username,
                        market_is_enterprise=market_is_enterprise,
                        market_is_admin=market_is_admin,
                    )
                if invitation_code and not solution_code:
                    if (
                        not market_token
                        or local_demo_market
                        or personal_plan
                        or not market_is_enterprise
                        or market_is_admin
                    ):
                        raise TenantIdentityError("邀请需要真实市场企业账号登录")
                    tenant_info = accept_verified_tenant_invitation(
                        user_id=int(user_id),
                        market_user_id=market_user_id,
                        market_username=verified_username,
                        code=invitation_code,
                        session_id=str(session_id),
                    )
                    result["user"]["role"] = tenant_info["role"]
                else:
                    tenant_info = flow.bind_tenant_for_login(
                        user_id=int(user_id),
                        company_brand=company_brand,
                        username=username,
                    )
                if market_token and not local_demo_market:
                    bind_verified_market_identity(
                        user_id=int(user_id),
                        market_user_id=market_user_id,
                        market_username=verified_username,
                        market_is_enterprise=market_is_enterprise,
                        market_is_admin=market_is_admin,
                    )
                if tenant_info.get("tenant_id") is not None:
                    tenant_id = int(tenant_info["tenant_id"])
                    result["tenant_id"] = tenant_id
                if tenant_info.get("tenant_name"):
                    tenant_name = str(tenant_info["tenant_name"])
                    result["tenant_name"] = tenant_name
                active_plan_id = str(market_result.get("active_plan_id") or "").strip()
                if active_plan_id:
                    from app.application.tenant_subscription_app_service import (
                        apply_paid_plan_for_user,
                    )

                    trial_sync = active_plan_id == "saas-trial-30"
                    verified_account_sync = (
                        bool(market_token)
                        and not local_demo_market
                        and market_is_enterprise
                        and not market_is_admin
                        and market_user_id is not None
                        and market_user_id > 0
                        and market_result.get("account_state") == "active"
                        and market_result.get("desktop_access") is True
                    )
                    applied = False
                    if verified_account_sync:
                        applied = apply_paid_plan_for_user(
                            user_id=int(user_id),
                            plan_id=active_plan_id,
                            sync_from_market=True,
                            active_plan_expires_at=market_result.get("active_plan_expires_at"),
                            verified_account_sync=verified_account_sync,
                        )
                    if trial_sync and not applied:
                        raise TenantIdentityError("体验授权的到期信息未同步，请重新登录后重试")
                    if verified_account_sync and not applied:
                        raise TenantIdentityError("市场账号授权未同步，请重新登录后重试")
                    if applied:
                        result["personal_plan"] = personal_plan
                        result["account_license_plan_id"] = active_plan_id
                        result["account_tier"] = (
                            "personal"
                            if personal_plan
                            else str(market_result.get("account_tier") or "normal")
                        )
            account_kind = flow._derive_and_heal_account_kind(
                user_id=user_id,
                market_is_admin=market_is_admin,
                market_is_enterprise=market_is_enterprise,
                fallback=account_kind,
            )
            flow.persist_session_account_meta(
                str(session_id),
                account_kind=account_kind,
                company_brand=company_brand,
                market_user_id=market_user_id,
                market_is_admin=market_is_admin,
                market_is_enterprise=market_is_enterprise,
                tenant_id=tenant_id,
            )
            result["account_kind"] = account_kind
            result["company_brand"] = company_brand
            result["market_is_admin"] = market_is_admin
            result["market_is_enterprise"] = market_is_enterprise
            if market_token and not local_demo_market:
                from app.application.session_account_meta import (
                    persist_session_membership_tier,
                )

                async def sync_membership() -> None:
                    try:
                        membership_tier = await fetch_market_membership_tier(market_token)
                        if membership_tier:
                            persist_session_membership_tier(str(session_id), membership_tier)
                            result["market_membership_tier"] = membership_tier
                    except _DELIVERY_ERRORS:
                        logger.warning("Membership sync deferred until next authenticated retry")

                if background_tasks is None:
                    await sync_membership()
                else:
                    membership_sync = sync_membership
        elif skip_market_sync:
            user_id = (result.get("user") or {}).get("id")
            if user_id is not None:
                from app.db.models.tenant import Tenant
                from app.db.models.user import User
                from app.db.session import get_host_db

                # A local account has no market profile to restore its name.
                # Preserve its existing workspace instead of renaming it to
                # the login username whenever a new session is created.
                local_company_brand = str(result.get("company_brand") or "").strip()
                with get_host_db() as db:
                    local_user = db.query(User).filter(User.id == int(user_id)).first()
                    tenant = (
                        db.query(Tenant).filter(Tenant.id == local_user.tenant_id).first()
                        if local_user and local_user.tenant_id
                        else None
                    )
                    if tenant and str(tenant.name or "").strip():
                        local_company_brand = str(tenant.name).strip()
                local_company_brand = local_company_brand or username
                tenant_info = flow.bind_tenant_for_login(
                    user_id=int(user_id),
                    company_brand=local_company_brand,
                    username=username,
                )
                if tenant_info.get("tenant_id") is not None:
                    result["tenant_id"] = tenant_info["tenant_id"]
                if tenant_info.get("tenant_name"):
                    result["tenant_name"] = tenant_info["tenant_name"]
                flow.persist_session_account_meta(
                    str(session_id),
                    account_kind=account_kind,
                    company_brand=local_company_brand,
                    tenant_id=(
                        int(tenant_info["tenant_id"]) if tenant_info.get("tenant_id") else None
                    ),
                )
                result["company_brand"] = local_company_brand
            result["account_kind"] = account_kind

        if (
            sku == "enterprise"
            and market_result
            and market_result.get("success")
            and market_token
            and not local_demo_market
        ):
            from app.enterprise.mod_entitlements import (
                get_cached_entitled_client_mod_ids,
                persist_entitlements_to_session_row,
                refresh_session_entitlements_from_market,
                reload_enterprise_mods_after_login,
            )

            market_user_id = None
            raw_login = market_result.get("raw")
            if isinstance(raw_login, dict):
                raw_user = raw_login.get("user")
                if isinstance(raw_user, dict) and raw_user.get("id") is not None:
                    market_user_id = int(raw_user["id"])
            client_ids = await refresh_session_entitlements_from_market(
                market_token=market_token,
                market_user_id=market_user_id,
                market_username=username,
                session_id=str(session_id),
            )
            persist_entitlements_to_session_row(str(session_id), client_ids)
            await reload_enterprise_mods_after_login()
            cached = get_cached_entitled_client_mod_ids()
            if cached is not None:
                result["entitled_mod_ids"] = sorted(cached)

        if market_result:
            result["market_account"] = {
                "success": bool(market_result.get("success")),
                "market_base_url": market_result.get("market_base_url"),
                "message": market_result.get("message", ""),
                "is_enterprise": bool(market_result.get("is_enterprise")),
                "is_market_admin": bool(market_result.get("is_market_admin")),
            }
    except TenantIdentityError as exc:
        flow.delete_session_quiet(str(session_id))
        return {
            "success": False,
            "message": str(exc),
            "error": {"code": "TENANT_IDENTITY_REJECTED", "message": str(exc)},
        }
    except RECOVERABLE_ERRORS as exc:
        result["market_account"] = {
            "success": False,
            "message": f"市场账号自动同步失败：{exc}",
        }

    if session_id and "entitled_mod_ids" not in result:
        try:
            from app.enterprise.account_mod_binding import (
                augment_entitled_client_mod_ids_for_username,
            )
            from app.enterprise.mod_entitlements import (
                enterprise_mod_filter_active,
                get_cached_entitled_client_mod_ids,
                persist_entitlements_to_session_row,
                reload_enterprise_mods_after_login,
                set_session_entitlements,
            )

            fallback = augment_entitled_client_mod_ids_for_username(username, set())
            if fallback:
                set_session_entitlements(
                    market_user_id=None,
                    market_username=username,
                    entitled_client_mod_ids=fallback,
                )
                persist_entitlements_to_session_row(str(session_id), fallback)
                if enterprise_mod_filter_active():
                    await reload_enterprise_mods_after_login()
                cached = get_cached_entitled_client_mod_ids()
                if cached:
                    result["entitled_mod_ids"] = sorted(cached)
        except RECOVERABLE_ERRORS:
            logger.exception("account_mod_binding fallback on login failed")

    denied = reject_admin_on_desktop(
        session_id=str(session_id) if session_id else None,
        account_kind=str(result.get("account_kind") or account_kind or ""),
    )
    if denied is not None:
        return cast(dict[str, Any], denied)
    if solution_code:
        from app.application.enterprise_solution_handoff import enterprise_solution_plans

        try:
            if (
                (result.get("market_account") or {}).get("success") is not True
                or not result.get("account_license_plan_id")
                or result.get("personal_plan")
                or (result.get("user") or {}).get("id") is None
            ):
                raise TenantIdentityError("企业账号同步尚未完成，请重新登录后核销。")
            plans = await enterprise_solution_plans(
                result["user"]["id"], str(session_id), invitation=invitation_code
            )
            result["enterprise_solution_work_order"] = plans[0]["work_order_no"]
            if plans[0].get("manifest"):
                result["enterprise_solution_digest"] = plans[0]["approval_digest"]
                if sku == "enterprise" and market_token and not local_demo_market:
                    # Redemption can change the approved account scope after initial sign-in.
                    granted = await refresh_session_entitlements_from_market(
                        market_token=market_token, market_user_id=market_user_id,
                        market_username=username, session_id=str(session_id),
                    )
                    persist_entitlements_to_session_row(str(session_id), granted)
                    result["entitled_mod_ids"] = sorted(granted)
        except _DELIVERY_ERRORS as exc:
            flow.delete_session_quiet(str(session_id))
            message = (
                str(exc)
                if isinstance(exc, TenantIdentityError)
                else "暂时无法核验小C工作区，请重试。"
            )
            return {
                "success": False,
                "message": message,
                "error": {"code": "SOLUTION_HANDOFF_FAILED", "message": message},
            }
    if background_tasks is not None and membership_sync is not None:
        background_tasks.add_task(membership_sync)
    if (
        market_result
        and market_result.get("success")
        and market_token
        and not local_demo_market
        and flow._is_desktop_runtime()
    ):
        from app.application.desktop_delivery_receipt import (
            report_desktop_login_delivery_receipt,
        )

        async def sync_delivery_receipts() -> None:
            try:
                result["delivery_receipt"] = await report_desktop_login_delivery_receipt(market_token)
            except _DELIVERY_ERRORS:
                logger.warning("Desktop installation receipt deferred until the next authenticated retry")
                result["delivery_receipt"] = {"reported": False, "reason": "delivery_receipt_deferred"}
            try:
                from app.application.mod_delivery_receipt_outbox import (
                    retry_delivery_receipts_for_session,
                )

                result["mod_delivery_receipts"] = await retry_delivery_receipts_for_session(
                    str(session_id),
                    market_token,
                )
            except _DELIVERY_ERRORS:
                logger.warning("Mod delivery receipts deferred until the next authenticated retry")

        if background_tasks is None:
            await sync_delivery_receipts()
        else:
            background_tasks.add_task(sync_delivery_receipts)
    return result


def _existing_guarded_login(
    result: dict[str, Any],
    session_id: str,
    market_result: dict[str, Any] | None,
    account_kind: AccountKind,
    username: str,
    invitation: str,
) -> dict[str, Any]:
    """Read an already-bound identity; market login is not an enrollment protocol."""
    from app.application.session_account_meta import enrich_session_meta_with_tenant
    from app.db.bootstrap.guarded import validate_auth_schema
    from app.db.models import User, UserSession
    from app.db.session import get_host_db
    from app.utils.time import utc_now_naive

    def refuse() -> NoReturn:
        raise HTTPException(409, "Guarded login requires an existing unchanged identity")

    if invitation or not result.get("success"):
        refuse()
    with get_host_db() as db:
        validate_auth_schema(db.connection())
        row = db.query(UserSession).filter(UserSession.session_id == session_id).first()
        user = db.get(User, row.user_id) if row else None
        if (
            row is None
            or row.expires_at <= utc_now_naive()
            or user is None
            or not user.is_active
            or user.username != username
            or (result.get("user") or {}).get("id") != user.id
        ):
            refuse()
        meta = enrich_session_meta_with_tenant(session_id, user)
        if account_kind != meta.get("account_kind") or user.market_user_id != meta.get(
            "market_user_id"
        ):
            refuse()
        if market_result and market_result.get("success"):
            flow = _login_flow_module()
            blob = flow.extract_market_user_blob(market_result)
            if (
                blob.get("id") != meta.get("market_user_id")
                or flow.resolve_market_username(market_result) != user.username
                or bool(market_result.get("is_market_admin")) != meta.get("market_is_admin")
                or bool(market_result.get("is_enterprise")) != meta.get("market_is_enterprise")
            ):
                refuse()
        # No token, tenant, subscription, role, session metadata or entitlement
        # writes, no refresh/reload callbacks, and no invitation acceptance.
        return {**result, **meta}
