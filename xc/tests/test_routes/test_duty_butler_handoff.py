"""A desktop duty handoff uses the active market session and one upstream POST."""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import Request
from fastapi.responses import JSONResponse

from app.application.admin_control.protocols import MarketTransport
from app.fastapi_routes.admin_control import market_gateway


@pytest.mark.parametrize("allowed", [True, False])
@pytest.mark.parametrize(
    ("method", "path", "timeout"),
    [
        ("POST", "/api/agent/butler/chat/analysis", 180),
        ("POST", "/api/admin/duty-graph/runs", 870),
        ("POST", "/api/employees/order-agent/execute", 870),
        ("GET", "/api/admin/duty-graph/runs/12", 10),
        ("GET", "/api/admin/duty-graph/handoffs?kind=cron&limit=20", 10),
        ("GET", "/api/admin/duty-graph/handoffs/cron/12", 10),
        ("GET", "/api/admin/duty-graph/handoffs/incident/23", 10),
    ],
)
def test_duty_handoff(monkeypatch, allowed, method, path, timeout):
    request = Request({"type": "http", "method": method, "path": "/", "headers": []})
    gate = Mock(return_value=None if allowed else JSONResponse({}, status_code=403))
    monkeypatch.setattr(market_gateway, "require_live_market_admin_session", gate)
    bound = AsyncMock(return_value="test-session")
    monkeypatch.setattr(market_gateway, "bound_market_authorization", bound)
    upstream = AsyncMock(return_value={"conversation_id": 1, "text": "reply"})
    transport = MarketTransport(str, AsyncMock(), upstream, str)
    gateway = market_gateway.MarketGateway(
        errors=Mock(),
        gate=Mock(return_value=None),
        proxy=None,
        maintenance=None,
        transport=lambda: transport,
    )
    body = {
        "request_id": "duty-example",
        "messages": [{"role": "user", "content": "test"}],
    }
    if method == "GET":
        body = None
    result = asyncio.run(gateway._market_admin_proxy(request, method, path, json_body=body))
    gate.assert_called_once_with(request)
    if allowed:
        bound.assert_awaited_once_with(request)
        upstream.assert_awaited_once_with(
            method,
            path,
            json_body=body,
            authorization="test-session",
            return_error_payload=True,
            retries=1,
            timeout=timeout,
        )
        assert result == upstream.return_value
    else:
        assert result.status_code == 403
        bound.assert_not_awaited()
        upstream.assert_not_awaited()


def test_handoff_index_forwards_paging_and_kind_only():
    request = Request(
        {
            "type": "http",
            "path": "/",
            "method": "GET",
            "headers": [],
            "query_string": b"kind=cron&employee_id=staff&before_id=72&tenant_id=other&limit=10&user_id=99",
        }
    )
    proxy = AsyncMock(return_value={"kind": "cron", "records": [70]})
    gateway = market_gateway.MarketGateway(
        errors=Mock(), gate=Mock(), proxy=proxy, maintenance=None, transport=Mock()
    )
    result = asyncio.run(gateway._xcmax_market_proxy_impl(request, "admin/duty-graph/handoffs"))
    assert result == proxy.return_value
    proxy.assert_awaited_once_with(
        request,
        "GET",
        "/api/admin/duty-graph/handoffs?kind=cron&employee_id=staff&before_id=72&limit=10",
        json_body=None,
    )
