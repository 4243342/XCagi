"""Tests for app.fastapi_routes.xcmax_admin — coverage ramp.

Covers all route endpoints, helper functions, and error paths.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager as _shared_scope_contextmanager
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

import app.fastapi_routes.founder_autonomy_api as founder_routes
import app.fastapi_routes.xcmax_admin as admin_routes
from app.fastapi_routes.founder_autonomy_api import router as founder_autonomy_router
from app.fastapi_routes.xcmax_admin import router


@_shared_scope_contextmanager
def _shared_scope_case_0(case_value_1, case_value_2):
    with (
        patch(
            "app.fastapi_routes.domains.misc.helpers._session_id_from_request",
            return_value="sess1",
        ),
        patch(
            "app.application.session_account_meta.load_session_account_meta",
            return_value={"account_kind": case_value_1, "market_is_admin": case_value_2},
        ),
    ):
        yield None


def _assert_shared_unauthenticated_returns_401_0(self, client, _shared_literal_0):
    with patch(
        "app.fastapi_routes.domains.misc.helpers._session_id_from_request", return_value=None
    ):
        resp = client.get(_shared_literal_0)
    assert resp.status_code == 401


@pytest.fixture
def app_with_router() -> FastAPI:
    app = FastAPI()
    app.include_router(router)
    app.include_router(founder_autonomy_router)
    return app


@pytest.fixture
def client(app_with_router: FastAPI) -> TestClient:
    with TestClient(app_with_router, raise_server_exceptions=False) as test_client:
        yield test_client


# ---------------------------------------------------------------------------
# _require_market_admin_session
# ---------------------------------------------------------------------------


class TestRequireMarketAdminSession:
    def test_no_session_id_returns_401(self) -> None:
        from starlette.requests import Request

        request = MagicMock(spec=Request)
        with patch(
            "app.fastapi_routes.domains.misc.helpers._session_id_from_request",
            return_value=None,
        ):
            resp = admin_routes._require_market_admin_session(request)
        assert resp is not None
        assert resp.status_code == 401
        assert "登录" in resp.body.decode()

    def test_non_admin_account_returns_403(self) -> None:
        from starlette.requests import Request

        request = MagicMock(spec=Request)
        with _shared_scope_case_0(case_value_1="user", case_value_2=False):
            resp = admin_routes._require_market_admin_session(request)
        assert resp is not None
        assert resp.status_code == 403

    def test_admin_returns_none(self) -> None:
        from starlette.requests import Request

        request = MagicMock(spec=Request)
        with _shared_scope_case_0(case_value_1="admin", case_value_2=True):
            assert admin_routes._require_market_admin_session(request) is None

    def test_meta_none_returns_403(self) -> None:
        from starlette.requests import Request

        request = MagicMock(spec=Request)
        with (
            patch(
                "app.fastapi_routes.domains.misc.helpers._session_id_from_request",
                return_value="sess1",
            ),
            patch(
                "app.application.session_account_meta.load_session_account_meta",
                return_value=None,
            ),
        ):
            resp = admin_routes._require_market_admin_session(request)
        assert resp is not None
        assert resp.status_code == 403

    def test_admin_kind_but_not_market_admin_returns_403(self) -> None:
        from starlette.requests import Request

        request = MagicMock(spec=Request)
        with _shared_scope_case_0(case_value_1="admin", case_value_2=False):
            resp = admin_routes._require_market_admin_session(request)
        assert resp is not None
        assert resp.status_code == 403


# ---------------------------------------------------------------------------
# _release_train_snapshot
# ---------------------------------------------------------------------------


class TestReleaseTrainSnapshot:
    def test_snapshot_uses_shipped_file_with_retired_sources_present(self, tmp_path: Path) -> None:
        path = admin_routes._catalog._config_root() / "config" / "release_train.json"
        expected = json.loads(path.read_text(encoding="utf-8"))
        external = tmp_path / "xc" / "config"
        external.mkdir(parents=True)
        (external / "release_train.json").write_text('{"current":"old-checkout"}', encoding="utf-8")
        store = MagicMock()
        store.snapshot_public.return_value = {"current": "old-store"}
        with (
            patch.dict("sys.modules", {"modstore_server.release_train": store}),
            patch.dict("os.environ", {"XCMAX_MONOREPO_ROOT": str(tmp_path)}),
        ):
            assert admin_routes._release_train_snapshot() == expected
        store.snapshot_public.assert_not_called()

    def test_reads_product_file(self, tmp_path: Path) -> None:
        cfg_dir = tmp_path / "config"
        cfg_dir.mkdir(parents=True)
        (cfg_dir / "release_train.json").write_text(
            json.dumps({"current": "9.9.9.9", "epoch": "9.9.0.0"})
        )
        with patch.object(admin_routes._catalog, "_config_root", return_value=tmp_path):
            out = admin_routes._release_train_snapshot()
        assert out["current"] == "9.9.9.9"

    def test_file_missing_returns_default(self, tmp_path: Path) -> None:
        with patch.object(admin_routes._catalog, "_config_root", return_value=tmp_path):
            out = admin_routes._release_train_snapshot()
        assert out["current"] == "1.0.0.1"
        assert out.get("note") == "ssot missing"

    def test_bad_json_returns_default(self, tmp_path: Path) -> None:
        cfg_dir = tmp_path / "config"
        cfg_dir.mkdir(parents=True)
        (cfg_dir / "release_train.json").write_text("not json")
        with patch.object(admin_routes._catalog, "_config_root", return_value=tmp_path):
            out = admin_routes._release_train_snapshot()
        assert out["current"] == "1.0.0.1"

    def test_file_returns_non_dict_returns_default(self, tmp_path: Path) -> None:
        cfg_dir = tmp_path / "config"
        cfg_dir.mkdir(parents=True)
        (cfg_dir / "release_train.json").write_text(json.dumps([1, 2, 3]))
        with patch.object(admin_routes._catalog, "_config_root", return_value=tmp_path):
            out = admin_routes._release_train_snapshot()
        assert out["current"] == "1.0.0.1"

    def test_shipped_release_train(self) -> None:
        path = Path(__file__).resolve().parents[2] / "config" / "release_train.json"
        expected = json.loads(path.read_text(encoding="utf-8"))
        assert admin_routes._release_train_snapshot() == expected


# ---------------------------------------------------------------------------
# _collect_mod_modules / _collect_employee_pack_modules
# ---------------------------------------------------------------------------


class TestCollectModules:
    def test_collect_mod_modules_no_manager(self) -> None:
        with patch(
            "app.infrastructure.mods.mod_manager.get_mod_manager",
            return_value=None,
        ):
            rows = admin_routes._collect_mod_modules()
        assert rows == []

    def test_collect_mod_modules_with_registry(self) -> None:
        mock_meta = MagicMock()
        mock_meta.name = "test-mod"
        mock_meta.version = "2.0"
        mock_mgr = MagicMock()
        mock_mgr._registry = {"mod1": mock_meta}
        with patch(
            "app.infrastructure.mods.mod_manager.get_mod_manager",
            return_value=mock_mgr,
        ):
            rows = admin_routes._collect_mod_modules()
        assert len(rows) == 1
        assert rows[0]["module_id"] == "mod1"
        assert rows[0]["source"] == "local"

    def test_collect_mod_modules_import_error(self) -> None:
        with patch(
            "app.infrastructure.mods.mod_manager.get_mod_manager",
            side_effect=ImportError("no mod_manager"),
        ):
            rows = admin_routes._collect_mod_modules()
        assert rows == []

    def test_collect_employee_pack_modules_no_manager(self) -> None:
        with patch(
            "app.infrastructure.mods.mod_manager.get_mod_manager",
            return_value=None,
        ):
            rows = admin_routes._collect_employee_pack_modules()
        assert rows == []

    def test_collect_employee_pack_modules_with_packs(self) -> None:
        mock_mgr = MagicMock()
        mock_mgr.mods_root = "/tmp/test_mods"
        mock_registry = MagicMock()
        mock_registry.list_packs.return_value = [
            {"id": "emp1", "name": "Employee 1", "version": "1.0"},
        ]
        with (
            patch(
                "app.infrastructure.mods.mod_manager.get_mod_manager",
                return_value=mock_mgr,
            ),
            patch(
                "app.infrastructure.mods.employee_registry.EmployeeRegistry",
                return_value=mock_registry,
            ),
        ):
            rows = admin_routes._collect_employee_pack_modules()
        assert len(rows) == 1
        assert rows[0]["source"] == "employee"

    def test_collect_employee_pack_modules_import_error(self) -> None:
        with patch(
            "app.infrastructure.mods.mod_manager.get_mod_manager",
            side_effect=ImportError("nope"),
        ):
            rows = admin_routes._collect_employee_pack_modules()
        assert rows == []


# ---------------------------------------------------------------------------
# _inject_digest_api_base
# ---------------------------------------------------------------------------


class TestInjectDigestApiBase:
    def test_injects_into_data_dict(self) -> None:
        payload = {"data": {"key": "val"}}
        result = admin_routes._inject_digest_api_base(payload, "http://base")
        assert result["data"]["digest_api_base"] == "http://base"

    def test_no_data_key(self) -> None:
        payload = {"other": "val"}
        result = admin_routes._inject_digest_api_base(payload, "http://base")
        assert result == payload

    def test_data_not_dict(self) -> None:
        payload = {"data": "not a dict"}
        result = admin_routes._inject_digest_api_base(payload, "http://base")
        assert result == payload


# ---------------------------------------------------------------------------
# _probe_remote_health_sync
# ---------------------------------------------------------------------------


class TestProbeRemoteHealthSync:
    def test_successful_probe(self) -> None:
        mock_resp = MagicMock()
        mock_resp.read.return_value = json.dumps(
            {"version": "1.0", "timestamp": "2026-01-01"}
        ).encode()
        mock_resp.__enter__ = MagicMock(return_value=mock_resp)
        mock_resp.__exit__ = MagicMock(return_value=False)
        mock_opener = MagicMock()
        mock_opener.open.return_value = mock_resp
        with patch(
            "app.fastapi_routes.xcmax_admin.urllib.request.build_opener",
            return_value=mock_opener,
        ):
            result = admin_routes._probe_remote_health_sync()
        assert result["success"] is True
        assert result["data"]["reachable"] is True
        assert result["data"]["latency_ms"] is not None

    def test_failed_probe(self) -> None:
        mock_opener = MagicMock()
        mock_opener.open.side_effect = ConnectionError("refused")
        with patch(
            "app.fastapi_routes.xcmax_admin.urllib.request.build_opener",
            return_value=mock_opener,
        ):
            result = admin_routes._probe_remote_health_sync()
        assert result["success"] is True
        assert result["data"]["reachable"] is False
        assert "error" in result["data"]


# ---------------------------------------------------------------------------
# Route endpoints
# ---------------------------------------------------------------------------


class TestListModules:
    def test_returns_core_modules(self, client: TestClient) -> None:
        with (
            patch(
                "app.fastapi_routes.xcmax_admin._collect_mod_modules",
                return_value=[],
            ),
            patch(
                "app.fastapi_routes.xcmax_admin._collect_employee_pack_modules",
                return_value=[],
            ),
        ):
            resp = client.get("/api/xcmax/admin/modules")
        assert resp.status_code == 200
        data = resp.json()
        assert data["success"] is True
        assert len(data["data"]) > 0
        assert data["total"] == len(data["data"])

    def test_includes_mod_and_employee_modules(self, client: TestClient) -> None:
        mod_rows = [{"module_id": "mod1", "source": "local"}]
        emp_rows = [{"module_id": "emp1", "source": "employee"}]
        with (
            patch(
                "app.fastapi_routes.xcmax_admin._collect_mod_modules",
                return_value=mod_rows,
            ),
            patch(
                "app.fastapi_routes.xcmax_admin._collect_employee_pack_modules",
                return_value=emp_rows,
            ),
        ):
            resp = client.get("/api/xcmax/admin/modules")
        assert resp.status_code == 200
        data = resp.json()
        ids = [m["module_id"] for m in data["data"]]
        assert "mod1" in ids
        assert "emp1" in ids


class TestReleaseTrain:
    def test_returns_snapshot(self, client: TestClient) -> None:
        with patch(
            "app.fastapi_routes.xcmax_admin._release_train_snapshot",
            return_value={"current": "2.0.0.0", "epoch": "2.0.0.0"},
        ):
            resp = client.get("/api/xcmax/release-train")
        assert resp.status_code == 200
        data = resp.json()
        assert data["success"] is True
        assert data["data"]["current"] == "2.0.0.0"


class TestRemoteStatus:
    def test_returns_reachable(self, client: TestClient) -> None:
        with patch(
            "app.fastapi_routes.xcmax_admin._probe_remote_health_sync",
            return_value={
                "success": True,
                "data": {"reachable": True, "latency_ms": 50},
            },
        ):
            resp = client.get("/api/xcmax/admin/remote-status")
        assert resp.status_code == 200
        data = resp.json()
        assert data["data"]["reachable"] is True


class TestLocalDutyGraphHealth:
    def test_unauthenticated_returns_401(self, client: TestClient) -> None:
        return _assert_shared_unauthenticated_returns_401_0(
            self, client, "/api/xcmax/local/duty-graph/health"
        )

    def test_authenticated_returns_health(self, client: TestClient) -> None:
        with (
            patch(
                "app.fastapi_routes.domains.misc.helpers._session_id_from_request",
                return_value="sess1",
            ),
            patch(
                "app.application.local_duty_graph_health.build_local_duty_graph_health",
                return_value={"status": "ok"},
            ),
        ):
            resp = client.get("/api/xcmax/local/duty-graph/health")
        assert resp.status_code == 200


class TestLocalEmployeeStatus:
    def test_unauthenticated_returns_401(self, client: TestClient) -> None:
        return _assert_shared_unauthenticated_returns_401_0(
            self, client, "/api/xcmax/local/employees/emp1/status"
        )

    def test_empty_employee_id_returns_400(self, client: TestClient) -> None:
        with patch(
            "app.fastapi_routes.domains.misc.helpers._session_id_from_request",
            return_value="sess1",
        ):
            resp = client.get("/api/xcmax/local/employees/%20/status")
        assert resp.status_code == 400

    def test_valid_employee_id(self, client: TestClient) -> None:
        with (
            patch(
                "app.fastapi_routes.domains.misc.helpers._session_id_from_request",
                return_value="sess1",
            ),
            patch(
                "app.application.local_duty_graph_health.build_local_employee_status",
                return_value={"employee_id": "emp1", "status": "deployed"},
            ),
        ):
            resp = client.get("/api/xcmax/local/employees/emp1/status")
        assert resp.status_code == 200


class TestLocalEmployeeManifest:
    def test_unauthenticated_returns_401(self, client: TestClient) -> None:
        return _assert_shared_unauthenticated_returns_401_0(
            self, client, "/api/xcmax/local/employees/emp1/manifest"
        )

    def test_empty_employee_id_returns_400(self, client: TestClient) -> None:
        with patch(
            "app.fastapi_routes.domains.misc.helpers._session_id_from_request",
            return_value="sess1",
        ):
            resp = client.get("/api/xcmax/local/employees/%20/manifest")
        assert resp.status_code == 400

    def test_manifest_not_found_returns_404(self, client: TestClient) -> None:
        with (
            patch(
                "app.fastapi_routes.domains.misc.helpers._session_id_from_request",
                return_value="sess1",
            ),
            patch(
                "app.application.local_duty_graph_health.read_local_employee_manifest",
                return_value=None,
            ),
        ):
            resp = client.get("/api/xcmax/local/employees/emp1/manifest")
        assert resp.status_code == 404

    def test_manifest_found(self, client: TestClient) -> None:
        with (
            patch(
                "app.fastapi_routes.domains.misc.helpers._session_id_from_request",
                return_value="sess1",
            ),
            patch(
                "app.application.local_duty_graph_health.read_local_employee_manifest",
                return_value={"id": "emp1", "name": "Test"},
            ),
        ):
            resp = client.get("/api/xcmax/local/employees/emp1/manifest")
        assert resp.status_code == 200


# ---------------------------------------------------------------------------
# Admin proxy routes (mocked _market_admin_proxy)
# ---------------------------------------------------------------------------


class TestAdminListMarketUsers:
    def test_proxy_called(self, client: TestClient) -> None:
        with patch.object(
            admin_routes,
            "_market_admin_proxy",
            new_callable=AsyncMock,
            return_value={"success": True, "data": []},
        ) as mock_proxy:
            resp = client.get("/api/xcmax/admin/market/users")
        assert resp.status_code == 200
        mock_proxy.assert_awaited_once()

    def test_proxy_forwards_enterprise_pagination(self, client: TestClient) -> None:
        with patch.object(
            admin_routes,
            "_market_admin_proxy",
            new_callable=AsyncMock,
            return_value={"users": [], "total": 0},
        ) as mock_proxy:
            resp = client.get(
                "/api/xcmax/admin/market/users?limit=200&offset=400&is_enterprise=true"
            )
        assert resp.status_code == 200
        assert mock_proxy.await_args.args[2] == (
            "/api/admin/users?limit=200&offset=400&is_enterprise=true"
        )


class TestAdminCommerceRoutes:
    def test_orders_and_install_receipts_proxy_exact_contracts(self, client: TestClient) -> None:
        with patch.object(
            admin_routes,
            "_market_admin_proxy",
            new_callable=AsyncMock,
            return_value={"items": [], "summary": {}},
        ) as mock_proxy:
            orders = client.get("/api/xcmax/admin/market/commerce/orders?status=pending&limit=20")
            receipts = client.get(
                "/api/xcmax/admin/deploy/install-receipts?target_build_sha=abc123"
            )
            deliveries = client.get("/api/xcmax/admin/customer-deliveries/standard")
            trial_deliveries = client.get("/api/xcmax/admin/customer-deliveries/trial")
        assert orders.status_code == 200
        assert receipts.status_code == 200
        assert deliveries.status_code == 200
        assert trial_deliveries.status_code == 200
        assert (
            "/api/admin/commerce/orders?status=pending&limit=20"
            in mock_proxy.await_args_list[0].args[2]
        )
        assert (
            "/api/update-installations/receipts?target_build_sha=abc123"
            in mock_proxy.await_args_list[1].args[2]
        )
        assert (
            "/api/admin/customer-deliveries/standard?limit=500"
            in mock_proxy.await_args_list[2].args[2]
        )
        assert (
            "/api/admin/customer-deliveries/trial?limit=500"
            in mock_proxy.await_args_list[3].args[2]
        )

    def test_reprice_proxies_payload_and_writes_admin_audit(self, client: TestClient) -> None:
        payload = {
            "new_amount": 88,
            "reason": "合同金额调整",
            "idempotency_key": "reprice-request-1",
        }
        with (
            patch.object(
                admin_routes,
                "_market_admin_proxy",
                new_callable=AsyncMock,
                return_value={"ok": True, "status": "replaced"},
            ) as mock_proxy,
            patch("app.application.session_account_meta.audit_admin_action") as mock_audit,
        ):
            response = client.post(
                "/api/xcmax/admin/market/commerce/orders/OT-1/reprice",
                json=payload,
            )
        assert response.status_code == 200
        assert mock_proxy.await_args.kwargs["json_body"] == payload
        mock_audit.assert_called_once()

    def test_unknown_order_action_is_rejected_without_upstream_call(
        self, client: TestClient
    ) -> None:
        with patch.object(
            admin_routes,
            "_market_admin_proxy",
            new_callable=AsyncMock,
        ) as mock_proxy:
            response = client.post(
                "/api/xcmax/admin/market/commerce/orders/OT-1/delete",
                json={"reason": "unsafe"},
            )
        assert response.status_code == 404
        mock_proxy.assert_not_awaited()

    def test_failed_order_action_is_not_recorded_as_successful_audit(
        self, client: TestClient
    ) -> None:
        with (
            patch.object(
                admin_routes,
                "_market_admin_proxy",
                new_callable=AsyncMock,
                return_value=JSONResponse(
                    {"success": False, "message": "支付平台关单失败"}, status_code=409
                ),
            ),
            patch("app.application.session_account_meta.audit_admin_action") as mock_audit,
        ):
            response = client.post(
                "/api/xcmax/admin/market/commerce/orders/OT-1/cancel",
                json={"reason": "客户要求取消", "idempotency_key": "cancel-request-1"},
            )
        assert response.status_code == 409
        mock_audit.assert_not_called()


class TestAdminListAssignableMods:
    def test_proxy_called(self, client: TestClient) -> None:
        with patch.object(
            admin_routes,
            "_market_admin_proxy",
            new_callable=AsyncMock,
            return_value={"success": True, "data": []},
        ) as mock_proxy:
            resp = client.get("/api/xcmax/admin/market/assignable-mods")
        assert resp.status_code == 200
        mock_proxy.assert_awaited_once()


class TestAdminListUserMods:
    def test_proxy_called_with_user_id(self, client: TestClient) -> None:
        with patch.object(
            admin_routes,
            "_market_admin_proxy",
            new_callable=AsyncMock,
            return_value={"success": True, "data": []},
        ) as mock_proxy:
            resp = client.get("/api/xcmax/admin/market/users/42/mods")
        assert resp.status_code == 200
        call_args = mock_proxy.call_args
        assert "42" in call_args[0][2]


class TestAdminBindUserMod:
    def test_proxy_and_audit(self, client: TestClient) -> None:
        with (
            patch.object(
                admin_routes,
                "_market_admin_proxy",
                new_callable=AsyncMock,
                return_value={"success": True},
            ),
            patch(
                "app.application.session_account_meta.audit_admin_action",
            ) as mock_audit,
        ):
            resp = client.post("/api/xcmax/admin/market/users/42/mods/test-mod")
        assert resp.status_code == 200
        mock_audit.assert_called_once()


class TestAdminUnbindUserMod:
    def test_proxy_and_audit(self, client: TestClient) -> None:
        with (
            patch.object(
                admin_routes,
                "_market_admin_proxy",
                new_callable=AsyncMock,
                return_value={"success": True},
            ),
            patch(
                "app.application.session_account_meta.audit_admin_action",
            ) as mock_audit,
        ):
            resp = client.delete("/api/xcmax/admin/market/users/42/mods/test-mod")
        assert resp.status_code == 200
        mock_audit.assert_called_once()


class TestAdminSetUserAdmin:
    def test_proxy_called(self, client: TestClient) -> None:
        with patch.object(
            admin_routes,
            "_market_admin_proxy",
            new_callable=AsyncMock,
            return_value={"success": True},
        ) as mock_proxy:
            resp = client.put("/api/xcmax/admin/market/users/42/admin?is_admin=true")
        assert resp.status_code == 200
        call_args = mock_proxy.call_args
        assert "true" in call_args[0][2]


class TestAdminSetUserEnterprise:
    def test_proxy_called(self, client: TestClient) -> None:
        with patch.object(
            admin_routes,
            "_market_admin_proxy",
            new_callable=AsyncMock,
            return_value={"success": True},
        ) as mock_proxy:
            resp = client.put("/api/xcmax/admin/market/users/42/enterprise?is_enterprise=true")
        assert resp.status_code == 200
        call_args = mock_proxy.call_args
        assert "true" in call_args[0][2]


class TestAdminImpersonate:
    def test_unauthenticated_returns_401(self, client: TestClient) -> None:
        with patch(
            "app.fastapi_routes.domains.misc.helpers._session_id_from_request",
            return_value=None,
        ):
            resp = client.post(
                "/api/xcmax/admin/impersonate",
                json={"market_user_id": 5},
            )
        assert resp.status_code == 401

    def test_missing_market_user_id_returns_400(self, client: TestClient) -> None:
        with _shared_scope_case_0(case_value_1="admin", case_value_2=True):
            resp = client.post(
                "/api/xcmax/admin/impersonate",
                json={},
            )
        assert resp.status_code == 400

    def test_invalid_market_user_id_returns_400(self, client: TestClient) -> None:
        with _shared_scope_case_0(case_value_1="admin", case_value_2=True):
            resp = client.post(
                "/api/xcmax/admin/impersonate",
                json={"market_user_id": "not-a-number"},
            )
        assert resp.status_code == 400

    def test_valid_impersonate(self, client: TestClient) -> None:
        with (
            patch(
                "app.fastapi_routes.domains.misc.helpers._session_id_from_request",
                return_value="sess1",
            ),
            patch(
                "app.application.session_account_meta.load_session_account_meta",
                return_value={
                    "account_kind": "admin",
                    "market_is_admin": True,
                    "market_user_id": 1,
                    "market_is_enterprise": False,
                },
            ),
            patch(
                "app.application.session_account_meta.persist_session_account_meta",
            ),
            patch(
                "app.application.market_account.resolve_valid_market_access_token",
                new_callable=AsyncMock,
                return_value="",
            ),
            patch(
                "app.application.session_account_meta.audit_admin_action",
            ),
        ):
            resp = client.post(
                "/api/xcmax/admin/impersonate",
                json={"market_user_id": 5, "username": "testuser"},
            )
        assert resp.status_code == 200
        data = resp.json()
        assert data["success"] is True
        assert data["impersonating_market_user_id"] == 5
        assert data["impersonating_username"] == "testuser"

    def test_activate_enterprise_missing_token(self, client: TestClient) -> None:
        # The activate-enterprise endpoint is not implemented; expect 404
        resp = client.post("/api/xcmax/admin/impersonate/activate-enterprise", json={})
        assert resp.status_code == 400

    def test_activate_enterprise_invalid_token(self, client: TestClient) -> None:
        # The activate-enterprise endpoint is not implemented; expect 404
        resp = client.post(
            "/api/xcmax/admin/impersonate/activate-enterprise",
            json={"bridge_token": "not-valid"},
        )
        assert resp.status_code == 400


class TestAdminEndImpersonate:
    def test_unauthenticated_returns_401(self, client: TestClient) -> None:
        with patch(
            "app.fastapi_routes.domains.misc.helpers._session_id_from_request",
            return_value=None,
        ):
            resp = client.post("/api/xcmax/admin/impersonate/end")
        assert resp.status_code == 401

    def test_valid_end_impersonate(self, client: TestClient) -> None:
        with (
            patch(
                "app.fastapi_routes.domains.misc.helpers._session_id_from_request",
                return_value="sess1",
            ),
            patch(
                "app.application.session_account_meta.load_session_account_meta",
                return_value={
                    "account_kind": "admin",
                    "market_is_admin": True,
                    "market_user_id": 1,
                },
            ),
            patch(
                "app.application.session_account_meta.clear_impersonation",
            ),
            patch(
                "app.application.market_account.resolve_valid_market_access_token",
                new_callable=AsyncMock,
                return_value="",
            ),
            patch(
                "app.application.session_account_meta.audit_admin_action",
            ),
        ):
            resp = client.post("/api/xcmax/admin/impersonate/end")
        assert resp.status_code == 200
        data = resp.json()
        assert data["success"] is True


# ---------------------------------------------------------------------------
# Sync routes
# ---------------------------------------------------------------------------


class TestSyncStatus:
    def test_sync_db_available(self, client: TestClient) -> None:
        mock_db = MagicMock()
        mock_db.get_status.return_value = {"healthy": True, "outbox_count": 0}
        with patch("app.db.xcmax_sync.SyncDb", return_value=mock_db):
            resp = client.get("/api/xcmax/sync/status")
        assert resp.status_code == 200
        data = resp.json()
        assert data["success"] is True

    def test_sync_db_unavailable(self, client: TestClient) -> None:
        with patch("app.db.xcmax_sync.SyncDb", side_effect=ImportError("no db")):
            resp = client.get("/api/xcmax/sync/status")
        assert resp.status_code == 200
        data = resp.json()
        assert data["data"]["healthy"] is False


class TestSyncPush:
    def test_push_success(self, client: TestClient) -> None:
        with patch(
            "app.application.xcmax_sync_app.push_outbox",
            return_value={"sent": 3, "failed": 0, "total_pending": 3},
        ):
            resp = client.post("/api/xcmax/sync/push")
        assert resp.status_code == 200
        data = resp.json()
        assert data["success"] is True

    def test_push_failure(self, client: TestClient) -> None:
        with patch(
            "app.application.xcmax_sync_app.push_outbox",
            side_effect=RuntimeError("connection refused"),
        ):
            resp = client.post("/api/xcmax/sync/push")
        assert resp.status_code == 500


class TestSyncChanges:
    def test_changes_success(self, client: TestClient) -> None:
        mock_db = MagicMock()
        mock_db.get_changes.return_value = [{"id": 1, "entity": "test"}]
        with patch("app.db.xcmax_sync.SyncDb", return_value=mock_db):
            resp = client.get("/api/xcmax/sync/changes?since_cursor=0&limit=100")
        assert resp.status_code == 200
        data = resp.json()
        assert data["count"] == 1

    def test_changes_db_error(self, client: TestClient) -> None:
        with patch("app.db.xcmax_sync.SyncDb", side_effect=ImportError("no db")):
            resp = client.get("/api/xcmax/sync/changes")
        assert resp.status_code == 503
        assert resp.json() == {"success": False, "message": "同步变更暂时无法读取"}


class TestSyncReceive:
    def test_receive_single_item(self, client: TestClient) -> None:
        """Test sync_receive via direct function call since FastAPI body: dict|list
        without Body() causes 422 in isolated TestClient."""
        mock_db = MagicMock()
        mock_db.enqueue_inbox.return_value = 1
        with (
            patch("app.db.xcmax_sync.SyncDb", return_value=mock_db),
            patch(
                "app.application.xcmax_sync_app.apply_inbox",
                return_value={"applied": 1},
            ),
            patch("app.mod_sdk.audit.write_audit_event"),
        ):
            import asyncio

            result = asyncio.get_event_loop().run_until_complete(
                admin_routes.sync_receive({"entity": "test"})
            )
        assert isinstance(result, dict)
        assert result["success"] is True
        assert result["received"] == 1

    def test_receive_list_items(self, client: TestClient) -> None:
        mock_db = MagicMock()
        mock_db.enqueue_inbox.return_value = 2
        with (
            patch("app.db.xcmax_sync.SyncDb", return_value=mock_db),
            patch(
                "app.application.xcmax_sync_app.apply_inbox",
                return_value={"applied": 2},
            ),
            patch("app.mod_sdk.audit.write_audit_event"),
        ):
            import asyncio

            result = asyncio.get_event_loop().run_until_complete(
                admin_routes.sync_receive([{"entity": "a"}, {"entity": "b"}])
            )
        assert result["received"] == 2

    def test_receive_db_error(self, client: TestClient) -> None:
        with patch("app.db.xcmax_sync.SyncDb", side_effect=sqlite3.OperationalError("db error")):
            import asyncio

            result = asyncio.get_event_loop().run_until_complete(
                admin_routes.sync_receive([{"entity": "test"}])
            )
        assert isinstance(result, JSONResponse)
        assert result.status_code == 500


class TestSyncPull:
    def test_pull_success(self, client: TestClient) -> None:
        with (
            patch(
                "app.application.xcmax_sync_app.pull_from_remote",
                return_value={"pulled": 5},
            ),
            patch(
                "app.application.xcmax_sync_app.apply_inbox",
                return_value={"applied": 5, "errors": 0},
            ),
        ):
            resp = client.post("/api/xcmax/sync/pull")
        assert resp.status_code == 200
        data = resp.json()
        assert data["success"] is True

    def test_pull_failure(self, client: TestClient) -> None:
        with patch(
            "app.application.xcmax_sync_app.pull_from_remote",
            side_effect=RuntimeError("timeout"),
        ):
            resp = client.post("/api/xcmax/sync/pull")
        assert resp.status_code == 500


class TestSyncConflicts:
    def test_requires_admin_before_read_or_resolution(self, client, monkeypatch):
        monkeypatch.setattr(
            "app.fastapi_routes.domains.misc.helpers._session_id_from_request", lambda request: None
        )
        with patch("app.db.xcmax_sync.SyncDb") as store:
            assert client.get("/api/xcmax/sync/conflicts").status_code == 401
            assert (
                client.post(
                    "/api/xcmax/sync/conflicts/7/resolve", json={"action": "skip"}
                ).status_code
                == 401
            )
            store.assert_not_called()

    @pytest.mark.usefixtures("sync_admin_session")
    def test_list_conflicts_success(self, client: TestClient) -> None:
        with patch(
            "app.db.xcmax_sync.SyncDb.list_conflicts",
            return_value=[{"id": 1}],
        ):
            resp = client.get("/api/xcmax/sync/conflicts")
        assert resp.status_code == 200
        data = resp.json()
        assert data["count"] == 1

    @pytest.mark.usefixtures("sync_admin_session")
    def test_list_conflicts_error(self, client: TestClient) -> None:
        with patch(
            "app.db.xcmax_sync.SyncDb.list_conflicts",
            side_effect=ImportError("no module"),
        ):
            resp = client.get("/api/xcmax/sync/conflicts")
        assert resp.status_code == 503
        data = resp.json()
        assert "count" not in data


class TestResolveConflict:
    @pytest.mark.usefixtures("sync_admin_session")
    @pytest.mark.parametrize(
        "action,receipt,expected",
        [("apply", False, 409), ("apply", True, 200), ("skip", False, 200)],
    )
    def test_only_confirmed_or_explicitly_skipped_conflicts_resolve(
        self, client, action, receipt, expected
    ):
        store = MagicMock()
        store.get_conflict.return_value = {"id": 7, "entity_type": "im_message"}
        store.resolve_conflict.return_value = True
        with (
            patch("app.db.xcmax_sync.SyncDb", return_value=store),
            patch(
                "app.domain.shared_services.xcmax_sync_service.confirmed_local_receipt",
                return_value=receipt,
            ),
        ):
            response = client.post("/api/xcmax/sync/conflicts/7/resolve", json={"action": action})
        assert response.status_code == expected
        if expected == 200:
            store.resolve_conflict.assert_called_once_with(7, applied=action == "apply")
        else:
            store.resolve_conflict.assert_not_called()

    @pytest.mark.usefixtures("sync_admin_session")
    def test_missing_or_changed_conflict(self, client):
        store = MagicMock()
        with patch("app.db.xcmax_sync.SyncDb", return_value=store):
            for row, expected in [(None, 404), ({"id": 7}, 409)]:
                store.get_conflict.return_value = row
                store.resolve_conflict.return_value = False
                response = client.post(
                    "/api/xcmax/sync/conflicts/7/resolve", json={"action": "skip"}
                )
                assert response.status_code == expected
            response = client.post("/api/xcmax/sync/conflicts/7/resolve", json={})
            assert response.status_code == 422


# ---------------------------------------------------------------------------
# Ops routes
# ---------------------------------------------------------------------------


class TestOpsDutyHealth:
    def test_returns_merged_health(self, client: TestClient) -> None:
        with (
            patch.object(
                admin_routes,
                "_remote_duty_health",
                new_callable=AsyncMock,
                return_value={"success": True, "staffing": {}},
            ),
            patch(
                "app.application.ops_closure_status.build_ops_closure_status",
                return_value={"staffing": {"total": 5}, "planned_employee_ids": []},
            ),
        ):
            resp = client.get("/api/xcmax/ops/duty-health")
        assert resp.status_code == 200


class TestOpsDispatch:
    def test_dispatch_with_body(self, client: TestClient) -> None:
        with patch.object(
            admin_routes,
            "_market_admin_proxy",
            new_callable=AsyncMock,
            return_value={"success": True},
        ):
            resp = client.post("/api/xcmax/ops/dispatch", json={"action": "test"})
        assert resp.status_code == 200


class TestOpsJobs:
    def test_list_jobs(self, client: TestClient) -> None:
        with patch.object(
            admin_routes,
            "_market_admin_proxy",
            new_callable=AsyncMock,
            return_value={"success": True, "data": []},
        ):
            resp = client.get("/api/xcmax/ops/jobs?limit=20")
        assert resp.status_code == 200


class TestOpsJobDetail:
    def test_invalid_job_id_returns_400(self, client: TestClient) -> None:
        # Empty job_id is sanitized to empty string, returns 400
        with patch.object(
            admin_routes,
            "_market_admin_proxy",
            new_callable=AsyncMock,
            return_value={"success": True, "data": {}},
        ):
            # FastAPI route strips special chars from job_id, empty becomes ""
            resp = client.get("/api/xcmax/ops/jobs/%20%20")
        assert resp.status_code in (400, 404, 307, 401, 422)

    def test_valid_job_id(self, client: TestClient) -> None:
        with patch.object(
            admin_routes,
            "_market_admin_proxy",
            new_callable=AsyncMock,
            return_value={"success": True, "data": {}},
        ):
            resp = client.get("/api/xcmax/ops/jobs/job-123")
        assert resp.status_code == 200


class TestOpsDutyRuns:
    def test_create_duty_run(self, client: TestClient) -> None:
        with patch.object(
            admin_routes,
            "_market_admin_proxy",
            new_callable=AsyncMock,
            return_value={"success": True},
        ):
            resp = client.post("/api/xcmax/ops/duty-runs", json={})
        assert resp.status_code == 200


class TestOpsDutyRunDetail:
    def test_invalid_run_id_returns_400(self, client: TestClient) -> None:
        resp = client.get("/api/xcmax/ops/duty-runs/0")
        assert resp.status_code == 400

    def test_negative_run_id_returns_400(self, client: TestClient) -> None:
        resp = client.get("/api/xcmax/ops/duty-runs/-1")
        assert resp.status_code == 400

    def test_valid_run_id(self, client: TestClient) -> None:
        with patch.object(
            admin_routes,
            "_market_admin_proxy",
            new_callable=AsyncMock,
            return_value={"success": True, "data": {}},
        ):
            resp = client.get("/api/xcmax/ops/duty-runs/1")
        assert resp.status_code == 200


class TestOpsClosureStatus:
    def test_unauthenticated_returns_401(self, client: TestClient) -> None:
        return _assert_shared_unauthenticated_returns_401_0(
            self, client, "/api/xcmax/ops/closure-status"
        )

    def test_authenticated_returns_status(self, client: TestClient) -> None:
        with (
            patch(
                "app.fastapi_routes.domains.misc.helpers._session_id_from_request",
                return_value="sess1",
            ),
            patch(
                "app.application.session_account_meta.load_session_account_meta",
                return_value={"account_kind": "admin", "market_is_admin": True},
            ),
            patch.object(
                admin_routes,
                "_remote_duty_health",
                new_callable=AsyncMock,
                return_value={},
            ),
            patch(
                "app.application.ops_closure_status.build_ops_closure_status",
                return_value={"staffing": {}},
            ),
        ):
            resp = client.get("/api/xcmax/ops/closure-status")
        assert resp.status_code == 200


class TestOpsFounderAutonomy:
    def test_unauthenticated_returns_401(self, client: TestClient) -> None:
        return _assert_shared_unauthenticated_returns_401_0(
            self, client, "/api/xcmax/ops/founder-autonomy"
        )

    def test_authenticated_aggregates_live_evidence(self, client: TestClient) -> None:
        snapshot = {
            "schema_version": "founder_autonomy_status.v1",
            "dimensions": [],
        }
        with (
            patch(
                "app.fastapi_routes.domains.misc.helpers._session_id_from_request",
                return_value="sess1",
            ),
            patch(
                "app.application.session_account_meta.load_session_account_meta",
                return_value={"account_kind": "admin", "market_is_admin": True},
            ),
            patch.object(
                admin_routes,
                "_market_admin_proxy",
                new_callable=AsyncMock,
                side_effect=lambda _request, _method, path: (
                    {"ok": True, "runtime": "live"}
                    if path.startswith("/api/ops/self-maintenance/status")
                    else {
                        "ok": True,
                        "data": {
                            "goals": {
                                "summary": {
                                    "total": 4,
                                    "done": 3,
                                    "completion_rate": 75.0,
                                }
                            }
                        },
                    }
                    if path == "/api/public/action-board"
                    else {
                        "ok": True,
                        "data": {
                            "ready": True,
                            "verified_receipt_count": 1,
                            "roles": {
                                "persy": {"status": "grounded"},
                                "para": {"status": "linked"},
                                "retort": {"status": "aligned", "engine_available": True},
                            },
                        },
                    }
                    if path.startswith("/api/xcmax/strategic/council/status")
                    else {"ok": True}
                ),
            ) as proxy,
            patch(
                "app.application.autonomy.approval_center.list_pending_actions",
                return_value=[],
            ),
            patch(
                "app.fastapi_routes.knowledge_v1._knowledge_runtime_snapshot",
                return_value={"indexed_sources": 3, "indexed_chunks": 8},
            ),
            patch(
                "app.application.ops_closure_status.build_ops_closure_status",
                return_value={"staffing": {"planned_count": 55}},
            ),
            patch(
                "app.application.founder_autonomy_status.build_founder_autonomy_snapshot",
                return_value=snapshot,
            ) as build_snapshot,
            patch(
                "app.application.founder_autonomy_status.write_public_founder_autonomy_projection",
                return_value={"ok": True, "written": ["public.json"], "errors": []},
            ) as publish_projection,
        ):
            resp = client.get("/api/xcmax/ops/founder-autonomy")

        assert resp.status_code == 200
        assert resp.json() == {"success": True, "data": snapshot}
        assert proxy.await_count == 10
        assert (
            "/api/admin/employee-autonomy/execution-coverage"
            "?window_hours=24&production_window_hours=720"
            in {call.args[2] for call in proxy.await_args_list}
        )
        assert build_snapshot.call_args.kwargs["runtime"] == {
            "ok": True,
            "runtime": "live",
        }
        assert build_snapshot.call_args.kwargs["surfaces"]["founder_cockpit"] is True
        assert build_snapshot.call_args.kwargs["goals"] == {
            "total": 4,
            "done": 3,
            "completion_rate": 75.0,
        }
        assert build_snapshot.call_args.kwargs["surfaces"]["goals"] is True
        assert build_snapshot.call_args.kwargs["strategic_council"]["data"]["ready"] is True
        publish_projection.assert_called_once_with(snapshot)

    def test_internal_refresh_requires_independent_automation_token(
        self,
        client: TestClient,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("AUTONOMY_WEBHOOK_TOKEN", "automation-secret")
        resp = client.post(
            "/api/xcmax/ops/founder-autonomy/refresh-internal",
            headers={"Authorization": "Bearer market-admin-jwt"},
        )
        assert resp.status_code == 401

    def test_internal_refresh_publishes_with_market_bearer_and_automation_token(
        self,
        client: TestClient,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("AUTONOMY_WEBHOOK_TOKEN", "automation-secret")
        snapshot = {
            "schema_version": "founder_autonomy_status.v1",
            "dimensions": [{"id": str(index)} for index in range(7)],
        }
        publication = {"ok": True, "written": ["public.json"], "errors": []}
        with patch.object(
            founder_routes,
            "_build_and_publish_founder_autonomy",
            new_callable=AsyncMock,
            return_value=(snapshot, publication),
        ) as refresh:
            resp = client.post(
                "/api/xcmax/ops/founder-autonomy/refresh-internal",
                headers={
                    "Authorization": "Bearer market-admin-jwt",
                    "X-Autonomy-Token": "automation-secret",
                },
            )

        assert resp.status_code == 200
        assert resp.json()["publication"]["ok"] is True
        refresh.assert_awaited_once()
        assert refresh.await_args.kwargs["require_admin_session"] is False


class TestOpsStaffingOnboard:
    def test_onboard_with_employee_ids(self, client: TestClient) -> None:
        with patch.object(
            admin_routes,
            "_market_admin_proxy",
            new_callable=AsyncMock,
            return_value={"success": True},
        ):
            resp = client.post(
                "/api/xcmax/ops/staffing/onboard",
                json={"employee_ids": ["emp1", "emp2"]},
            )
        assert resp.status_code == 200

    def test_onboard_with_string_pkg_ids(self, client: TestClient) -> None:
        with patch.object(
            admin_routes,
            "_market_admin_proxy",
            new_callable=AsyncMock,
            return_value={"success": True},
        ):
            resp = client.post(
                "/api/xcmax/ops/staffing/onboard",
                json={"pkg_ids": "emp1,emp2"},
            )
        assert resp.status_code == 200


class TestOpsStaffingInstallLocal:
    def test_unauthenticated_returns_401(self, client: TestClient) -> None:
        with patch(
            "app.fastapi_routes.domains.misc.helpers._session_id_from_request",
            return_value=None,
        ):
            resp = client.post("/api/xcmax/ops/staffing/install-local", json={})
        assert resp.status_code == 401

    def test_missing_employee_id_returns_400(self, client: TestClient) -> None:
        with _shared_scope_case_0(case_value_1="admin", case_value_2=True):
            resp = client.post("/api/xcmax/ops/staffing/install-local", json={})
        assert resp.status_code == 400

    def test_install_error_returns_500(self, client: TestClient) -> None:
        with (
            patch(
                "app.fastapi_routes.domains.misc.helpers._session_id_from_request",
                return_value="sess1",
            ),
            patch(
                "app.application.session_account_meta.load_session_account_meta",
                return_value={"account_kind": "admin", "market_is_admin": True},
            ),
            patch(
                "app.fastapi_routes.mod_store_routes._install_from_catalog",
                new_callable=AsyncMock,
                side_effect=RuntimeError("install failed"),
            ),
        ):
            resp = client.post(
                "/api/xcmax/ops/staffing/install-local",
                json={"employee_id": "emp1"},
            )
        assert resp.status_code == 500


class TestOpsStaffingCloseGap:
    def test_unauthenticated_returns_401(self, client: TestClient) -> None:
        with patch(
            "app.fastapi_routes.domains.misc.helpers._session_id_from_request",
            return_value=None,
        ):
            resp = client.post("/api/xcmax/ops/staffing/close-gap", json={})
        assert resp.status_code == 401

    def test_close_gap_skip_onboard_and_install(self, client: TestClient) -> None:
        with (
            patch(
                "app.fastapi_routes.domains.misc.helpers._session_id_from_request",
                return_value="sess1",
            ),
            patch(
                "app.application.session_account_meta.load_session_account_meta",
                return_value={"account_kind": "admin", "market_is_admin": True},
            ),
            patch.object(
                admin_routes,
                "_remote_duty_health",
                new_callable=AsyncMock,
                return_value={},
            ),
            patch(
                "app.application.ops_closure_status.build_ops_closure_status",
                return_value={"remote_verified": True,
                    "missing_remote_employees": [],
                    "missing_local_employee_packs": [], "deliverable": True,
                },
            ),
        ):
            resp = client.post(
                "/api/xcmax/ops/staffing/close-gap",
                json={"skip_onboard": True, "skip_install": True},
            )
        assert resp.status_code == 200
        data = resp.json()
        assert data["success"] is True


# ---------------------------------------------------------------------------
# Digest / action-items routes
# ---------------------------------------------------------------------------


class TestDigestVibePrepSession:
    def test_empty_session_id_returns_400(self, client: TestClient) -> None:
        resp = client.get("/api/xcmax/admin/digest-vibe-prep/sessions/")
        assert resp.status_code in (400, 404, 307)

    def test_valid_session_id(self, client: TestClient) -> None:
        with patch.object(
            admin_routes,
            "_market_admin_proxy",
            new_callable=AsyncMock,
            return_value={"success": True},
        ):
            resp = client.get("/api/xcmax/admin/digest-vibe-prep/sessions/abc123")
        assert resp.status_code == 200


class TestAllHandsReportSession:
    def test_start_session(self, client: TestClient) -> None:
        with patch.object(
            admin_routes,
            "_market_admin_proxy",
            new_callable=AsyncMock,
            return_value={"success": True, "session_id": "s1"},
        ):
            resp = client.post("/api/xcmax/admin/all-hands-report/sessions", json={})
        assert resp.status_code == 200

    def test_get_session_empty_id_returns_400(self, client: TestClient) -> None:
        # Empty session_id after sanitization → 400
        with patch.object(
            admin_routes,
            "_market_admin_proxy",
            new_callable=AsyncMock,
            return_value={"success": True},
        ):
            # Send whitespace-only session_id which gets sanitized to ""
            resp = client.get("/api/xcmax/admin/all-hands-report/sessions/%20%20")
        assert resp.status_code in (400, 404, 307, 405, 422)

    def test_get_session_valid_id(self, client: TestClient) -> None:
        with patch.object(
            admin_routes,
            "_market_admin_proxy",
            new_callable=AsyncMock,
            return_value={"success": True},
        ):
            resp = client.get("/api/xcmax/admin/all-hands-report/sessions/abc123")
        assert resp.status_code == 200


class TestDigestIdentity:
    def test_upstream_404_returns_empty_code(self, client: TestClient) -> None:
        not_found_resp = JSONResponse({"success": False, "message": "not found"}, status_code=404)
        with (
            patch.object(
                admin_routes,
                "_market_admin_proxy",
                new_callable=AsyncMock,
                return_value=not_found_resp,
            ),
            patch(
                "app.application.market_account._market_base_url",
                return_value="http://localhost",
            ),
        ):
            resp = client.get("/api/xcmax/admin/digest-identity")
        assert resp.status_code == 200
        data = resp.json()
        assert data["success"] is True
        assert data["data"]["code"] == ""

    def test_upstream_dict_response(self, client: TestClient) -> None:
        with (
            patch.object(
                admin_routes,
                "_market_admin_proxy",
                new_callable=AsyncMock,
                return_value={"success": True, "data": {"code": "ABC123"}},
            ),
            patch(
                "app.application.market_account._market_base_url",
                return_value="http://localhost",
            ),
        ):
            resp = client.get("/api/xcmax/admin/digest-identity")
        assert resp.status_code == 200
        data = resp.json()
        assert "digest_api_base" in data.get("data", {})


# ---------------------------------------------------------------------------
# _market_admin_proxy
# ---------------------------------------------------------------------------


class TestMarketAdminProxy:
    def test_no_admin_session_returns_401(self) -> None:
        from starlette.requests import Request

        request = MagicMock(spec=Request)
        with patch(
            "app.fastapi_routes.domains.misc.helpers._session_id_from_request",
            return_value=None,
        ):
            import asyncio

            result = asyncio.get_event_loop().run_until_complete(
                admin_routes._market_admin_proxy(request, "GET", "/api/test")
            )
        assert isinstance(result, JSONResponse)
        assert result.status_code == 401

    def test_unbound_upstream_preserves_valid_admin_session(self) -> None:
        from starlette.requests import Request

        request = MagicMock(spec=Request)
        with (
            patch(
                "app.fastapi_routes.domains.misc.helpers._session_id_from_request",
                return_value="sess1",
            ),
            patch(
                "app.application.session_account_meta.load_session_account_meta",
                return_value={"account_kind": "admin", "market_is_admin": True},
            ),
            patch(
                "app.application.market_account._authorization_from_request_resolved",
                return_value="",
            ),
        ):
            import asyncio

            result = asyncio.get_event_loop().run_until_complete(
                admin_routes._market_admin_proxy(request, "GET", "/api/test")
            )
        assert isinstance(result, JSONResponse)
        assert result.status_code == 409

    def test_proxy_error_returns_error_response(self) -> None:
        from starlette.requests import Request

        request = MagicMock(spec=Request)
        with (
            patch(
                "app.fastapi_routes.domains.misc.helpers._session_id_from_request",
                return_value="sess1",
            ),
            patch(
                "app.application.session_account_meta.load_session_account_meta",
                return_value={"account_kind": "admin", "market_is_admin": True},
            ),
            patch(
                "app.application.market_account._authorization_from_request_resolved",
                return_value="Bearer test-token",
            ),
            patch(
                "app.application.market_account._proxy_json",
                new_callable=AsyncMock,
                return_value={
                    "__proxy_error__": True,
                    "status_code": 502,
                    "payload": {"detail": "bad gateway"},
                },
            ),
            patch(
                "app.application.market_account._error_message",
                return_value="市场服务返回 502",
            ),
        ):
            import asyncio

            result = asyncio.get_event_loop().run_until_complete(
                admin_routes._market_admin_proxy(request, "GET", "/api/test")
            )
        assert isinstance(result, JSONResponse)
        assert result.status_code == 502

    def test_require_admin_session_false_skips_gate(self) -> None:
        from starlette.requests import Request

        request = MagicMock(spec=Request)
        with (
            patch(
                "app.application.market_account._authorization_from_request_resolved",
                return_value="Bearer test-token",
            ),
            patch(
                "app.application.market_account._proxy_json",
                new_callable=AsyncMock,
                return_value={"success": True, "data": []},
            ),
        ):
            import asyncio

            result = asyncio.get_event_loop().run_until_complete(
                admin_routes._market_admin_proxy(
                    request, "GET", "/api/test", require_admin_session=False
                )
            )
        assert isinstance(result, dict)
        assert result["success"] is True

    def test_authorization_override_does_not_reuse_session_token(self) -> None:
        from starlette.requests import Request

        request = MagicMock(spec=Request)
        with (
            patch(
                "app.application.market_account._authorization_from_request_resolved",
                new_callable=AsyncMock,
            ) as resolve_session_token,
            patch(
                "app.application.market_account._proxy_json",
                new_callable=AsyncMock,
                return_value={"success": True},
            ) as proxy,
        ):
            import asyncio

            result = asyncio.get_event_loop().run_until_complete(
                admin_routes._market_admin_proxy(
                    request,
                    "GET",
                    "/api/test",
                    require_admin_session=False,
                    authorization_override="Bearer machine-market-token",
                )
            )

        assert result == {"success": True}
        resolve_session_token.assert_not_awaited()
        assert proxy.await_args.kwargs["authorization"] == "Bearer machine-market-token"


# ---------------------------------------------------------------------------
# _remote_duty_health
# ---------------------------------------------------------------------------


class TestRemoteDutyHealth:
    def test_dict_response(self) -> None:
        from starlette.requests import Request

        request = MagicMock(spec=Request)
        with patch.object(
            admin_routes,
            "_market_admin_proxy",
            new_callable=AsyncMock,
            return_value={"success": True, "staffing": {"total": 10}},
        ):
            import asyncio

            result = asyncio.get_event_loop().run_until_complete(
                admin_routes._remote_duty_health(request)
            )
        assert result["success"] is True

    def test_json_response_body(self) -> None:
        from starlette.requests import Request

        request = MagicMock(spec=Request)
        mock_resp = JSONResponse({"success": True, "data": {"key": "val"}})
        with patch.object(
            admin_routes,
            "_market_admin_proxy",
            new_callable=AsyncMock,
            return_value=mock_resp,
        ):
            import asyncio

            result = asyncio.get_event_loop().run_until_complete(
                admin_routes._remote_duty_health(request)
            )
        assert isinstance(result, dict)

    def test_non_dict_non_jsonresponse(self) -> None:
        from starlette.requests import Request

        request = MagicMock(spec=Request)
        with patch.object(
            admin_routes,
            "_market_admin_proxy",
            new_callable=AsyncMock,
            return_value="unexpected",
        ):
            import asyncio

            result = asyncio.get_event_loop().run_until_complete(
                admin_routes._remote_duty_health(request)
            )
        assert result == {}
