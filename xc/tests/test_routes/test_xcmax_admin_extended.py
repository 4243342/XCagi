"""Comprehensive tests for xcmax_admin — covering _require_market_admin_session,
_market_admin_proxy, _digest_local_or_proxy, _inject_digest_api_base, _probe_remote_health_sync,
route handlers, sync endpoints, and other uncovered branches.

Extends the existing test file with additional coverage for uncovered lines.
"""

from __future__ import annotations

import asyncio
import json
import os
from contextlib import contextmanager as _shared_scope_contextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

import app.fastapi_routes.xcmax_admin as admin_routes
from app.fastapi_routes.xcmax_admin import (
    CORE_MODULES,
    REMOTE_HOST,
    REMOTE_PORT,
    _inject_digest_api_base,
    _probe_remote_health_sync,
    _release_train_snapshot,
    _require_market_admin_session,
    router,
)


@_shared_scope_contextmanager
def _shared_scope_case_0(case_value_1, case_value_2):
    with (
        patch(
            "app.fastapi_routes.domains.misc.helpers._session_id_from_request",
            return_value="sid123",
        ),
        patch(
            "app.application.session_account_meta.load_session_account_meta",
            return_value={"account_kind": case_value_1, "market_is_admin": case_value_2},
        ),
    ):
        yield None


@pytest.fixture
def app_with_router() -> FastAPI:
    app = FastAPI()
    app.include_router(router)
    return app


@pytest.fixture
def client(app_with_router: FastAPI) -> TestClient:
    return TestClient(app_with_router, raise_server_exceptions=False)


# ---------------------------------------------------------------------------
# _require_market_admin_session
# ---------------------------------------------------------------------------


class TestRequireMarketAdminSession:
    """Tests for _require_market_admin_session."""

    def test_no_session_id_returns_401(self):
        """When no session ID, should return 401."""
        req = MagicMock(spec=Request)
        with patch(
            "app.fastapi_routes.domains.misc.helpers._session_id_from_request",
            return_value=None,
        ):
            result = _require_market_admin_session(req)
            assert result is not None
            assert result.status_code == 401

    def test_non_admin_returns_403(self):
        """When session is not admin, should return 403."""
        req = MagicMock(spec=Request)
        with _shared_scope_case_0(case_value_1="user", case_value_2=False):
            result = _require_market_admin_session(req)
            assert result is not None
            assert result.status_code == 403

    def test_admin_returns_none(self):
        """When session is admin, should return None (no gate)."""
        req = MagicMock(spec=Request)
        with _shared_scope_case_0(case_value_1="admin", case_value_2=True):
            result = _require_market_admin_session(req)
            assert result is None

    def test_admin_kind_but_not_market_admin_returns_403(self):
        """When account_kind is admin but market_is_admin is False, should return 403."""
        req = MagicMock(spec=Request)
        with _shared_scope_case_0(case_value_1="admin", case_value_2=False):
            result = _require_market_admin_session(req)
            assert result is not None
            assert result.status_code == 403

    def test_no_meta_returns_403(self):
        """When load_session_account_meta returns None, should return 403."""
        req = MagicMock(spec=Request)
        with (
            patch(
                "app.fastapi_routes.domains.misc.helpers._session_id_from_request",
                return_value="sid123",
            ),
            patch(
                "app.application.session_account_meta.load_session_account_meta",
                return_value=None,
            ),
        ):
            result = _require_market_admin_session(req)
            assert result is not None
            assert result.status_code == 403


# ---------------------------------------------------------------------------
# _release_train_snapshot — additional edge cases
# ---------------------------------------------------------------------------


