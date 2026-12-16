"""Digest queries, routing, identity and daily reports."""

from __future__ import annotations

import json
from contextlib import contextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

import app.fastapi_routes.xcmax_admin as admin_routes
from app.fastapi_routes.xcmax_admin import _inject_digest_api_base, _probe_remote_health_sync
from tests.fixtures.xcmax_admin_routes import (
    admin_request,
    admin_request_with_query,
    assert_admin_dispatch,
    assert_admin_list,
    authenticated_admin,
)
from tests.fixtures.xcmax_admin_routes import client as client


@contextmanager
def local_digest_proxy(result, service):
    with (
        patch(
            "app.application.modstore_local_client.prefer_local_modstore",
            return_value=True,
        ),
        patch(
            service,
            new=AsyncMock(return_value=result),
        ),
    ):
        yield None


class TestDigestLocalOrProxyQueryParseContinue:
    """Cover the continue branches in query string parsing loops."""

    @pytest.mark.asyncio
    async def test_daily_digests_query_with_unknown_params_continues(self, digest_admin_branch):
        """Lines 185->182: query parts that don't start with limit= or offset= are skipped."""
        req = admin_request_with_query()
        svc_result = {"items": []}
        with (
            patch(
                "app.application.modstore_local_client.prefer_local_modstore",
                return_value=True,
            ),
            patch(
                "app.application.digest_email_app_service.list_daily_digests_local",
                new=AsyncMock(return_value=svc_result),
            ),
            patch(
                "app.fastapi_routes.xcmax_admin._fetch_remote_xcmax_daily_digests",
                new=AsyncMock(return_value=None),
            ),
        ):
            result = await admin_routes._digest_local_or_proxy(
                req,
                "GET",
                "/api/agent/butler/daily-digests?foo=bar&limit=10&baz=qux&offset=5",
            )
        assert result == svc_result

    @pytest.mark.asyncio
    async def test_action_items_stats_query_with_unknown_params_continues(
        self, digest_admin_branch
    ):
        """Lines 200->197: query parts that don't start with kind= or day= are skipped."""
        req = admin_request_with_query()
        stats_result = {"total": 10}
        with (
            patch(
                "app.application.modstore_local_client.prefer_local_modstore",
                return_value=True,
            ),
            patch(
                "app.application.digest_email_app_service.action_items_stats_local",
                new=AsyncMock(return_value=stats_result),
            ),
        ):
            result = await admin_routes._digest_local_or_proxy(
                req,
                "GET",
                "/api/admin/action-items/stats?foo=bar&kind=patch&extra=x&day=2026-01-01",
            )
        assert result == stats_result

    @pytest.mark.asyncio
    async def test_action_items_list_query_with_unknown_params_continues(self, digest_admin_branch):
        """Lines 209->206: query parts that don't start with kind= or day= are skipped."""
        req = admin_request_with_query()
        list_result = {"items": []}
        with (
            patch(
                "app.application.modstore_local_client.prefer_local_modstore",
                return_value=True,
            ),
            patch(
                "app.application.digest_email_app_service.list_action_items_local",
                new=AsyncMock(return_value=list_result),
            ),
        ):
            result = await admin_routes._digest_local_or_proxy(
                req,
                "GET",
                "/api/admin/action-items?foo=bar&kind=update&extra=x&day=2026-01-01",
            )
        assert result == list_result


