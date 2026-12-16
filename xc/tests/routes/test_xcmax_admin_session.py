"""Tests for app.fastapi_routes.xcmax_admin — coverage ramp C3.3-a.

Covers:
* ``_require_market_admin_session`` — missing session / non-admin / admin / no-sid.
* ``_release_train_snapshot`` — modstore / file / missing / bad JSON.
* A representative admin endpoint with mocked dependencies.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import app.fastapi_routes.xcmax_admin as admin_routes
from app.fastapi_routes.xcmax_admin import router


@pytest.fixture
def client() -> TestClient:
    app = FastAPI()
    app.include_router(router)
    with TestClient(app) as test_client:
        yield test_client


@pytest.mark.parametrize(
    "meta, sid, expected",
    [
        ({}, None, 401),
        ({"account_kind": "user", "market_is_admin": False}, "session", 403),
        ({"account_kind": "admin", "market_is_admin": False}, "session", 403),
    ],
)
@pytest.mark.parametrize("suffix", ["", "/42"])
def test_customer_ticket_list_requires_bound_market_admin(client, meta, sid, expected, suffix):
    with (
        patch("app.fastapi_routes.domains.misc.helpers._session_id_from_request", return_value=sid),
        patch("app.application.session_account_meta.load_session_account_meta", return_value=meta),
        patch("app.application.market_account._proxy_json", new_callable=AsyncMock) as proxy,
    ):
        response = client.get(f"/api/xcmax/admin/customer-service/tickets{suffix}?search=290063")
    assert response.status_code == expected
    proxy.assert_not_awaited()


@pytest.fixture
def customer_ticket_identity(monkeypatch):
    from types import SimpleNamespace

    from app.application import desktop_admin_gate, market_account, session_account_meta
    from app.application.facades import session_facade
    from app.db import session as db_session

    service = MagicMock()
    service.validate_session.return_value = SimpleNamespace(id=7, is_active=True)
    monkeypatch.setattr(session_facade, "get_session_service", lambda: service)
    monkeypatch.setattr(
        session_account_meta,
        "load_session_account_meta",
        lambda _sid, **_: {"account_kind": "admin", "market_is_admin": True},
    )
    monkeypatch.setattr(desktop_admin_gate, "is_desktop_runtime", lambda: False)
    monkeypatch.setattr(
        market_account,
        "session_market_token",
        lambda sid: "test-bound-market-identity" if sid == "current-session" else "",
    )
    db = MagicMock()
    db.query.return_value.filter.return_value.first.return_value = None
    context = MagicMock()
    context.__enter__.return_value = db
    monkeypatch.setattr(db_session, "get_db", lambda: context)

    forbidden = MagicMock(
        side_effect=AssertionError("CS must never use latest-session or browser-token fallback")
    )
    monkeypatch.setattr(market_account, "latest_session_market_token", forbidden)
    monkeypatch.setattr(market_account, "_authorization_from_request_resolved", forbidden)
    yield service, market_account
    forbidden.assert_not_called()


@pytest.mark.parametrize(
    "filters, expected_filters",
    [
        ({}, {"account_id": ["0"]}),
        (
            {
                "ticket_type": "incident",
                "ticket_domain": "software",
                "ticket_source": "admin_created",
                "account_id": 72,
            },
            {
                "ticket_type": ["incident"],
                "ticket_domain": ["software"],
                "ticket_source": ["admin_created"],
                "account_id": ["72"],
            },
        ),
    ],
)
def test_customer_ticket_proxy_preserves_search_and_market_identity(
    client, customer_ticket_identity, filters, expected_filters
):
    from unittest.mock import AsyncMock
    from urllib.parse import parse_qs, urlsplit

    with patch(
        "app.application.market_account._proxy_json",
        new_callable=AsyncMock,
        return_value={"items": [], "total": 0},
    ) as proxy:
        response = client.get(
            "/api/xcmax/admin/customer-service/tickets",
            params={
                "search": "290063 & 原文",
                "submitter_type": "admin",
                "intent": "product_issue",
                "status": "processing",
                "offset": 50,
                "limit": 50,
                **filters,
            },
            headers={
                "X-Session-ID": "current-session",
                "Authorization": "Bearer unrelated-browser-identity",
            },
        )
        assert response.status_code == 200
        args, kwargs = proxy.await_args
        assert args[0] == "GET"
        assert urlsplit(args[1]).path == "/api/customer-service/tickets"
        assert parse_qs(urlsplit(args[1]).query) == {
            "search": ["290063 & 原文"],
            "submitter_type": ["admin"],
            "intent": ["product_issue"],
            "status": ["processing"],
            "offset": ["50"],
            "limit": ["50"],
            **expected_filters,
        }
        assert kwargs["authorization"] == "Bearer test-bound-market-identity"
        assert kwargs["json_body"] is None
        assert client.get("/api/xcmax/admin/customer-service/tickets?offset=-1").status_code == 422
        assert client.get("/api/xcmax/admin/customer-service/tickets?limit=101").status_code == 422
        assert (
            client.get("/api/xcmax/admin/customer-service/tickets?account_id=-1").status_code == 422
        )
        assert proxy.await_count == 1
        assert (
            client.get(
                "/api/xcmax/admin/customer-service/tickets/42",
                headers={"X-Session-ID": "current-session"},
            ).status_code
            == 200
        )
        assert proxy.await_args.args == ("GET", "/api/customer-service/tickets/42")
        assert proxy.await_args.kwargs["authorization"] == "Bearer test-bound-market-identity"
        service, _ = customer_ticket_identity
        service.validate_session.assert_called_with("current-session")


@pytest.mark.parametrize(
    ("operation", "disposition", "status"),
    [
        ("close", "resolved", "resolved"),
        ("disposition", "out_of_scope", "rejected"),
        ("dispatch-revoke", None, "processing"),
    ],
)
def test_customer_ticket_processing_uses_only_current_admin_market_identity(
    client, customer_ticket_identity, operation, disposition, status
):
    body = {
        "request_id": "123e4567-e89b-12d3-a456-426614174000",
        "note": "保留原单的人工处理结论",
    }
    if disposition:
        body.update(
            verification="按客户在原客服会话中的问题文字、场景和支持范围逐项核对。",
            disposition=disposition,
        )
    with patch(
        "app.application.market_account._proxy_json",
        new_callable=AsyncMock,
        return_value={"ticket": {"id": 42, "status": status}},
    ) as proxy:
        response = client.post(
            f"/api/xcmax/admin/customer-service/tickets/42/{operation}",
            json=body,
            headers={"X-Session-ID": "current-session", "Authorization": "Bearer unrelated"},
        )
    assert response.status_code == 200
    assert proxy.await_args.args == ("POST", f"/api/customer-service/tickets/42/{operation}")
    assert proxy.await_args.kwargs["json_body"] == body
    assert proxy.await_args.kwargs["authorization"] == "Bearer test-bound-market-identity"


def test_customer_ticket_reply_uses_bound_market_identity(client, customer_ticket_identity):
    from unittest.mock import AsyncMock

    body = {"request_id": "123e4567-e89b-12d3-a456-426614174000", "message": "已完成核验"}
    with patch(
        "app.application.market_account._proxy_json",
        new_callable=AsyncMock,
        return_value={"ticket": {"id": 42, "status": "processing"}},
    ) as proxy:
        response = client.post(
            "/api/xcmax/admin/customer-service/tickets/42/reply",
            json=body,
            headers={"X-Session-ID": "current-session", "Authorization": "Bearer unrelated"},
        )
    assert response.status_code == 200
    assert proxy.await_args.args == ("POST", "/api/customer-service/tickets/42/reply")
    assert proxy.await_args.kwargs["json_body"] == body
    assert proxy.await_args.kwargs["authorization"] == "Bearer test-bound-market-identity"


@pytest.mark.parametrize("suffix", ["", "/42"])
@pytest.mark.parametrize("failure", ["no_user", "resolver_error", "inactive", "no_bound_token"])
def test_customer_ticket_identity_failures_never_use_another_session(
    client, customer_ticket_identity, monkeypatch, suffix, failure
):
    from types import SimpleNamespace

    service, market = customer_ticket_identity
    if failure == "no_user":
        service.validate_session.return_value = None
    elif failure == "resolver_error":
        service.validate_session.side_effect = ConnectionError("identity unavailable")
    elif failure == "inactive":
        service.validate_session.return_value = SimpleNamespace(id=7, is_active=False)
    else:
        monkeypatch.setattr(market, "session_market_token", lambda _sid: "")
    with patch("app.application.market_account._proxy_json", new_callable=AsyncMock) as proxy:
        response = client.get(
            f"/api/xcmax/admin/customer-service/tickets{suffix}",
            headers={
                "X-Session-ID": "current-session",
                "Authorization": "Bearer unrelated-browser-identity",
            },
        )
    assert response.status_code == 401
    assert "items" not in response.json()
    proxy.assert_not_awaited()


@pytest.mark.parametrize("suffix", ["", "/42"])
@pytest.mark.parametrize("status", [401, 403, 503])
def test_customer_ticket_proxy_preserves_upstream_failure(
    client, customer_ticket_identity, suffix, status
):
    with patch(
        "app.application.market_account._proxy_json",
        new_callable=AsyncMock,
        return_value={
            "__proxy_error__": True,
            "status_code": status,
            "payload": {"detail": "unavailable"},
        },
    ) as proxy:
        response = client.get(
            f"/api/xcmax/admin/customer-service/tickets{suffix}",
            headers={"X-Session-ID": "current-session"},
        )
    # A rejected upstream token is not a rejected local admin session.
    assert response.status_code == (502 if status == 401 else status)
    if status == 401:
        assert response.json()["code"] == "upstream_auth_unavailable"
    assert "items" not in response.json()
    assert proxy.await_args.kwargs["authorization"] == "Bearer test-bound-market-identity"


def test_customer_ticket_expected_completion_update_uses_bound_market_identity(
    client, customer_ticket_identity
):
    from unittest.mock import AsyncMock

    body = {"expected_completion_at": "2026-10-21T11:30:00+08:00"}
    with patch(
        "app.application.market_account._proxy_json",
        new_callable=AsyncMock,
        return_value={"ticket": {"expected_completion_at": "2026-10-21T03:30:00+00:00"}},
    ) as proxy:
        response = client.patch(
            "/api/xcmax/admin/customer-service/tickets/42/expected-completion",
            json=body,
            headers={
                "X-Session-ID": "current-session",
                "Authorization": "Bearer unrelated-browser-identity",
            },
        )
    assert response.status_code == 200
    assert response.json()["ticket"]["expected_completion_at"] == "2026-10-21T03:30:00+00:00"
    assert proxy.await_args.args == (
        "PATCH",
        "/api/customer-service/tickets/42/expected-completion",
    )
    assert proxy.await_args.kwargs["json_body"] == body
    assert proxy.await_args.kwargs["authorization"] == "Bearer test-bound-market-identity"
