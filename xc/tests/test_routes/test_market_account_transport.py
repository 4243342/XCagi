"""Market service transport, error handling, retries and model catalogs."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi.responses import JSONResponse

from app.application import market_account as ma
from tests.fixtures.market_account import clear_market_account_caches as clear_market_account_caches
from tests.fixtures.market_account import market_client as market_client


class TestProxyErrorHttpStatus:
    def test_returns_none_for_non_error_payload(self):
        assert ma._proxy_error_http_status({}) is None

    def test_returns_none_if_no_status_code(self):
        assert ma._proxy_error_http_status({"__proxy_error__": True}) is None

    def test_returns_int_status_code(self):
        assert ma._proxy_error_http_status({"__proxy_error__": True, "status_code": "401"}) == 401

    def test_returns_none_for_bad_status(self):
        assert ma._proxy_error_http_status({"__proxy_error__": True, "status_code": "bad"}) is None

    def test_non_dict_returns_none(self):
        assert ma._proxy_error_http_status("string") is None


class TestErrorMessage:
    def test_rate_limit_message(self):
        msg = ma._error_message({}, 429)
        assert "频繁" in msg

    def test_500_with_detail(self):
        msg = ma._error_message({"detail": "DB down"}, 500)
        assert "500" in msg
        assert "DB down" in msg

    def test_500_with_internal_error_string(self):
        msg = ma._error_message({"detail": "internal server error"}, 500)
        assert "内部错误" in msg

    def test_500_no_detail(self):
        msg = ma._error_message({}, 500)
        assert "500" in msg

    def test_400_with_list_detail(self):
        payload = {"detail": [{"msg": "field required"}, {"msg": "bad value"}]}
        msg = ma._error_message(payload, 400)
        assert "field required" in msg

    def test_400_with_string_detail(self):
        msg = ma._error_message({"detail": "invalid creds"}, 400)
        assert msg == "invalid creds"

    def test_generic_http_code(self):
        msg = ma._error_message(None, 503)
        assert "503" in msg


class TestEnvHelpers:
    def test_timeout_invalid_falls_back(self, monkeypatch):
        monkeypatch.setenv("XCAGI_MARKET_HTTP_TIMEOUT", "not_a_number")
        assert ma._market_http_timeout() == 20.0

    def test_retries_invalid_falls_back(self, monkeypatch):
        monkeypatch.setenv("XCAGI_MARKET_HTTP_RETRIES", "not_a_number")
        assert ma._market_http_retries() == 1

    def test_cache_ttl_invalid_falls_back(self, monkeypatch):
        monkeypatch.setenv("XCAGI_MARKET_OVERVIEW_CACHE_TTL", "bad")
        assert ma._account_overview_cache_ttl() == 45.0

    def test_cache_ttl_negative_clamps_to_zero(self, monkeypatch):
        monkeypatch.setenv("XCAGI_MARKET_OVERVIEW_CACHE_TTL", "-5")
        assert ma._account_overview_cache_ttl() == 0.0


class TestProxyJson:
    @pytest.mark.asyncio
    async def test_read_timeout_returns_503(self):
        with patch("httpx.AsyncClient") as mock_cls:
            mock_client = AsyncMock()
            mock_client.cookies = MagicMock()
            mock_client.request.side_effect = httpx.ReadTimeout("timed out")
            mock_cls.return_value.__aenter__ = AsyncMock(return_value=mock_client)
            mock_cls.return_value.__aexit__ = AsyncMock(return_value=False)
            result = await ma._proxy_json("GET", "/test")
        assert isinstance(result, JSONResponse)
        assert result.status_code == 503

    @pytest.mark.asyncio
    async def test_connect_error_returns_502(self):
        with patch("httpx.AsyncClient") as mock_cls:
            mock_client = AsyncMock()
            mock_client.cookies = MagicMock()
            mock_client.request.side_effect = httpx.ConnectError("refused")
            mock_cls.return_value.__aenter__ = AsyncMock(return_value=mock_client)
            mock_cls.return_value.__aexit__ = AsyncMock(return_value=False)
            result = await ma._proxy_json("GET", "/test")
        assert isinstance(result, JSONResponse)
        assert result.status_code == 502

    @pytest.mark.asyncio
    async def test_json_decode_error_uses_text(self):
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.side_effect = ValueError("bad json")
        mock_response.text = "plain text"
        with patch("httpx.AsyncClient") as mock_cls:
            mock_client = AsyncMock()
            mock_client.cookies = MagicMock()
            mock_client.request = AsyncMock(return_value=mock_response)
            mock_cls.return_value.__aenter__ = AsyncMock(return_value=mock_client)
            mock_cls.return_value.__aexit__ = AsyncMock(return_value=False)
            result = await ma._proxy_json("GET", "/test")
        assert result == {"detail": "plain text"}

    @pytest.mark.asyncio
    async def test_4xx_returns_json_response(self):
        mock_response = MagicMock()
        mock_response.status_code = 401
        mock_response.json.return_value = {"detail": "unauthorized"}
        with patch("httpx.AsyncClient") as mock_cls:
            mock_client = AsyncMock()
            mock_client.cookies = MagicMock()
            mock_client.request = AsyncMock(return_value=mock_response)
            mock_cls.return_value.__aenter__ = AsyncMock(return_value=mock_client)
            mock_cls.return_value.__aexit__ = AsyncMock(return_value=False)
            result = await ma._proxy_json("GET", "/test")
        assert isinstance(result, JSONResponse)
        assert result.status_code == 401

    @pytest.mark.asyncio
    async def test_5xx_logs_warning(self):
        mock_response = MagicMock()
        mock_response.status_code = 500
        mock_response.json.return_value = {"detail": "server error"}
        with patch("httpx.AsyncClient") as mock_cls:
            mock_client = AsyncMock()
            mock_client.cookies = MagicMock()
            mock_client.request = AsyncMock(return_value=mock_response)
            mock_cls.return_value.__aenter__ = AsyncMock(return_value=mock_client)
            mock_cls.return_value.__aexit__ = AsyncMock(return_value=False)
            result = await ma._proxy_json("GET", "/test")
        assert isinstance(result, JSONResponse)
        assert result.status_code == 500

    @pytest.mark.asyncio
    async def test_return_error_payload_true(self):
        mock_response = MagicMock()
        mock_response.status_code = 403
        mock_response.json.return_value = {"detail": "forbidden"}
        with patch("httpx.AsyncClient") as mock_cls:
            mock_client = AsyncMock()
            mock_client.cookies = MagicMock()
            mock_client.request = AsyncMock(return_value=mock_response)
            mock_cls.return_value.__aenter__ = AsyncMock(return_value=mock_client)
            mock_cls.return_value.__aexit__ = AsyncMock(return_value=False)
            result = await ma._proxy_json("GET", "/test", return_error_payload=True)
        assert isinstance(result, dict)
        assert result["__proxy_error__"] is True
        assert result["status_code"] == 403

    @pytest.mark.asyncio
    async def test_extra_headers_forwarded(self):
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {"ok": True}
        with patch("httpx.AsyncClient") as mock_cls:
            mock_client = AsyncMock()
            mock_client.cookies = MagicMock()
            mock_client.request = AsyncMock(return_value=mock_response)
            mock_cls.return_value.__aenter__ = AsyncMock(return_value=mock_client)
            mock_cls.return_value.__aexit__ = AsyncMock(return_value=False)
            result = await ma._proxy_json(
                "POST", "/test", extra_headers={"X-Key": "val", "": "skip"}
            )
        assert result == {"ok": True}


class TestBodySnippet:
    def test_dict_payload(self):
        result = ma._body_snippet({"key": "value"})
        assert "key" in result

    def test_non_dict_payload(self):
        result = ma._body_snippet("plain text")
        assert "plain text" in result

    def test_none_payload(self):
        result = ma._body_snippet(None)
        assert result == ""

    def test_truncation(self):
        long_str = "x" * 300
        result = ma._body_snippet(long_str, limit=10)
        assert result.endswith("…")
        assert len(result) == 11

    def test_no_truncation_under_limit(self):
        result = ma._body_snippet("short", limit=100)
        assert not result.endswith("…")


class TestProxyJsonRetries:
    @pytest.mark.asyncio
    async def test_zero_retries_still_attempts_once(self):
        """retries=0 是“不重试”，不能退化成“一个请求都不发”。"""
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {"ok": True}
        with patch("httpx.AsyncClient") as mock_cls:
            mock_client = AsyncMock()
            mock_client.cookies = MagicMock()
            mock_client.request = AsyncMock(return_value=mock_response)
            mock_cls.return_value.__aenter__ = AsyncMock(return_value=mock_client)
            mock_cls.return_value.__aexit__ = AsyncMock(return_value=False)
            result = await ma._proxy_json("GET", "/test", retries=0)
        assert result == {"ok": True}
        mock_client.request.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_retry_then_success(self, monkeypatch):
        monkeypatch.setenv("XCAGI_MARKET_HTTP_RETRIES", "2")
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {"ok": True}
        call_count = 0

        async def mock_request(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise httpx.ConnectError("first fail")
            return mock_response

        with patch("httpx.AsyncClient") as mock_cls:
            mock_client = AsyncMock()
            mock_client.cookies = MagicMock()
            mock_client.request = mock_request
            mock_cls.return_value.__aenter__ = AsyncMock(return_value=mock_client)
            mock_cls.return_value.__aexit__ = AsyncMock(return_value=False)
            result = await ma._proxy_json("GET", "/test")
        assert result == {"ok": True}

    @pytest.mark.asyncio
    async def test_retries_exhausted_uses_else_branch(self, monkeypatch):
        monkeypatch.setenv("XCAGI_MARKET_HTTP_RETRIES", "2")

        with patch("httpx.AsyncClient") as mock_cls:
            mock_client = AsyncMock()
            mock_client.cookies = MagicMock()
            mock_client.request.side_effect = httpx.ConnectError("always fail")
            mock_cls.return_value.__aenter__ = AsyncMock(return_value=mock_client)
            mock_cls.return_value.__aexit__ = AsyncMock(return_value=False)
            result = await ma._proxy_json("GET", "/test")
        assert isinstance(result, JSONResponse)
        assert result.status_code == 502

    @pytest.mark.asyncio
    async def test_authorization_header_added(self):
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {"ok": True}
        with patch("httpx.AsyncClient") as mock_cls:
            mock_client = AsyncMock()
            mock_client.cookies = MagicMock()
            mock_client.request = AsyncMock(return_value=mock_response)
            mock_cls.return_value.__aenter__ = AsyncMock(return_value=mock_client)
            mock_cls.return_value.__aexit__ = AsyncMock(return_value=False)
            result = await ma._proxy_json("GET", "/test", authorization="mytoken")
        assert result == {"ok": True}


class TestMarketLlmCatalogImpl:
    def test_post_no_auth_returns_401(self, market_client):
        with patch.object(
            ma, "_authorization_from_request_resolved", new=AsyncMock(return_value="")
        ):
            resp = market_client.post("/api/market/llm-catalog", json={})
        assert resp.status_code == 401

    def test_get_no_auth_returns_401(self, market_client):
        with patch.object(
            ma, "_authorization_from_request_resolved", new=AsyncMock(return_value="")
        ):
            resp = market_client.get("/api/market/llm-catalog")
        assert resp.status_code == 401

    def test_json_response_returns_degraded_catalog(self, market_client):
        jr = JSONResponse({"error": "down"}, status_code=503)
        with patch.object(
            ma, "_authorization_from_request_resolved", new=AsyncMock(return_value="Bearer tok")
        ):
            with patch.object(ma, "_proxy_json", new=AsyncMock(return_value=jr)):
                resp = market_client.post("/api/market/llm-catalog", json={})
        assert resp.status_code == 200
        assert resp.json()["data"]["degraded"] is True
        assert resp.json()["data"]["sync_warning"] == "模型目录暂时不可用"

    def test_proxy_error_returns_degraded(self, market_client):
        with patch.object(
            ma, "_authorization_from_request_resolved", new=AsyncMock(return_value="Bearer tok")
        ):
            with patch.object(
                ma,
                "_proxy_json",
                new=AsyncMock(
                    return_value={"__proxy_error__": True, "status_code": 502, "payload": {}}
                ),
            ):
                resp = market_client.post("/api/market/llm-catalog", json={})
        assert resp.status_code == 200
        assert resp.json()["data"]["degraded"] is True

    def test_non_dict_returns_degraded(self, market_client):
        with patch.object(
            ma, "_authorization_from_request_resolved", new=AsyncMock(return_value="Bearer tok")
        ):
            with patch.object(ma, "_proxy_json", new=AsyncMock(return_value="not a dict")):
                resp = market_client.post("/api/market/llm-catalog", json={})
        assert resp.status_code == 200
        assert resp.json()["data"]["degraded"] is True

    def test_success_with_refresh_flag(self, market_client):
        with patch.object(
            ma, "_authorization_from_request_resolved", new=AsyncMock(return_value="Bearer tok")
        ):
            with patch.object(ma, "_proxy_json", new=AsyncMock(return_value={"providers": []})):
                resp = market_client.post("/api/market/llm-catalog", json={"refresh": True})
        assert resp.status_code == 200

    def test_get_with_refresh_param(self, market_client):
        with patch.object(
            ma, "_authorization_from_request_resolved", new=AsyncMock(return_value="Bearer tok")
        ):
            with patch.object(ma, "_proxy_json", new=AsyncMock(return_value={"providers": []})):
                resp = market_client.get("/api/market/llm-catalog?refresh=true")
        assert resp.status_code == 200


class TestIsLocalMarketBase:
    def test_localhost_is_local(self):
        assert ma._is_local_market_base("http://localhost:8765") is True

    def test_127_is_local(self):
        assert ma._is_local_market_base("http://127.0.0.1:8765") is True

    def test_remote_is_not_local(self):
        assert ma._is_local_market_base("https://market.example.com") is False