class TestDigestLocalOrProxyBranches:
    """Hit the missing branches in _digest_local_or_proxy."""

    @pytest.mark.asyncio
    async def test_prefer_local_post_falls_through_to_proxy(self, digest_admin_branch):
        """Lines 175: prefer_local=True but method POST → skips local, goes to proxy."""
        req = admin_request()
        proxy_result = {"proxied": True}
        with local_digest_proxy(
            proxy_result, service="app.fastapi_routes.xcmax_admin._market_admin_proxy"
        ):
            result = await admin_routes._digest_local_or_proxy(req, "POST", "/api/other")
        assert result == proxy_result

    @pytest.mark.asyncio
    async def test_prefer_local_false_uses_proxy_with_admin_session(self, digest_admin_branch):
        """Lines 216-222: prefer_local=False → require_admin_session=True."""
        req = admin_request()
        proxy_result = {"ok": True}
        with (
            patch(
                "app.application.modstore_local_client.prefer_local_modstore",
                return_value=False,
            ),
            patch(
                "app.fastapi_routes.xcmax_admin._market_admin_proxy",
                new=AsyncMock(return_value=proxy_result),
            ) as mock_proxy,
        ):
            result = await admin_routes._digest_local_or_proxy(req, "GET", "/api/path")
        assert result == proxy_result
        _, kwargs = mock_proxy.call_args
        assert kwargs.get("require_admin_session") is True

    @pytest.mark.asyncio
    async def test_daily_digests_with_limit_offset_params(self, digest_admin_branch):
        """Lines 183-187: path has limit= and offset= query params parsed correctly."""
        req = admin_request()
        svc_result = {"items": []}
        with (
            patch(
                "app.application.modstore_local_client.prefer_local_modstore",
                return_value=True,
            ),
            patch(
                "app.application.digest_email_app_service.list_daily_digests_local",
                new=AsyncMock(return_value=svc_result),
            ),
            patch(
                "app.fastapi_routes.xcmax_admin._fetch_remote_xcmax_daily_digests",
                new=AsyncMock(return_value=None),
            ),
        ):
            result = await admin_routes._digest_local_or_proxy(
                req, "GET", "/api/agent/butler/daily-digests?limit=10&offset=5"
            )
        assert result == svc_result

    @pytest.mark.asyncio
    async def test_daily_digests_artifacts_path(self, digest_admin_branch):
        """Lines 188-190: path ends with /artifacts."""
        req = admin_request()
        arts_result = {"artifacts": []}
        with local_digest_proxy(
            arts_result,
            service="app.application.digest_email_app_service.get_daily_digest_artifacts_local",
        ):
            result = await admin_routes._digest_local_or_proxy(
                req, "GET", "/api/agent/butler/daily-digests/42/artifacts"
            )
        assert result == arts_result

    @pytest.mark.asyncio
    async def test_action_items_stats_with_params(self, digest_admin_branch):
        """Lines 194-202: action-items/stats path with kind and day."""
        req = admin_request()
        stats_result = {"total": 10}
        with local_digest_proxy(
            stats_result,
            service="app.application.digest_email_app_service.action_items_stats_local",
        ):
            result = await admin_routes._digest_local_or_proxy(
                req, "GET", "/api/admin/action-items/stats?kind=patch&day=2026-01-01"
            )
        assert result == stats_result

    @pytest.mark.asyncio
    async def test_action_items_list_with_params(self, digest_admin_branch):
        """Lines 203-211: action-items list path with kind and day."""
        req = admin_request()
        list_result = {"items": []}
        with local_digest_proxy(
            list_result,
            service="app.application.digest_email_app_service.list_action_items_local",
        ):
            result = await admin_routes._digest_local_or_proxy(
                req, "GET", "/api/admin/action-items?kind=update&day=2026-06-01"
            )
        assert result == list_result

    @pytest.mark.asyncio
    async def test_local_digest_raises_returns_502(self, digest_admin_branch):
        """Lines 212-214: RECOVERABLE_ERRORS in local path → 502."""
        req = admin_request()
        with (
            patch(
                "app.application.modstore_local_client.prefer_local_modstore",
                return_value=True,
            ),
            patch(
                "app.application.digest_email_app_service.list_daily_digests_local",
                new=AsyncMock(side_effect=ConnectionError("digest store unavailable")),
            ),
            patch(
                "app.fastapi_routes.xcmax_admin._fetch_remote_xcmax_daily_digests",
                new=AsyncMock(return_value=None),
            ),
        ):
            result = await admin_routes._digest_local_or_proxy(
                req, "GET", "/api/agent/butler/daily-digests?limit=20&offset=0"
            )
        assert isinstance(result, JSONResponse)
        assert result.status_code == 502


