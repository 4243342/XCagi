"""Late-bound adapters to canonical services; no import of the public admin facade."""

from dataclasses import replace

from fastapi import Request

from app.application.admin_control.protocols import JsonObject, MarketTransport, SyncStore


def load_market_transport() -> MarketTransport:
    from app.application.market_account import (
        _auth_header,
        _authorization_from_request_resolved,
        _error_message,
        _proxy_json,
        _request_identity,
        resolve_valid_market_access_token_fast,
    )

    async def resolve_read_authorization(request: Request, body: JsonObject) -> str:
        # Keep the same owner, session and fallback checks. Only the preliminary
        # /auth/me probe uses the bounded session-validation path.
        identity = replace(
            _request_identity(), resolve_token=resolve_valid_market_access_token_fast
        )
        return await identity.resolved_authorization(request, body)

    return MarketTransport(
        _auth_header,
        _authorization_from_request_resolved,
        _proxy_json,
        _error_message,
        resolve_read_authorization=resolve_read_authorization,
    )


async def bound_market_authorization(request: Request) -> str:
    """Use only the verified session's token for platform secret administration."""
    from app.application.market_account import _auth_header, resolve_valid_market_access_token
    from app.infrastructure.auth.dependencies import session_id_from_request

    token = await resolve_valid_market_access_token(
        session_id_from_request(request), allow_latest=False
    )
    return _auth_header(token or "")


def open_sync_store() -> SyncStore:
    from app.db.xcmax_sync import SyncDb

    return SyncDb()


async def refresh_impersonation_entitlements(
    session_id: str,
    market_user_id: int | None,
    *,
    username: str | None = None,
) -> None:
    from app.application.market_account import resolve_valid_market_access_token
    from app.enterprise.mod_entitlements import (
        persist_entitlements_to_session_row,
        refresh_session_entitlements_from_market,
        reload_enterprise_mods_after_login,
    )

    token = await resolve_valid_market_access_token(session_id)
    if token:
        # Ending impersonation omits the target username, as the canonical API requires.
        target = {} if username is None else {"market_username": username}
        client_ids = await refresh_session_entitlements_from_market(
            market_token=token, market_user_id=market_user_id, session_id=session_id, **target
        )
        persist_entitlements_to_session_row(session_id, client_ids)
        await reload_enterprise_mods_after_login()
