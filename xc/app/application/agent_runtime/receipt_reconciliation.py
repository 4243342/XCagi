"""Refresh an unresolved qualification attempt through its original receipt key.

Only a verified original terminal receipt can authorize a fresh qualification.
An expired or missing receipt is not proof of a failed or unbilled request.
"""

from __future__ import annotations

import re
import time
from typing import TYPE_CHECKING

import httpx

from app.infrastructure.modstore_transport import httpx_sync_client

if TYPE_CHECKING:
    from app.infrastructure.xiaox.policy import ModelRoute


def _check_qualification_receipt(
    route: ModelRoute, previous: dict, *, diagnostic: dict | None = None
) -> dict:
    """Refresh an unresolved setup attempt only through its original receipt key."""

    def unresolved(reason: str, receipt: dict) -> dict:
        if diagnostic is not None:
            diagnostic["reason"] = reason
        return receipt

    def release(reason: str) -> dict:
        if time.time() < previous.get("pending_receipt_until", float("inf")):
            return unresolved(reason, pending)
        if diagnostic is not None:
            diagnostic["reason"] = reason
        return {
            **previous,
            "pending_request_id": None,
            "reconciled_request_id": key,
            "error_code": "runtime_qualification_receipt_unavailable",
            "receipt_timeout_released": previous.get("automatic_receipt_retry_used") is not True,
        }

    key = previous.get("pending_request_id")
    if (
        route.gateway_kind != "market"
        or not isinstance(key, str)
        or not re.fullmatch(r"[a-f0-9]{32}", key)
    ):
        return unresolved("invalid_binding", previous)
    url = httpx.URL(route.base_url)
    prefix = url.raw_path.rstrip(b"/").removesuffix(b"/v1")
    url = url.copy_with(raw_path=prefix + f"/api/llm/chat/requests/{key}".encode())
    pending = (
        {**previous, "error_code": "runtime_qualification_receipt_unknown"}
        if time.time() >= previous.get("pending_receipt_until", float("inf"))
        else previous
    )
    try:
        with httpx_sync_client(timeout=3, follow_redirects=False, trust_env=False) as client:
            response = client.get(url, headers={"Authorization": f"Bearer {route.token()}"})
            response.raise_for_status()
            payload = response.json()
    except httpx.TimeoutException:
        return unresolved("read_timeout", pending)
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        if status in {401, 403}:
            reason = "access_denied"
        elif status == 404:
            reason = "not_found"
        elif status >= 500:
            reason = "read_unavailable"
        else:
            reason = "invalid_response"
        return unresolved(reason, pending)
    except httpx.HTTPError:
        return unresolved("read_unavailable", pending)
    except ValueError:
        return unresolved("invalid_response", pending)
    if not isinstance(payload, dict):
        return unresolved("invalid_response", pending)
    if payload.get("client_request_id") != key:
        return unresolved("identity_mismatch", pending)
    # A status label alone (including a legacy age-derived failure) is not a receipt.
    state = payload.get("state")
    if state != "completed":
        # Only an original failed/no-result ledger record can prove no execution.
        # Missing rows cannot fence a delayed POST, even with a legacy retry hint.
        if state == "failed" and payload.get("retry_safe") is True:
            return release("terminal_unverified")
        if state in ("processing", "settling"):
            return unresolved(state, pending)
        if state == "not_found":
            return unresolved("not_found", pending)
        if state == "receipt_missing":
            return unresolved("receipt_missing", pending)
        return unresolved("terminal_unverified", pending)
    rejection = payload.get("rejection")
    if isinstance(rejection, dict):
        from app.infrastructure.llm.retry_policy import verified_refusal

        if not verified_refusal(route, rejection):
            return unresolved("proof_unverified", pending)
    else:
        from app.infrastructure.xiaox.model_gateway import response_usage
        from app.infrastructure.xiaox.qualification import _market_receipt, _QualificationError

        terminal = payload.get("response")
        if (
            not isinstance(terminal, dict)
            or terminal.get("status") not in ("completed", "failed", "incomplete")
            or terminal.get("model") != route.response_model
            or response_usage(terminal) is None
        ):
            return unresolved("proof_unverified", pending)
        try:
            _market_receipt(terminal, route, key)
        except _QualificationError:
            return unresolved("proof_unverified", pending)
    quota = isinstance(rejection, dict) and rejection["code"] == "CODEX_UPSTREAM_QUOTA_EXHAUSTED"
    return {
        **previous,
        "pending_request_id": None,
        "reconciled_request_id": key,
        "receipt_timeout_released": (
            not quota
            and time.time() >= previous.get("pending_receipt_until", float("inf"))
            and previous.get("automatic_receipt_retry_used") is not True
        ),
        "error_code": "runtime_model_quota_exhausted"
        if quota
        else "runtime_qualification_receipt_unavailable",
    }