class TestReleaseTrainSnapshotEdgeCases:
    """Additional edge cases for _release_train_snapshot."""

    def test_with_valid_json_file(self, tmp_path):
        """Should read and return JSON from file."""
        cfg_dir = tmp_path / "config"
        cfg_dir.mkdir(parents=True)
        test_data = {
            "epoch": "2.0.0.0",
            "current": "2.0.0.0",
            "started_at": "2026-06-01",
            "day_index": 15,
        }
        (cfg_dir / "release_train.json").write_text(json.dumps(test_data), encoding="utf-8")
        with patch.object(admin_routes._catalog, "_config_root", return_value=tmp_path):
            result = _release_train_snapshot()
            assert result["epoch"] == "2.0.0.0"
            assert result["day_index"] == 15

    def test_with_invalid_json_file(self, tmp_path):
        """Should return defaults when JSON is invalid."""
        cfg_dir = tmp_path / "config"
        cfg_dir.mkdir(parents=True)
        (cfg_dir / "release_train.json").write_text("not valid json{{{")
        with patch.object(admin_routes._catalog, "_config_root", return_value=tmp_path):
            result = _release_train_snapshot()
            assert "epoch" in result

    def test_with_non_dict_json(self, tmp_path):
        """Should return defaults when JSON is not a dict."""
        cfg_dir = tmp_path / "config"
        cfg_dir.mkdir(parents=True)
        (cfg_dir / "release_train.json").write_text(json.dumps([1, 2, 3]))
        with patch.object(admin_routes._catalog, "_config_root", return_value=tmp_path):
            result = _release_train_snapshot()
            assert "epoch" in result


# ---------------------------------------------------------------------------
# _inject_digest_api_base
# ---------------------------------------------------------------------------


class TestInjectDigestApiBase:
    """Tests for _inject_digest_api_base."""

    def test_injects_base_into_data(self):
        """Should inject digest_api_base into data dict."""
        payload = {"success": True, "data": {"key": "value"}}
        result = _inject_digest_api_base(payload, "https://api.example.com")
        assert result["data"]["digest_api_base"] == "https://api.example.com"

    def test_no_data_key(self):
        """When payload has no 'data' key, should return unchanged."""
        payload = {"success": True}
        result = _inject_digest_api_base(payload, "https://api.example.com")
        assert "digest_api_base" not in result

    def test_data_not_dict(self):
        """When data is not a dict, should return unchanged."""
        payload = {"success": True, "data": "not a dict"}
        result = _inject_digest_api_base(payload, "https://api.example.com")
        assert result["data"] == "not a dict"

    def test_empty_base(self):
        """Empty base string should still be injected."""
        payload = {"success": True, "data": {}}
        result = _inject_digest_api_base(payload, "")
        assert result["data"]["digest_api_base"] == ""


# ---------------------------------------------------------------------------
# _probe_remote_health_sync
# ---------------------------------------------------------------------------


class TestProbeRemoteHealthSync:
    """Tests for _probe_remote_health_sync."""

    def test_prefers_configured_internal_modstore_base(self, monkeypatch):
        """同机生产部署应通过内部地址探测，避免公网 IP 回环失败。"""
        monkeypatch.setenv("MODSTORE_LOCAL_BASE_URL", "http://127.0.0.1:9999/")
        mock_response = MagicMock()
        mock_response.read.return_value = json.dumps({"git_sha": "exact-sha"}).encode("utf-8")
        mock_response.__enter__ = MagicMock(return_value=mock_response)
        mock_response.__exit__ = MagicMock(return_value=False)
        mock_opener = MagicMock()
        mock_opener.open.return_value = mock_response

        with patch(
            "app.fastapi_routes.xcmax_admin.urllib.request.build_opener",
            return_value=mock_opener,
        ):
            result = _probe_remote_health_sync()

        request = mock_opener.open.call_args.args[0]
        assert request.full_url == "http://127.0.0.1:9999/api/health"
        assert result["data"]["reachable"] is True
        assert result["data"]["version"] == "exact-sha"

    def test_successful_probe(self):
        """Should return success with latency when remote is reachable."""
        mock_response = MagicMock()
        mock_response.read.return_value = json.dumps(
            {"version": "1.0.0", "timestamp": "2026-06-16T00:00:00"}
        ).encode("utf-8")
        mock_response.__enter__ = MagicMock(return_value=mock_response)
        mock_response.__exit__ = MagicMock(return_value=False)

        mock_opener = MagicMock()
        mock_opener.open.return_value = mock_response
        with patch(
            "app.fastapi_routes.xcmax_admin.urllib.request.build_opener",
            return_value=mock_opener,
        ):
            result = _probe_remote_health_sync()
            assert result["success"] is True
            assert result["data"]["reachable"] is True
            assert result["data"]["latency_ms"] is not None
            assert result["data"]["version"] == "1.0.0"

    def test_failed_probe(self):
        """Should return unreachable when remote is not reachable."""
        mock_opener = MagicMock()
        mock_opener.open.side_effect = ConnectionError("connection refused")
        with patch(
            "app.fastapi_routes.xcmax_admin.urllib.request.build_opener",
            return_value=mock_opener,
        ):
            result = _probe_remote_health_sync()
            assert result["success"] is True
            assert result["data"]["reachable"] is False
            assert result["data"]["error"] is not None

    def test_timeout_probe(self):
        """Should return unreachable when remote times out."""
        mock_opener = MagicMock()
        mock_opener.open.side_effect = TimeoutError("timed out")
        with patch(
            "app.fastapi_routes.xcmax_admin.urllib.request.build_opener",
            return_value=mock_opener,
        ):
            result = _probe_remote_health_sync()
            assert result["data"]["reachable"] is False

    def test_probe_returns_host_and_port(self):
        """Should include host and port in result."""
        mock_response = MagicMock()
        mock_response.read.return_value = json.dumps({"version": "1.0"}).encode("utf-8")
        mock_response.__enter__ = MagicMock(return_value=mock_response)
        mock_response.__exit__ = MagicMock(return_value=False)

        mock_opener = MagicMock()
        mock_opener.open.return_value = mock_response
        with patch(
            "app.fastapi_routes.xcmax_admin.urllib.request.build_opener",
            return_value=mock_opener,
        ):
            result = _probe_remote_health_sync()
            assert result["data"]["host"] == REMOTE_HOST
            assert result["data"]["port"] == REMOTE_PORT


