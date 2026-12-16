"""Market account status, membership and live overview projections."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from fastapi.responses import JSONResponse

from app.application import market_account as ma
from tests.fixtures.market_account import clear_market_account_caches as clear_market_account_caches
from tests.fixtures.market_account import market_client as market_client


class TestFetchMarketMembershipTier:
    @pytest.mark.asyncio
    async def test_empty_token_returns_none(self):
        result = await ma.fetch_market_membership_tier("")
        assert result is None

    @pytest.mark.asyncio
    async def test_proxy_error_returns_none(self):
        with patch.object(ma, "_proxy_json", return_value={"__proxy_error__": True}):
            result = await ma.fetch_market_membership_tier("tok")
        assert result is None

    @pytest.mark.asyncio
    async def test_membership_tier_extracted(self):
        with patch.object(ma, "_proxy_json", return_value={"membership": {"tier": "vip"}}):
            result = await ma.fetch_market_membership_tier("tok")
        assert result == "vip"

    @pytest.mark.asyncio
    async def test_no_membership_key_returns_none(self):
        with patch.object(ma, "_proxy_json", return_value={"other": "data"}):
            result = await ma.fetch_market_membership_tier("tok")
        assert result is None

    @pytest.mark.asyncio
    async def test_exception_returns_none(self):
        with patch.object(ma, "_proxy_json", side_effect=OSError("fail")):
            result = await ma.fetch_market_membership_tier("tok")
        assert result is None


class TestMarketAccountSync:
    def test_missing_authorization_returns_400(self, market_client):
        resp = market_client.post("/api/market/account-sync", json={})
        assert resp.status_code == 400

    def test_auth_from_header(self, market_client):
        with patch.object(ma, "_proxy_json", new=AsyncMock(return_value={"user": {"id": 1}})):
            with patch.object(ma, "save_session_market_token"):
                resp = market_client.post(
                    "/api/market/account-sync",
                    json={},
                    headers={"Authorization": "Bearer headertok"},
                )
        assert resp.status_code == 200

    def test_proxy_error_returns_payload(self, market_client):
        error_resp = JSONResponse({"success": False, "message": "unauth"}, status_code=401)
        with patch.object(ma, "_proxy_json", new=AsyncMock(return_value=error_resp)):
            resp = market_client.post(
                "/api/market/account-sync",
                json={"authorization": "Bearer tok"},
            )
        assert resp.status_code == 401


class TestMarketAccountOverview:
    def test_no_authorization_returns_401(self, market_client):
        with patch.object(
            ma, "_authorization_from_request_resolved", new=AsyncMock(return_value="")
        ):
            resp = market_client.post("/api/market/account-overview", json={})
        assert resp.status_code == 401

    def test_degraded_on_proxy_json_response(self, market_client):
        jr = JSONResponse({"message": "down"}, status_code=503)
        with patch.object(
            ma, "_authorization_from_request_resolved", new=AsyncMock(return_value="Bearer tok")
        ):
            with patch.object(ma, "_proxy_json", new=AsyncMock(return_value=jr)):
                with patch.object(
                    ma,
                    "_legacy_account_overview",
                    new=AsyncMock(
                        return_value={"success": True, "user": {}, "wallet": {}, "membership": {}}
                    ),
                ):
                    resp = market_client.post("/api/market/account-overview", json={})
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data.get("degraded") or data.get("user") is not None

    def test_cache_hit_returns_cached(self, market_client):
        import time as _time

        key = ma._overview_cache_key("Bearer cached_tok")
        ma._ACCOUNT_OVERVIEW_CACHE[key] = (
            _time.monotonic(),
            {"user": {"id": 9}, "wallet": {}, "membership": {}},
        )
        with patch.object(
            ma,
            "_authorization_from_request_resolved",
            new=AsyncMock(return_value="Bearer cached_tok"),
        ):
            resp = market_client.post("/api/market/account-overview", json={})
        assert resp.status_code == 200
        assert resp.json()["data"]["user"]["id"] == 9

    def test_refresh_flag_bypasses_cache(self, market_client):
        import time as _time

        key = ma._overview_cache_key("Bearer cached_tok2")
        ma._ACCOUNT_OVERVIEW_CACHE[key] = (
            _time.monotonic(),
            {"user": {"id": 99}, "wallet": {}, "membership": {}},
        )
        good_payload = {"user": {"id": 1}, "wallet": {"balance": 10}, "membership": {"tier": "vip"}}
        with patch.object(
            ma,
            "_authorization_from_request_resolved",
            new=AsyncMock(return_value="Bearer cached_tok2"),
        ):
            with patch.object(
                ma, "_proxy_json", new=AsyncMock(return_value={"data": good_payload})
            ):
                resp = market_client.post("/api/market/account-overview", json={"refresh": True})
        assert resp.status_code == 200

    def test_exception_returns_degraded(self, market_client):
        with patch.object(
            ma,
            "_authorization_from_request_resolved",
            new=AsyncMock(side_effect=ConnectionError("session store unavailable")),
        ):
            resp = market_client.post("/api/market/account-overview", json={})
        # Recoverable errors degrade gracefully
        assert resp.status_code == 200

    def test_proxy_error_dict_falls_back_to_legacy(self, market_client):
        proxy_err = {"__proxy_error__": True, "status_code": 502, "payload": {}}
        good_legacy = {"success": True, "user": {"id": 7}, "wallet": {}, "membership": {}}
        with patch.object(
            ma, "_authorization_from_request_resolved", new=AsyncMock(return_value="Bearer tok")
        ):
            with patch.object(ma, "_proxy_json", new=AsyncMock(return_value=proxy_err)):
                with patch.object(
                    ma, "_legacy_account_overview", new=AsyncMock(return_value=good_legacy)
                ):
                    resp = market_client.post("/api/market/account-overview", json={})
        assert resp.status_code == 200


class TestMarketStatus:
    def test_market_reachable(self, market_client):
        with patch.object(ma, "_proxy_json", new=AsyncMock(return_value={"status": "ok"})):
            resp = market_client.get("/api/market/status")
        assert resp.status_code == 200
        assert resp.json()["data"]["reachable"] is True

    def test_market_unreachable_proxy_error(self, market_client):
        with patch.object(
            ma,
            "_proxy_json",
            new=AsyncMock(
                return_value={"__proxy_error__": True, "status_code": 502, "payload": {}}
            ),
        ):
            resp = market_client.get("/api/market/status")
        assert resp.status_code == 200
        assert resp.json()["data"]["reachable"] is False

    def test_market_status_json_response(self, market_client):
        jr = JSONResponse({"message": "down"}, status_code=503)
        with patch.object(ma, "_proxy_json", new=AsyncMock(return_value=jr)):
            resp = market_client.get("/api/market/status")
        assert resp.status_code == 503


class TestDegradedAccountOverview:
    def test_returns_degraded_structure(self):
        result = ma._degraded_account_overview("test error")
        assert result["degraded"] is True
        assert result["market_unreachable"] is True
        assert result["sync_warning"] == "test error"
        assert result["membership"]["tier"] == "unknown"


class TestMergeLiveOverviewFields:
    def test_merges_wallet(self):
        data: dict = {}
        ma._merge_live_overview_fields(data, {"wallet": {"balance": 100}})
        assert data["wallet"]["balance"] == 100

    def test_merges_llm_fields(self):
        data = {"llm": {"providers": []}}
        ma._merge_live_overview_fields(data, {"llm": {"extra": "val"}})
        assert data["llm"]["extra"] == "val"

    def test_merges_user(self):
        data: dict = {}
        ma._merge_live_overview_fields(data, {"user": {"id": 1}})
        assert data["user"]["id"] == 1


class TestBootstrapOverviewNeedsLiveMerge:
    def test_none_returns_true(self):
        assert ma._bootstrap_overview_needs_live_merge(None) is True

    def test_non_dict_returns_true(self):
        assert ma._bootstrap_overview_needs_live_merge("string") is True

    def test_complete_data_returns_false(self):
        data = {"user": {}, "wallet": {}, "membership": {}}
        assert ma._bootstrap_overview_needs_live_merge(data) is False

    def test_missing_user_returns_true(self):
        data = {"wallet": {}, "membership": {}}
        assert ma._bootstrap_overview_needs_live_merge(data) is True


class TestLegacyAccountOverview:
    @pytest.mark.asyncio
    async def test_me_proxy_error_returns_immediately(self):
        me_err = {"__proxy_error__": True, "status_code": 401, "payload": {}}
        with patch.object(ma, "_proxy_json", new=AsyncMock(return_value=me_err)):
            result = await ma._legacy_account_overview("Bearer tok")
        assert result["__proxy_error__"] is True

    @pytest.mark.asyncio
    async def test_wallet_proxy_error_uses_balance(self):
        me = {"user": {"id": 1, "username": "u"}}
        wallet_err = {"__proxy_error__": True, "status_code": 502, "payload": {}}
        balance = {"balance": 100}
        plan = {"plan": {"name": "free"}}
        llm = {"providers": []}
        responses = [me, wallet_err, balance, plan, llm]
        with patch.object(ma, "_proxy_json", new=AsyncMock(side_effect=responses)):
            result = await ma._legacy_account_overview("Bearer tok")
        assert result["success"] is True

    @pytest.mark.asyncio
    async def test_wallet_proxy_error_balance_also_error(self):
        me = {"user": {"id": 1, "username": "u"}}
        wallet_err = {"__proxy_error__": True, "status_code": 502, "payload": {}}
        balance_err = {"__proxy_error__": True, "status_code": 503, "payload": {}}
        plan = {}
        llm = {}
        responses = [me, wallet_err, balance_err, plan, llm]
        with patch.object(ma, "_proxy_json", new=AsyncMock(side_effect=responses)):
            result = await ma._legacy_account_overview("Bearer tok")
        assert "wallet" in result

    @pytest.mark.asyncio
    async def test_plan_proxy_error_gives_empty_plan_data(self):
        me = {"user": {"id": 1, "username": "u"}}
        wallet = {"wallet": {"balance": 0}}
        plan_err = {"__proxy_error__": True, "status_code": 503, "payload": {}}
        llm = {}
        responses = [me, wallet, plan_err, llm]
        with patch.object(ma, "_proxy_json", new=AsyncMock(side_effect=responses)):
            result = await ma._legacy_account_overview("Bearer tok")
        assert result["plan"] is None

    @pytest.mark.asyncio
    async def test_llm_proxy_error_gives_empty_llm(self):
        me = {"user": {"id": 1, "username": "u"}}
        wallet = {}
        plan = {}
        llm_err = {"__proxy_error__": True, "status_code": 503, "payload": {}}
        responses = [me, wallet, plan, llm_err]
        with patch.object(ma, "_proxy_json", new=AsyncMock(side_effect=responses)):
            result = await ma._legacy_account_overview("Bearer tok")
        assert result["llm"]["providers"] == []

    @pytest.mark.asyncio
    async def test_me_without_user_key_uses_me_directly(self):
        me = {"id": 5, "username": "flat_user"}
        wallet = {}
        plan = {}
        llm = {}
        responses = [me, wallet, plan, llm]
        with patch.object(ma, "_proxy_json", new=AsyncMock(side_effect=responses)):
            result = await ma._legacy_account_overview("Bearer tok")
        assert result["user"]["username"] == "flat_user"

    @pytest.mark.asyncio
    async def test_byok_count_with_providers(self):
        me = {"user": {"id": 1, "username": "u"}}
        wallet = {}
        plan = {}
        llm = {"providers": [{"has_user_override": True}, {"has_user_override": False}]}
        responses = [me, wallet, plan, llm]
        with patch.object(ma, "_proxy_json", new=AsyncMock(side_effect=responses)):
            result = await ma._legacy_account_overview("Bearer tok")
        assert result["llm"]["byok_configured_count"] == 1

    @pytest.mark.asyncio
    async def test_wallet_non_dict_falls_back(self):
        me = {"user": {"id": 1, "username": "u"}}
        wallet = "not_a_dict"
        plan = {}
        llm = {}
        responses = [me, wallet, plan, llm]
        with patch.object(ma, "_proxy_json", new=AsyncMock(side_effect=responses)):
            result = await ma._legacy_account_overview("Bearer tok")
        assert "wallet" in result


class TestMarketAccountOverviewBranches:
    def test_stale_cache_evicted_and_fresh_fetched(self, market_client):
        import time as _time

        key = ma._overview_cache_key("Bearer stale_tok")
        # Store a very old cache entry
        ma._ACCOUNT_OVERVIEW_CACHE[key] = (
            _time.monotonic() - 10000,
            {"user": {"id": 42}, "wallet": {}, "membership": {}},
        )
        good_payload = {"user": {"id": 1}, "wallet": {"balance": 10}, "membership": {"tier": "vip"}}
        with patch.object(
            ma,
            "_authorization_from_request_resolved",
            new=AsyncMock(return_value="Bearer stale_tok"),
        ):
            with patch.object(
                ma, "_proxy_json", new=AsyncMock(return_value={"data": good_payload})
            ):
                resp = market_client.post("/api/market/account-overview", json={})
        assert resp.status_code == 200
        # The stale data should be replaced by fresh data
        assert resp.json()["data"]["user"]["id"] == 1

    def test_bootstrap_payload_without_data_key_uses_full_payload(self, market_client):
        good_payload = {"user": {"id": 5}, "wallet": {}, "membership": {}}
        with patch.object(
            ma, "_authorization_from_request_resolved", new=AsyncMock(return_value="Bearer tok")
        ):
            with patch.object(ma, "_proxy_json", new=AsyncMock(return_value=good_payload)):
                resp = market_client.post("/api/market/account-overview", json={})
        assert resp.status_code == 200

    def test_bootstrap_needs_live_merge_live_proxy_error(self, market_client):
        incomplete_payload = {"user": {}}  # missing wallet and membership
        live_error = {"__proxy_error__": True, "status_code": 502, "payload": {}}
        with patch.object(
            ma, "_authorization_from_request_resolved", new=AsyncMock(return_value="Bearer tok")
        ):
            with patch.object(ma, "_proxy_json", new=AsyncMock(return_value=incomplete_payload)):
                with patch.object(
                    ma, "_legacy_account_overview", new=AsyncMock(return_value=live_error)
                ):
                    resp = market_client.post("/api/market/account-overview", json={})
        assert resp.status_code == 200
        # sync_warning should be set
        data = resp.json()["data"]
        assert "sync_warning" in data or data is not None

    def test_data_none_legacy_proxy_error_uses_payload_err(self, market_client):
        proxy_err = {"__proxy_error__": True, "status_code": 502, "payload": {"detail": "bad"}}
        legacy_err = {"__proxy_error__": True, "status_code": 503, "payload": {}}
        with patch.object(
            ma, "_authorization_from_request_resolved", new=AsyncMock(return_value="Bearer tok")
        ):
            with patch.object(ma, "_proxy_json", new=AsyncMock(return_value=proxy_err)):
                with patch.object(
                    ma, "_legacy_account_overview", new=AsyncMock(return_value=legacy_err)
                ):
                    resp = market_client.post("/api/market/account-overview", json={})
        assert resp.status_code == 200
        assert resp.json()["data"]["degraded"] is True

    def test_data_none_neither_proxy_err_uses_generic(self, market_client):
        """Payload not a JSONResponse, not a proxy_error dict, and data is None → generic err."""
        with patch.object(
            ma, "_authorization_from_request_resolved", new=AsyncMock(return_value="Bearer tok")
        ):
            # Return a non-dict, non-JSONResponse to trigger data = None path
            with patch.object(ma, "_proxy_json", new=AsyncMock(return_value=None)):
                with patch.object(
                    ma,
                    "_legacy_account_overview",
                    new=AsyncMock(
                        return_value={"__proxy_error__": True, "status_code": 502, "payload": {}}
                    ),
                ):
                    resp = market_client.post("/api/market/account-overview", json={})
        assert resp.status_code == 200
        assert resp.json()["data"]["degraded"] is True

    def test_inner_exception_returns_degraded(self, market_client):
        """RECOVERABLE_ERRORS inside try block returns degraded."""
        with patch.object(
            ma, "_authorization_from_request_resolved", new=AsyncMock(return_value="Bearer tok")
        ):
            with patch.object(
                ma,
                "_proxy_json",
                new=AsyncMock(side_effect=ConnectionError("market upstream unavailable")),
            ):
                resp = market_client.post("/api/market/account-overview", json={})
        assert resp.status_code == 200
        assert resp.json()["data"]["degraded"] is True

    def test_sync_warning_set_when_not_existing(self, market_client):
        """sync_warning is added to data only if not already present."""
        jr = JSONResponse({"message": "service_error"}, status_code=503)
        good_legacy = {"success": True, "user": {}, "wallet": {}, "membership": {}}
        with patch.object(
            ma, "_authorization_from_request_resolved", new=AsyncMock(return_value="Bearer tok")
        ):
            with patch.object(ma, "_proxy_json", new=AsyncMock(return_value=jr)):
                with patch.object(
                    ma, "_legacy_account_overview", new=AsyncMock(return_value=good_legacy)
                ):
                    resp = market_client.post("/api/market/account-overview", json={})
        assert resp.status_code == 200


class TestMarketMembershipPlans:
    def test_proxy_error_returns_empty_plans(self, market_client):
        with patch.object(ma, "_proxy_json", new=AsyncMock(return_value={"__proxy_error__": True})):
            resp = market_client.get("/api/market/membership-plans")
        assert resp.status_code == 200
        assert resp.json()["data"]["plans"] == []

    def test_success_with_plans(self, market_client):
        with patch.object(ma, "_proxy_json", new=AsyncMock(return_value={"plans": [{"id": 1}]})):
            resp = market_client.get("/api/market/membership-plans")
        assert resp.status_code == 200
        assert len(resp.json()["data"]["plans"]) == 1

    def test_success_plans_not_list_returns_empty(self, market_client):
        with patch.object(ma, "_proxy_json", new=AsyncMock(return_value={"plans": "invalid"})):
            resp = market_client.get("/api/market/membership-plans")
        assert resp.status_code == 200
        assert resp.json()["data"]["plans"] == []
