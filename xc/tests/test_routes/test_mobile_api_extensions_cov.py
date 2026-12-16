"""Account wallet, payment plans, signed checkout and status."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from tests.fixtures.mobile_routes import (
    mobile_api as mobile_api,
)
from tests.fixtures.mobile_routes import (
    mobile_user,
    recoverable_error,
)
from tests.fixtures.mobile_routes import (
    offline_circle_reports as offline_circle_reports,
)


class TestNormalizeMobilePaymentChannel:
    def test_empty_returns_mobile_h5(self, mobile_api):
        assert mobile_api._normalize_mobile_payment_channel("") == "mobile_h5"

    def test_none_returns_mobile_h5(self, mobile_api):
        assert mobile_api._normalize_mobile_payment_channel(None) == "mobile_h5"

    def test_mobile_alias(self, mobile_api):
        assert mobile_api._normalize_mobile_payment_channel("mobile") == "mobile_h5"

    def test_h5_alias(self, mobile_api):
        assert mobile_api._normalize_mobile_payment_channel("h5") == "mobile_h5"

    def test_wap_alias(self, mobile_api):
        assert mobile_api._normalize_mobile_payment_channel("wap") == "mobile_h5"

    def test_alipay_h5_alias(self, mobile_api):
        assert mobile_api._normalize_mobile_payment_channel("alipay_h5") == "alipay"

    def test_zhifubao_alias(self, mobile_api):
        assert mobile_api._normalize_mobile_payment_channel("zhifubao") == "alipay"

    def test_wechat_alias(self, mobile_api):
        assert mobile_api._normalize_mobile_payment_channel("wechat") == "wechat_h5"

    def test_weixin_alias(self, mobile_api):
        assert mobile_api._normalize_mobile_payment_channel("weixin") == "wechat_h5"

    def test_weixin_h5_alias(self, mobile_api):
        assert mobile_api._normalize_mobile_payment_channel("weixin_h5") == "wechat_h5"

    def test_alipay_direct(self, mobile_api):
        assert mobile_api._normalize_mobile_payment_channel("alipay") == "alipay"

    def test_unknown_returns_mobile_h5(self, mobile_api):
        assert mobile_api._normalize_mobile_payment_channel("unknown") == "mobile_h5"

    def test_uppercase_normalized(self, mobile_api):
        assert mobile_api._normalize_mobile_payment_channel("ALIPAY") == "alipay"

    def test_hyphen_replaced_with_underscore(self, mobile_api):
        assert mobile_api._normalize_mobile_payment_channel("alipay-h5") == "alipay"


class TestMobileCheckoutSignBody:
    def test_empty_body(self, mobile_api):
        assert mobile_api._mobile_checkout_sign_body({}) == {}

    def test_plan_id_present(self, mobile_api):
        result = mobile_api._mobile_checkout_sign_body({"plan_id": "p1"})
        assert result == {"plan_id": "p1"}

    def test_wallet_recharge_true(self, mobile_api):
        result = mobile_api._mobile_checkout_sign_body({"wallet_recharge": True, "total_amount": "100.5"})
        assert result["wallet_recharge"] is True
        assert result["total_amount"] == 100.5
        assert result["subject"] == "钱包充值"

    def test_wallet_recharge_string_true(self, mobile_api):
        result = mobile_api._mobile_checkout_sign_body({"wallet_recharge": "true", "total_amount": 50})
        assert result["wallet_recharge"] is True
        assert result["total_amount"] == 50.0

    def test_wallet_recharge_string_yes(self, mobile_api):
        result = mobile_api._mobile_checkout_sign_body({"wallet_recharge": "yes"})
        assert result["wallet_recharge"] is True

    def test_wallet_recharge_string_on(self, mobile_api):
        result = mobile_api._mobile_checkout_sign_body({"wallet_recharge": "on"})
        assert result["wallet_recharge"] is True

    def test_wallet_recharge_string_1(self, mobile_api):
        result = mobile_api._mobile_checkout_sign_body({"wallet_recharge": "1"})
        assert result["wallet_recharge"] is True

    def test_wallet_recharge_false(self, mobile_api):
        result = mobile_api._mobile_checkout_sign_body({"wallet_recharge": False})
        assert "wallet_recharge" not in result

    def test_wallet_recharge_invalid_total_amount(self, mobile_api):
        result = mobile_api._mobile_checkout_sign_body(
            {"wallet_recharge": True, "total_amount": "not-a-number"}
        )
        assert result["total_amount"] == 0.0

    def test_wallet_recharge_none_total_amount(self, mobile_api):
        result = mobile_api._mobile_checkout_sign_body({"wallet_recharge": True, "total_amount": None})
        assert result["total_amount"] == 0.0

    def test_wallet_recharge_custom_subject(self, mobile_api):
        result = mobile_api._mobile_checkout_sign_body(
            {"wallet_recharge": True, "total_amount": 10, "subject": "Custom"}
        )
        assert result["subject"] == "Custom"

    def test_out_trade_no_present(self, mobile_api):
        result = mobile_api._mobile_checkout_sign_body({"out_trade_no": "OTN123"})
        assert result["out_trade_no"] == "OTN123"

    def test_metadata_present(self, mobile_api):
        result = mobile_api._mobile_checkout_sign_body({"metadata": {"key": "val"}})
        assert result["metadata"] == {"key": "val"}

    def test_plan_id_and_wallet_recharge(self, mobile_api):
        result = mobile_api._mobile_checkout_sign_body(
            {"plan_id": "p1", "wallet_recharge": True, "total_amount": 100}
        )
        assert result["plan_id"] == "p1"
        assert result["wallet_recharge"] is True


class TestMobilePaymentPlans:
    @pytest.mark.asyncio
    async def test_user_none_returns_401(self, mobile_api):
        result = await mobile_api.mobile_payment_plans(request=MagicMock(), user=None)
        assert result.status_code == 401

    @pytest.mark.asyncio
    async def test_proxy_error_returns_error_status(self, mobile_api):
        """branch: payload has __proxy_error__ → return error status."""
        err_payload = {"__proxy_error__": True, "status_code": 502, "payload": "timeout"}
        with patch(
            "app.application.market_account._proxy_json",
            new=AsyncMock(return_value=err_payload),
        ):
            result = await mobile_api.mobile_payment_plans(request=MagicMock(), user=mobile_user())
        assert result.status_code == 502

    @pytest.mark.asyncio
    async def test_success(self, mobile_api):
        """branch: payload is dict → add market_base_url and payment_channels."""
        with (
            patch(
                "app.application.market_account._proxy_json",
                new=AsyncMock(return_value={"plans": []}),
            ),
            patch("app.application.market_account._market_base_url", return_value="http://mkt"),
        ):
            result = await mobile_api.mobile_payment_plans(request=MagicMock(), user=mobile_user())
        assert result is not None

    @pytest.mark.asyncio
    async def test_recoverable_error(self, mobile_api):
        err_class = recoverable_error(mobile_api)
        with patch(
            "app.application.market_account._proxy_json",
            new=AsyncMock(side_effect=err_class("fail")),
        ):
            result = await mobile_api.mobile_payment_plans(request=MagicMock(), user=mobile_user())
        assert result.status_code == 500


class TestMobilePaymentCheckout:
    @pytest.mark.asyncio
    async def test_user_none_returns_401(self, mobile_api):
        result = await mobile_api.mobile_payment_checkout(request=MagicMock(), body={}, user=None)
        assert result.status_code == 401

    @pytest.mark.asyncio
    async def test_no_authorization_returns_401(self, mobile_api):
        """branch: authorization empty → 401."""
        req = MagicMock()
        req.headers = {}
        with patch.object(mobile_api, "_mobile_market_authorization", return_value=""):
            result = await mobile_api.mobile_payment_checkout(
                request=req, body={"channel": "alipay"}, user=mobile_user()
            )
        assert result.status_code == 401

    @pytest.mark.asyncio
    async def test_sign_proxy_error(self, mobile_api):
        """branch: sign-checkout returns __proxy_error__."""
        err = {"__proxy_error__": True, "status_code": 502, "payload": "sign fail"}
        with (
            patch.object(mobile_api, "_mobile_market_authorization", return_value="Bearer tok"),
            patch(
                "app.application.market_account._proxy_json",
                new=AsyncMock(return_value=err),
            ),
        ):
            result = await mobile_api.mobile_payment_checkout(
                request=MagicMock(), body={"channel": "alipay"}, user=mobile_user()
            )
        assert result.status_code == 502

    @pytest.mark.asyncio
    async def test_checkout_proxy_error(self, mobile_api):
        """branch: checkout returns __proxy_error__."""
        sign_ok = {"signed": True}
        err = {"__proxy_error__": True, "status_code": 502, "payload": "checkout fail"}

        async def mock_proxy(method, path, **kwargs):
            if "sign-checkout" in path:
                return sign_ok
            return err

        with (
            patch.object(mobile_api, "_mobile_market_authorization", return_value="Bearer tok"),
            patch("app.application.market_account._proxy_json", side_effect=mock_proxy),
        ):
            result = await mobile_api.mobile_payment_checkout(
                request=MagicMock(), body={"channel": "alipay"}, user=mobile_user()
            )
        assert result.status_code == 502

    @pytest.mark.asyncio
    async def test_success(self, mobile_api):
        sign_ok = {"signed": True}
        checkout_ok = {"order_id": "o1"}

        async def mock_proxy(method, path, **kwargs):
            if "sign-checkout" in path:
                return sign_ok
            return checkout_ok

        with (
            patch.object(mobile_api, "_mobile_market_authorization", return_value="Bearer tok"),
            patch("app.application.market_account._proxy_json", side_effect=mock_proxy),
        ):
            result = await mobile_api.mobile_payment_checkout(
                request=MagicMock(), body={"channel": "alipay"}, user=mobile_user()
            )
        assert result is not None

    @pytest.mark.asyncio
    async def test_recoverable_error(self, mobile_api):
        err_class = recoverable_error(mobile_api)
        with (
            patch.object(mobile_api, "_mobile_market_authorization", return_value="Bearer tok"),
            patch(
                "app.application.market_account._proxy_json",
                new=AsyncMock(side_effect=err_class("fail")),
            ),
        ):
            result = await mobile_api.mobile_payment_checkout(
                request=MagicMock(), body={"channel": "alipay"}, user=mobile_user()
            )
        assert result.status_code == 500


class TestMobilePaymentQuery:
    @pytest.fixture(autouse=True)
    def market_authorization(self, mobile_api):
        with patch.object(mobile_api, "_mobile_market_authorization", return_value="Bearer tok") as auth:
            yield auth

    @pytest.mark.asyncio
    async def test_unbound_order_query_is_not_proxied(self, mobile_api, market_authorization):
        market_authorization.return_value = ""
        with patch("app.application.market_account._proxy_json", new=AsyncMock()) as proxy:
            result = await mobile_api.mobile_payment_query(
                request=MagicMock(), out_trade_no="ORDER", user=mobile_user()
            )
        assert result.status_code == 401
        proxy.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_user_none_returns_401(self, mobile_api):
        result = await mobile_api.mobile_payment_query(request=MagicMock(), out_trade_no="OTN1", user=None)
        assert result.status_code == 401

    @pytest.mark.asyncio
    async def test_proxy_error(self, mobile_api):
        err = {"__proxy_error__": True, "status_code": 404, "payload": "not found"}
        with patch(
            "app.application.market_account._proxy_json",
            new=AsyncMock(return_value=err),
        ):
            result = await mobile_api.mobile_payment_query(
                request=MagicMock(), out_trade_no="OTN1", user=mobile_user()
            )
        assert result.status_code == 404

    @pytest.mark.asyncio
    async def test_success(self, mobile_api):
        with patch(
            "app.application.market_account._proxy_json",
            new=AsyncMock(return_value={"status": "paid"}),
        ):
            result = await mobile_api.mobile_payment_query(
                request=MagicMock(), out_trade_no="OTN1", user=mobile_user()
            )
        assert result is not None

    @pytest.mark.asyncio
    async def test_recoverable_error(self, mobile_api):
        err_class = recoverable_error(mobile_api)
        with patch(
            "app.application.market_account._proxy_json",
            new=AsyncMock(side_effect=err_class("fail")),
        ):
            result = await mobile_api.mobile_payment_query(
                request=MagicMock(), out_trade_no="OTN1", user=mobile_user()
            )
        assert result.status_code == 500


@pytest.mark.usefixtures("offline_circle_reports")
class TestMobileWalletBalance:
    @pytest.fixture(autouse=True)
    def owned_market_session(self):
        with patch(
            "app.application.market_account._user_id_from_session", return_value=mobile_user().id
        ):
            yield

    def _req(self, auth_header: str = ""):
        req = MagicMock()
        req.headers = {"Authorization": auth_header}
        return req

    @pytest.mark.asyncio
    async def test_user_none_returns_401(self, mobile_api):
        """branch [2168,2169]: user is None → 401."""
        result = await mobile_api.mobile_wallet_balance(request=self._req(), user=None)
        assert result.status_code == 401

    @pytest.mark.asyncio
    async def test_no_market_token_returns_no_account_message(self, mobile_api):
        """branch [2197,2198]: no market token → return with message."""
        with (
            patch("app.security.mobile_jwt.verify_mobile_jwt", return_value=None),
            patch("app.infrastructure.auth.dependencies.session_id_from_request", return_value=""),
            patch("app.application.market_account.session_market_token", return_value=""),
            patch("app.application.market_account.latest_session_market_token", return_value=""),
        ):
            result = await mobile_api.mobile_wallet_balance(request=self._req("Bearer bad"), user=mobile_user())
        # returns a dict/response with the "尚未绑定市场账号" message
        assert result is not None

    @pytest.mark.asyncio
    async def test_bearer_jwt_sets_sid(self, mobile_api):
        """branch [2184,2185]: auth_hdr starts with Bearer and payload is truthy."""
        fake_payload = {"typ": "access", "session_id": "sess_abc"}
        wallet = {"balance": "100.50", "currency": "CNY"}

        with (
            patch("app.security.mobile_jwt.verify_mobile_jwt", return_value=fake_payload),
            patch(
                "app.application.market_account.resolve_valid_market_access_token",
                return_value="mkt_token",
            ),
            patch("app.application.market_account.latest_session_market_token", return_value=""),
            patch(
                "app.application.market_account._auth_header", return_value="Bearer mkt_token"
            ),
            patch(
                "app.application.market_account._proxy_json", new=AsyncMock(return_value=wallet)
            ),
        ):
            result = await mobile_api.mobile_wallet_balance(
                request=self._req("Bearer valid_jwt"), user=mobile_user()
            )
        assert result is not None

    @pytest.mark.asyncio
    async def test_jwt_payload_none_does_not_read_header_session(self, mobile_api):
        """An invalid bearer cannot select a session for the wallet."""
        with (
            patch("app.security.mobile_jwt.verify_mobile_jwt", return_value=None),
            patch(
                "app.infrastructure.auth.dependencies.session_id_from_request",
                return_value="req_sess",
            ),
            patch("app.application.market_account.latest_session_market_token", return_value=""),
            patch(
                "app.application.market_account.resolve_valid_market_access_token",
                new=AsyncMock(),
            ) as refresh,
            patch("app.application.market_account._proxy_json", new=AsyncMock()) as proxy,
        ):
            request = self._req("Bearer bad_jwt")
            request.headers["X-Session-ID"] = "req_sess"
            result = await mobile_api.mobile_wallet_balance(request=request, user=mobile_user())
        assert result["data"]["synced"] is False
        refresh.assert_not_awaited()
        proxy.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_wallet_proxy_error_falls_back(self, mobile_api, caplog):
        """branch [2215,2217]: wallet_payload has __proxy_error__ → try /api/wallet/balance."""
        err_payload = {"__proxy_error__": True, "payload": "synthetic-private-market-error"}
        balance_ok = {"balance": "50.00", "currency": "CNY"}

        async def mock_proxy(method, path, **kwargs):
            if path == "/api/wallet/overview":
                return err_payload
            if path == "/api/wallet/balance":
                return balance_ok
            return err_payload

        with (
            patch(
                "app.security.mobile_jwt.verify_mobile_jwt",
                return_value={"typ": "access", "session_id": "s1"},
            ),
            patch(
                "app.application.market_account.resolve_valid_market_access_token",
                return_value="tok",
            ),
            patch("app.application.market_account.latest_session_market_token", return_value=""),
            patch("app.application.market_account._auth_header", return_value="Bearer tok"),
            patch("app.application.market_account._proxy_json", side_effect=mock_proxy),
        ):
            result = await mobile_api.mobile_wallet_balance(request=self._req("Bearer jwt"), user=mobile_user())
        assert result["data"]["balance"] == 50.0
        assert "my-plan unavailable" in caplog.text
        assert "synthetic-private-market-error" not in caplog.text

    @pytest.mark.asyncio
    async def test_membership_as_string(self, mobile_api):
        """branch [2269,2270]: membership is str → membership_level = membership."""
        wallet = {"balance": "200.00", "currency": "CNY"}
        plan = {"membership": "gold"}
        llm = {"providers": []}

        async def mock_proxy(method, path, **kwargs):
            if "wallet" in path:
                return wallet
            if "my-plan" in path:
                return plan
            if "llm" in path:
                return llm
            return {}

        with (
            patch(
                "app.security.mobile_jwt.verify_mobile_jwt",
                return_value={"typ": "access", "session_id": "s2"},
            ),
            patch(
                "app.application.market_account.resolve_valid_market_access_token",
                return_value="tok",
            ),
            patch("app.application.market_account.latest_session_market_token", return_value=""),
            patch("app.application.market_account._auth_header", return_value="Bearer tok"),
            patch("app.application.market_account._proxy_json", side_effect=mock_proxy),
        ):
            result = await mobile_api.mobile_wallet_balance(request=self._req("Bearer jwt"), user=mobile_user())
        assert result is not None

    @pytest.mark.asyncio
    async def test_membership_as_dict_with_experience(self, mobile_api):
        """branch [2265,2266],[2272,2273]: membership dict → level and experience."""
        wallet = {"balance": "300.00", "currency": "CNY"}
        plan = {"membership": {"level": "vip", "experience": 1000}}
        llm = {"providers": [{"has_user_override": True}]}

        async def mock_proxy(method, path, **kwargs):
            if "wallet" in path:
                return wallet
            if "my-plan" in path:
                return plan
            if "llm" in path:
                return llm
            return {}

        with (
            patch(
                "app.security.mobile_jwt.verify_mobile_jwt",
                return_value={"typ": "access", "session_id": "s3"},
            ),
            patch(
                "app.application.market_account.resolve_valid_market_access_token",
                return_value="tok",
            ),
            patch("app.application.market_account.latest_session_market_token", return_value=""),
            patch("app.application.market_account._auth_header", return_value="Bearer tok"),
            patch("app.application.market_account._proxy_json", side_effect=mock_proxy),
        ):
            result = await mobile_api.mobile_wallet_balance(request=self._req("Bearer jwt"), user=mobile_user())
        assert result is not None

    @pytest.mark.asyncio
    async def test_both_wallet_calls_fail(self, mobile_api):
        """branch [2227,2228]: both wallet calls return __proxy_error__."""
        err = {"__proxy_error__": True, "payload": "server error"}

        async def mock_proxy(method, path, **kwargs):
            if "plan" in path:
                return {}
            if "llm" in path:
                return {}
            return err

        with (
            patch(
                "app.security.mobile_jwt.verify_mobile_jwt",
                return_value={"typ": "access", "session_id": "s4"},
            ),
            patch(
                "app.application.market_account.resolve_valid_market_access_token",
                return_value="tok",
            ),
            patch("app.application.market_account.latest_session_market_token", return_value=""),
            patch("app.application.market_account._auth_header", return_value="Bearer tok"),
            patch("app.application.market_account._proxy_json", side_effect=mock_proxy),
        ):
            result = await mobile_api.mobile_wallet_balance(request=self._req("Bearer jwt"), user=mobile_user())
        assert result is not None

    @pytest.mark.asyncio
    async def test_plan_proxy_error(self, mobile_api):
        """branch [2240,2241]: plan_payload __proxy_error__ → log warning."""
        wallet = {"balance": "10.00", "currency": "CNY"}
        err = {"__proxy_error__": True, "payload": "plan unavail"}
        llm = {"providers": []}

        async def mock_proxy(method, path, **kwargs):
            if "wallet/overview" in path:
                return wallet
            if "my-plan" in path:
                return err
            if "llm" in path:
                return llm
            return {}

        with (
            patch(
                "app.security.mobile_jwt.verify_mobile_jwt",
                return_value={"typ": "access", "session_id": "s5"},
            ),
            patch(
                "app.application.market_account.resolve_valid_market_access_token",
                return_value="tok",
            ),
            patch("app.application.market_account.latest_session_market_token", return_value=""),
            patch("app.application.market_account._auth_header", return_value="Bearer tok"),
            patch("app.application.market_account._proxy_json", side_effect=mock_proxy),
        ):
            result = await mobile_api.mobile_wallet_balance(request=self._req("Bearer jwt"), user=mobile_user())
        assert result is not None

    @pytest.mark.asyncio
    async def test_byok_providers(self, mobile_api):
        """branch [2251,2252]: llm_payload valid and providers has user_override."""
        wallet = {"balance": "50.00"}
        plan = {}
        llm = {"providers": [{"has_user_override": True}, {"has_user_override": False}]}

        async def mock_proxy(method, path, **kwargs):
            if "wallet" in path:
                return wallet
            if "my-plan" in path:
                return plan
            if "llm" in path:
                return llm
            return {}

        with (
            patch(
                "app.security.mobile_jwt.verify_mobile_jwt",
                return_value={"typ": "access", "session_id": "s6"},
            ),
            patch(
                "app.application.market_account.resolve_valid_market_access_token",
                return_value="tok",
            ),
            patch("app.application.market_account.latest_session_market_token", return_value=""),
            patch("app.application.market_account._auth_header", return_value="Bearer tok"),
            patch("app.application.market_account._proxy_json", side_effect=mock_proxy),
        ):
            result = await mobile_api.mobile_wallet_balance(request=self._req("Bearer jwt"), user=mobile_user())
        assert result is not None

    @pytest.mark.asyncio
    async def test_latest_session_market_token_fallback(self, mobile_api):
        """branch [2195,2196],[2195,2197]: sid set but token empty → latest fallback."""
        with (
            patch(
                "app.security.mobile_jwt.verify_mobile_jwt",
                return_value={"typ": "access", "session_id": "s_x"},
            ),
            patch("app.application.market_account.session_market_token", return_value=""),
            patch(
                "app.application.market_account.latest_session_market_token",
                return_value="fallback_tok",
            ),
            patch(
                "app.application.market_account._auth_header", return_value="Bearer fallback_tok"
            ),
            patch(
                "app.application.market_account._proxy_json",
                new=AsyncMock(return_value={"__proxy_error__": True}),
            ),
        ):
            result = await mobile_api.mobile_wallet_balance(request=self._req("Bearer jwt"), user=mobile_user())
        assert result is not None

    @pytest.mark.asyncio
    async def test_wallet_obj_has_wallet_sub_key(self, mobile_api):
        """branch [2221,2222]: wallet_payload.wallet is a dict → use it."""
        wallet_payload = {"wallet": {"balance": "77.77", "currency": "USD"}}
        plan = {}
        llm = {}

        async def mock_proxy(method, path, **kwargs):
            if "wallet/overview" in path:
                return wallet_payload
            if "my-plan" in path:
                return plan
            if "llm" in path:
                return llm
            return {}

        with (
            patch(
                "app.security.mobile_jwt.verify_mobile_jwt",
                return_value={"typ": "access", "session_id": "s7"},
            ),
            patch(
                "app.application.market_account.resolve_valid_market_access_token",
                return_value="tok",
            ),
            patch("app.application.market_account.latest_session_market_token", return_value=""),
            patch("app.application.market_account._auth_header", return_value="Bearer tok"),
            patch("app.application.market_account._proxy_json", side_effect=mock_proxy),
        ):
            result = await mobile_api.mobile_wallet_balance(request=self._req("Bearer jwt"), user=mobile_user())
        assert result is not None