# ---------------------------------------------------------------------------
# CORE_MODULES
# ---------------------------------------------------------------------------


class TestCoreModules:
    """Tests for CORE_MODULES constant."""

    def test_core_modules_not_empty(self):
        assert len(CORE_MODULES) > 0

    def test_kellai_has_one_canonical_registry_entry(self):
        entries = [
            m
            for m in CORE_MODULES
            if m["module_id"] == "data-sources" or m["display_name"] == "客来来"
        ]
        assert len(entries) == 1
        assert entries[0]["module_id"] == "data-sources"
        assert entries[0]["display_name"] == "客来来"
        assert entries[0]["route"] == "/kellai"

    def test_core_modules_have_required_keys(self):
        for mod in CORE_MODULES:
            assert "module_id" in mod
            assert "display_name" in mod
            assert "route" in mod
            assert "source" in mod
            assert "sync_scope" in mod
            assert "active" in mod
            assert "version" in mod

    def test_all_core_modules_active(self):
        for mod in CORE_MODULES:
            assert mod["active"] is True

    def test_all_core_modules_source_core(self):
        for mod in CORE_MODULES:
            assert mod["source"] == "core"


# ---------------------------------------------------------------------------
# Route handlers — using TestClient
# ---------------------------------------------------------------------------


class TestListModulesRoute:
    """Tests for GET /api/xcmax/admin/modules."""

    def test_list_modules_returns_modules(self, client: TestClient):
        """Should return core + mod + employee modules."""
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
            response = client.get("/api/xcmax/admin/modules")
            assert response.status_code == 200
            data = response.json()
            assert data["success"] is True
            assert data["total"] == len(CORE_MODULES)
            assert len(data["data"]) == len(CORE_MODULES)

    def test_list_modules_includes_mods(self, client: TestClient):
        """Should include mod modules in response."""
        mock_mod = {
            "module_id": "test_mod",
            "display_name": "Test Mod",
            "route": "/mod/test_mod",
            "source": "local",
            "sync_scope": "module_info",
            "active": True,
            "version": "1.0",
        }

        with (
            patch(
                "app.fastapi_routes.xcmax_admin._collect_mod_modules",
                return_value=[mock_mod],
            ),
            patch(
                "app.fastapi_routes.xcmax_admin._collect_employee_pack_modules",
                return_value=[],
            ),
        ):
            response = client.get("/api/xcmax/admin/modules")
            data = response.json()
            assert data["total"] == len(CORE_MODULES) + 1
            mod_ids = [m["module_id"] for m in data["data"]]
            assert "test_mod" in mod_ids


