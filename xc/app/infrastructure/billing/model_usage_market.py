"""Market-wallet HTTP integration for model usage billing."""

from __future__ import annotations

import hashlib
import os
import uuid
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, cast
from urllib.parse import quote

import httpx

from app.utils.scalars import coerce_int as _coerce_int


def _wallet_user_id(user_id: str) -> str:
    return str(user_id or "anonymous").strip() or "anonymous"


def _money(value: Any) -> Decimal:
    try:
        return Decimal(str(value or "0")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except (InvalidOperation, TypeError, ValueError):
        return Decimal("0.00")


def _money_str(value: Any) -> str:
    return format(_money(value), "f")


def _market_amount_for_cost_units(cost_units: int) -> Decimal:
    unit = _money(os.environ.get("MODEL_USAGE_MARKET_YUAN_PER_COST_UNIT") or "0.01")
    minimum = _money(os.environ.get("MODEL_USAGE_MARKET_MIN_CHARGE") or "0.01")
    amount = _money(max(_coerce_int(cost_units), 0) * unit)
    if cost_units > 0 and amount < minimum:
        amount = minimum
    return cast(Decimal, amount)


def _market_base_url() -> str:
    return (
        (
            os.environ.get("MODEL_USAGE_MARKET_BASE_URL")
            or os.environ.get("XCAGI_MARKET_BASE_URL")
            or os.environ.get("MODSTORE_PLATFORM_URL")
            or "http://127.0.0.1:8765"
        )
        .strip()
        .rstrip("/")
    )


def _strip_bearer(value: str) -> str:
    token = (value or "").strip()
    if token.lower().startswith("authorization:"):
        token = token.split(":", 1)[1].strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    return token


def _market_auth_token(user_id: str | None = None) -> str:
    token = _strip_bearer(
        os.environ.get("MODEL_USAGE_MARKET_AUTH_TOKEN")
        or os.environ.get("XCAGI_MARKET_AUTH_TOKEN")
        or os.environ.get("MODSTORE_AUTH_TOKEN")
        or ""
    )
    if token:
        return cast(str, token)
    try:
        from app.application.market_account import latest_session_market_token

        uid_int: int | None = None
        if user_id:
            try:
                uid_int = int(str(user_id).strip())
            except (TypeError, ValueError):
                uid_int = None
        return cast(str, _strip_bearer(latest_session_market_token(user_id=uid_int)))
    except (AttributeError, ImportError, OSError, RuntimeError):
        return ""


def _market_timeout() -> float:
    try:
        return max(1.0, float(os.environ.get("MODEL_USAGE_MARKET_TIMEOUT") or "10"))
    except ValueError:
        return 10.0


def _prepare_market_request(user_id: str, cost_units: int) -> dict[str, str]:
    """Freeze price/destination without persisting an authentication secret."""
    return {
        "amount_yuan": _money_str(_market_amount_for_cost_units(cost_units)),
        "market_base_url": _market_base_url(),
        "auth_fingerprint": hashlib.sha256(
            _market_auth_token(user_id=user_id).encode()
        ).hexdigest(),
    }


def _bound_market_token(user_id: str, request: dict[str, Any]) -> str | None:
    token = _market_auth_token(user_id=user_id)
    fingerprint = request.get("auth_fingerprint")
    if fingerprint and hashlib.sha256(token.encode()).hexdigest() != fingerprint:
        return None
    return cast(str, token)


def _market_post_json(
    path: str, *, token: str, payload: dict[str, Any], base_url: str | None = None
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    return _market_request_json(path, token=token, payload=payload, base_url=base_url)


def _market_request_json(
    path: str, *, token: str, payload: dict[str, Any] | None, base_url: str | None
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    base = _market_base_url() if base_url is None else base_url
    if not base:
        return (None, {"status": "market_debit_failed", "message": "market_base_url_missing"})
    if not token:
        return (None, {"status": "market_auth_missing", "message": "market_auth_token_missing"})
    url = f"{base}{path}"
    try:
        with httpx.Client(timeout=_market_timeout(), trust_env=False) as client:
            headers = {
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
                "Content-Type": "application/json",
            }
            if payload is None:
                response = client.get(url, headers=headers)
            else:
                response = client.post(url, headers=headers, json=payload)
    except httpx.HTTPError as exc:
        return (
            None,
            {
                "status": "market_debit_failed",
                "message": str(exc) or type(exc).__name__,
                "market_base_url": base,
                "path": path,
                "outcome_unknown": True,
            },
        )
    try:
        data = response.json()
    except ValueError:
        data = {"message": response.text[:500]}
        if 200 <= response.status_code < 300:
            data["outcome_unknown"] = True
    if not isinstance(data, dict):
        data = {"message": "invalid_market_response", "outcome_unknown": True}
    if (
        response.status_code >= 500
        or response.status_code in {408, 409}
        or data.get("outcome_unknown")
    ):
        return None, {
            "status": "market_debit_failed",
            "outcome_unknown": True,
            "message": str(data.get("message") or f"HTTP {response.status_code}"),
            "market_base_url": base,
            "path": path,
        }
    if response.status_code == 402:
        return (
            None,
            {
                "status": "insufficient_balance",
                "message": str(data.get("message") or data.get("detail") or "余额不足"),
                "market_base_url": base,
                "path": path,
            },
        )
    if response.status_code >= 400 or data.get("ok") is False or data.get("success") is False:
        msg = str(data.get("message") or data.get("detail") or data.get("error") or "")
        status = "insufficient_balance" if "余额不足" in msg else "market_debit_failed"
        return (
            None,
            {
                "status": status,
                "message": msg or f"HTTP {response.status_code}",
                "market_base_url": base,
                "path": path,
            },
        )
    return (data, None)


def _same_market_amount(value: Any, expected: Decimal) -> bool:
    try:
        received = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return False
    return received.is_finite() and received == expected


def _matches_settlement_receipt(
    data: dict[str, Any] | None, hold_no: str, request_id: str, amount: Decimal
) -> bool:
    if not isinstance(data, dict) or data.get("ok") is not True:
        return False
    hold = data.get("hold")
    if not isinstance(hold, dict):
        return False
    return (
        _same_market_amount(hold.get("settled_amount"), amount)
        and hold.get("hold_no") == hold_no
        and hold.get("request_id") == request_id
        and hold.get("status") == "settled"
    )


def _verify_market_debit(
    debit: dict[str, Any],
    *,
    user_id: str,
    request_id: str,
    request: dict[str, Any],
) -> tuple[str, dict[str, Any]]:
    """Read the original account's committed hold through a separate, read-only request."""
    pending = {
        **debit,
        "status": "market_debit_failed",
        "outcome_unknown": True,
        "message": "market_settlement_readback_unconfirmed",
    }
    hold_no = debit.get("hold_no")
    if not isinstance(hold_no, str) or not hold_no.strip() or not request.get("auth_fingerprint"):
        return "market_debit_failed", pending
    token = _bound_market_token(user_id, request)
    if not token or not request.get("market_base_url") or not request.get("amount_yuan"):
        return "market_debit_failed", pending
    receipt, err = _market_request_json(
        f"/api/wallet/ai/holds/{quote(hold_no, safe='')}",
        payload=None,
        token=token,
        base_url=request["market_base_url"],
    )
    if err or not _matches_settlement_receipt(
        receipt, hold_no, request_id, _money(request["amount_yuan"])
    ):
        return "market_debit_failed", pending
    assert receipt is not None
    hold = receipt["hold"]
    preauth_id = hold.get("preauth_transaction_id")
    if (
        type(preauth_id) is not int
        or preauth_id <= 0
        or not _same_market_amount(hold.get("amount"), _money(request["amount_yuan"]))
    ):
        return "market_debit_failed", pending
    for source in (debit.get("preauthorize"), debit.get("settle")):
        original = source.get("hold") if isinstance(source, dict) else None
        if isinstance(original, dict):
            for field in ("preauth_transaction_id", "settlement_transaction_id"):
                previous_id = original.get(field)
                if previous_id is not None and (
                    type(previous_id) is not int or previous_id != hold.get(field)
                ):
                    return "market_debit_failed", pending
    # Java settles an equal-valued reservation via its original preauthorization transaction.
    tx_id = hold.get("settlement_transaction_id")
    if tx_id is not None and (type(tx_id) is not int or tx_id <= 0):
        return "market_debit_failed", pending
    confirmed = {**debit, "status": "debited", "settlement_readback": hold}
    for field in ("outcome_unknown", "reconciliation_required", "message", "legacy_readback_only"):
        confirmed.pop(field, None)
    return "debited", confirmed


def _apply_market_wallet_debit(
    *,
    user_id: str,
    provider: str,
    model: str,
    cost_units: int,
    usage_key: str,
    request: dict[str, Any] | None = None,
) -> tuple[str, dict[str, Any]]:
    uid = _wallet_user_id(user_id)
    if cost_units <= 0:
        return ("unmetered", {"status": "not_required", "user_id": uid, "cost_units": 0})
    request = request or _prepare_market_request(user_id, cost_units)
    amount = _money(request["amount_yuan"])
    token = _bound_market_token(user_id, request)
    base_payload = {
        "backend": "market",
        "user_id": uid,
        "cost_units": cost_units,
        "amount_yuan": _money_str(amount),
        "market_base_url": request["market_base_url"],
    }
    if token is None:
        return "market_debit_failed", {
            **base_payload,
            "status": "market_debit_failed",
            "outcome_unknown": True,
            "message": "market_account_changed_reconciliation_required",
        }
    request_id = (usage_key or f"usage_{uuid.uuid4().hex}")[:128]
    preauth_payload = {
        "amount": _money_str(amount),
        "provider": provider or "",
        "model": model or "",
        "request_id": request_id,
        "idempotency_key": f"{request_id}:preauth",
    }
    (preauth, err) = _market_post_json(
        "/api/wallet/ai/preauthorize",
        token=token,
        payload=preauth_payload,
        base_url=request["market_base_url"],
    )
    if err:
        return (str(err.get("status") or "market_debit_failed"), {**base_payload, **err})
    hold = preauth.get("hold") if isinstance(preauth, dict) else {}
    hold_no = hold.get("hold_no") if isinstance(hold, dict) else None
    if not isinstance(hold_no, str) or not hold_no.strip():
        return (
            "market_debit_failed",
            {
                **base_payload,
                "status": "market_debit_failed",
                "message": "market_preauthorize_missing_hold_no",
                "outcome_unknown": True,
                "preauthorize": preauth,
            },
        )
    if (
        preauth.get("ok") is not True
        or hold.get("request_id") != request_id
        or not _same_market_amount(hold.get("amount"), amount)
        or hold.get("status") not in ("held", "settled")
        or type(hold.get("preauth_transaction_id")) is not int
        or hold["preauth_transaction_id"] <= 0
    ):
        return "market_debit_failed", {
            **base_payload,
            "status": "market_debit_failed",
            "outcome_unknown": True,
            "message": "market_preauthorize_receipt_unconfirmed",
        }
    settle_payload = {
        "hold_no": hold_no,
        "actual_amount": _money_str(amount),
        "idempotency_key": f"{request_id}:settle",
    }
    (settled, settle_err) = _market_post_json(
        "/api/wallet/ai/settle",
        token=token,
        payload=settle_payload,
        base_url=request["market_base_url"],
    )
    if settle_err:
        return (
            str(settle_err.get("status") or "market_debit_failed"),
            {
                **base_payload,
                **settle_err,
                "hold_no": hold_no,
                "preauthorized": True,
                "outcome_unknown": True,
                "preauthorize": preauth,
            },
        )
    if not _matches_settlement_receipt(settled, hold_no, request_id, amount):
        return "market_debit_failed", {
            **base_payload,
            "status": "market_debit_failed",
            "message": "market_settlement_receipt_unconfirmed",
            "hold_no": hold_no,
            "preauthorized": True,
            "outcome_unknown": True,
            "preauthorize": preauth,
        }
    balance = settled.get("balance") if isinstance(settled, dict) else None
    return _verify_market_debit(
        {
            **base_payload,
            "hold_no": hold_no,
            "preauthorize": preauth,
            "settle": settled,
            "balance_after_yuan": None if balance is None else _money_str(balance),
        },
        user_id=user_id,
        request_id=request_id,
        request=request,
    )


def _matches_refund_receipt(data: dict[str, Any] | None, hold_no: str, amount: Decimal) -> bool:
    if not data or data.get("ok") is not True or not isinstance(data.get("refund"), dict):
        return False
    refund = data["refund"]
    try:
        received = Decimal(str(refund.get("amount")))
    except (InvalidOperation, ValueError):
        return False
    tx_id = refund.get("refund_transaction_id")
    return (
        received.is_finite()
        and received == amount
        and refund.get("hold_no") == hold_no
        and refund.get("status") == "refunded"
        and type(tx_id) is int
        and tx_id > 0
    )


def _apply_market_wallet_refund(
    *,
    user_id: str,
    hold_no: str,
    amount_yuan: Any,
    refund_key: str,
    reason: str,
    request: dict[str, Any] | None = None,
) -> tuple[str, dict[str, Any]]:
    uid = _wallet_user_id(user_id)
    amount = _money(amount_yuan)
    if not hold_no:
        return (
            "refund_pending",
            {
                "status": "refund_pending",
                "user_id": uid,
                "message": "market_wallet_hold_no_missing",
            },
        )
    if amount <= 0:
        return ("not_required", {"status": "not_required", "user_id": uid, "amount_yuan": "0.00"})
    request = request or {"market_base_url": _market_base_url()}
    token = _bound_market_token(user_id, request)
    if token is None:
        return "refund_pending", {
            "status": "refund_pending",
            "user_id": uid,
            "message": "market_account_changed_reconciliation_required",
        }
    payload = {
        "hold_no": hold_no,
        "refund_amount": _money_str(amount),
        "reason": str(reason or "")[:128],
        "idempotency_key": str(refund_key or f"{hold_no}:refund")[:128],
    }
    (data, err) = _market_post_json(
        "/api/wallet/ai/refund",
        token=token,
        payload=payload,
        base_url=request["market_base_url"],
    )
    base_payload = {
        "backend": "market",
        "user_id": uid,
        "hold_no": hold_no,
        "amount_yuan": _money_str(amount),
        "market_base_url": request["market_base_url"],
    }
    if err:
        return ("refund_pending", {**base_payload, **err, "status": "refund_pending"})
    if not _matches_refund_receipt(data, hold_no, amount):
        return "refund_pending", {
            **base_payload,
            "status": "refund_pending",
            "message": "market_refund_receipt_unconfirmed",
            "outcome_unknown": True,
        }
    assert data is not None
    return (
        "refunded",
        {
            **base_payload,
            "status": "refunded",
            "balance_after_yuan": data.get("balance"),
            "refund": data["refund"],
        },
    )