class TestInjectDigestApiBase:
    def test_data_is_dict_injects_base(self):
        payload = {"data": {"code": "abc"}}
        result = _inject_digest_api_base(payload, "https://api.example.com")
        assert result["data"]["digest_api_base"] == "https://api.example.com"

    def test_data_not_dict_no_inject(self):
        payload = {"data": [1, 2, 3]}
        result = _inject_digest_api_base(payload, "https://api.example.com")
        assert isinstance(result["data"], list)

    def test_data_missing_no_inject(self):
        payload = {"other": "field"}
        result = _inject_digest_api_base(payload, "https://api.example.com")
        assert "digest_api_base" not in result


class TestProbeRemoteHealthSync:
    def test_success_path(self):
        mock_resp = MagicMock()
        mock_resp.read.return_value = json.dumps(
            {"version": "1.2.3", "timestamp": "2026-01-01"}
        ).encode()
        mock_resp.__enter__ = MagicMock(return_value=mock_resp)
        mock_resp.__exit__ = MagicMock(return_value=False)
        with patch("urllib.request.urlopen", return_value=mock_resp):
            result = _probe_remote_health_sync()
        assert result["success"] is True
        assert result["data"]["reachable"] is True
        assert result["data"]["version"] == "1.2.3"

    def test_network_error_path(self):
        with patch("urllib.request.urlopen", side_effect=OSError("connection refused")):
            result = _probe_remote_health_sync()
        assert result["success"] is True
        assert result["data"]["reachable"] is False
        assert "error" in result["data"]

    def test_version_from_git_sha(self):
        """Line 1412: falls back to git_sha when version missing."""
        mock_resp = MagicMock()
        mock_resp.read.return_value = json.dumps({"git_sha": "abc123"}).encode()
        mock_resp.__enter__ = MagicMock(return_value=mock_resp)
        mock_resp.__exit__ = MagicMock(return_value=False)
        with patch("urllib.request.urlopen", return_value=mock_resp):
            result = _probe_remote_health_sync()
        assert result["data"]["version"] == "abc123"


class TestGetDigestIdentity:
    def test_404_upstream_returns_empty_code(self, client: TestClient):
        """Lines 1019-1032: upstream 404 → success with empty code."""
        with (
            authenticated_admin(),
            patch(
                "app.application.market_account._market_base_url",
                return_value="https://market.example.com",
            ),
            patch(
                "app.fastapi_routes.xcmax_admin._market_admin_proxy",
                new=AsyncMock(return_value=JSONResponse({}, status_code=404)),
            ),
        ):
            resp = client.get("/api/xcmax/admin/digest-identity")
        assert resp.status_code == 200
        body = resp.json()
        assert body["success"] is True
        assert body["data"]["code"] == ""
        assert body["data"]["valid"] is False

    def test_dict_result_injected_with_base(self, client: TestClient):
        """Lines 1033-1034: result is dict → inject digest_api_base."""
        with (
            authenticated_admin(),
            patch(
                "app.application.market_account._market_base_url",
                return_value="https://market.example.com",
            ),
            patch(
                "app.fastapi_routes.xcmax_admin._market_admin_proxy",
                new=AsyncMock(
                    return_value={"success": True, "data": {"code": "XYZ", "valid": True}}
                ),
            ),
        ):
            resp = client.get("/api/xcmax/admin/digest-identity")
        assert resp.status_code == 200
        body = resp.json()
        assert body["data"]["digest_api_base"] == "https://market.example.com"

    def test_non_dict_non_404_passthrough(self, client: TestClient):
        """Line 1035: result is JSONResponse (non-404) → pass through."""
        upstream = JSONResponse({"success": False}, status_code=502)
        with (
            authenticated_admin(),
            patch(
                "app.application.market_account._market_base_url",
                return_value="https://market.example.com",
            ),
            patch(
                "app.fastapi_routes.xcmax_admin._market_admin_proxy",
                new=AsyncMock(return_value=upstream),
            ),
        ):
            resp = client.get("/api/xcmax/admin/digest-identity")
        assert resp.status_code == 502


