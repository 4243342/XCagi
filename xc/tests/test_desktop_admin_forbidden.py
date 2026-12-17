"""仅本机隔离视图内的在线管理员可登录，平台管理操作保持隔离。"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from app.application.desktop_admin_gate import (
    DESKTOP_ADMIN_FORBIDDEN_CODE,
    DESKTOP_ADMIN_FORBIDDEN_MESSAGE,
    assert_desktop_allows_session,
    assert_desktop_allows_session_id,
    forbidden_payload,
    is_desktop_admin_api_path,
)
from app.application.desktop_admin_gate import (
    reject_admin_on_desktop as _reject_admin_on_desktop,
)


def test_reject_admin_on_desktop_noop_for_enterprise() -> None:
    assert _reject_admin_on_desktop(session_id="s1", account_kind="enterprise") is None


def test_reject_admin_on_desktop_noop_when_not_desktop() -> None:
    with patch(
        "app.application.desktop_admin_gate.is_desktop_runtime",
        return_value=False,
    ):
        assert _reject_admin_on_desktop(session_id="s1", account_kind="admin") is None


def test_reject_admin_on_desktop_deletes_session() -> None:
    sm = MagicMock()
    with (
        patch(
            "app.application.desktop_admin_gate.is_desktop_runtime",
            return_value=True,
        ),
        patch(
            "app.infrastructure.session.get_session_manager",
            return_value=sm,
        ),
    ):
        denied = _reject_admin_on_desktop(session_id="sid-admin", account_kind="admin")
    assert denied is not None
    assert denied["success"] is False
    assert denied["error"]["code"] == DESKTOP_ADMIN_FORBIDDEN_CODE
    assert DESKTOP_ADMIN_FORBIDDEN_MESSAGE in denied["message"]
    sm.delete_session.assert_called_once_with("sid-admin")


def test_assert_desktop_allows_session_deletes_admin() -> None:
    sm = MagicMock()
    with (
        patch("app.application.desktop_admin_gate.is_desktop_runtime", return_value=True),
        patch("app.infrastructure.session.get_session_manager", return_value=sm),
    ):
        denied = assert_desktop_allows_session({"account_kind": "admin"}, session_id="legacy-admin")
    assert denied is not None
    assert denied["error"]["code"] == DESKTOP_ADMIN_FORBIDDEN_CODE
    sm.delete_session.assert_called_once_with("legacy-admin")


def test_assert_desktop_allows_session_id_loads_meta() -> None:
    sm = MagicMock()
    with (
        patch("app.application.desktop_admin_gate.is_desktop_runtime", return_value=True),
        patch(
            "app.application.session_account_meta.load_session_account_meta",
            return_value={"account_kind": "admin"},
        ),
        patch("app.infrastructure.session.get_session_manager", return_value=sm),
    ):
        denied = assert_desktop_allows_session_id("sid-x")
    assert denied is not None
    sm.delete_session.assert_called_once_with("sid-x")


def test_auth_permission_admin_shell_blocked_on_desktop_mode() -> None:
    from app.application.auth_permission_resolver import resolve_permissions

    with patch("app.application.desktop_admin_gate.is_desktop_runtime", return_value=True):
        decision = resolve_permissions(
            user=MagicMock(account_kind="admin", tier="admin", role="admin"),
            account_kind="admin",
            session_meta={},
            route="/api/auth/me",
        )
    assert decision["admin_shell_blocked"] is True
    assert decision["allowed"] is False


def test_desktop_admin_api_path_prefixes() -> None:
    assert is_desktop_admin_api_path("/api/admin/foo")
    assert is_desktop_admin_api_path("/api/xcmax/admin/modules")
    assert is_desktop_admin_api_path("/api/mobile/v1/admin/employees")
    assert not is_desktop_admin_api_path("/api/auth/me")
    assert not is_desktop_admin_api_path("/api/xcmax/sync/status")


def test_forbidden_payload_shape() -> None:
    body = forbidden_payload()
    assert body["error"]["code"] == DESKTOP_ADMIN_FORBIDDEN_CODE
    assert body["valid"] is False


def test_local_admin_requires_host_and_current_market_identity() -> None:
    from app.application.desktop_admin_gate import local_admin_request, verified_local_admin

    meta = {"account_kind": "admin", "market_user_id": 41, "market_is_admin": True}
    with patch("app.application.session_account_meta.load_session_account_meta", return_value=meta) as load:
        assert not verified_local_admin("s")
        token = local_admin_request.set(True)
        try:
            assert verified_local_admin("s")
            load.assert_called_once_with("s", require_current_admin=True)
            meta["impersonating_market_user_id"] = 8
            assert not verified_local_admin("s")
            meta.update(impersonating_market_user_id=None, market_user_id=None)
            assert not verified_local_admin("s")
        finally:
            local_admin_request.reset(token)
        assert not local_admin_request.get()


@pytest.mark.asyncio
async def test_signed_console_reads_use_only_current_market_session(monkeypatch):
    import hmac
    from unittest.mock import AsyncMock

    import httpx
    from fastapi import FastAPI

    from app.fastapi_routes.xcmax_admin import router
    from app.middleware.desktop_admin_gate import DesktopAdminForbiddenMiddleware

    app = FastAPI()
    app.include_router(router)
    app.add_middleware(DesktopAdminForbiddenMiddleware)
    key = b"x" * 64
    meta = {"account_kind": "admin", "market_is_admin": True, "market_user_id": 41}
    resolve = AsyncMock(return_value="test-bound")
    proxy = AsyncMock(return_value={"items": []})
    monkeypatch.setattr("app.application.desktop_admin_gate.is_desktop_runtime", lambda: True)
    monkeypatch.setattr("app.application.desktop_consent._host_key", lambda: key)
    monkeypatch.setattr("app.application.session_account_meta.load_session_account_meta", lambda *a, **kw: meta)
    monkeypatch.setattr("app.application.market_account.resolve_valid_market_access_token", resolve)
    monkeypatch.setattr("app.application.market_account._proxy_json", proxy)

    def signed(url, method="GET"):
        payload = f"xcagi-admin-v1:{method}:/api/xcmax/{url.partition('?')[0]}"
        return {"X-XCAGI-Local-Admin": hmac.digest(key, payload.encode(), "sha256").hex(), "X-Session-ID": "current"}

    users = "admin/market/users"
    roster = users + "?limit=200&offset=0&is_enterprise=true"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1/api/xcmax/") as c:
        for url, upstream in (
            (users, "/api/admin/users"),
            ("admin/market/commerce/orders", "/api/admin/commerce/orders"),
            ("admin/market/commerce/refunds/pending", "/api/admin/commerce/refunds/pending"),
            ("market-proxy/admin/catalog?limit=8", "/api/admin/catalog?limit=8"),
            ("market-proxy/scheduler/runtime", "/api/scheduler/runtime"),
            ("market-proxy/admin/employee-autonomy/execution-coverage", "/api/admin/employee-autonomy/execution-coverage"),
            ("ops/jobs", "/api/ops/orchestrate/jobs?limit=20"),
            (roster, "/api/admin/users?limit=200&offset=0&is_enterprise=true"),
            ("admin/customer-deliveries/standard", "/api/admin/customer-deliveries/standard?limit=500"),
            ("admin/customer-deliveries/trial", "/api/admin/customer-deliveries/trial?limit=500"),
            ("market-proxy/customer-service/custom-deliveries?limit=100", "/api/customer-service/custom-deliveries?limit=100"),
        ):
            assert (await c.get(url)).status_code == 403
            assert (await c.get(url, headers=signed(url))).status_code == 200
            resolve.assert_called_with("current", allow_latest=False)
            assert proxy.await_args.args == ("GET", upstream)
            assert proxy.await_args.kwargs["authorization"] == "Bearer test-bound"
        for url in ("market-proxy/admin/users", "market-proxy/llm/admin/platform-model-config/private",
                    "admin/impersonate", "admin/market/users/2/wallet/credit", "admin/deploy/push"):
            assert (await c.get(url, headers=signed(url))).status_code == 403
        assert (await c.get(users + "?is_enterprise=false", headers=signed(users))).status_code == 403
        assert (await c.get(roster + "&is_enterprise=false", headers=signed(roster))).status_code == 403
        assert (await c.post(users, headers=signed(users, "POST"))).status_code == 403
        assert (await c.get(roster, headers=signed("admin/customer-deliveries/trial"))).status_code == 403
        meta["impersonating_market_user_id"] = 42
        assert (await c.get(roster, headers=signed(roster))).status_code == 403
        meta.update(impersonating_market_user_id=None, market_is_admin=False)
        assert (await c.get(users, headers=signed(users))).status_code == 403
        assert proxy.await_count == resolve.await_count == 11


def test_console_page_loads_are_scoped_to_get():
    from starlette.requests import Request

    from app.application.desktop_admin_gate import console_read

    paths = """
        admin/autonomy/maintenance admin/autonomy/health admin/autonomy/overview admin/autonomy/github-items
        admin/autonomy/cross-tier-gate admin/autonomy/audit-cross-tier admin/remote-status admin/modules
        admin/deploy/check admin/digest-identity admin/daily-digests admin/customer-service/tickets
        admin/market/commerce/orders admin/market/commerce/refunds/pending local/ops/self-maintenance/status
        ops/closure-status ops/jobs ops/founder-autonomy sync/stream market-proxy/admin/catalog
        market-proxy/scheduler/runtime market-proxy/admin/employee-autonomy/execution-coverage
    """
    for path in ["/api/ops/autonomy/work-orders", *("/api/xcmax/" + p for p in paths.split())]:
        for method in ("GET", "POST", "PUT", "PATCH", "DELETE"):
            request = Request({"type": "http", "method": method, "path": path, "headers": []})
            assert console_read(request) is (method == "GET"), (path, method)
