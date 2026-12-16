"""Deployment health, remote status and installed identity."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import Request
from fastapi.responses import JSONResponse, Response
from fastapi.testclient import TestClient

import app.fastapi_routes.xcmax_admin as admin_routes
from tests.fixtures.xcmax_admin_routes import client as client


class TestRemoteDutyHealth:
    @pytest.mark.asyncio
    async def test_dict_passthrough(self):
        req = MagicMock(spec=Request)
        with patch(
            "app.fastapi_routes.xcmax_admin._market_admin_proxy",
            new=AsyncMock(return_value={"healthy": True, "staffing": {}}),
        ):
            result = await admin_routes._remote_duty_health(req)
        assert isinstance(result, dict)
        assert result["healthy"] is True

    @pytest.mark.asyncio
    async def test_jsonresponse_body_parsing(self):
        req = MagicMock(spec=Request)
        mock_resp = JSONResponse({"healthy": True})
        with patch(
            "app.fastapi_routes.xcmax_admin._market_admin_proxy",
            new=AsyncMock(return_value=mock_resp),
        ):
            result = await admin_routes._remote_duty_health(req)
        assert isinstance(result, dict)
        assert result["healthy"] is True

    @pytest.mark.asyncio
    async def test_jsonresponse_body_invalid_json(self):
        req = MagicMock(spec=Request)
        mock_resp = Response(b"not json", media_type="application/json")
        with patch(
            "app.fastapi_routes.xcmax_admin._market_admin_proxy",
            new=AsyncMock(return_value=mock_resp),
        ):
            result = await admin_routes._remote_duty_health(req)
        assert result == {}

    @pytest.mark.asyncio
    async def test_failed_status_is_unavailable_even_with_a_health_payload(self):
        response = JSONResponse({"healthy": True}, status_code=503)
        with patch(
            "app.fastapi_routes.xcmax_admin._market_admin_proxy",
            new=AsyncMock(return_value=response),
        ):
            result = await admin_routes._remote_duty_health(MagicMock(spec=Request))
        assert result == {"ok": False, "error": "remote_duty_health_unavailable"}

    @pytest.mark.asyncio
    async def test_non_dict_non_jsonresponse(self):
        req = MagicMock(spec=Request)
        with patch(
            "app.fastapi_routes.xcmax_admin._market_admin_proxy",
            new=AsyncMock(return_value="some string"),
        ):
            result = await admin_routes._remote_duty_health(req)
        assert result == {}


class TestGetDigestIdentity:
    @pytest.mark.asyncio
    async def test_404_fallback(self, client: TestClient):
        with (
            patch(
                "app.application.market_account._market_base_url",
                return_value="https://api.example.com",
            ),
            patch(
                "app.fastapi_routes.xcmax_admin._market_admin_proxy",
                new=AsyncMock(return_value=JSONResponse({"detail": "not found"}, status_code=404)),
            ),
        ):
            response = client.get("/api/xcmax/admin/digest-identity")
        assert response.status_code == 200
        data = response.json()
        assert data["success"] is True
        assert data["data"]["code"] == ""
        assert data["data"]["digest_api_base"] == "https://api.example.com"

    @pytest.mark.asyncio
    async def test_dict_passthrough(self, client: TestClient):
        with (
            patch(
                "app.application.market_account._market_base_url",
                return_value="https://api.example.com",
            ),
            patch(
                "app.fastapi_routes.xcmax_admin._market_admin_proxy",
                new=AsyncMock(
                    return_value={"success": True, "data": {"code": "abc", "valid": True}}
                ),
            ),
        ):
            response = client.get("/api/xcmax/admin/digest-identity")
        assert response.status_code == 200
        data = response.json()
        assert data["data"]["code"] == "abc"
        assert data["data"]["digest_api_base"] == "https://api.example.com"

    @pytest.mark.asyncio
    async def test_other_response_passthrough(self, client: TestClient):
        with (
            patch(
                "app.application.market_account._market_base_url",
                return_value="https://api.example.com",
            ),
            patch(
                "app.fastapi_routes.xcmax_admin._market_admin_proxy",
                new=AsyncMock(
                    return_value=JSONResponse({"detail": "server error"}, status_code=500)
                ),
            ),
        ):
            response = client.get("/api/xcmax/admin/digest-identity")
        # Non-404 JSONResponse should be returned as-is
        assert response.status_code == 500


class TestProbeRemoteHealthSync:
    """Cover all branches of _probe_remote_health_sync."""

    def test_success_returns_reachable(self):
        """When remote is reachable, should return success with data."""
        mock_resp = MagicMock()
        mock_resp.read.return_value = json.dumps(
            {"version": "1.0.0", "timestamp": "2026-06-17"}
        ).encode("utf-8")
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
        assert result["data"]["version"] == "1.0.0"
        assert result["data"]["deploy_time"] == "2026-06-17"
        assert "latency_ms" in result["data"]

    def test_success_with_git_sha(self):
        """When response has git_sha, should use it as version."""
        mock_resp = MagicMock()
        mock_resp.read.return_value = json.dumps(
            {"git_sha": "abc123", "timestamp": "2026-06-17"}
        ).encode("utf-8")
        mock_resp.__enter__ = MagicMock(return_value=mock_resp)
        mock_resp.__exit__ = MagicMock(return_value=False)

        mock_opener = MagicMock()
        mock_opener.open.return_value = mock_resp
        with patch(
            "app.fastapi_routes.xcmax_admin.urllib.request.build_opener",
            return_value=mock_opener,
        ):
            result = admin_routes._probe_remote_health_sync()
        assert result["data"]["version"] == "abc123"

    def test_network_error_returns_unreachable(self):
        """When network error occurs, should return unreachable."""
        with (
            patch(
                "app.fastapi_routes.xcmax_admin.urllib.request.build_opener",
                return_value=MagicMock(open=MagicMock(side_effect=ConnectionError("network fail"))),
            ),
            patch("app.fastapi_routes.xcmax_admin.RECOVERABLE_ERRORS", (ConnectionError,)),
        ):
            result = admin_routes._probe_remote_health_sync()
        assert result["success"] is True
        assert result["data"]["reachable"] is False
        assert result["data"]["latency_ms"] is None
        assert "network fail" in result["data"]["error"]


class TestInjectDigestApiBase:
    """Cover all branches of _inject_digest_api_base."""

    def test_data_dict_gets_api_base(self):
        """When data is a dict, should add digest_api_base."""
        payload = {"success": True, "data": {"code": "abc"}}
        result = admin_routes._inject_digest_api_base(payload, "https://api.example.com")
        assert result["data"]["digest_api_base"] == "https://api.example.com"

    def test_data_not_dict_no_change(self):
        """When data is not a dict, should not modify payload."""
        payload = {"success": True, "data": "not a dict"}
        result = admin_routes._inject_digest_api_base(payload, "https://api.example.com")
        assert result["data"] == "not a dict"

    def test_data_missing_no_change(self):
        """When data key is missing, should not modify payload."""
        payload = {"success": True}
        result = admin_routes._inject_digest_api_base(payload, "https://api.example.com")
        assert "data" not in result

    def test_returns_same_payload(self):
        """Should return the same payload object (mutated)."""
        payload = {"success": True, "data": {}}
        result = admin_routes._inject_digest_api_base(payload, "https://api.example.com")
        assert result is payload


class TestLocalDutyGraphHealth:
    """Cover all branches of local_duty_graph_health."""

    @pytest.mark.asyncio
    async def test_no_session_returns_401(self, client: TestClient):
        with patch(
            "app.fastapi_routes.domains.misc.helpers._session_id_from_request",
            return_value=None,
        ):
            response = client.get("/api/xcmax/local/duty-graph/health")
        assert response.status_code == 401

    @pytest.mark.asyncio
    async def test_with_session_returns_data(self, client: TestClient):
        with (
            patch(
                "app.fastapi_routes.domains.misc.helpers._session_id_from_request",
                return_value="sid123",
            ),
            patch(
                "app.application.local_duty_graph_health.build_local_duty_graph_health",
                return_value={"success": True, "data": {"healthy": True}},
            ),
        ):
            response = client.get("/api/xcmax/local/duty-graph/health")
        assert response.status_code == 200


class TestRemoteStatus:
    """Cover remote_status route."""

    @pytest.mark.asyncio
    async def test_returns_reachable(self, client: TestClient):
        with patch(
            "app.fastapi_routes.xcmax_admin._probe_remote_health_sync",
            return_value={"success": True, "data": {"reachable": True}},
        ):
            response = client.get("/api/xcmax/admin/remote-status")
        assert response.status_code == 200
        data = response.json()
        assert data["success"] is True
        assert data["data"]["reachable"] is True

    @pytest.mark.asyncio
    async def test_returns_unreachable(self, client: TestClient):
        with patch(
            "app.fastapi_routes.xcmax_admin._probe_remote_health_sync",
            return_value={"success": True, "data": {"reachable": False, "error": "timeout"}},
        ):
            response = client.get("/api/xcmax/admin/remote-status")
        assert response.status_code == 200
        data = response.json()
        assert data["data"]["reachable"] is False