class TestDigestLocalOrProxyLocalPaths:
    @pytest.mark.asyncio
    async def test_local_daily_digests_list(self, digest_admin_branch):
        req = MagicMock(spec=Request)
        with (
            patch(
                "app.application.modstore_local_client.prefer_local_modstore",
                return_value=True,
            ),
            patch(
                "app.application.digest_email_app_service.list_daily_digests_local",
                new=AsyncMock(return_value={"success": True, "data": [{"id": 1}]}),
            ),
        ):
            result = await admin_routes._digest_local_or_proxy(
                req, "GET", "/api/agent/butler/daily-digests?limit=10&offset=5"
            )
        assert isinstance(result, dict)
        assert result["success"] is True
        assert result["data"][0]["id"] == 1

    @pytest.mark.asyncio
    async def test_empty_local_falls_back_to_remote_xcmax(self, digest_admin_branch):
        req = MagicMock(spec=Request)
        remote = {"success": True, "data": [{"id": 24}], "total": 24}
        with (
            patch(
                "app.application.modstore_local_client.prefer_local_modstore",
                return_value=True,
            ),
            patch(
                "app.application.digest_email_app_service.list_daily_digests_local",
                new=AsyncMock(return_value={"success": True, "data": [], "total": 0}),
            ),
            patch(
                "app.fastapi_routes.xcmax_admin._fetch_remote_xcmax_daily_digests",
                new=AsyncMock(return_value=remote),
            ) as mock_remote,
        ):
            result = await admin_routes._digest_local_or_proxy(
                req, "GET", "/api/xcmax/admin/daily-digests?limit=30"
            )
        assert result == remote
        mock_remote.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_local_daily_digests_single(self, digest_admin_branch):
        req = MagicMock(spec=Request)
        with (
            patch(
                "app.application.modstore_local_client.prefer_local_modstore",
                return_value=True,
            ),
            patch(
                "app.application.digest_email_app_service.get_daily_digest_local",
                new=AsyncMock(return_value={"success": True, "data": {"id": 1}}),
            ),
        ):
            result = await admin_routes._digest_local_or_proxy(
                req, "GET", "/api/agent/butler/daily-digests/123"
            )
        assert isinstance(result, dict)

    @pytest.mark.asyncio
    async def test_local_daily_digests_artifacts(self, digest_admin_branch):
        req = MagicMock(spec=Request)
        with (
            patch(
                "app.application.modstore_local_client.prefer_local_modstore",
                return_value=True,
            ),
            patch(
                "app.application.digest_email_app_service.get_daily_digest_artifacts_local",
                new=AsyncMock(return_value={"success": True, "data": []}),
            ),
        ):
            result = await admin_routes._digest_local_or_proxy(
                req, "GET", "/api/agent/butler/daily-digests/123/artifacts"
            )
        assert isinstance(result, dict)

    @pytest.mark.asyncio
    async def test_local_action_items_stats(self, digest_admin_branch):
        req = MagicMock(spec=Request)
        with (
            patch(
                "app.application.modstore_local_client.prefer_local_modstore",
                return_value=True,
            ),
            patch(
                "app.application.digest_email_app_service.action_items_stats_local",
                new=AsyncMock(return_value={"success": True, "data": {}}),
            ),
        ):
            result = await admin_routes._digest_local_or_proxy(
                req, "GET", "/api/admin/action-items/stats?kind=patch&day=2026-06-17"
            )
        assert isinstance(result, dict)

    @pytest.mark.asyncio
    async def test_local_action_items_list(self, digest_admin_branch):
        req = MagicMock(spec=Request)
        with (
            patch(
                "app.application.modstore_local_client.prefer_local_modstore",
                return_value=True,
            ),
            patch(
                "app.application.digest_email_app_service.list_action_items_local",
                new=AsyncMock(return_value={"success": True, "data": []}),
            ),
        ):
            result = await admin_routes._digest_local_or_proxy(
                req, "GET", "/api/admin/action-items?kind=patch&day=2026-06-17"
            )
        assert isinstance(result, dict)

    @pytest.mark.asyncio
    async def test_local_read_failure(self, digest_admin_branch):
        req = MagicMock(spec=Request)
        with (
            patch(
                "app.application.modstore_local_client.prefer_local_modstore",
                return_value=True,
            ),
            patch(
                "app.application.digest_email_app_service.list_daily_digests_local",
                new=AsyncMock(side_effect=RuntimeError("local fail")),
            ),
            patch(
                "app.fastapi_routes.xcmax_admin.RECOVERABLE_ERRORS",
                (RuntimeError,),
            ),
            patch(
                "app.fastapi_routes.xcmax_admin._fetch_remote_xcmax_daily_digests",
                new=AsyncMock(return_value=None),
            ),
        ):
            result = await admin_routes._digest_local_or_proxy(
                req, "GET", "/api/agent/butler/daily-digests?limit=10"
            )
        assert isinstance(result, JSONResponse)
        assert result.status_code == 502

    @pytest.mark.asyncio
    async def test_non_get_method_skips_local(self, digest_admin_branch):
        """Non-GET methods should skip local path and go to proxy."""
        req = MagicMock(spec=Request)
        with (
            patch(
                "app.application.modstore_local_client.prefer_local_modstore",
                return_value=True,
            ),
            patch(
                "app.fastapi_routes.xcmax_admin._market_admin_proxy",
                new=AsyncMock(return_value={"success": True, "proxied": True}),
            ),
        ):
            result = await admin_routes._digest_local_or_proxy(
                req, "POST", "/api/agent/butler/daily-digests"
            )
        assert isinstance(result, dict)
        assert result.get("proxied") is True

    @pytest.mark.asyncio
    async def test_unknown_path_falls_through_to_proxy(self, digest_admin_branch):
        """Unknown path in local mode falls through to proxy."""
        req = MagicMock(spec=Request)
        with (
            patch(
                "app.application.modstore_local_client.prefer_local_modstore",
                return_value=True,
            ),
            patch(
                "app.fastapi_routes.xcmax_admin._market_admin_proxy",
                new=AsyncMock(return_value={"success": True, "proxied": True}),
            ),
        ):
            result = await admin_routes._digest_local_or_proxy(req, "GET", "/api/unknown/path")
        assert isinstance(result, dict)
        assert result.get("proxied") is True


