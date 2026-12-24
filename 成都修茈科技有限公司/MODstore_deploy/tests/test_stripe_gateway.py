"""Unit tests for Stripe Checkout USD gateway and HMAC webhook verification."""

from __future__ import annotations

import hashlib
import hmac
import os
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

MODSTORE_ROOT = Path(__file__).resolve().parent.parent
if str(MODSTORE_ROOT) not in sys.path:
    sys.path.insert(0, str(MODSTORE_ROOT))

from modstore_server.payments import stripe_gateway  # noqa: E402


class _FakeHttpResponse:
    def __init__(self, status_code: int, payload: dict):
        self.status_code = status_code
        self._payload = payload

    def json(self) -> dict:
        return self._payload


class _FakeHttpClient:
    def __init__(self, status_code: int, payload: dict):
        self.status_code = status_code
        self.payload = payload
        self.last_post: tuple[str, dict, dict] | None = None
        self.last_get: tuple[str, dict] | None = None

    def post(self, url: str, *, data=None, headers=None, timeout=None):
        self.last_post = (url, dict(data or {}), dict(headers or {}))
        return _FakeHttpResponse(self.status_code, self.payload)

    def get(self, url: str, *, headers=None, timeout=None):
        self.last_get = (url, dict(headers or {}))
        return _FakeHttpResponse(self.status_code, self.payload)


class StripeGatewayTestCase(unittest.TestCase):
    def test_cny_to_usd_cents_conversion_and_minimum_floor(self):
        with mock.patch.dict(os.environ, {"STRIPE_CNY_PER_USD": "7.2"}, clear=False):
            self.assertEqual(stripe_gateway.cny_to_usd_cents("0"), 0)
            self.assertEqual(stripe_gateway.cny_to_usd_cents("-10"), 0)
            self.assertEqual(stripe_gateway.cny_to_usd_cents("1.00"), 50)  # min $0.50 floor
            self.assertEqual(stripe_gateway.cny_to_usd_cents("99.00"), 1375)  # $13.75
            self.assertEqual(stripe_gateway.cny_to_usd_cents("3000.00"), 41667)  # $416.67
            self.assertEqual(stripe_gateway.format_usd_from_cents(1375), "13.75")

    def test_verify_webhook_signature_valid_and_rejects_tampering(self):
        payload = b'{"id":"evt_1","type":"checkout.session.completed"}'
        secret = "whsec_test_secret_123"
        now = 1_750_000_000
        signed = f"{now}.".encode("utf-8") + payload
        sig = hmac.new(secret.encode("utf-8"), signed, hashlib.sha256).hexdigest()
        header = f"t={now},v1={sig}"

        self.assertTrue(
            stripe_gateway.verify_webhook_signature(
                payload, header, secret=secret, now=now + 30
            )
        )
        # Tampered payload fails
        self.assertFalse(
            stripe_gateway.verify_webhook_signature(
                b'{"id":"evt_2"}', header, secret=secret, now=now + 30
            )
        )
        # Expired timestamp fails
        self.assertFalse(
            stripe_gateway.verify_webhook_signature(
                payload, header, secret=secret, now=now + 600
            )
        )

    def test_create_checkout_session_requires_secret_key(self):
        with mock.patch.dict(os.environ, {"STRIPE_SECRET_KEY": ""}, clear=False):
            res = stripe_gateway.create_checkout_session(
                out_trade_no="MOD123",
                subject="XCAGI License",
                total_amount_cny="99.00",
                success_url="https://xiu-ci.com/ok",
                cancel_url="https://xiu-ci.com/cancel",
            )
            self.assertFalse(res["ok"])
            self.assertIn("STRIPE_SECRET_KEY", res["message"])

    def test_create_and_retrieve_checkout_session_with_mock_client(self):
        fake_client = _FakeHttpClient(
            200,
            {
                "id": "cs_test_abc123",
                "url": "https://checkout.stripe.com/c/pay/cs_test_abc123",
                "payment_status": "paid",
                "amount_total": 1375,
            },
        )
        with mock.patch.dict(
            os.environ,
            {"STRIPE_SECRET_KEY": "sk_test_999", "STRIPE_CNY_PER_USD": "7.2"},
            clear=False,
        ):
            res = stripe_gateway.create_checkout_session(
                out_trade_no="MOD1750000001",
                subject="30-Day Enterprise Trial",
                total_amount_cny="99.00",
                success_url="https://xiu-ci.com/checkout/MOD1750000001?stripe_return=1",
                cancel_url="https://xiu-ci.com/checkout/MOD1750000001?stripe_cancel=1",
                customer_email="buyer@example.com",
                client=fake_client,
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["type"], "stripe_checkout")
            self.assertEqual(res["session_id"], "cs_test_abc123")
            self.assertEqual(res["usd_cents"], 1375)
            self.assertEqual(res["usd_amount"], "13.75")
            self.assertEqual(fake_client.last_post[1]["line_items[0][price_data][currency]"], "usd")
            self.assertEqual(fake_client.last_post[1]["line_items[0][price_data][unit_amount]"], "1375")
            self.assertEqual(fake_client.last_post[1]["customer_email"], "buyer@example.com")

            retrieved = stripe_gateway.retrieve_checkout_session("cs_test_abc123", client=fake_client)
            self.assertTrue(retrieved["ok"])
            self.assertEqual(retrieved["raw"]["payment_status"], "paid")


if __name__ == "__main__":
    unittest.main()