class TestReleaseTrainRoute:
    """Tests for GET /api/xcmax/release-train."""

    def test_release_train_returns_snapshot(self, client: TestClient):
        """Should return release train snapshot."""
        with patch(
            "app.fastapi_routes.xcmax_admin._release_train_snapshot",
            return_value={"epoch": "2.0.0.0", "current": "2.0.0.0"},
        ):
            response = client.get("/api/xcmax/release-train")
            assert response.status_code == 200
            data = response.json()
            assert data["success"] is True


class TestRemoteStatusRoute:
    """Tests for GET /api/xcmax/admin/remote-status."""

    def test_remote_status_returns_result(self, client: TestClient):
        """Should return remote status."""
        with patch(
            "app.fastapi_routes.xcmax_admin._probe_remote_health_sync",
            return_value={
                "success": True,
                "data": {"reachable": False, "latency_ms": None, "error": "timeout"},
            },
        ):
            response = client.get("/api/xcmax/admin/remote-status")
            assert response.status_code == 200
            data = response.json()
            assert data["success"] is True


# ---------------------------------------------------------------------------
# Sync routes
# ---------------------------------------------------------------------------


class TestSyncStatusRoute:
    """Tests for GET /api/xcmax/sync/status."""

    def test_sync_status_returns_data(self, client: TestClient):
        """Should return sync status."""
        mock_db = MagicMock()
        mock_db.get_status.return_value = {
            "healthy": True,
            "local_cursor": 1,
            "remote_cursor": 1,
            "outbox_count": 0,
            "last_sync_at": "2026-06-16",
            "conflict_count": 0,
        }
        with patch("app.db.xcmax_sync.SyncDb", return_value=mock_db):
            response = client.get("/api/xcmax/sync/status")
            assert response.status_code == 200
            data = response.json()
            assert data["success"] is True

    def test_sync_status_db_unavailable(self, client: TestClient):
        """Should return fallback when SyncDb is unavailable."""
        with patch("app.db.xcmax_sync.SyncDb", side_effect=ImportError("no module")):
            response = client.get("/api/xcmax/sync/status")
            assert response.status_code == 200
            data = response.json()
            assert data["success"] is True
            assert data["data"]["healthy"] is False
            for key in (
                "outbox_count",
                "outbox_failed_count",
                "inbox_pending_count",
                "conflict_count",
            ):
                assert data["data"][key] is None


class TestSyncChangesRoute:
    """Tests for GET /api/xcmax/sync/changes."""

    def test_sync_changes_returns_data(self, client: TestClient):
        """Should return changes list."""
        mock_db = MagicMock()
        mock_db.get_changes.return_value = [
            {"id": 1, "entity_type": "product", "action": "update"},
        ]
        with patch("app.db.xcmax_sync.SyncDb", return_value=mock_db):
            response = client.get("/api/xcmax/sync/changes?since_cursor=0&limit=100")
            assert response.status_code == 200
            data = response.json()
            assert data["success"] is True
            assert data["count"] == 1

    def test_sync_changes_db_unavailable(self, client: TestClient):
        """An unavailable store must not produce a successful empty page."""
        with patch("app.db.xcmax_sync.SyncDb", side_effect=ImportError("no module")):
            response = client.get("/api/xcmax/sync/changes")
        assert response.status_code == 503
        assert response.json() == {"success": False, "message": "同步变更暂时无法读取"}


class TestSyncPushRoute:
    """Tests for POST /api/xcmax/sync/push."""

    def test_sync_push_success(self, client: TestClient):
        """Should return push result."""
        with patch(
            "app.application.xcmax_sync_app.push_outbox",
            return_value={"sent": 5, "failed": 0, "total_pending": 5},
        ):
            response = client.post("/api/xcmax/sync/push")
            assert response.status_code == 200
            data = response.json()
            assert data["success"] is True

    def test_sync_push_failure(self, client: TestClient):
        """Should return 500 when push fails."""
        with patch(
            "app.application.xcmax_sync_app.push_outbox",
            side_effect=RuntimeError("connection failed"),
        ):
            response = client.post("/api/xcmax/sync/push")
            assert response.status_code == 500


