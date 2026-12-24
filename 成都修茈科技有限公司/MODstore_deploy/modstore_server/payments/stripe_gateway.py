"""Stripe Checkout & webhook boundary for international USD card payments."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

logger = logging.getLogger("modstore_server.stripe_gateway")

STRIPE_API_BASE = "https://api.stripe.com/v1"
DEFAULT_CNY_PER_USD = Decimal("7.2")
MIN_STRIPE_USD_CENTS = 50


def _http_post_form(
    url: str,
    *,
    data: dict[str, str],
    headers: dict[str, str],
    client: Any = None,
) -> tuple[int, Any]:
    if client is not None:
        resp = client.post(url, data=data, headers=headers, timeout=20.0)
        return int(resp.status_code), resp.json()
    try:
        import httpx

        with httpx.Client(timeout=20.0) as owned_client:
            resp = owned_client.post(url, data=data, headers=headers)
        return int(resp.status_code), resp.json()
    except ModuleNotFoundError:
        encoded = urllib.parse.urlencode(data).encode("utf-8")
        req = urllib.request.Request(url, data=encoded, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=20.0) as resp:
                return int(resp.status), json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            body = err.read().decode("utf-8")
            try:
                return int(err.code), json.loads(body)
            except ValueError:
                return int(err.code), {"error": {"message": body}}


def _http_get_json(
    url: str,
    *,
    headers: dict[str, str],
    client: Any = None,
) -> tuple[int, Any]:
    if client is not None:
        resp = client.get(url, headers=headers, timeout=15.0)
        return int(resp.status_code), resp.json()
    try:
        import httpx

        with httpx.Client(timeout=15.0) as owned_client:
            resp = owned_client.get(url, headers=headers)
        return int(resp.status_code), resp.json()
    except ModuleNotFoundError:
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=15.0) as resp:
                return int(resp.status), json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            body = err.read().decode("utf-8")
            try:
                return int(err.code), json.loads(body)
            except ValueError:
                return int(err.code), {"error": {"message": body}}


def stripe_secret_key() -> str:
    return (os.environ.get("STRIPE_SECRET_KEY") or "").strip()


def stripe_webhook_secret() -> str:
    return (os.environ.get("STRIPE_WEBHOOK_SECRET") or "").strip()


def stripe_cny_per_usd() -> Decimal:
    raw = (os.environ.get("STRIPE_CNY_PER_USD") or "").strip()
    if not raw:
        return DEFAULT_CNY_PER_USD
    try:
        val = Decimal(raw)
        if val > 0:
            return val
    except (InvalidOperation, ValueError):
        pass
    return DEFAULT_CNY_PER_USD


def stripe_enabled() -> bool:
    return bool(stripe_secret_key())


def stripe_not_ready_reason() -> str:
    missing: list[str] = []
    if not stripe_secret_key():
        missing.append("STRIPE_SECRET_KEY")
    if not stripe_webhook_secret():
        missing.append("STRIPE_WEBHOOK_SECRET")
    return ", ".join(missing)


def cny_to_usd_cents(total_amount_cny: str | float | int | Decimal) -> int:
    """Convert a positive CNY amount into USD cents (minimum $0.50 for Stripe)."""
    try:
        cny = Decimal(str(total_amount_cny))
    except (InvalidOperation, ValueError):
        return 0
    if cny <= 0:
        return 0
    rate = stripe_cny_per_usd()
    usd = cny / rate
    cents = int((usd * Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    return max(MIN_STRIPE_USD_CENTS, cents)


def format_usd_from_cents(usd_cents: int) -> str:
    dollars = Decimal(int(usd_cents)) / Decimal("100")
    return f"{dollars:.2f}"


def parse_stripe_signature_header(header: str) -> tuple[int | None, list[str]]:
    timestamp: int | None = None
    signatures: list[str] = []
    for part in (header or "").split(","):
        key, sep, value = part.strip().partition("=")
        if not sep:
            continue
        if key == "t":
            try:
                timestamp = int(value)
            except ValueError:
                timestamp = None
        elif key == "v1" and value:
            signatures.append(value.lower())
    return timestamp, signatures


def verify_webhook_signature(
    payload: bytes,
    sig_header: str,
    secret: str | None = None,
    *,
    tolerance_seconds: int = 300,
    now: int | None = None,
) -> bool:
    sec = (secret if secret is not None else stripe_webhook_secret()).strip()
    if not sec or not sig_header:
        return False
    timestamp, signatures = parse_stripe_signature_header(sig_header)
    if timestamp is None or not signatures:
        return False
    current_ts = int(time.time()) if now is None else int(now)
    if abs(current_ts - timestamp) > tolerance_seconds:
        return False
    signed_payload = f"{timestamp}.".encode("utf-8") + payload
    expected = hmac.new(sec.encode("utf-8"), signed_payload, hashlib.sha256).hexdigest().lower()
    return any(hmac.compare_digest(expected, sig) for sig in signatures)


def create_checkout_session(
    *,
    out_trade_no: str,
    subject: str,
    total_amount_cny: str | float | int | Decimal,
    success_url: str,
    cancel_url: str,
    customer_email: str | None = None,
    currency: str = "usd",
    client: Any = None,
) -> dict[str, Any]:
    secret = stripe_secret_key()
    if not secret:
        return {
            "ok": False,
            "type": "",
            "redirect_url": None,
            "session_id": None,
            "usd_cents": 0,
            "message": "Stripe is not configured (missing STRIPE_SECRET_KEY)",
        }

    usd_cents = cny_to_usd_cents(total_amount_cny)
    if usd_cents <= 0:
        return {
            "ok": False,
            "type": "",
            "redirect_url": None,
            "session_id": None,
            "usd_cents": 0,
            "message": "Invalid Stripe order amount",
        }

    curr = (currency or "usd").strip().lower() or "usd"
    form_data: dict[str, str] = {
        "mode": "payment",
        "client_reference_id": out_trade_no,
        "success_url": success_url,
        "cancel_url": cancel_url,
        "line_items[0][price_data][currency]": curr,
        "line_items[0][price_data][unit_amount]": str(usd_cents),
        "line_items[0][price_data][product_data][name]": (subject or "XCAGI Purchase")[:250],
        "line_items[0][quantity]": "1",
        "metadata[out_trade_no]": out_trade_no,
        "metadata[total_amount_cny]": str(total_amount_cny),
        "metadata[usd_cents]": str(usd_cents),
    }
    if customer_email and "@" in customer_email:
        form_data["customer_email"] = customer_email.strip()

    headers = {
        "Authorization": f"Bearer {secret}",
        "Content-Type": "application/x-www-form-urlencoded",
    }
    url = f"{STRIPE_API_BASE}/checkout/sessions"

    try:
        status_code, payload = _http_post_form(url, data=form_data, headers=headers, client=client)
    except Exception as exc:
        logger.warning("[stripe] create session failed: %s", exc)
        return {
            "ok": False,
            "type": "",
            "redirect_url": None,
            "session_id": None,
            "usd_cents": usd_cents,
            "message": f"Stripe request failed: {exc}",
        }

    if status_code >= 400 or not isinstance(payload, dict) or not payload.get("url"):
        err_msg = (
            (payload.get("error") or {}).get("message")
            if isinstance(payload, dict) and isinstance(payload.get("error"), dict)
            else None
        ) or f"HTTP {status_code}"
        return {
            "ok": False,
            "type": "",
            "redirect_url": None,
            "session_id": None,
            "usd_cents": usd_cents,
            "message": f"Stripe Checkout error: {err_msg}",
            "raw": payload,
        }

    return {
        "ok": True,
        "type": "stripe_checkout",
        "session_id": str(payload.get("id") or ""),
        "redirect_url": str(payload["url"]),
        "currency": curr,
        "usd_cents": usd_cents,
        "usd_amount": format_usd_from_cents(usd_cents),
        "raw": payload,
    }


def retrieve_checkout_session(
    session_id: str,
    *,
    client: Any = None,
) -> dict[str, Any]:
    secret = stripe_secret_key()
    if not secret or not session_id:
        return {"ok": False, "message": "Stripe not ready or missing session_id", "raw": None}
    url = f"{STRIPE_API_BASE}/checkout/sessions/{session_id}"
    headers = {"Authorization": f"Bearer {secret}"}
    try:
        status_code, payload = _http_get_json(url, headers=headers, client=client)
    except Exception as exc:
        logger.warning("[stripe] retrieve session failed: %s", exc)
        return {"ok": False, "message": str(exc), "raw": None}

    if status_code >= 400 or not isinstance(payload, dict):
        return {"ok": False, "message": f"HTTP {status_code}", "raw": payload}
    return {"ok": True, "raw": payload}


def diagnostics_snapshot() -> dict[str, Any]:
    return {
        "enabled": stripe_enabled(),
        "webhook_secret_configured": bool(stripe_webhook_secret()),
        "cny_per_usd": str(stripe_cny_per_usd()),
        "missing": [
            item
            for item in (
                "STRIPE_SECRET_KEY" if not stripe_secret_key() else "",
                "STRIPE_WEBHOOK_SECRET" if not stripe_webhook_secret() else "",
            )
            if item
        ],
    }
