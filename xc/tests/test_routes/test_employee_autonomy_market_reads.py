"""Isolate interactive autonomy reads from long market deadlines and hidden retries."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import Request
from fastapi.responses import JSONResponse

from app.application.admin_control.protocols import MarketTransport
from app.fastapi_routes.admin_control import market_gateway
from app.fastapi_routes.admin_control.backends import load_market_transport
from app.fastapi_routes.admin_control.market_gateway import MarketGateway


def _request(query: str = "") -> Request:
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/api/xcmax/market-proxy/",
            "query_string": query.encode(),
            "headers": [(b"x-session-id", b"current")],
        }
    )


@pytest.mark.parametrize(
    "route,filters",
    [
        ("scheduler/runtime", "stale_after_seconds=3600"),
        (
            "admin/employee-autonomy/execution-coverage",
            "window_hours=48&production_window_hours=96",
        ),
        ("admin/employee-autonomy/questions", "limit=17&include_history=true"),
        ("admin/employee-autonomy/scorecard", "days=14&sort_by=success_rate&top_n=6"),
        ("admin/employee-autonomy/suggestions", "status=pending&risk_level=low&limit=10&offset=20"),
    ],
)
def test_filters_and_single_attempt_follow_admin_check(route, filters):
    auth = AsyncMock(return_value="bound")
    regular = AsyncMock()
    upstream = AsyncMock(return_value={"ok": True})
    transport = MarketTransport(str, regular, upstream, str, auth)
    gate = Mock(return_value=None)
    gateway = MarketGateway(
        errors=Mock(), gate=gate, proxy=None, maintenance=None, transport=lambda: transport
    )
    gateway._proxy = gateway._market_admin_proxy
    request = _request(filters + "&unknown=ignored")
    assert asyncio.run(gateway._xcmax_market_proxy_impl(request, route)) == {"ok": True}
    gate.assert_called_once_with(request)
    auth.assert_awaited_once_with(request, {})
    regular.assert_not_awaited()
    upstream.assert_awaited_once_with(
        "GET",
        "/api/" + route + "?" + filters,
        json_body=None,
        authorization="bound",
        return_error_payload=True,
        retries=1,
    )


def test_denied_read_stops_before_market_lookup():
    denied = JSONResponse({}, status_code=403)
    transport = Mock()
    gateway = MarketGateway(
        errors=Mock(), gate=lambda _: denied, proxy=None, maintenance=None, transport=transport
    )
    result = asyncio.run(gateway._market_admin_proxy(_request(), "GET", "/api/scheduler/runtime"))
    assert result is denied
    transport.assert_not_called()


def test_timeout_cancels_pending_proxy(monkeypatch):
    monkeypatch.setattr(market_gateway, "_AUTONOMY_READ_SECONDS", 0.01)
    cancelled = asyncio.Event()

    async def stalled(*args, **kwargs):
        try:
            await asyncio.Future()
        finally:
            cancelled.set()

    gateway = MarketGateway(
        errors=Mock(), gate=None, proxy=stalled, maintenance=None, transport=None
    )
    result = asyncio.run(gateway._xcmax_market_proxy_impl(_request(), "scheduler/runtime"))
    assert result.status_code == 504
    assert cancelled.is_set()


def test_machine_evidence_and_review_writes_keep_existing_authorization():
    auth = AsyncMock()
    regular = AsyncMock(return_value="regular")
    upstream = AsyncMock(return_value={"ok": True})
    transport = MarketTransport(str, regular, upstream, str, auth)
    gate = Mock(return_value=None)
    gateway = MarketGateway(
        errors=Mock(), gate=gate, proxy=None, maintenance=None, transport=lambda: transport
    )
    request = _request()
    path = "/api/admin/employee-autonomy/execution-coverage?window_hours=24"
    asyncio.run(
        gateway._market_admin_proxy(
            request, "GET", path, require_admin_session=False, authorization_override="machine"
        )
    )
    gate.assert_not_called()
    assert upstream.await_args.args == ("GET", path)
    assert upstream.await_args.kwargs["authorization"] == "machine"
    asyncio.run(
        gateway._market_admin_proxy(
            request, "POST", "/api/admin/employee-autonomy/suggestions/1/approve"
        )
    )
    gate.assert_called_once_with(request)
    regular.assert_awaited_once_with(request, {})
    auth.assert_not_awaited()
    assert upstream.await_args.kwargs["authorization"] == "regular"


def test_read_probe_uses_the_owned_session(monkeypatch):
    from app.application import market_account as market

    monkeypatch.setattr(market.bindings, "current_user", lambda _: SimpleNamespace(id=7))
    monkeypatch.setattr(market, "_user_id_from_session", lambda _: 7)
    fast = AsyncMock(return_value="owned")
    regular = AsyncMock()
    monkeypatch.setattr(market, "resolve_valid_market_access_token_fast", fast)
    monkeypatch.setattr(market, "resolve_valid_market_access_token", regular)
    monkeypatch.setattr(market, "_authorization_from_request", lambda *_: "")
    resolve = load_market_transport().resolve_read_authorization
    assert resolve is not None
    assert asyncio.run(resolve(_request(), {})) == "Bearer owned"
    monkeypatch.setattr(market, "_user_id_from_session", lambda _: 8)
    assert asyncio.run(resolve(_request(), {})) == ""
    fast.assert_awaited_once_with("current")
    regular.assert_not_awaited()


def test_overview_reuses_validated_session_but_reads_fresh_data(monkeypatch):
    from app.application import market_account as market
    from app.infrastructure.market_bridge import token_lifecycle

    monkeypatch.setattr(token_lifecycle, "_fast_ok_until", {})
    monkeypatch.setattr(market.bindings, "current_user", lambda _: SimpleNamespace(id=7))
    monkeypatch.setattr(market.bindings, "is_demo_token", lambda _: False)
    monkeypatch.setattr(market, "_user_id_from_session", lambda _: 7)
    monkeypatch.setattr(market, "session_market_token", lambda _: "owned")
    monkeypatch.setattr(market, "session_market_refresh_token", lambda _: "")
    monkeypatch.setattr(market, "confirm_market_session_credentials", lambda _: None)
    monkeypatch.setattr(market, "_market_validate_fast_timeout", lambda: 2.0)
    upstream = AsyncMock(side_effect=[{"ok": True}, {"jobs": []}, {"planned_count": 12}])
    monkeypatch.setattr(market, "_proxy_json", upstream)
    gateway = MarketGateway(
        errors=Mock(),
        gate=lambda _: None,
        proxy=None,
        maintenance=None,
        transport=load_market_transport,
    )
    gateway._proxy = gateway._market_admin_proxy
    for path in ("scheduler/runtime", "admin/employee-autonomy/execution-coverage"):
        asyncio.run(gateway._xcmax_market_proxy_impl(_request(), path))
    calls = upstream.await_args_list
    assert [call.args[1] for call in calls] == [
        "/api/auth/me",
        "/api/scheduler/runtime",
        "/api/admin/employee-autonomy/execution-coverage",
    ]
    assert calls[0].kwargs["timeout"] == 2.0
    assert all(call.kwargs["authorization"] == "Bearer owned" for call in calls)
