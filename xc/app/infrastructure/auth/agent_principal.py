"""Authenticated principal used by the public Agent Run API."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any

from fastapi import Header, HTTPException, Request

from app.infrastructure.auth.dependencies import resolve_session_user
from app.security.mobile_jwt import verify_mobile_jwt


@dataclass(frozen=True)
class AgentPrincipal:
    user_id: str
    username: str = ""
    tenant_id: str = ""
    is_admin: bool = False
    mod_authorization: dict[str, Any] | None = None
    actor_authorization: dict[str, Any] | None = None


def _bind_mod(
    request: Request, principal: AgentPrincipal, *, verified_session_id: str | None = None
) -> AgentPrincipal:
    from app.infrastructure.auth.agent_mod_scope import (
        AgentModAuthorizationError,
        bind_agent_actor_scope,
        bind_agent_mod_scope,
    )
    from app.infrastructure.auth.dependencies import session_id_from_request
    from app.request_active_mod_ctx import parse_active_mod_header

    mod_id = parse_active_mod_header(request.headers)
    session_id = (
        verified_session_id if verified_session_id is not None else session_id_from_request(request)
    )
    if verified_session_id is None:
        from app.security.web_jwt import verify_web_jwt, web_jwt_auth_enabled

        if web_jwt_auth_enabled():
            payload = verify_web_jwt(session_id)
            if (
                payload
                and payload.get("typ") == "access"
                and str(payload.get("user_id")) == principal.user_id
            ):
                session_id = str(payload.get("session_id") or "")
    try:
        actor = bind_agent_actor_scope(
            session_id=session_id,
            user_id=principal.user_id,
            mod_id=mod_id,
            execution_tenant_id=principal.tenant_id
            if getattr(request.state, "tutorial_active", False) is True
            else None,
        )
        binding = (
            bind_agent_mod_scope(session_id=session_id, user_id=principal.user_id, mod_id=mod_id)
            if mod_id
            else None
        )
    except AgentModAuthorizationError as exc:
        raise HTTPException(
            status_code=403 if mod_id else 401,
            detail={"code": "MOD_NOT_ENTITLED" if mod_id else "UNAUTHORIZED", "message": str(exc)},
        ) from exc
    request.state.verified_conversation_scope = (
        principal.user_id,
        actor["execution_tenant_id"],
        mod_id,
    )
    return replace(
        principal,
        tenant_id=actor["execution_tenant_id"],
        mod_authorization=binding,
        actor_authorization=actor,
    )


def _from_user(user: Any) -> AgentPrincipal | None:
    user_id = getattr(user, "id", None)
    if user_id is None or not getattr(user, "is_active", True):
        return None
    tier = str(getattr(user, "tier", "") or "").strip().lower()
    role = str(getattr(user, "role", "") or "").strip().lower()
    return AgentPrincipal(
        user_id=str(user_id),
        username=str(getattr(user, "username", "") or ""),
        tenant_id=str(getattr(user, "tenant_id", "") or ""),
        is_admin=tier == "admin" or role == "admin",
    )


def _mobile_principal(payload: dict[str, Any]) -> AgentPrincipal:
    from app.db import HostSessionLocal
    from app.db.models.user import Session as UserSession
    from app.infrastructure.session.session_manager import session_has_expired
    from app.utils.time import utc_now_naive

    with HostSessionLocal() as db:
        row = (
            db.query(UserSession)
            .filter(
                UserSession.session_id == str(payload.get("session_id") or ""),
                UserSession.expires_at > utc_now_naive(),
            )
            .first()
        )
        if (
            row is not None
            and str(row.user_id) == str(payload["user_id"])
            and row.user is not None
            and row.user.is_active
            and not session_has_expired(db, row)
        ):
            principal = _from_user(row.user)
            if principal is not None:
                return principal
    raise HTTPException(
        status_code=401,
        detail={
            "code": "UNAUTHORIZED",
            "message": "登录会话已失效，请重新登录",
        },
    )


def verified_mobile_principal(authorization: str) -> tuple[AgentPrincipal, str] | None:
    """Require a signed access token and its current, matching session and account."""
    if not isinstance(authorization, str) or not authorization.startswith("Bearer "):
        return None
    payload = verify_mobile_jwt(authorization[7:].strip())
    if not payload or payload.get("typ") != "access" or payload.get("user_id") is None:
        return None
    return _mobile_principal(payload), str(payload.get("session_id") or "")


def require_agent_principal(
    request: Request,
    x_user_id: str | None = Header(default=None, alias="X-User-ID"),
) -> AgentPrincipal:
    """Resolve a verified session/mobile JWT identity; reject anonymous callers."""
    session_user = resolve_session_user(request)
    principal = _from_user(session_user) if session_user is not None else None
    if principal is not None:
        # The tutorial middleware is the only authority allowed to replace the
        # business tenant. Keep the authenticated user/role while making task
        # list, detail and commands observe the same shadow tenant as chat.
        if getattr(request.state, "tutorial_active", False) is True:
            tutorial_tenant = getattr(request.state, "tenant_id", None)
            if tutorial_tenant is not None:
                return _bind_mod(
                    request,
                    replace(
                        principal,
                        tenant_id=str(int(tutorial_tenant)),
                    ),
                )
        return _bind_mod(request, principal)

    mobile = verified_mobile_principal(request.headers.get("authorization", ""))
    if mobile is not None:
        principal, session_id = mobile
        return _bind_mod(request, principal, verified_session_id=session_id)

    raise HTTPException(
        status_code=401,
        detail={"code": "UNAUTHORIZED", "message": "请先登录后使用 Agent"},
    )


__all__ = ["AgentPrincipal", "require_agent_principal"]
