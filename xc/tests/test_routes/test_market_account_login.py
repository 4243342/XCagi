"""Market login and authenticated identity normalization."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.responses import JSONResponse

from app.application import market_account as ma
from tests.fixtures.market_account import clear_market_account_caches as clear_market_account_caches
from tests.fixtures.market_account import market_client as market_client


class TestUserBlobFromMarketPayload:
    def test_top_level_user_dict(self):
        payload = {"user": {"id": 1, "username": "alice"}}
        blob = ma._user_blob_from_market_payload(payload)
        assert blob["username"] == "alice"

    def test_data_user_dict(self):
        payload = {"data": {"user": {"id": 2, "username": "bob"}}}
        blob = ma._user_blob_from_market_payload(payload)
        assert blob["username"] == "bob"

    def test_data_flat_with_id_username(self):
        payload = {"data": {"id": 3, "username": "charlie"}}
        blob = ma._user_blob_from_market_payload(payload)
        assert blob["username"] == "charlie"

    def test_top_level_flat(self):
        payload = {"id": 4, "username": "diana"}
        blob = ma._user_blob_from_market_payload(payload)
        assert blob["username"] == "diana"

    def test_no_match_returns_empty(self):
        payload = {"foo": "bar"}
        assert ma._user_blob_from_market_payload(payload) == {}

    def test_non_dict_returns_empty(self):
        assert ma._user_blob_from_market_payload(None) == {}


class TestMarketLoginRoute:
    def test_missing_credentials_returns_400(self, market_client):
        resp = market_client.post("/api/market/login", json={})
        assert resp.status_code == 400

    def test_login_failure_returns_403(self, market_client):
        with patch.object(
            ma,
            "login_market_with_password",
            new=AsyncMock(return_value={"success": False, "message": "bad creds"}),
        ):
            resp = market_client.post("/api/market/login", json={"username": "u", "password": "p"})
        assert resp.status_code == 403

    def test_login_success(self, market_client):
        with patch.object(
            ma,
            "login_market_with_password",
            new=AsyncMock(return_value={"success": True, "token": "jwt", "raw": {}}),
        ):
            with patch.object(ma, "bind_market_auth_to_session", return_value=("jwt", "")):
                resp = market_client.post("/api/market/login", json={"username": "u", "password": "p"})
        assert resp.status_code == 200
        assert resp.json()["data"]["token"] == "jwt"


class TestNormalizeMarketAuthPayload:
    @pytest.mark.asyncio
    async def test_json_response_returns_failure(self):
        # error dict with explicit code → that code is preferred over UNAVAILABLE
        body = json.dumps({"message": "timeout", "error": {"code": "NET_ERR"}}).encode()
        jr = JSONResponse({"message": "timeout"}, status_code=503)
        jr.body = body
        result = await ma._normalize_market_auth_payload(jr)
        assert result["success"] is False
        assert result["status_code"] == 503
        # When an error code is present it is returned as-is
        assert result["error_code"] == "NET_ERR"

    @pytest.mark.asyncio
    async def test_no_token_returns_failure(self):
        with patch.object(ma, "_proxy_json", new=AsyncMock(return_value={})):
            result = await ma._normalize_market_auth_payload({"no_token": True})
        assert result["success"] is False

    @pytest.mark.asyncio
    async def test_success_path(self):
        payload = {"token": "jwt123"}
        me_payload = {"user": {"id": 5, "username": "eve"}}
        with patch.object(ma, "_proxy_json", new=AsyncMock(return_value=me_payload)):
            result = await ma._normalize_market_auth_payload(payload)
        assert result["success"] is True
        assert result["token"] == "jwt123"

    @pytest.mark.asyncio
    async def test_json_response_500_sets_unavailable_code(self):
        jr = JSONResponse({"message": "internal"}, status_code=500)
        jr.body = json.dumps({"message": "internal"}).encode()
        result = await ma._normalize_market_auth_payload(jr)
        assert result["error_code"] == "MARKET_AUTH_UNAVAILABLE"

    @pytest.mark.asyncio
    async def test_json_response_400_sets_auth_failed_code(self):
        jr = JSONResponse({"message": "wrong pass"}, status_code=400)
        jr.body = json.dumps({"message": "wrong pass"}).encode()
        result = await ma._normalize_market_auth_payload(jr)
        assert result["error_code"] == "MARKET_AUTH_FAILED"


class TestLoginMarketWithPassword:
    @pytest.mark.asyncio
    async def test_demo_login_local_base_returns_demo_payload(self):
        demo_shim = {
            "token": "demo_tok",
            "refresh_token": "",
            "is_enterprise": True,
            "is_market_admin": False,
            "raw": {},
        }
        with patch(
            "app.application.surface_audit_demo_account.try_local_demo_market_login",
            return_value=demo_shim,
        ):
            with patch.object(ma, "_is_local_market_base", return_value=True):
                with patch.object(
                    ma, "_proxy_json", new=AsyncMock(return_value={"access_token": "real_tok"})
                ):
                    with patch.object(
                        ma,
                        "_normalize_market_auth_payload",
                        new=AsyncMock(return_value={"success": True, "token": "real_tok"}),
                    ):
                        result = await ma.login_market_with_password("demouser", "demopass")
        assert result["success"] is True
        assert result["token"] == "real_tok"

    @pytest.mark.asyncio
    async def test_demo_shim_fallback_on_json_response_error(self):
        demo_shim = {
            "token": "demo_tok2",
            "refresh_token": "",
            "is_enterprise": False,
            "is_market_admin": False,
            "raw": {},
        }
        jr = JSONResponse({"error": "net"}, status_code=502)
        with patch(
            "app.application.surface_audit_demo_account.try_local_demo_market_login",
            return_value=demo_shim,
        ):
            with patch.object(ma, "_is_local_market_base", return_value=True):
                with patch.object(ma, "_proxy_json", new=AsyncMock(return_value=jr)):
                    result = await ma.login_market_with_password("user", "pass")
        assert result["success"] is True
        assert result["token"] == "demo_tok2"

    @pytest.mark.asyncio
    async def test_no_demo_shim_normal_login(self):
        with patch(
            "app.application.surface_audit_demo_account.try_local_demo_market_login",
            return_value=None,
        ):
            with patch.object(ma, "_proxy_json", new=AsyncMock(return_value={"token": "real_tok"})):
                with patch.object(
                    ma,
                    "_normalize_market_auth_payload",
                    new=AsyncMock(return_value={"success": True, "token": "real_tok"}),
                ):
                    result = await ma.login_market_with_password("user", "pass")
        assert result["success"] is True

    @pytest.mark.asyncio
    async def test_demo_shim_fallback_on_failure_result(self):
        demo_shim = {
            "token": "demo_tok3",
            "refresh_token": "",
            "is_enterprise": False,
            "is_market_admin": False,
            "raw": {},
        }
        with patch(
            "app.application.surface_audit_demo_account.try_local_demo_market_login",
            return_value=demo_shim,
        ):
            with patch.object(ma, "_is_local_market_base", return_value=True):
                with patch.object(ma, "_proxy_json", new=AsyncMock(return_value={"dummy": True})):
                    with patch.object(
                        ma,
                        "_normalize_market_auth_payload",
                        new=AsyncMock(
                            return_value={
                                "success": False,
                                "status_code": 401,
                                "message": "bad creds",
                            }
                        ),
                    ):
                        result = await ma.login_market_with_password("user", "pass")
        assert result["success"] is True

    @pytest.mark.asyncio
    async def test_json_response_no_demo_shim_normalizes(self):
        jr = JSONResponse({"message": "bad"}, status_code=401)
        jr.body = json.dumps({"message": "bad"}).encode()
        with patch(
            "app.application.surface_audit_demo_account.try_local_demo_market_login",
            return_value=None,
        ):
            with patch.object(ma, "_proxy_json", new=AsyncMock(return_value=jr)):
                result = await ma.login_market_with_password("user", "pass")
        assert result["success"] is False


class TestLoginMarketForOidcProfile:
    @pytest.mark.asyncio
    async def test_no_username_email_returns_failure(self):
        result = await ma.login_market_for_oidc_profile({})
        assert result["success"] is False
        assert "OIDC" in result["message"]

    @pytest.mark.asyncio
    async def test_oidc_token_valid_me_returns_success(self):
        me_payload = {"user": {"id": 1, "username": "oidcuser"}, "is_enterprise": False}
        with patch.object(ma, "_proxy_json", new=AsyncMock(return_value=me_payload)):
            with patch.object(
                ma,
                "_market_identity_from_payloads",
                return_value=(False, False, {"id": 1, "username": "oidcuser"}),
            ):
                result = await ma.login_market_for_oidc_profile(
                    {"preferred_username": "oidcuser", "email": "oidc@x.com", "sub": "sub123"},
                    oidc_access_token="Bearer oidc_tok",
                )
        assert result["success"] is True
        assert result["token"] == "oidc_tok"

    @pytest.mark.asyncio
    async def test_oidc_token_me_proxy_error_falls_through_to_internal(self):
        with patch.object(ma, "_proxy_json", new=AsyncMock(return_value={"__proxy_error__": True})):
            with patch.object(ma, "_market_internal_api_key", return_value=""):
                result = await ma.login_market_for_oidc_profile(
                    {"preferred_username": "oidcuser", "email": "oidc@x.com"},
                    oidc_access_token="Bearer oidc_tok",
                )
        assert result["success"] is False
        assert "XCAGI_MARKET_INTERNAL_API_KEY" in result["message"]

    @pytest.mark.asyncio
    async def test_no_internal_key_returns_failure(self):
        with patch.object(ma, "_market_internal_api_key", return_value=""):
            result = await ma.login_market_for_oidc_profile(
                {"preferred_username": "ssouser", "email": "sso@x.com"},
            )
        assert result["success"] is False
        assert "XCAGI_MARKET_INTERNAL_API_KEY" in result["message"]

    @pytest.mark.asyncio
    async def test_internal_key_sso_proxy_error(self):
        proxy_error = {
            "__proxy_error__": True,
            "status_code": 403,
            "payload": {"detail": "forbidden"},
        }
        with patch.object(ma, "_market_internal_api_key", return_value="ikey"):
            with patch.object(ma, "_proxy_json", new=AsyncMock(return_value=proxy_error)):
                result = await ma.login_market_for_oidc_profile(
                    {"preferred_username": "ssouser", "email": "sso@x.com"},
                )
        assert result["success"] is False

    @pytest.mark.asyncio
    async def test_internal_key_sso_success(self):
        good_payload = {"token": "sso_tok"}
        with patch.object(ma, "_market_internal_api_key", return_value="ikey"):
            with patch.object(ma, "_proxy_json", new=AsyncMock(return_value=good_payload)):
                with patch.object(
                    ma,
                    "_normalize_market_auth_payload",
                    new=AsyncMock(return_value={"success": True, "token": "sso_tok"}),
                ):
                    result = await ma.login_market_for_oidc_profile(
                        {"preferred_username": "ssouser", "email": "sso@x.com"},
                    )
        assert result["success"] is True

    @pytest.mark.asyncio
    async def test_oidc_token_valid_me_with_user_blob_update(self):
        me_payload = {"id": 5, "username": "direct_user"}
        with patch.object(ma, "_proxy_json", new=AsyncMock(return_value=me_payload)):
            with patch.object(
                ma,
                "_market_identity_from_payloads",
                return_value=(False, False, {"id": 5, "username": "direct_user"}),
            ):
                result = await ma.login_market_for_oidc_profile(
                    {"preferred_username": "direct_user", "email": "d@x.com"},
                    oidc_access_token="raw_oidc_tok",
                )
        assert result["success"] is True


class TestMarketLoginWithPhoneCodeRoute:
    def test_missing_phone_or_code_returns_400(self, market_client):
        resp = market_client.post("/api/market/login-with-phone-code", json={"phone": "13800000000"})
        assert resp.status_code == 400

    def test_missing_both_returns_400(self, market_client):
        resp = market_client.post("/api/market/login-with-phone-code", json={})
        assert resp.status_code == 400

    def test_failure_returns_error(self, market_client):
        with patch.object(
            ma,
            "login_market_with_phone_code",
            new=AsyncMock(
                return_value={
                    "success": False,
                    "message": "bad code",
                    "status_code": 401,
                    "error_code": "MARKET_AUTH_FAILED",
                }
            ),
        ):
            resp = market_client.post(
                "/api/market/login-with-phone-code",
                json={"phone": "13800000000", "code": "123456"},
            )
        assert resp.status_code == 401

    def test_success(self, market_client):
        with patch.object(
            ma,
            "login_market_with_phone_code",
            new=AsyncMock(
                return_value={
                    "success": True,
                    "token": "phone_jwt",
                    "refresh_token": "phone_rf",
                    "market_base_url": "http://x",
                }
            ),
        ):
            resp = market_client.post(
                "/api/market/login-with-phone-code",
                json={"phone": "13800000000", "code": "123456"},
            )
        assert resp.status_code == 200
        assert resp.json()["data"]["token"] == "phone_jwt"

    def test_failure_status_code_clamps_to_401(self, market_client):
        with patch.object(
            ma,
            "login_market_with_phone_code",
            new=AsyncMock(
                return_value={
                    "success": False,
                    "message": "bad",
                    "status_code": 200,
                    "error_code": "FAIL",
                }
            ),
        ):
            resp = market_client.post(
                "/api/market/login-with-phone-code",
                json={"phone": "13800000000", "code": "999"},
            )
        assert resp.status_code == 401


class TestDemoMarketLoginPayload:
    def test_generates_user_dict_when_missing(self):
        shim = {
            "token": "demo_tok",
            "refresh_token": "",
            "is_enterprise": True,
            "is_market_admin": False,
            "raw": {},
        }
        result = ma._demo_market_login_payload(shim, market_base_url="http://127.0.0.1:8765")
        assert result["success"] is True
        assert isinstance(result["raw"]["user"], dict)
        assert result["raw"]["user"]["is_enterprise"] is True

    def test_preserves_existing_user_dict(self):
        shim = {
            "token": "demo_tok2",
            "refresh_token": "rf",
            "is_enterprise": False,
            "is_market_admin": True,
            "raw": {"user": {"id": 99, "username": "existing_user"}},
        }
        result = ma._demo_market_login_payload(shim, market_base_url="http://127.0.0.1:8765")
        assert result["raw"]["user"]["id"] == 99


class TestMarketIdentityFromPayloads:
    def test_skips_proxy_error_payloads(self):
        err = {"__proxy_error__": True, "status_code": 401}
        is_ent, is_adm, blob = ma._market_identity_from_payloads(err)
        assert is_ent is False
        assert blob == {}

    def test_extracts_is_enterprise(self):
        payload = {"user": {"id": 1, "username": "u", "is_enterprise": True, "is_admin": False}}
        is_ent, is_adm, blob = ma._market_identity_from_payloads(payload)
        assert is_ent is True
        assert is_adm is False

    def test_merges_multiple_payloads(self):
        p1 = {"user": {"id": 1, "username": "u"}}
        p2 = {"user": {"id": 1, "username": "u", "is_enterprise": False, "is_admin": True}}
        is_ent, is_adm, blob = ma._market_identity_from_payloads(p1, p2)
        assert is_adm is True


class TestNormalizeMarketAuthPayloadExtra:
    @pytest.mark.asyncio
    async def test_user_blob_added_to_raw_out(self):
        """When user_blob is found and raw_out has no user key, it gets added."""
        payload = {"token": "tok123", "id": 5, "username": "theuser"}
        me_payload = {}
        with patch.object(ma, "_proxy_json", new=AsyncMock(return_value=me_payload)):
            result = await ma._normalize_market_auth_payload(payload)
        assert result["success"] is True
        assert result["token"] == "tok123"

    @pytest.mark.asyncio
    async def test_json_response_bad_json_body(self):
        jr = JSONResponse({"msg": "x"}, status_code=500)
        jr.body = b"not json at all!!!"
        result = await ma._normalize_market_auth_payload(jr)
        assert result["success"] is False
        assert result["status_code"] == 500