class TestDailyDigestRoutes:
    @pytest.mark.asyncio
    async def test_list_daily_digests(self, client: TestClient):
        assert_admin_list(
            client,
            "app.fastapi_routes.xcmax_admin._digest_local_or_proxy",
            "/api/xcmax/admin/daily-digests?limit=10&offset=0",
        )

    @pytest.mark.asyncio
    async def test_get_daily_digest(self, client: TestClient):
        with patch(
            "app.fastapi_routes.xcmax_admin._digest_local_or_proxy",
            new=AsyncMock(return_value={"success": True, "data": {"id": 1}}),
        ):
            response = client.get("/api/xcmax/admin/daily-digests/1")
        assert response.status_code == 200

    @pytest.mark.asyncio
    async def test_get_daily_digest_artifacts(self, client: TestClient):
        assert_admin_list(
            client,
            "app.fastapi_routes.xcmax_admin._digest_local_or_proxy",
            "/api/xcmax/admin/daily-digests/1/artifacts",
        )

    @pytest.mark.asyncio
    async def test_list_action_items(self, client: TestClient):
        assert_admin_list(
            client,
            "app.fastapi_routes.xcmax_admin._digest_local_or_proxy",
            "/api/xcmax/admin/action-items?kind=patch&day=2026-06-17",
        )

    @pytest.mark.asyncio
    async def test_list_action_items_no_params(self, client: TestClient):
        assert_admin_list(
            client,
            "app.fastapi_routes.xcmax_admin._digest_local_or_proxy",
            "/api/xcmax/admin/action-items",
        )

    @pytest.mark.asyncio
    async def test_action_items_stats(self, client: TestClient):
        with patch(
            "app.fastapi_routes.xcmax_admin._digest_local_or_proxy",
            new=AsyncMock(return_value={"success": True, "data": {}}),
        ):
            response = client.get("/api/xcmax/admin/action-items/stats?kind=patch&day=2026-06-17")
        assert response.status_code == 200

    @pytest.mark.asyncio
    async def test_action_items_stats_no_params(self, client: TestClient):
        with patch(
            "app.fastapi_routes.xcmax_admin._digest_local_or_proxy",
            new=AsyncMock(return_value={"success": True, "data": {}}),
        ):
            response = client.get("/api/xcmax/admin/action-items/stats")
        assert response.status_code == 200

    @pytest.mark.asyncio
    async def test_start_digest_vibe_prep_session(self, client: TestClient):
        assert_admin_dispatch(
            client, "/api/xcmax/admin/daily-digests/1/vibe-prep/sessions", "option", "value"
        )

    @pytest.mark.asyncio
    async def test_start_digest_line_execute(self, client: TestClient):
        assert_admin_dispatch(
            client, "/api/xcmax/admin/daily-digests/1/line-execute", "option", "value"
        )

    @pytest.mark.asyncio
    async def test_get_digest_vibe_prep_session(self, client: TestClient):
        with patch(
            "app.fastapi_routes.xcmax_admin._market_admin_proxy",
            new=AsyncMock(return_value={"success": True}),
        ):
            response = client.get("/api/xcmax/admin/digest-vibe-prep/sessions/abc123")
        assert response.status_code == 200

    @pytest.mark.asyncio
    async def test_get_digest_vibe_prep_session_empty_id(self, client: TestClient):
        response = client.get("/api/xcmax/admin/digest-vibe-prep/sessions/")
        assert response.status_code in (400, 404, 422)

    @pytest.mark.asyncio
    async def test_start_all_hands_report_session(self, client: TestClient):
        assert_admin_dispatch(
            client, "/api/xcmax/admin/all-hands-report/sessions", "option", "value"
        )

    @pytest.mark.asyncio
    async def test_get_all_hands_report_session(self, client: TestClient):
        with patch(
            "app.fastapi_routes.xcmax_admin._market_admin_proxy",
            new=AsyncMock(return_value={"success": True}),
        ):
            response = client.get("/api/xcmax/admin/all-hands-report/sessions/abc123")
        assert response.status_code == 200