class TestSyncReceiveRoute:
    """Tests for POST /api/xcmax/sync/receive."""

    def test_sync_receive_single_item(self):
        """Should receive and apply a single item."""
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
            result = asyncio.get_event_loop().run_until_complete(
                admin_routes.sync_receive({"entity_type": "product", "action": "create"})
            )
            assert isinstance(result, dict)
            assert result["success"] is True
            assert result["received"] == 1

    def test_sync_receive_list_items(self):
        """Should receive and apply a list of items."""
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
            result = asyncio.get_event_loop().run_until_complete(
                admin_routes.sync_receive(
                    [
                        {"entity_type": "product", "action": "create"},
                        {"entity_type": "order", "action": "update"},
                    ]
                )
            )
            assert result["received"] == 2


class TestSyncConflictsRoute:
    """Tests for GET /api/xcmax/sync/conflicts."""

    @pytest.mark.usefixtures("sync_admin_session")
    def test_list_conflicts(self, client: TestClient):
        """Should return conflicts list."""
        with patch(
            "app.db.xcmax_sync.SyncDb.list_conflicts",
            return_value=[{"id": 1, "entity_type": "product"}],
        ):
            response = client.get("/api/xcmax/sync/conflicts")
            assert response.status_code == 200
            data = response.json()
            assert data["success"] is True
            assert data["count"] == 1

    @pytest.mark.usefixtures("sync_admin_session")
    def test_list_conflicts_unavailable(self, client: TestClient):
        """Should report an unavailable conflict store."""
        with patch(
            "app.db.xcmax_sync.SyncDb.list_conflicts",
            side_effect=ImportError("no module"),
        ):
            response = client.get("/api/xcmax/sync/conflicts")
            assert response.status_code == 503
            data = response.json()
            assert "count" not in data


# ---------------------------------------------------------------------------
# Local employee routes
# ---------------------------------------------------------------------------


class TestLocalEmployeeRoutes:
    """Tests for local employee routes."""

    def test_local_employee_status_no_session(self, client: TestClient):
        """Should return 401 when no session."""
        with patch(
            "app.fastapi_routes.domains.misc.helpers._session_id_from_request",
            return_value=None,
        ):
            response = client.get("/api/xcmax/local/employees/emp1/status")
            assert response.status_code == 401

    def test_local_employee_manifest_no_session(self, client: TestClient):
        """Should return 401 when no session."""
        with patch(
            "app.fastapi_routes.domains.misc.helpers._session_id_from_request",
            return_value=None,
        ):
            response = client.get("/api/xcmax/local/employees/emp1/manifest")
            assert response.status_code == 401

    def test_local_employee_status_empty_id(self, client: TestClient):
        """Should return 400 when employee_id is empty."""
        with patch(
            "app.fastapi_routes.domains.misc.helpers._session_id_from_request",
            return_value="sid123",
        ):
            response = client.get("/api/xcmax/local/employees/%20/status")
            assert response.status_code == 400

    def test_local_employee_manifest_not_found(self, client: TestClient):
        """Should return 404 when manifest not found."""
        with (
            patch(
                "app.fastapi_routes.domains.misc.helpers._session_id_from_request",
                return_value="sid123",
            ),
            patch(
                "app.application.local_duty_graph_health.read_local_employee_manifest",
                return_value=None,
            ),
        ):
            response = client.get("/api/xcmax/local/employees/emp1/manifest")
            assert response.status_code == 404

    def test_local_employee_manifest_found(self, client: TestClient):
        """Should return manifest when found."""
        mock_manifest = {"id": "emp1", "name": "Employee 1"}
        with (
            patch(
                "app.fastapi_routes.domains.misc.helpers._session_id_from_request",
                return_value="sid123",
            ),
            patch(
                "app.application.local_duty_graph_health.read_local_employee_manifest",
                return_value=mock_manifest,
            ),
        ):
            response = client.get("/api/xcmax/local/employees/emp1/manifest")
            assert response.status_code == 200


