"""Account wallet, order payments, checkout signatures and queries."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

from app.application import market_account as ma
from tests.fixtures.market_account import clear_market_account_caches as clear_market_account_caches
from tests.fixtures.market_account import market_client as market_client


class TestMarketPaymentOrders:
    def test_with_status_filter(self, market_client):
        with patch.object(ma, "_proxy_json", new=AsyncMock(return_value={"orders": []})):
            resp = market_client.get("/api/market/payment/orders?status=paid&limit=10&offset=0")
        assert resp.status_code == 200

    def test_proxy_error_returns_error_code(self, market_client):
        with patch.object(
            ma,
            "_proxy_json",
            new=AsyncMock(
                return_value={"__proxy_error__": True, "status_code": 502, "payload": {}}
            ),
        ):
            resp = market_client.get("/api/market/payment/orders")
        assert resp.status_code == 502


class TestCheckoutSignBodyFromRequest:
    def test_plan_id_extracted(self):
        result = ma._checkout_sign_body_from_request({"plan_id": "p1"})
        assert result["plan_id"] == "p1"

    def test_wallet_recharge_true(self):
        result = ma._checkout_sign_body_from_request(
            {"wallet_recharge": True, "total_amount": "99.5", "subject": "充值"}
        )
        assert result["wallet_recharge"] is True
        assert result["total_amount"] == 99.5

    def test_wallet_recharge_string_true(self):
        result = ma._checkout_sign_body_from_request({"wallet_recharge": "yes"})
        assert result["wallet_recharge"] is True

    def test_wallet_recharge_invalid_amount(self):
        result = ma._checkout_sign_body_from_request(
            {
                "wallet_recharge": True,
                "total_amount": "notanumber",
            }
        )
        assert result["total_amount"] == 0.0

    def test_out_trade_no_passed_through(self):
        result = ma._checkout_sign_body_from_request({"out_trade_no": "OTN123"})
        assert result["out_trade_no"] == "OTN123"

    def test_empty_body_returns_empty(self):
        result = ma._checkout_sign_body_from_request({})
        assert result == {}


class TestMarketPaymentRoutes:
    def test_payment_plans_proxy_error(self, market_client):
        with patch.object(
            ma,
            "_proxy_json",
            new=AsyncMock(
                return_value={"__proxy_error__": True, "status_code": 502, "payload": {}}
            ),
        ):
            resp = market_client.get("/api/market/payment/plans")
        assert resp.status_code == 502

    def test_payment_plans_success(self, market_client):
        with patch.object(ma, "_proxy_json", new=AsyncMock(return_value={"plans": []})):
            resp = market_client.get("/api/market/payment/plans")
        assert resp.status_code == 200

    def test_payment_checkout_proxy_error(self, market_client):
        with patch.object(
            ma,
            "_proxy_json",
            new=AsyncMock(
                return_value={"__proxy_error__": True, "status_code": 400, "payload": {}}
            ),
        ):
            resp = market_client.post("/api/market/payment/checkout", json={})
        assert resp.status_code == 400

    def test_payment_checkout_success(self, market_client):
        with patch.object(ma, "_proxy_json", new=AsyncMock(return_value={"order_id": "abc"})):
            resp = market_client.post("/api/market/payment/checkout", json={})
        assert resp.status_code == 200

    def test_direct_checkout_no_auth_returns_401(self, market_client):
        with patch.object(
            ma, "_authorization_from_request_resolved", new=AsyncMock(return_value="")
        ):
            resp = market_client.post("/api/market/payment/direct-checkout", json={})
        assert resp.status_code == 401

    def test_direct_checkout_sign_error_returns_error(self, market_client):
        with patch.object(
            ma, "_authorization_from_request_resolved", new=AsyncMock(return_value="Bearer tok")
        ):
            with patch.object(
                ma,
                "_proxy_json",
                new=AsyncMock(
                    return_value={"__proxy_error__": True, "status_code": 400, "payload": {}}
                ),
            ):
                resp = market_client.post("/api/market/payment/direct-checkout", json={"plan_id": "p1"})
        assert resp.status_code == 400

    def test_direct_checkout_checkout_error(self, market_client):
        sign_ok = {"request_id": "rid", "signature": "sig", "timestamp": "ts"}
        checkout_err = {"__proxy_error__": True, "status_code": 402, "payload": {}}
        with patch.object(
            ma, "_authorization_from_request_resolved", new=AsyncMock(return_value="Bearer tok")
        ):
            with patch.object(
                ma, "_proxy_json", new=AsyncMock(side_effect=[sign_ok, checkout_err])
            ):
                resp = market_client.post("/api/market/payment/direct-checkout", json={"plan_id": "p1"})
        assert resp.status_code == 402

    def test_direct_checkout_success(self, market_client):
        sign_ok = {"request_id": "rid", "signature": "sig", "timestamp": "ts"}
        checkout_ok = {"order_id": "o1"}
        with patch.object(
            ma, "_authorization_from_request_resolved", new=AsyncMock(return_value="Bearer tok")
        ):
            with patch.object(ma, "_proxy_json", new=AsyncMock(side_effect=[sign_ok, checkout_ok])):
                resp = market_client.post("/api/market/payment/direct-checkout", json={"plan_id": "p1"})
        assert resp.status_code == 200


class TestMarketPaymentQuery:
    def test_proxy_error_returns_error(self, market_client):
        with patch.object(
            ma,
            "_proxy_json",
            new=AsyncMock(
                return_value={"__proxy_error__": True, "status_code": 404, "payload": {}}
            ),
        ):
            resp = market_client.get("/api/market/payment/query/OTN123")
        assert resp.status_code == 404

    def test_success(self, market_client):
        with patch.object(ma, "_proxy_json", new=AsyncMock(return_value={"status": "paid"})):
            resp = market_client.get("/api/market/payment/query/OTN123")
        assert resp.status_code == 200
        assert resp.json()["data"]["status"] == "paid"


class TestMarketWalletOverview:
    def test_proxy_error_returns_error(self, market_client):
        with patch.object(
            ma,
            "_proxy_json",
            new=AsyncMock(
                return_value={"__proxy_error__": True, "status_code": 503, "payload": {}}
            ),
        ):
            resp = market_client.get(
                "/api/market/wallet/overview", headers={"Authorization": "Bearer test-token"}
            )
        assert resp.status_code == 503

    def test_success(self, market_client):
        with patch.object(ma, "_proxy_json", new=AsyncMock(return_value={"balance": 50})):
            resp = market_client.get(
                "/api/market/wallet/overview", headers={"Authorization": "Bearer test-token"}
            )
        assert resp.status_code == 200


class TestCheckoutSignBodyMetadata:
    def test_metadata_passed_through(self):
        result = ma._checkout_sign_body_from_request({"metadata": {"order": "ref"}})
        assert result["metadata"] == {"order": "ref"}

    def test_wallet_recharge_invalid_amount_defaults_to_zero(self):
        result = ma._checkout_sign_body_from_request(
            {
                "wallet_recharge": "on",
                "total_amount": None,
                "subject": "",
            }
        )
        assert result["total_amount"] == 0.0
        assert result["subject"] == "钱包充值"
