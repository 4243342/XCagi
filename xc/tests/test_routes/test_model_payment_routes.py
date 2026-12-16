"""Tests for app.fastapi_routes.model_payment — route endpoints."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.errors import ErrorCode, PaymentError
from app.fastapi_routes.model_payment import router


@pytest.fixture
def app_mp(monkeypatch):
    """Create a FastAPI app with the model_payment router mounted."""
    _app = FastAPI()
    monkeypatch.setenv("FHD_DEMO_PAYMENT", "1")
    _app.include_router(router)

    # Register AppError handler so PaymentError returns correct status code
    from app.errors import AppError

    @_app.exception_handler(AppError)
    async def app_error_handler(request, exc):
        from fastapi.responses import JSONResponse

        return JSONResponse(
            {"success": False, "code": exc.code.value, "message": exc.message},
            status_code=exc.status_code,
        )

    return _app


@pytest.fixture
def client_mp(app_mp):
    """TestClient for model_payment routes."""
    with TestClient(app_mp, raise_server_exceptions=False, follow_redirects=False) as c:
        yield c


# ========================= GET /api/model-payment/plans ==================


class TestGetPlans:
    def test_plans_returns_200(self, client_mp):
        with (
            patch("app.fastapi_routes.model_payment.mp_ali") as mock_ali,
            patch("app.fastapi_routes.model_payment.is_modstore_payment_sot", return_value=False),
            patch(
                "app.fastapi_routes.model_payment.is_fhd_postgres_payment_sot", return_value=False
            ),
            patch("app.fastapi_routes.model_payment.model_payment_backend", return_value="json"),
            patch("app.fastapi_routes.model_payment.list_saas_plans", return_value=[]),
        ):
            mock_ali.alipay_ui_ready.return_value = False
            r = client_mp.get("/api/model-payment/plans")
            assert r.status_code == 200
            body = r.json()
            assert body["success"] is True
            assert "plans" in body["data"]
            assert "integration" in body["data"]

    def test_plans_includes_demo_plans(self, client_mp):
        with (
            patch("app.fastapi_routes.model_payment.mp_ali") as mock_ali,
            patch("app.fastapi_routes.model_payment.is_modstore_payment_sot", return_value=False),
            patch(
                "app.fastapi_routes.model_payment.is_fhd_postgres_payment_sot", return_value=False
            ),
            patch("app.fastapi_routes.model_payment.model_payment_backend", return_value="json"),
            patch("app.fastapi_routes.model_payment.list_saas_plans", return_value=[]),
        ):
            mock_ali.alipay_ui_ready.return_value = False
            r = client_mp.get("/api/model-payment/plans")
            plans = r.json()["data"]["plans"]
            ids = [p["id"] for p in plans]
            assert "demo-starter" in ids
            assert "demo-standard" in ids
            assert "demo-pro" in ids


# ========================= GET /api/model-payment/wechat-redirect ========


class TestWechatRedirect:
    def test_wechat_redirect_no_url_returns_503(self, client_mp):
        mock_proxy = MagicMock()
        mock_proxy.wechat_checkout_redirect_url.return_value = None
        with patch.dict(
            "sys.modules", {"app.infrastructure.payment.modstore_payment_proxy": mock_proxy}
        ):
            r = client_mp.get("/api/model-payment/wechat-redirect", params={"plan_id": "p1"})
            assert r.status_code == 503
            assert r.json()["success"] is False

    def test_wechat_redirect_with_url_returns_302(self, client_mp):
        mock_proxy = MagicMock()
        mock_proxy.wechat_checkout_redirect_url.return_value = "https://pay.example.com/checkout"
        with patch.dict(
            "sys.modules", {"app.infrastructure.payment.modstore_payment_proxy": mock_proxy}
        ):
            r = client_mp.get("/api/model-payment/wechat-redirect", params={"plan_id": "p1"})
            assert r.status_code == 302


# ========================= POST /api/model-payment/checkout ==============


class TestCheckout:
    @pytest.fixture(autouse=True)
    def authenticated_business_branch(self, monkeypatch):
        monkeypatch.setattr(
            "app.fastapi_routes.model_payment.require_local_payment_backend", lambda: None
        )
        # Business response contracts; real identity boundaries live in checkout_identity.
        monkeypatch.setattr(
            "app.infrastructure.auth.dependencies.get_logged_in_user",
            lambda _: SimpleNamespace(id=71, tenant_id=None),
        )
        monkeypatch.setattr(
            "app.infrastructure.payment.modstore_payment_proxy.checkout_session_token",
            lambda *args, **kwargs: "synthetic-market-71",
        )

    def test_checkout_modstore_sot_with_plan_success(self, client_mp):
        mock_proxy = MagicMock()
        mock_proxy.proxy_checkout.return_value = {"success": True, "data": {"order_id": "x1"}}
        with (
            patch("app.fastapi_routes.model_payment.is_modstore_payment_sot", return_value=True),
            patch("app.fastapi_routes.model_payment.modstore_payment_hint", return_value="hint"),
            patch.dict(
                "sys.modules", {"app.infrastructure.payment.modstore_payment_proxy": mock_proxy}
            ),
        ):
            r = client_mp.post(
                "/api/model-payment/checkout", json={"plan_id": "demo-starter", "channel": "alipay"}
            )
            assert r.status_code == 200
            assert r.json()["success"] is True

    def test_checkout_modstore_sot_no_plan_returns_409(self, client_mp):
        with (
            patch("app.fastapi_routes.model_payment.is_modstore_payment_sot", return_value=True),
            patch("app.fastapi_routes.model_payment.modstore_payment_hint", return_value="hint"),
        ):
            r = client_mp.post("/api/model-payment/checkout", json={})
            assert r.status_code == 409
            assert r.json()["success"] is False

    def test_checkout_modstore_sot_proxy_fails_returns_409(self, client_mp):
        mock_proxy = MagicMock()
        mock_proxy.proxy_checkout.return_value = {"success": False, "error": "proxy error"}
        with (
            patch("app.fastapi_routes.model_payment.is_modstore_payment_sot", return_value=True),
            patch("app.fastapi_routes.model_payment.modstore_payment_hint", return_value="hint"),
            patch.dict(
                "sys.modules", {"app.infrastructure.payment.modstore_payment_proxy": mock_proxy}
            ),
        ):
            r = client_mp.post("/api/model-payment/checkout", json={"plan_id": "p1"})
            assert r.status_code == 409
            assert r.json()["data"]["proxy_error"] == "market_checkout_unavailable"

    def test_checkout_json_legacy_with_postgres_url_returns_409(self, client_mp):
        with (
            patch("app.fastapi_routes.model_payment.is_modstore_payment_sot", return_value=False),
            patch("app.fastapi_routes.model_payment.is_json_legacy_payment_sot", return_value=True),
            patch.dict(
                "os.environ", {"DATABASE_URL": "postgresql://user:pass@host/db"}, clear=False
            ),
        ):
            r = client_mp.post("/api/model-payment/checkout", json={"plan_id": "demo-starter"})
            assert r.status_code == 409
            assert r.json()["data"]["postgres_order_store_available"] is False
            assert "migrate_script" not in r.json()["data"]

    def test_checkout_invalid_channel_returns_400(self, client_mp):
        with (
            patch("app.fastapi_routes.model_payment.is_modstore_payment_sot", return_value=False),
            patch(
                "app.fastapi_routes.model_payment.is_json_legacy_payment_sot", return_value=False
            ),
            patch.dict("os.environ", {}, clear=False),
        ):
            r = client_mp.post(
                "/api/model-payment/checkout", json={"plan_id": "demo-starter", "channel": "wechat"}
            )
            assert r.status_code == 400
            assert "仅支持支付宝" in r.json()["message"]

    def test_checkout_unknown_plan_raises_payment_error(self, client_mp):
        with (
            patch("app.fastapi_routes.model_payment.is_modstore_payment_sot", return_value=False),
            patch(
                "app.fastapi_routes.model_payment.is_json_legacy_payment_sot", return_value=False
            ),
            patch("app.fastapi_routes.model_payment._plan_by_id", return_value=None),
            patch.dict("os.environ", {}, clear=False),
        ):
            r = client_mp.post("/api/model-payment/checkout", json={"plan_id": "nonexistent"})
            assert r.status_code == 400

    def test_checkout_demo_mode_alipay_not_ready(self, client_mp):
        with (
            patch("app.fastapi_routes.model_payment.is_modstore_payment_sot", return_value=False),
            patch(
                "app.fastapi_routes.model_payment.is_json_legacy_payment_sot", return_value=False
            ),
            patch(
                "app.fastapi_routes.model_payment._plan_by_id",
                return_value={"id": "demo-starter", "title": "体验档", "amount_cents": 990},
            ),
            patch("app.fastapi_routes.model_payment.mp_ali") as mock_ali,
            patch.dict("os.environ", {}, clear=False),
        ):
            mock_ali.alipay_ui_ready.return_value = False
            mock_ali.credentials_ready.return_value = False
            mock_ali.warn_notify_url_path_once.return_value = None
            r = client_mp.post("/api/model-payment/checkout", json={"plan_id": "demo-starter"})
            assert r.status_code == 200
            body = r.json()
            assert body["success"] is True
            assert body["data"]["status"] == "demo_pending"
            assert body["data"]["client_payload"]["demo"] is True

    def test_checkout_demo_mode_sdk_import_error(self, client_mp):
        with (
            patch("app.fastapi_routes.model_payment.is_modstore_payment_sot", return_value=False),
            patch(
                "app.fastapi_routes.model_payment.is_json_legacy_payment_sot", return_value=False
            ),
            patch(
                "app.fastapi_routes.model_payment._plan_by_id",
                return_value={"id": "demo-starter", "title": "体验档", "amount_cents": 990},
            ),
            patch("app.fastapi_routes.model_payment.mp_ali") as mock_ali,
            patch.dict("os.environ", {}, clear=False),
        ):
            mock_ali.alipay_ui_ready.return_value = False
            mock_ali.credentials_ready.return_value = True
            mock_ali.sdk_import_error.return_value = "python-alipay-sdk not installed"
            mock_ali.warn_notify_url_path_once.return_value = None
            r = client_mp.post("/api/model-payment/checkout", json={"plan_id": "demo-starter"})
            assert r.status_code == 200
            body = r.json()
            assert body["data"]["status"] == "demo_pending"

    def test_checkout_alipay_ready_pay_success(self, client_mp):
        with (
            patch("app.fastapi_routes.model_payment.is_modstore_payment_sot", return_value=False),
            patch(
                "app.fastapi_routes.model_payment.is_json_legacy_payment_sot", return_value=False
            ),
            patch(
                "app.fastapi_routes.model_payment._plan_by_id",
                return_value={"id": "demo-starter", "title": "体验档", "amount_cents": 990},
            ),
            patch("app.fastapi_routes.model_payment.mp_ali") as mock_ali,
            patch("app.fastapi_routes.model_payment.mp_orders") as mock_orders,
            patch.dict("os.environ", {}, clear=False),
        ):
            mock_ali.alipay_ui_ready.return_value = True
            mock_ali.warn_notify_url_path_once.return_value = None
            mock_ali.create_pay_order.return_value = {
                "success": True,
                "type": "page",
                "redirect_url": "https://pay.alipay.com/xxx",
                "qr_code": None,
                "raw": {"trade_no": "T123"},
            }
            mock_orders.record_checkout_pending.return_value = None
            r = client_mp.post("/api/model-payment/checkout", json={"plan_id": "demo-starter"})
            assert r.status_code == 200
            body = r.json()
            assert body["success"] is True
            assert body["data"]["status"] == "pending_payment"
            assert body["data"]["redirect_url"] == "https://pay.alipay.com/xxx"

    def test_usage_returns_model_usage_ledger_entries(self, client_mp, tmp_path, monkeypatch):
        ledger_path = tmp_path / "model_usage_ledger.json"
        monkeypatch.setenv("MODEL_USAGE_LEDGER_PATH", str(ledger_path))
        from app.infrastructure.billing.model_usage import (
            record_model_usage,
            set_model_wallet_balance,
        )

        set_model_wallet_balance("u1", 3, reason="route-test")
        record_model_usage(
            run_id="run-usage",
            user_id="u1",
            provider="xcauto",
            model="xcauto-account",
            total_tokens=5,
            cost_units=1,
            usage_key="run-usage:llm-1",
        )

        monkeypatch.setattr(
            "app.infrastructure.auth.dependencies.get_logged_in_user",
            lambda _: SimpleNamespace(id="u1", tenant_id=1),
        )
        r = client_mp.get("/api/model-payment/usage?run_id=run-usage&user_id=u1")
        assert r.status_code == 200
        body = r.json()
        assert body["success"] is True
        assert body["data"]["count"] == 1
        assert body["data"]["entries"][0]["run_id"] == "run-usage"
        assert body["data"]["entries"][0]["model"] == "xcauto-account"
        assert body["data"]["wallet"]["balance_units"] == 2
        assert body["data"]["wallet"]["configured"] is True
        assert body["data"]["wallet_backend"] == "local"

    def test_usage_returns_tool_usage_ledger_entries(self, client_mp, tmp_path, monkeypatch):
        ledger_path = tmp_path / "model_usage_ledger.json"
        monkeypatch.setenv("MODEL_USAGE_LEDGER_PATH", str(ledger_path))
        monkeypatch.setenv("MODEL_USAGE_WALLET_BACKEND", "audit")
        from app.infrastructure.billing.model_usage import record_tool_usage

        record_tool_usage(
            run_id="run-tool-usage",
            user_id="u1",
            tool_id="employee",
            action="execute",
            call_id="call-tool-1",
            permission="employee.execute",
            status="pre_execution",
            cost_units=5,
            usage_key="run-tool-usage:call-tool-1",
        )

        monkeypatch.setattr(
            "app.infrastructure.auth.dependencies.get_logged_in_user",
            lambda _: SimpleNamespace(id="u1", tenant_id=1),
        )
        r = client_mp.get("/api/model-payment/usage?run_id=run-tool-usage&user_id=u1")
        assert r.status_code == 200
        body = r.json()
        assert body["success"] is True
        assert body["data"]["count"] == 1
        entry = body["data"]["entries"][0]
        assert entry["entry_type"] == "tool_call"
        assert entry["tool_id"] == "employee"
        assert entry["action"] == "execute"
        assert entry["model"] == "employee.execute"
        assert entry["cost_units"] == 5
        assert entry["wallet_backend"] == "audit"

    def test_checkout_alipay_ready_pay_failure(self, client_mp):
        with (
            patch("app.fastapi_routes.model_payment.is_modstore_payment_sot", return_value=False),
            patch(
                "app.fastapi_routes.model_payment.is_json_legacy_payment_sot", return_value=False
            ),
            patch(
                "app.fastapi_routes.model_payment._plan_by_id",
                return_value={"id": "demo-starter", "title": "体验档", "amount_cents": 990},
            ),
            patch("app.fastapi_routes.model_payment.mp_ali") as mock_ali,
            patch.dict("os.environ", {}, clear=False),
        ):
            mock_ali.alipay_ui_ready.return_value = True
            mock_ali.warn_notify_url_path_once.return_value = None
            mock_ali.create_pay_order.return_value = {
                "success": False,
                "message": "下单失败",
            }
            r = client_mp.post("/api/model-payment/checkout", json={"plan_id": "demo-starter"})
            assert r.status_code == 200
            body = r.json()
            assert body["success"] is False

    def test_checkout_alipay_ready_write_order_fails(self, client_mp):
        with (
            patch("app.fastapi_routes.model_payment.is_modstore_payment_sot", return_value=False),
            patch(
                "app.fastapi_routes.model_payment.is_json_legacy_payment_sot", return_value=False
            ),
            patch(
                "app.fastapi_routes.model_payment._plan_by_id",
                return_value={"id": "demo-starter", "title": "体验档", "amount_cents": 990},
            ),
            patch("app.fastapi_routes.model_payment.mp_ali") as mock_ali,
            patch("app.fastapi_routes.model_payment.mp_orders") as mock_orders,
            patch.dict("os.environ", {}, clear=False),
        ):
            mock_ali.alipay_ui_ready.return_value = True
            mock_ali.warn_notify_url_path_once.return_value = None
            mock_ali.create_pay_order.return_value = {
                "success": True,
                "type": "page",
                "redirect_url": "https://pay.alipay.com/xxx",
                "qr_code": None,
                "raw": {},
            }
            mock_orders.record_checkout_pending.side_effect = OSError("disk full")
            r = client_mp.post("/api/model-payment/checkout", json={"plan_id": "demo-starter"})
            assert r.status_code == 503
            assert r.json()["success"] is False
            assert "redirect_url" not in r.json().get("data", {})


# ========================= POST /api/model-payment/notify/alipay =========


class TestAlipayNotify:
    def test_notify_not_local_sot_returns_410(self, client_mp):
        with patch(
            "app.fastapi_routes.model_payment.is_local_model_payment_sot", return_value=False
        ):
            r = client_mp.post("/api/model-payment/notify/alipay")
            assert r.status_code == 410

    def test_notify_no_signature_returns_400(self, client_mp):
        with patch(
            "app.fastapi_routes.model_payment.is_local_model_payment_sot", return_value=True
        ):
            r = client_mp.post("/api/model-payment/notify/alipay", data={"trade_no": "T1"})
            assert r.status_code == 400

    def test_notify_credentials_not_ready_returns_503(self, client_mp):
        with (
            patch("app.fastapi_routes.model_payment.is_local_model_payment_sot", return_value=True),
            patch("app.fastapi_routes.model_payment.mp_ali") as mock_ali,
        ):
            mock_ali.credentials_ready.return_value = False
            r = client_mp.post(
                "/api/model-payment/notify/alipay",
                data={"sign": "sig123", "trade_no": "T1"},
            )
            assert r.status_code == 503

    def test_notify_verify_fails_returns_400(self, client_mp):
        with (
            patch("app.fastapi_routes.model_payment.is_local_model_payment_sot", return_value=True),
            patch("app.fastapi_routes.model_payment.mp_ali") as mock_ali,
        ):
            mock_ali.credentials_ready.return_value = True
            mock_ali.verify_notify.return_value = False
            r = client_mp.post(
                "/api/model-payment/notify/alipay",
                data={"sign": "sig123", "trade_no": "T1"},
            )
            assert r.status_code == 400

    def test_notify_verify_success_returns_success(self, client_mp):
        with (
            patch("app.fastapi_routes.model_payment.is_local_model_payment_sot", return_value=True),
            patch("app.fastapi_routes.model_payment.mp_ali") as mock_ali,
            patch("app.fastapi_routes.model_payment.mp_orders") as mock_orders,
        ):
            mock_ali.credentials_ready.return_value = True
            mock_ali.verify_notify.return_value = True
            mock_orders.apply_notify_paid.return_value = (
                "marked_paid",
                {"plan_id": "p1", "amount_cents": 990, "entitlement": {"purchase_count": 1}},
            )
            r = client_mp.post(
                "/api/model-payment/notify/alipay",
                data={
                    "sign": "sig123",
                    "trade_status": "TRADE_SUCCESS",
                    "out_trade_no": "mp-123",
                    "trade_no": "T123",
                    "total_amount": "9.90",
                },
            )
            assert r.status_code == 200
            assert r.text == "success"

    def test_notify_amount_mismatch_returns_400(self, client_mp):
        with (
            patch("app.fastapi_routes.model_payment.is_local_model_payment_sot", return_value=True),
            patch("app.fastapi_routes.model_payment.mp_ali") as mock_ali,
            patch("app.fastapi_routes.model_payment.mp_orders") as mock_orders,
        ):
            mock_ali.credentials_ready.return_value = True
            mock_ali.verify_notify.return_value = True
            mock_orders.apply_notify_paid.return_value = ("amount_mismatch", None)
            r = client_mp.post(
                "/api/model-payment/notify/alipay",
                data={
                    "sign": "sig123",
                    "trade_status": "TRADE_SUCCESS",
                    "out_trade_no": "mp-123",
                    "trade_no": "T123",
                    "total_amount": "99.00",
                },
            )
            assert r.status_code == 400

    def test_notify_unknown_order_requires_reconciliation_retry(self, client_mp):
        with (
            patch("app.fastapi_routes.model_payment.is_local_model_payment_sot", return_value=True),
            patch("app.fastapi_routes.model_payment.mp_ali") as mock_ali,
            patch("app.fastapi_routes.model_payment.mp_orders") as mock_orders,
        ):
            mock_ali.credentials_ready.return_value = True
            mock_ali.verify_notify.return_value = True
            mock_orders.apply_notify_paid.return_value = ("unknown_order", None)
            r = client_mp.post(
                "/api/model-payment/notify/alipay",
                data={
                    "sign": "sig123",
                    "trade_status": "TRADE_SUCCESS",
                    "out_trade_no": "mp-unknown",
                    "trade_no": "T999",
                    "total_amount": "9.90",
                },
            )
            assert r.status_code == 503
            assert r.text == "fail"

    def test_notify_trade_conflict_is_not_acknowledged(self, client_mp):
        with (
            patch("app.fastapi_routes.model_payment.is_local_model_payment_sot", return_value=True),
            patch("app.fastapi_routes.model_payment.mp_ali") as mock_ali,
            patch("app.fastapi_routes.model_payment.mp_orders") as mock_orders,
        ):
            mock_ali.credentials_ready.return_value = True
            mock_ali.verify_notify.return_value = True
            mock_orders.apply_notify_paid.return_value = ("trade_mismatch", None)
            response = client_mp.post(
                "/api/model-payment/notify/alipay",
                data={
                    "sign": "sig123",
                    "trade_status": "TRADE_SUCCESS",
                    "out_trade_no": "mp-conflict",
                    "trade_no": "T-conflicting",
                    "total_amount": "9.90",
                },
            )
            assert response.status_code == 400
            assert response.text == "fail"

    def test_notify_verify_raises_infra_transient_returns_500(self, client_mp):
        with (
            patch("app.fastapi_routes.model_payment.is_local_model_payment_sot", return_value=True),
            patch("app.fastapi_routes.model_payment.mp_ali") as mock_ali,
        ):
            mock_ali.credentials_ready.return_value = True
            mock_ali.verify_notify.side_effect = OSError("network error")
            r = client_mp.post(
                "/api/model-payment/notify/alipay",
                data={"sign": "sig123", "trade_no": "T1"},
            )
            assert r.status_code == 500


# ========================= GET /api/model-payment/diagnostics ============


class TestDiagnostics:
    def test_diagnostics_returns_200(self, client_mp):
        with (
            patch("app.fastapi_routes.model_payment.mp_ali") as mock_ali,
            patch("app.fastapi_routes.model_payment.mp_orders") as mock_orders,
            patch("app.fastapi_routes.model_payment.model_payment_backend", return_value="json"),
            patch(
                "app.fastapi_routes.model_payment.is_fhd_postgres_payment_sot", return_value=False
            ),
        ):
            mock_ali.diagnostics_snapshot.return_value = {"alipay_ready": False}
            mock_orders.order_store_path.return_value = "/tmp/orders.json"
            r = client_mp.get("/api/model-payment/diagnostics")
            assert r.status_code == 200
            body = r.json()
            assert body["success"] is True
            assert "data" in body

    def test_diagnostics_postgres_sot_reports_unimplemented(self, client_mp):
        with (
            patch("app.fastapi_routes.model_payment.mp_ali") as mock_ali,
            patch("app.fastapi_routes.model_payment.mp_orders") as mock_orders,
            patch(
                "app.fastapi_routes.model_payment.model_payment_backend", return_value="postgres"
            ),
            patch(
                "app.fastapi_routes.model_payment.is_fhd_postgres_payment_sot", return_value=True
            ),
        ):
            mock_ali.diagnostics_snapshot.return_value = {"alipay_ready": True}
            mock_orders.order_store_path.return_value = "/tmp/orders.json"
            mock_orders.count_orders.return_value = 42
            mock_orders.json_store_has_unmigrated_orders.return_value = False
            r = client_mp.get("/api/model-payment/diagnostics")
            assert r.status_code == 200
            data = r.json()["data"]
            assert data["backend_available"] is False
            assert data["db_table"] is None
            assert "order_count" not in data
            mock_orders.count_orders.assert_not_called()

    def test_diagnostics_postgres_does_not_query_json_as_database(self, client_mp):
        with (
            patch("app.fastapi_routes.model_payment.mp_ali") as mock_ali,
            patch("app.fastapi_routes.model_payment.mp_orders") as mock_orders,
            patch(
                "app.fastapi_routes.model_payment.model_payment_backend", return_value="postgres"
            ),
            patch(
                "app.fastapi_routes.model_payment.is_fhd_postgres_payment_sot", return_value=True
            ),
        ):
            mock_ali.diagnostics_snapshot.return_value = {"alipay_ready": True}
            mock_orders.order_store_path.return_value = "/tmp/orders.json"
            mock_orders.count_orders.side_effect = RuntimeError("db down")
            r = client_mp.get("/api/model-payment/diagnostics")
            assert r.status_code == 200
            data = r.json()["data"]
            assert data["backend_error"] == "postgres_order_store_not_implemented"
            mock_orders.count_orders.assert_not_called()


# ========================= GET /api/model-payment/entitlements ===========


class TestEntitlements:
    def test_entitlements_modstore_sot_returns_409(self, client_mp):
        with (
            patch("app.fastapi_routes.model_payment.is_modstore_payment_sot", return_value=True),
            patch("app.fastapi_routes.model_payment.modstore_payment_hint", return_value="hint"),
        ):
            r = client_mp.get("/api/model-payment/entitlements")
            assert r.status_code == 409

    def test_entitlements_local_sot_returns_list(self, client_mp):
        with (
            patch("app.fastapi_routes.model_payment.is_modstore_payment_sot", return_value=False),
            patch(
                "app.infrastructure.auth.dependencies.get_logged_in_user",
                return_value=SimpleNamespace(id=71, tenant_id=11),
            ),
            patch("app.fastapi_routes.model_payment.mp_orders") as mock_orders,
            patch("app.fastapi_routes.model_payment.model_payment_backend", return_value="json"),
        ):
            mock_orders.list_owned_entitlements.return_value = [{"plan_id": "demo-starter"}]
            r = client_mp.get("/api/model-payment/entitlements")
            mock_orders.list_owned_entitlements.assert_called_once_with(
                local_user_id=71, tenant_id=11
            )
            assert r.status_code == 200
            body = r.json()
            assert body["success"] is True
            assert len(body["data"]["entitlements"]) == 1


def test_company_usage_report_reads_only_original_tenant_receipts(client_mp, tmp_path, monkeypatch):
    from app.infrastructure.billing import model_usage as ledger

    monkeypatch.setenv("MODEL_USAGE_LEDGER_PATH", str(tmp_path / "ledger.json"))
    monkeypatch.setenv("MODEL_USAGE_WALLET_BACKEND", "audit")
    principal = SimpleNamespace(id="admin", tenant_id=21, tier="enterprise", role="user")
    monkeypatch.setattr("app.fastapi_routes.rbac._require_rbac_manager", lambda _: principal)
    monkeypatch.setattr(
        "app.application.tenant_rbac_policy.owner_permission_for_user",
        lambda user: user.id == "admin",
    )
    monkeypatch.setattr(
        "app.infrastructure.auth.dependencies.get_logged_in_user", lambda _: principal
    )
    for tenant, task, employee, units in (
        ("21", "t1", "buyer", 2),
        ("21", "t2", "manager", 4),
        ("22", "other", "other", 8),
    ):
        ledger.record_model_usage(
            user_id="admin",
            run_id=task,
            cost_units=units,
            source="agent_run.llm_trace",
            metadata={
                "usage_scope": {"tenant_id": tenant, "task_id": task, "employee_id": employee}
            },
        )
    ledger.record_model_usage(user_id="admin", run_id="legacy", cost_units=16)

    def report():
        return client_mp.get("/api/model-payment/usage?scope=tenant&tenant_id=22&limit=1")

    data = report().json()["data"]
    assert data["tenant_id"] == "21" and data["settled_usage_units"] == 6
    assert {g["task_id"] for g in data["groups"]} == {"t1", "t2"}
    principal.tenant_id = 22
    assert report().json()["data"]["settled_usage_units"] == 8
    principal.id = "employee"
    assert report().status_code == 403
    principal.id = "admin"
    assert client_mp.get("/api/model-payment/usage?user_id=foreign").status_code == 403
    own = client_mp.get("/api/model-payment/usage").json()["data"]
    assert {e["run_id"] for e in own["entries"]} == {"legacy", "other"}


def test_tenant_units_separate_reservations_refunds_and_denied_spend(tmp_path, monkeypatch):
    from app.infrastructure.billing import model_usage as ledger
    from app.infrastructure.billing.model_reservation import reserve_model_usage

    monkeypatch.setenv("MODEL_USAGE_LEDGER_PATH", str(tmp_path / "ledger.json"))
    monkeypatch.setenv("MODEL_USAGE_WALLET_BACKEND", "local")
    scope = {"task_id": "work", "tenant_id": "1", "employee_id": "buyer"}
    ledger.set_model_wallet_balance("u", 10)
    reserve_model_usage(
        usage_key="res",
        run_id="r",
        user_id="u",
        provider_id="local",
        model="m",
        token_ceiling=3000,
        usage_scope=scope,
    )
    args = {
        "run_id": "r",
        "user_id": "u",
        "tool_id": "buy",
        "action": "check",
        "source": "agent_orchestrator.tool_call",
        "metadata": {"usage_scope": scope},
    }
    ledger.record_tool_usage(usage_key="tool", cost_units=2, **args)
    ledger.refund_tool_usage(usage_key="tool", reason="cancelled")
    ledger.record_tool_usage(usage_key="denied", cost_units=100, **args)
    report = ledger.tenant_usage_summary("1")
    assert report["settled_usage_units"] == report["refunded_units"] == 2
    assert report["pending_units"] == 3
    assert {(g["outcome"], g["cost_units"]) for g in report["groups"]} == {
        ("settled", 2),
        ("pending", 3),
        ("unconfirmed", 100),
    }
