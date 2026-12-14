"""Verified owner, tenant and authorized Mod for conversation routes."""

from typing import Any

from fastapi import HTTPException, Request


def verified_conversation_identity(request: Request, user: Any) -> tuple[str, dict]:
    from app.application.task_conversation_store import durable_user_id

    actor = durable_user_id(getattr(user, "id", None))
    if actor is None:
        raise HTTPException(status_code=401, detail="请先登录后再访问会话。")
    from app.request_active_mod_ctx import get_request_active_mod_id, parse_active_mod_header

    selected = parse_active_mod_header(request.headers)
    if request.headers.get("x-xcagi-active-mod-id", "").strip() and not selected:
        raise HTTPException(status_code=403, detail="无权访问该 Mod 的会话")
    if selected or get_request_active_mod_id():
        from app.infrastructure.auth.agent_principal import require_agent_principal

        principal = require_agent_principal(request, x_user_id=None)
        binding = principal.mod_authorization
        if (
            principal.user_id != str(actor)
            or not selected
            or not isinstance(binding, dict)
            or binding.get("mod_id") != selected
            or get_request_active_mod_id() != selected
        ):
            raise HTTPException(status_code=403, detail="无权访问该 Mod 的会话")
        return str(actor), {
            "tenant_id": principal.tenant_id,
            "mod_id": selected,
            "_mod_authorization": dict(binding),
        }
    # The industry middleware supplies the effective tenant for tutorial sessions.
    tenant = (
        getattr(request.state, "tenant_id", None)
        if getattr(request.state, "tutorial_active", False) is True
        else getattr(user, "tenant_id", None)
    )
    request.state.verified_conversation_scope = (str(actor), str(tenant or ""), "")
    return str(actor), {"tenant_id": str(tenant), "mod_id": ""} if tenant is not None else {}