class TestLocalDutyGraphHealthRoute:
    """Tests for GET /api/xcmax/local/duty-graph/health."""

    def test_no_session_returns_401(self, client: TestClient):
        """Should return 401 when no session."""
        with patch(
            "app.fastapi_routes.domains.misc.helpers._session_id_from_request",
            return_value=None,
        ):
            response = client.get("/api/xcmax/local/duty-graph/health")
            assert response.status_code == 401

    def test_with_session_returns_health(self, client: TestClient):
        """Should return health data when session exists."""
        with (
            patch(
                "app.fastapi_routes.domains.misc.helpers._session_id_from_request",
                return_value="sid123",
            ),
            patch(
                "app.application.local_duty_graph_health.build_local_duty_graph_health",
                return_value={"healthy": True},
            ),
        ):
            response = client.get("/api/xcmax/local/duty-graph/health")
            assert response.status_code == 200


# ---------------------------------------------------------------------------
# Ops routes
# ---------------------------------------------------------------------------


class TestOpsRoutes:
    """Tests for ops routes."""

    def test_ops_job_detail_invalid_id(self, client: TestClient):
        """Should return error when job_id is invalid."""
        response = client.get("/api/xcmax/ops/jobs/")
        assert response.status_code in (400, 401, 404, 422)

    def test_ops_duty_run_detail_invalid_id(self, client: TestClient):
        """Should return 400 when run_id is invalid."""
        response = client.get("/api/xcmax/ops/duty-runs/0")
        assert response.status_code == 400


# ---------------------------------------------------------------------------
# _market_admin_proxy — edge cases
# ---------------------------------------------------------------------------


class TestMarketAdminProxyEdgeCases:
    """Tests for _market_admin_proxy edge cases."""

    @pytest.mark.asyncio
    async def test_import_error_returns_500(self):
        """When market_account import fails, should return 500."""
        req = MagicMock(spec=Request)

        with (
            patch(
                "app.fastapi_routes.xcmax_admin._require_market_admin_session",
                return_value=None,
            ),
            patch.dict(
                "sys.modules",
                {"app.application.market_account": None},
            ),
        ):
            result = await admin_routes._market_admin_proxy(req, "GET", "/api/test")
            # Should handle import error gracefully
            assert result is not None
            if isinstance(result, JSONResponse):
                assert result.status_code == 500


# ---------------------------------------------------------------------------
# Impersonate routes
# ---------------------------------------------------------------------------


class TestImpersonateRoutes:
    """Tests for impersonate routes."""

    def test_impersonate_no_session(self, client: TestClient):
        """Should return 401 when no admin session."""
        with patch(
            "app.fastapi_routes.domains.misc.helpers._session_id_from_request",
            return_value=None,
        ):
            response = client.post("/api/xcmax/admin/impersonate", json={"market_user_id": 1})
            assert response.status_code == 401

    def test_impersonate_no_user_id(self, client: TestClient):
        """Should return 400 when market_user_id is missing."""
        with _shared_scope_case_0(case_value_1="admin", case_value_2=True):
            response = client.post("/api/xcmax/admin/impersonate", json={})
            assert response.status_code == 400

    def test_impersonate_invalid_user_id(self, client: TestClient):
        """Should return 400 when market_user_id is not a number."""
        with _shared_scope_case_0(case_value_1="admin", case_value_2=True):
            response = client.post(
                "/api/xcmax/admin/impersonate",
                json={"market_user_id": "not_a_number"},
            )
            assert response.status_code == 400


# ---------------------------------------------------------------------------
# Sync pull route
# ---------------------------------------------------------------------------


