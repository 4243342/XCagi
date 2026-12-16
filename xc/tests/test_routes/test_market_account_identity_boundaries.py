"""Market credential isolation and real transport contracts with synthetic IO."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from app.application import market_account as market
from app.infrastructure.market_bridge import token_lifecycle


@pytest.fixture(autouse=True)
def isolated_validation_cache(monkeypatch):
    monkeypatch.setattr(token_lifecycle, "_fast_ok_until", {})
    # Tests with explicit in-memory credential state do not own a SQL session.
    monkeypatch.setattr(market, "confirm_market_session_credentials", lambda sid: None)


def _request(session_id: str = "") -> Request:
    headers = [(b"x-session-id", session_id.encode())] if session_id else []
    return Request({"type": "http", "headers": headers})


@pytest.mark.parametrize("case", ["admin", "enterprise", "impersonating", "desktop", "disabled"])
@pytest.mark.asyncio
async def test_web_admin_validation_preserves_account_boundaries(case):
    import json
    from dataclasses import fields

    from fastapi import BackgroundTasks

    from app.fastapi_routes.domains.auth.session_access import SessionAccess

    meta = {"account_kind": "admin", "market_is_admin": True}
    if case == "enterprise":
        meta = {"account_kind": "enterprise", "market_is_admin": False}
    if case == "impersonating":
        meta["impersonating_market_user_id"] = 71
    ports = {field.name: Mock(return_value=None) for field in fields(SessionAccess)}
    ports.update(
        session_id=lambda request: "test-admin-session",
        backend=lambda: SimpleNamespace(
            session_manager=SimpleNamespace(get_session_info=lambda sid: {"id": sid})
        ),
        resolve_user=lambda request: SimpleNamespace(is_active=case != "disabled"),
        desktop_gate=lambda sid: {"valid": False} if case == "desktop" else None,
        product_sku=lambda: "enterprise",
        stored_market_token=lambda sid: "",
        session_meta=lambda *args: meta,
        profile_fields=lambda *args: {},
        infra_errors=lambda: (RuntimeError,),
    )
    result = await SessionAccess(**ports).validate(_request(), BackgroundTasks())
    payload = result if isinstance(result, dict) else json.loads(result.body)
    assert payload["valid"] is (case == "admin")
    if case in {"desktop", "disabled"}:
        assert result.status_code == 403


@pytest.mark.parametrize("resolved", [False, True])
@pytest.mark.parametrize("unavailable", [False, True])
@pytest.mark.asyncio
async def test_unresolved_request_identity_never_reads_another_users_latest_token(
    monkeypatch, resolved, unavailable
):
    identity = (
        Mock(side_effect=ConnectionError("identity store unavailable"))
        if unavailable
        else Mock(return_value=None)
    )
    monkeypatch.setattr("app.infrastructure.auth.dependencies.resolve_session_user", identity)
    monkeypatch.setattr(market, "session_market_token", lambda sid: "")
    monkeypatch.setattr(market, "_user_id_from_session", lambda sid: None)
    latest = Mock(return_value="synthetic-other-user-token")
    monkeypatch.setattr(market, "latest_session_market_token", latest)
    remote = AsyncMock(side_effect=AssertionError("No market request without a credential"))
    monkeypatch.setattr(market, "_proxy_json", remote)

    request = _request("synthetic-unresolved-session")
    authorization = (
        await market._authorization_from_request_resolved(request, {})
        if resolved
        else market._authorization_from_request(request, {})
    )

    assert authorization == ""
    latest.assert_not_called()
    remote.assert_not_awaited()


def test_direct_checkout_cannot_sign_or_submit_using_an_unresolved_sessions_fallback(
    monkeypatch,
):
    monkeypatch.setattr(
        "app.infrastructure.auth.dependencies.resolve_session_user", lambda request: None
    )
    monkeypatch.setattr(market, "session_market_token", lambda sid: "")
    monkeypatch.setattr(market, "_user_id_from_session", lambda sid: None)
    latest = Mock(return_value="synthetic-victim-token")
    monkeypatch.setattr(market, "latest_session_market_token", latest)
    remote = AsyncMock(
        return_value={
            "request_id": "synthetic-request",
            "signature": "synthetic-signature",
            "timestamp": 1,
        }
    )
    monkeypatch.setattr(market, "_proxy_json", remote)
    app = FastAPI()
    from app.fastapi_routes.market_account import router as market_router
    app.include_router(market_router)
    with TestClient(app) as client:
        response = client.post(
            "/api/market/payment/direct-checkout",
            headers={"X-Session-ID": "synthetic-unresolved-session"},
            json={"plan_id": "synthetic-plan"},
        )

    assert response.status_code == 401
    assert response.json()["success"] is False
    latest.assert_not_called()
    remote.assert_not_awaited()


@pytest.mark.asyncio
async def test_verified_request_fallback_and_requestless_resolver_keep_user_scope(monkeypatch):
    monkeypatch.setattr(
        "app.infrastructure.auth.dependencies.resolve_session_user",
        lambda request: SimpleNamespace(id=71, is_active=True),
    )
    monkeypatch.setattr(market, "session_market_token", lambda sid: "")
    monkeypatch.setattr(market, "_user_id_from_session", lambda sid: 71)
    latest = Mock(return_value="synthetic-owned-token")
    monkeypatch.setattr(market, "latest_session_market_token", latest)
    remote = AsyncMock(return_value={"user": {"id": 71}})
    monkeypatch.setattr(market, "_proxy_json", remote)

    assert (
        market._authorization_from_request(_request("verified-session"), {})
        == "Bearer synthetic-owned-token"
    )
    assert (
        await market.resolve_valid_market_access_token("trusted-internal-session")
        == "synthetic-owned-token"
    )
    assert latest.call_count == 2
    assert all(call.kwargs == {"user_id": 71} for call in latest.call_args_list)


def test_explicit_bearer_without_local_session_does_not_read_shared_tokens(monkeypatch):
    monkeypatch.setattr(
        "app.infrastructure.auth.dependencies.resolve_session_user", lambda request: None
    )
    monkeypatch.setattr(market, "session_market_token", lambda sid: "")
    latest = Mock(side_effect=AssertionError("No shared fallback for an explicit credential"))
    monkeypatch.setattr(market, "latest_session_market_token", latest)
    assert (
        market._authorization_from_request(_request(), {"token": "synthetic-explicit"})
        == "Bearer synthetic-explicit"
    )
    latest.assert_not_called()


@pytest.mark.parametrize("change", ["owner", "origin", "token", "expired", "cleared", "saved"])
@pytest.mark.asyncio
async def test_fast_validation_cache_is_scoped_expires_and_invalidates(monkeypatch, change):
    state = {"owner": 71, "token": "synthetic-access", "now": 100.0}
    monkeypatch.setattr(market, "session_market_refresh_token", lambda sid: "synthetic-refresh")
    monkeypatch.setattr(market, "_user_id_from_session", lambda sid: state["owner"])
    monkeypatch.setattr(market, "session_market_token", lambda sid: state["token"])
    monkeypatch.setattr(token_lifecycle.time, "monotonic", lambda: state["now"])
    monkeypatch.setenv("XCAGI_MARKET_BASE_URL", "https://market.invalid")
    remote = AsyncMock(return_value={"user": {"id": 71}})
    monkeypatch.setattr(market, "_proxy_json", remote)
    monkeypatch.setattr(
        market, "_session_tokens", lambda: SimpleNamespace(clear=Mock(), save=Mock())
    )

    await market.resolve_valid_market_access_token_fast("verified-session")
    await market.resolve_valid_market_access_token_fast("verified-session")
    assert remote.await_count == 1
    assert all(value[0] != state["token"] for value in token_lifecycle._fast_ok_until.values())
    if change == "owner":
        state["owner"] = 72
    elif change == "origin":
        monkeypatch.setenv("XCAGI_MARKET_BASE_URL", "https://other-market.invalid")
    elif change == "token":
        state["token"] = "synthetic-replaced-access"
    elif change == "expired":
        state["now"] += token_lifecycle._FAST_OK_TTL_S
    elif change == "cleared":
        market.clear_session_market_token("verified-session")
    else:
        market.save_session_market_token("verified-session", state["token"])
    await market.resolve_valid_market_access_token_fast("verified-session")
    assert remote.await_count == 2


@pytest.mark.parametrize("outcome", ["valid", "expired", "unavailable"])
@pytest.mark.asyncio
async def test_fast_validation_performs_one_probe_and_refreshes_only_rejection(
    monkeypatch, outcome
):
    monkeypatch.setattr(market, "_user_id_from_session", lambda sid: 71)
    monkeypatch.setattr(market, "session_market_token", lambda sid: "synthetic-old-access")
    monkeypatch.setattr(market, "session_market_refresh_token", lambda sid: "synthetic-refresh")
    monkeypatch.setenv("XCAGI_MARKET_BASE_URL", "https://market.invalid")
    monkeypatch.setenv("XCAGI_MARKET_HTTP_RETRIES", "3")
    saved = Mock(return_value=True)
    monkeypatch.setattr(market, "save_session_market_token_if_matches", saved)
    requests = []

    def transport(request: httpx.Request) -> httpx.Response:
        requests.append((request.method, request.url.path))
        if request.url.path == "/api/auth/me":
            assert request.headers["Authorization"] == "Bearer synthetic-old-access"
            if outcome == "unavailable":
                raise httpx.ConnectError("synthetic unavailable", request=request)
            return httpx.Response(401 if outcome == "expired" else 200, json={"user": {"id": 71}})
        if request.url.path == "/api/csrf":
            return httpx.Response(200, headers={"set-cookie": "csrf_token=synthetic-csrf"}, json={})
        assert request.url.path == "/api/auth/refresh"
        assert request.headers["X-CSRF-Token"] == "synthetic-csrf"
        return httpx.Response(
            200,
            json={"access_token": "synthetic-new-access", "refresh_token": "synthetic-new-refresh"},
        )

    monkeypatch.setattr(
        market.httpx,
        "AsyncHTTPTransport",
        lambda **kwargs: httpx.MockTransport(transport),
    )
    result = await market.resolve_valid_market_access_token_fast("verified-session")

    assert requests.count(("GET", "/api/auth/me")) == 1
    if outcome == "expired":
        assert result == "synthetic-new-access"
        assert requests == [
            ("GET", "/api/auth/me"),
            ("GET", "/api/csrf"),
            ("POST", "/api/auth/refresh"),
        ]
        saved.assert_called_once_with(
            "verified-session", "synthetic-new-access", "synthetic-new-refresh",
            ("synthetic-old-access", "synthetic-refresh", 71),
        )
    else:
        assert result == "synthetic-old-access"
        assert requests == [("GET", "/api/auth/me")]
        saved.assert_not_called()


@pytest.mark.parametrize(
    "outcome", [400, 401, 403, 503, "transport", "malformed", "success", "missing"]
)
@pytest.mark.parametrize("race", ["none", "token", "owner", "refresh", "logout"])
@pytest.mark.asyncio
async def test_background_probe_applies_only_definitive_current_credential_rejection(
    monkeypatch, outcome, race
):
    state = {"token": "old-access", "refresh": "old-refresh", "owner": 71}
    if outcome == "missing":
        state["refresh"] = ""
    monkeypatch.setattr(market, "session_market_token", lambda sid: state["token"])
    monkeypatch.setattr(market, "session_market_refresh_token", lambda sid: state["refresh"])
    monkeypatch.setattr(market, "_user_id_from_session", lambda sid: state["owner"])
    clear = Mock(side_effect=lambda sid, expected=None: state.update(token="", refresh=""))
    def save_current(sid, access, refresh, expected):
        assert expected == (state["token"], state["refresh"], state["owner"])
        state.update(token=access, refresh=refresh)
        return True

    save = Mock(side_effect=save_current)
    monkeypatch.setattr(market, "clear_session_market_token", clear)
    monkeypatch.setattr(market, "save_session_market_token_if_matches", save)
    latest = Mock(side_effect=AssertionError("Probe cannot borrow another session's token"))
    monkeypatch.setattr(market, "latest_session_market_token", latest)

    async def remote(method, path, **kwargs):
        if path == "/api/auth/me":
            if outcome == "missing" and race != "none":
                state[race if race != "logout" else "token"] = "" if race == "logout" else "new"
            return {"__proxy_error__": True, "status_code": 401}
        assert path == "/api/auth/refresh"
        if race != "none":
            state[race if race != "logout" else "token"] = "" if race == "logout" else "new"
        if outcome == "transport":
            raise httpx.ConnectError("synthetic unavailable")
        if outcome == "malformed":
            return {}
        if outcome == "success":
            return {"access_token": "rotated-access", "refresh_token": "rotated-refresh"}
        return {"__proxy_error__": True, "status_code": outcome}

    monkeypatch.setattr(market, "_proxy_json", remote)
    result = await market.resolve_valid_market_access_token_fast("probe-session")
    assert result == state["token"]
    assert clear.call_count == int(race == "none" and outcome in (401, 403, "missing"))
    assert save.call_count == int(race == "none" and outcome == "success")
    latest.assert_not_called()
    if race == "none":
        assert result == (
            ""
            if outcome in (401, 403, "missing")
            else "rotated-access"
            if outcome == "success"
            else "old-access"
        )


@pytest.mark.parametrize("failure_phase", ["start", "before_clear"])
@pytest.mark.asyncio
async def test_probe_never_clears_when_authoritative_credential_read_fails(
    monkeypatch, failure_phase
):
    import sqlite3

    state = {"token": "old-access", "refresh": "old-refresh", "confirmations": 0}
    monkeypatch.setattr(market, "session_market_token", lambda sid: state["token"])
    monkeypatch.setattr(market, "session_market_refresh_token", lambda sid: state["refresh"])
    monkeypatch.setattr(market, "_user_id_from_session", lambda sid: 71)
    clear = Mock(side_effect=lambda sid, expected=None: state.update(token="", refresh=""))
    save = Mock()
    monkeypatch.setattr(market, "clear_session_market_token", clear)
    monkeypatch.setattr(market, "save_session_market_token", save)

    def confirm(sid):
        state["confirmations"] += 1
        if failure_phase == "start" or state["confirmations"] == 2:
            raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(market, "confirm_market_session_credentials", confirm)
    remote = AsyncMock(return_value={"__proxy_error__": True, "status_code": 401})
    monkeypatch.setattr(market, "_proxy_json", remote)

    result = await market.resolve_valid_market_access_token_fast("probe-session")

    assert result == "old-access"
    assert state["token"] == "old-access"
    clear.assert_not_called()
    save.assert_not_called()
    assert remote.await_count == (0 if failure_phase == "start" else 2)


@pytest.mark.asyncio
async def test_validate_returns_before_probe_and_rejects_after_confirmed_revocation(monkeypatch):
    from dataclasses import fields

    from fastapi import BackgroundTasks

    from app.fastapi_routes.domains.auth.session_access import SessionAccess

    state = {"token": "revoked-access"}
    monkeypatch.setattr(market, "session_market_token", lambda sid: state["token"])
    monkeypatch.setattr(market, "session_market_refresh_token", lambda sid: "")
    monkeypatch.setattr(market, "_user_id_from_session", lambda sid: 71)
    monkeypatch.setattr(
        market,
        "clear_session_market_token",
        lambda sid, expected=None: state.update(token=""),
    )
    remote = AsyncMock(return_value={"__proxy_error__": True, "status_code": 401})
    monkeypatch.setattr(market, "_proxy_json", remote)
    backend = SimpleNamespace(
        session_manager=SimpleNamespace(get_session_info=lambda sid: {"id": sid})
    )
    ports = {field.name: Mock(return_value=None) for field in fields(SessionAccess)}
    ports.update(
        session_id=lambda request: "revoked-session",
        backend=lambda: backend,
        product_sku=lambda: "enterprise",
        stored_market_token=market.session_market_token,
        market_token=market.resolve_valid_market_access_token_fast,
        sync_entitlements=AsyncMock(return_value=set()),
        session_meta=lambda *args: {},
        infra_errors=lambda: (RuntimeError,),
    )
    sessions = SessionAccess(**ports)
    tasks = BackgroundTasks()
    assert (await sessions.validate(_request(), tasks))["valid"] is True
    remote.assert_not_awaited()
    await tasks()
    response = await sessions.validate(_request(), BackgroundTasks())
    assert response.status_code == 200
    import json

    assert json.loads(response.body)["valid"] is False
    remote.assert_awaited_once()


@pytest.mark.parametrize("payload", [{"ok": False}, {"success": False}, {}])
@pytest.mark.parametrize("refresh", ["", "synthetic-refresh"])
@pytest.mark.asyncio
async def test_fast_probe_never_revokes_on_ambiguous_success_status(monkeypatch, payload, refresh):
    monkeypatch.setattr(market, "session_market_token", lambda sid: "synthetic-access")
    monkeypatch.setattr(market, "session_market_refresh_token", lambda sid: refresh)
    monkeypatch.setattr(market, "_user_id_from_session", lambda sid: 71)
    remote = AsyncMock(return_value=payload)
    clear = Mock()
    monkeypatch.setattr(market, "_proxy_json", remote)
    monkeypatch.setattr(market, "clear_session_market_token", clear)
    assert (
        await market.resolve_valid_market_access_token_fast("probe-session") == "synthetic-access"
    )
    remote.assert_awaited_once()
    clear.assert_not_called()


@pytest.mark.parametrize(
    "shell,cookies,expected",
    [
        ("admin", "admin_session_id=a; session_id=e", "a"),
        ("admin", "session_id=e", ""),
        ("enterprise", "admin_session_id=a; session_id=e", "e"),
        ("enterprise", "admin_session_id=a", ""),
    ],
)
def test_market_request_uses_only_current_shell(monkeypatch, shell, cookies, expected):
    monkeypatch.delenv("ADMIN_SESSION_COOKIE_NAME", raising=False)
    monkeypatch.delenv("SESSION_COOKIE_NAME", raising=False)
    request = Request(
        {
            "type": "http",
            "headers": [(b"x-xcmax-client-shell", shell.encode()), (b"cookie", cookies.encode())],
        }
    )
    assert market.session_id_from_request(request) == expected
