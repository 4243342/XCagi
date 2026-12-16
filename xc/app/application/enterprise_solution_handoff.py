"""Recover an approved market work order for its original desktop XiaoC identity."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlencode

from fastapi import HTTPException

from app.application.surface_audit_demo_account import is_local_demo_market_token
from app.application.tenant_rbac_app_service import TenantIdentityError
from app.application.tenant_workspace_prefs import workspace_life_identity
from app.db.models import Tenant, UserSession
from app.db.session import get_host_db
from app.infrastructure.session.session_manager import session_has_expired
from app.utils.operational_errors import RECOVERABLE_ERRORS

SOLUTION_INVITATION = re.compile(r"MXE1-[A-Za-z0-9_-]{43}")
_SCOPE_ERROR = "请使用已获授权的企业主账号和对应的小C工作区。"
_RECOVERY = "未能确认企业方案核销结果。可先不填邀请码登录，在小C中查看企业方案。"


@dataclass(frozen=True)
class _Scope:
    market_user_id: int
    life_id: str
    owner: str
    token: str = field(repr=False)


def _scope(user_id: int, session_id: str) -> _Scope:
    with get_host_db() as db:
        row = db.query(UserSession).filter_by(session_id=session_id, user_id=user_id).one_or_none()
        if not row or session_has_expired(db, row):
            raise TenantIdentityError(_SCOPE_ERROR)
        user = row.user
        tenant = db.get(Tenant, row.tenant_id) if row.tenant_id else None
        token = (row.market_access_token or "").strip()
        if (
            not tenant
            or not tenant.is_active
            or tenant.owner_user_id != user_id
            or not user.is_active
            or user.tenant_id != tenant.id
            or user.tier != "enterprise"
            or user.account_tier == "personal"
            or user.role in {"admin", "superadmin"}
            or not user.market_user_id
            or user.market_user_id != row.market_user_id
            or row.account_kind != "enterprise"
            or not row.market_is_enterprise
            or row.market_is_admin
            or row.impersonating_market_user_id is not None
            or row.impersonating_username
            or not token
            or is_local_demo_market_token(token)
        ):
            raise TenantIdentityError(_SCOPE_ERROR)
        market_user_id, tenant_id = user.market_user_id, tenant.id
    identity = workspace_life_identity(user_id)
    if not identity or identity["owner_user_id"] != user_id or identity["tenant_id"] != tenant_id:
        raise TenantIdentityError(_SCOPE_ERROR)
    return _Scope(market_user_id, identity["life_id"], f"tenant:{tenant_id}", token)


async def enterprise_solution_plans(
    user_id: int, session_id: str, *, invitation: str | None = None
) -> list[dict[str, Any]]:
    from app.application.market_account import _proxy_json

    scope = _scope(user_id, session_id)
    if invitation is not None:
        if not SOLUTION_INVITATION.fullmatch(invitation):
            raise TenantIdentityError("企业方案邀请码格式不正确。")
        method, path = "POST", "/api/enterprise-solutions/redeem"
        body = {"code": invitation, "workspace_life_id": scope.life_id}
    else:
        method = "GET"
        path = "/api/enterprise-solutions/mine?" + urlencode({"workspace_life_id": scope.life_id})
        body = None
    try:
        result = await _proxy_json(
            method,
            path,
            json_body=body,
            authorization=scope.token,
            sensitive=True,
            return_error_payload=True,
            retries=1,
            timeout=6.0,
        )
    except (HTTPException, *RECOVERABLE_ERRORS):
        raise TenantIdentityError(_RECOVERY if invitation else "暂时无法读取企业方案。") from None
    if not isinstance(result, dict) or result.get("ok") is not True:
        if (
            invitation
            and isinstance(result, dict)
            and result.get("status_code") in (400, 403, 404, 409, 410, 422)
        ):
            raise TenantIdentityError(
                "请核对邀请码、有效期及已确认方案的账号；如已核销，可直接登录查看。"
            )
        raise TenantIdentityError(
            _RECOVERY if invitation else "无法读取当前市场账号的企业方案，请重新登录后重试。"
        )
    plans = [result.get("plan")] if invitation is not None else result.get("plans")
    if not isinstance(plans, list) or _scope(user_id, session_id) != scope:
        raise TenantIdentityError(_SCOPE_ERROR)
    records = []
    for plan in plans:
        if (
            not isinstance(plan, dict)
            or type(plan.get("market_user_id")) is not int
            or plan["market_user_id"] != scope.market_user_id
            or plan.get("workspace_life_id") != scope.life_id
            or plan.get("status") != "redeemed"
            or not isinstance(plan.get("work_order_no"), str)
            or not plan["work_order_no"].strip()
            or not isinstance(plan.get("summary"), str)
            or not plan["summary"].strip()
            or not isinstance(plan.get("delivery_scope"), str)
            or not plan["delivery_scope"].strip()
            or not isinstance(plan.get("pricing_status"), str)
            or not plan["pricing_status"].strip()
        ):
            raise TenantIdentityError(_SCOPE_ERROR)
        public = {key: plan[key] for key in ("work_order_no", "summary", "delivery_scope", "pricing_status")}
        for key in ("acceptance_criteria", "pricing_summary"):
            if isinstance(plan.get(key), str) and plan[key].strip():
                public[key] = plan[key]
        if public["pricing_status"] == "verified_quote" and "pricing_summary" not in public:
            raise TenantIdentityError(_SCOPE_ERROR)
        if plan.get("manifest") is not None:
            from app.application.enterprise_solution_configuration import validate_manifest

            if (
                type(plan.get("landing_contact_id")) is not int or plan["landing_contact_id"] <= 0
                or not isinstance(plan.get("approval_digest"), str)
                or not re.fullmatch(r"[0-9a-f]{64}", plan["approval_digest"])
            ):
                raise TenantIdentityError(_SCOPE_ERROR)
            public.update(
                manifest=validate_manifest(plan["manifest"]), approval_digest=plan["approval_digest"],
                landing_contact_id=plan["landing_contact_id"],
                configuration_receipt=plan.get("configuration_receipt"),
                package_access=plan.get("package_access") or {},
                package_install_modes=plan.get("package_install_modes") or {},
            )
        records.append(public)
    return records