class TestSyncPullRoute:
    """Tests for POST /api/xcmax/sync/pull."""

    def test_sync_pull_success(self, client: TestClient):
        """Should return pull and apply results."""
        with (
            patch(
                "app.application.xcmax_sync_app.pull_from_remote",
                return_value={"pulled": 3},
            ),
            patch(
                "app.application.xcmax_sync_app.apply_inbox",
                return_value={"applied": 3, "errors": 0, "conflicts": 0},
            ),
        ):
            response = client.post("/api/xcmax/sync/pull")
            assert response.status_code == 200
            data = response.json()
            assert data["success"] is True
            assert "pull" in data["data"]
            assert "apply" in data["data"]

    def test_sync_pull_error_receipt(self, client: TestClient):
        with (
            patch(
                "app.application.xcmax_sync_app.pull_from_remote",
                return_value={"pulled": 0, "error": "internal peer detail"},
            ),
            patch("app.application.xcmax_sync_app.apply_inbox") as apply,
        ):
            response = client.post("/api/xcmax/sync/pull")
        assert response.status_code == 502
        assert response.json()["success"] is False
        assert "internal peer detail" not in response.text
        apply.assert_not_called()

    def test_confirmed_page_survives_locked_inbox_and_partial_application(
        self, client, tmp_path, monkeypatch
    ):
        import sqlite3
        from contextlib import closing, contextmanager

        from app.db import xcmax_sync
        from app.domain.shared_services import xcmax_sync_service

        path = tmp_path / "sync.db"
        monkeypatch.setattr(xcmax_sync, "_db_path", path)
        store = xcmax_sync.SyncDb()
        applied_ids = []
        monkeypatch.setitem(
            xcmax_sync_service._ENTITY_APPLIERS,
            "test_known_entity",
            lambda change: applied_ids.append(change["entity_id"]),
        )
        page = [
            {"id": 1, "entity_id": "ok", "entity_type": "test_known_entity"},
            {"id": 2, "entity_id": "unhandled", "entity_type": "test_unknown_entity"},
        ]

        def pull(**_):
            cursor = store.get_status()["remote_cursor"] or 0
            return {"pulled": store.store_pulled_changes(page), "since_cursor": cursor}

        monkeypatch.setattr("app.application.xcmax_sync_app.pull_from_remote", pull)
        original_connection = xcmax_sync._get_conn
        original_read = store.get_pending_inbox

        @contextmanager
        def fast_lock_timeout():
            with original_connection() as connection:
                connection.execute("PRAGMA busy_timeout=30")
                yield connection

        def locked_read(_self, limit):
            with closing(sqlite3.connect(path)) as blocker:
                blocker.execute("BEGIN EXCLUSIVE")
                return original_read(limit=limit)

        with monkeypatch.context() as lock:
            lock.setattr(xcmax_sync, "_get_conn", fast_lock_timeout)
            lock.setattr(xcmax_sync.SyncDb, "get_pending_inbox", locked_read)
            failed = client.post("/api/xcmax/sync/pull")
        assert failed.status_code == 200
        receipt = failed.json()
        assert receipt["success"] is False
        assert receipt["data"] == {
            "pull": {"pulled": 2, "since_cursor": 0},
            "apply": {"applied": 0, "errors": 1},
        }
        assert len(store.get_pending_inbox()) == 2
        assert store.get_status()["remote_cursor"] == 2
        assert applied_ids == []

        partial = client.post("/api/xcmax/sync/pull").json()
        assert partial["success"] is False
        assert partial["data"] == {
            "pull": {"pulled": 0, "since_cursor": 2},
            "apply": {"applied": 1, "conflicts": 1, "errors": 1},
        }
        completed = client.post("/api/xcmax/sync/pull").json()
        assert completed["success"] is True
        assert completed["data"] == {
            "pull": {"pulled": 0, "since_cursor": 2},
            "apply": {"applied": 0, "conflicts": 0, "errors": 0},
        }
        assert applied_ids == ["ok"]
        assert store.get_pending_inbox() == []
        assert len(store.list_conflicts(limit=10)) == 1
        assert store.get_status()["remote_cursor"] == 2

    def test_local_apply_exception_retains_pull_receipt(self, client):
        with (
            patch("app.application.xcmax_sync_app.pull_from_remote", return_value={"pulled": 2}),
            patch("app.application.xcmax_sync_app.apply_inbox", side_effect=OSError("internal")),
        ):
            response = client.post("/api/xcmax/sync/pull")
        assert response.status_code == 200
        assert response.json()["success"] is False
        assert response.json()["data"] == {"pull": {"pulled": 2}, "apply": None}
        assert "internal" not in response.text

    def test_sync_pull_failure(self, client: TestClient):
        """Should return 500 when pull fails."""
        with patch(
            "app.application.xcmax_sync_app.pull_from_remote",
            side_effect=RuntimeError("connection failed"),
        ):
            response = client.post("/api/xcmax/sync/pull")
            assert response.status_code == 500