class TestDigestLocalOrProxyDeep:
    """Deep coverage for _digest_local_or_proxy."""

    @pytest.mark.asyncio
    async def test_prefer_local_false_uses_proxy(self, digest_admin_branch):
        """When prefer_local_modstore is False, should use proxy with admin session."""
        req = MagicMock(spec=Request)
        with (
            patch(
                "app.application.modstore_local_client.prefer_local_modstore",
                return_value=False,
            ),
            patch(
                "app.fastapi_routes.xcmax_admin._market_admin_proxy",
                new=AsyncMock(return_value={"success": True, "proxied": True}),
            ) as mock_proxy,
            patch(
                "app.fastapi_routes.xcmax_admin._fetch_remote_xcmax_daily_digests",
                new=AsyncMock(return_value=None),
            ),
        ):
            result = await admin_routes._digest_local_or_proxy(
                req, "GET", "/api/agent/butler/daily-digests?limit=10"
            )
        assert isinstance(result, dict)
        assert result.get("proxied") is True
        # Should require admin session
        args, kwargs = mock_proxy.call_args
        assert kwargs.get("require_admin_session") is True

    @pytest.mark.asyncio
    async def test_prefer_local_true_get_uses_local(self, digest_admin_branch):
        """When prefer_local_modstore is True and GET, should use local."""
        req = MagicMock(spec=Request)
        with (
            patch(
                "app.application.modstore_local_client.prefer_local_modstore",
                return_value=True,
            ),
            patch(
                "app.application.digest_email_app_service.list_daily_digests_local",
                new=AsyncMock(return_value={"success": True, "data": [{"id": 9}]}),
            ),
        ):
            result = await admin_routes._digest_local_or_proxy(
                req, "GET", "/api/agent/butler/daily-digests?limit=20&offset=0"
            )
        assert isinstance(result, dict)
        assert result["success"] is True
        assert result["data"][0]["id"] == 9

    @pytest.mark.asyncio
    async def test_local_path_with_query_params(self, digest_admin_branch):
        """Local path with query params should parse them."""
        req = MagicMock(spec=Request)
        with (
            patch(
                "app.application.modstore_local_client.prefer_local_modstore",
                return_value=True,
            ),
            patch(
                "app.application.digest_email_app_service.list_daily_digests_local",
                new=AsyncMock(return_value={"success": True, "data": [{"id": 1}]}),
            ) as mock_list,
        ):
            result = await admin_routes._digest_local_or_proxy(
                req, "GET", "/api/agent/butler/daily-digests?limit=20&offset=0"
            )
        assert isinstance(result, dict)
        # Should parse limit and offset from query
        args, kwargs = mock_list.call_args
        assert kwargs.get("limit") == 20
        assert kwargs.get("offset") == 0

    @pytest.mark.asyncio
    async def test_local_action_items_with_query_params(self, digest_admin_branch):
        """Local action-items path with query params should parse them."""
        req = MagicMock(spec=Request)
        with (
            patch(
                "app.application.modstore_local_client.prefer_local_modstore",
                return_value=True,
            ),
            patch(
                "app.application.digest_email_app_service.action_items_stats_local",
                new=AsyncMock(return_value={"success": True, "data": {}}),
            ) as mock_stats,
        ):
            result = await admin_routes._digest_local_or_proxy(
                req, "GET", "/api/admin/action-items/stats?kind=patch&day=2026-06-17"
            )
        assert isinstance(result, dict)
        args, kwargs = mock_stats.call_args
        assert kwargs.get("kind") == "patch"
        assert kwargs.get("day") == "2026-06-17"

    @pytest.mark.asyncio
    async def test_local_action_items_with_only_kind(self, digest_admin_branch):
        """Local action-items path with only kind param."""
        req = MagicMock(spec=Request)
        with (
            patch(
                "app.application.modstore_local_client.prefer_local_modstore",
                return_value=True,
            ),
            patch(
                "app.application.digest_email_app_service.list_action_items_local",
                new=AsyncMock(return_value={"success": True, "data": []}),
            ) as mock_list,
        ):
            result = await admin_routes._digest_local_or_proxy(
                req, "GET", "/api/admin/action-items?kind=update"
            )
        assert isinstance(result, dict)
        args, kwargs = mock_list.call_args
        assert kwargs.get("kind") == "update"
        assert kwargs.get("day") == ""

    @pytest.mark.asyncio
    async def test_local_action_items_with_only_day(self, digest_admin_branch):
        """Local action-items path with only day param."""
        req = MagicMock(spec=Request)
        with (
            patch(
                "app.application.modstore_local_client.prefer_local_modstore",
                return_value=True,
            ),
            patch(
                "app.application.digest_email_app_service.list_action_items_local",
                new=AsyncMock(return_value={"success": True, "data": []}),
            ) as mock_list,
        ):
            result = await admin_routes._digest_local_or_proxy(
                req, "GET", "/api/admin/action-items?day=2026-06-17"
            )
        assert isinstance(result, dict)
        args, kwargs = mock_list.call_args
        assert kwargs.get("kind") == ""
        assert kwargs.get("day") == "2026-06-17"
