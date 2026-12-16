"""Trusted dataset access context derived at the HTTP boundary."""

from __future__ import annotations

from typing import Any

from fastapi import HTTPException, Request

from app.application.dataset_rag_app_service import (
    DATASET_READ_PERMISSION,
    DATASET_WRITE_PERMISSION,
    DatasetAccessContext,
)
from app.infrastructure.auth.dependencies import resolve_session_user
from app.utils.operational_errors import RECOVERABLE_ERRORS

_CLIENT_ACCESS_KEYS = frozenset(
    {
        "_dataset_access_context",
        "_dataset_access_context_trusted",
        "dataset_access_context",
        "dataset_access_trusted",
        "dataset_permissions",
        "dataset_admin",
        "dataset_tenant_id",
    }
)


def dataset_access_context_from_request(
    request: Request,
    *,
    allow_local_default_read: bool = False,
) -> DatasetAccessContext | None:
    """Derive dataset ownership and permissions from an authenticated host session."""
    user = resolve_session_user(request)
    if user is not None:
        if not getattr(user, "is_active", True):
            return DatasetAccessContext()
        actor_id = str(getattr(user, "id", "") or "")
        tenant = str(getattr(user, "tenant_id", "") or "")
        role = str(getattr(user, "role", "") or "").strip().lower()
        is_admin = (
            role in {"admin", "super_admin"}
            and getattr(user, "tier", None) == "admin"
            and getattr(user, "tenant_id", None) is None
        )
        permissions: set[str] = set()
        try:
            from app.application.facades.session_facade import get_auth_service

            permissions.update(get_auth_service().get_user_permissions(user))
        except RECOVERABLE_ERRORS:
            permissions = set()

        # Market/admin-console sessions may not map role=admin on the User row;
        # promote from session account meta so Persy memory scope + cross-tenant work.
        try:
            from app.application.session_account_meta import is_session_market_admin
            from app.infrastructure.auth.dependencies import session_id_from_request

            sid = session_id_from_request(request)
            if sid and is_session_market_admin(sid):
                is_admin = True
                from app.application.session_account_meta import load_session_account_meta

                meta = load_session_account_meta(sid) or {}
                if not actor_id:
                    actor_id = str(
                        meta.get("username") or meta.get("market_username") or "admin"
                    ).strip()
                if not tenant:
                    tenant = str(meta.get("tenant_id") or "platform").strip() or "platform"
        except RECOVERABLE_ERRORS:
            pass

        if is_admin:
            permissions.add(DATASET_READ_PERMISSION)
            permissions.add(DATASET_WRITE_PERMISSION)
            try:
                from app.application.dataset_rag_app_service import DATASET_ADMIN_PERMISSION

                permissions.add(DATASET_ADMIN_PERMISSION)
            except RECOVERABLE_ERRORS:
                pass
            if not tenant:
                tenant = "platform"
            if not actor_id:
                actor_id = "admin"
        return DatasetAccessContext(
            actor_id=actor_id,
            tenant_id=tenant,
            permissions=frozenset(permissions),
            is_admin=is_admin,
            mod_id=_session_mod_id(request),
            source_authorization=_source_authorization(request, actor_id, tenant),
        )

    return DatasetAccessContext()


def _source_authorization(request: Request, actor_id: str, tenant_id: str) -> dict[str, Any]:
    """Keep the original sealed session only for an authenticated host principal."""
    from app.infrastructure.auth.agent_principal import require_agent_principal

    authority_errors: tuple[type[Exception], ...] = (HTTPException,) + RECOVERABLE_ERRORS
    try:
        principal = require_agent_principal(request, x_user_id=None)
        if (principal.user_id, principal.tenant_id) == (actor_id, tenant_id):
            return dict(principal.actor_authorization or {})
    except authority_errors:
        pass
    return {}


def _session_mod_id(request: Request) -> str:
    """A selected Mod is scoped only after the host checks this session's entitlement."""
    from app.request_active_mod_ctx import parse_active_mod_header

    mod_id = parse_active_mod_header(request.headers)
    if mod_id:
        from app.infrastructure.auth.agent_principal import require_agent_principal

        principal = require_agent_principal(request)
        return str((principal.actor_authorization or {}).get("mod_id") or "")
    return ""


def dataset_access_payload_from_request(
    request: Request,
    *,
    allow_local_default_read: bool = False,
) -> dict[str, Any]:
    context = dataset_access_context_from_request(
        request,
        allow_local_default_read=allow_local_default_read,
    )
    return context.to_dict() if context is not None else {}


def inject_trusted_dataset_access(
    runtime_context: dict[str, Any] | None,
    request: Request,
) -> dict[str, Any]:
    """Drop client claims and attach the server-derived access principal."""

    clean = {
        key: value
        for key, value in dict(runtime_context or {}).items()
        if key not in _CLIENT_ACCESS_KEYS
    }
    access = dataset_access_context_from_request(request)
    if access is not None:
        clean["_dataset_access_context"] = access.to_dict()
        clean["_dataset_access_context_trusted"] = True
    return clean
