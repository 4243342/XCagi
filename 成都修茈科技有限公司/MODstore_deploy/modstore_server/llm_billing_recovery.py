"""Read back wallet outcomes using the request journal and authenticated Java wallet."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx
from fastapi import HTTPException, Request
from sqlalchemy.orm import Session

from modstore_server import llm_client_requests as ledger
from modstore_server.db.llm_chat import LlmCallLog, LlmClientRequest
from modstore_server.llm_billing import UsageMeter, save_success_log
from modstore_server.llm_billing_values import WalletHold
from modstore_server.llm_wallet_client import JavaWalletClient


async def existing_chat_receipt(
    db: Session, user_id: int, key: str | None, original: dict[str, Any], request: Request
) -> dict[str, Any] | None:
    """Read completed or settling requests before resolving mutable model routes."""
    if not key:
        return None
    if not ledger.KEY_PATTERN.fullmatch(key):
        raise HTTPException(422, "模型请求键无效")
    digest = ledger.request_digest(original)
    replay = ledger.completed_receipt(db, user_id, key, digest)
    if replay:
        if replay[0] == "conflict":
            raise HTTPException(409, {"message": "同一请求键内容不同", "state": "conflict"})
        if isinstance(replay[1], dict):
            return replay[1]
        raise HTTPException(409, {"message": "原请求回执待核对", "state": "completed"})
    state = ledger.existing_state(db, user_id, key, digest)
    if state == "conflict":
        raise HTTPException(409, {"message": "同一请求键内容不同", "state": state})
    if state == "completed":
        replay = ledger.completed_receipt(db, user_id, key, digest)
        if not replay or replay[0] != "replay" or not isinstance(replay[1], dict):
            raise HTTPException(409, {"message": "原请求回执待核对", "state": state})
        return replay[1]
    if state == "settling":
        from modstore_server.llm_billing import authorization_header

        receipt = await recover_receipt(
            db, user_id, key, authorization_header(request), operation="chat", request=request
        )
        if receipt is None:
            raise HTTPException(409, {"message": "原请求结算状态待核对", "state": state})
        return receipt
    return None


def complete_receipt(
    db: Session,
    row: LlmClientRequest,
    receipt: dict[str, Any],
    *,
    save_chat=save_success_log,
) -> dict[str, Any]:
    """Publish the usage row and completed receipt in one database transaction."""
    if receipt["operation"] == "responses" and (receipt.get("rejection") or {}).get("code") in {
        ledger.UPSTREAM_ACCOUNT_OVERDUE,
        ledger.UPSTREAM_REFUSED,
    }:
        # The original request has no model result. Only a confirmed wallet
        # release (or BYOK) may make this attempt eligible for a fresh claim.
        ledger.finish_released_rejection(db, row, receipt)
        return receipt
    locked = ledger.lock_request(db, row.user_id, row.client_request_id)
    if locked is None:
        raise RuntimeError("billable request missing")
    if locked.state == "completed":
        stored = json.loads(locked.done_json or "{}")
        if isinstance(stored, dict):
            return stored
        raise RuntimeError("invalid stored billing receipt")
    if locked.state != "settling":
        raise RuntimeError("billable request not settling")
    receipt = dict(receipt)
    if receipt["operation"] == "responses" and receipt.get("rejection"):
        ledger.finish(db, locked, receipt)
        return receipt
    usage = receipt["usage"]
    if receipt["operation"] == "chat":
        receipt["conversation_id"] = save_chat(
            db,
            user_id=locked.user_id,
            provider=receipt["provider"],
            model=receipt["model"],
            messages=receipt.pop("_history"),
            content=receipt["content"],
            usage=UsageMeter(**usage),
            charge=Decimal(str(receipt["charge_amount"])),
            hold_no=receipt["hold_no"],
            conversation_id=receipt["conversation_id"],
            commit=False,
        )
    else:
        db.add(
            LlmCallLog(
                user_id=locked.user_id,
                provider=receipt["provider"],
                model=receipt["model"],
                hold_no=receipt["hold_no"],
                status="success",
                prompt_tokens=usage["prompt_tokens"],
                completion_tokens=usage["completion_tokens"],
                total_tokens=usage["total_tokens"],
                estimated=False,
                charge_amount=Decimal(str(receipt["charge_amount"])),
            )
        )
    ledger.finish(db, locked, receipt)
    return receipt


def _overdue_unbilled(updated_at: Any) -> bool:
    from modstore_server.llm_billed_chat import _chat_total_deadline_s

    if not isinstance(updated_at, datetime):
        return False
    updated = updated_at if updated_at.tzinfo is not None else updated_at.replace(tzinfo=UTC)
    return (datetime.now(UTC) - updated).total_seconds() > _chat_total_deadline_s() + 60.0


async def _attempt_hold_nos(
    wallet: JavaWalletClient, authorization: str, request_id: str
) -> tuple[bool, list[str]]:
    """Locate preauth holds of this attempt in the account's own wallet journal."""
    from modstore_server.infrastructure.http_clients import get_java_client

    found: set[str] = set()
    offset = 0
    for _ in range(50):
        try:
            response = await get_java_client().get(
                f"{wallet.gateway.target_base_url()}/api/wallet/transactions",
                params={"limit": 200, "offset": offset},
                headers={"Authorization": authorization},
                timeout=5.0,
            )
            payload = response.json() if response.status_code == 200 else None
        except (httpx.HTTPError, ValueError):
            return False, []
        if not isinstance(payload, dict) or not isinstance(payload.get("transactions"), list):
            return False, []
        rows = payload["transactions"]
        page_hits = 0
        for txn in rows:
            ref = txn.get("reference_no") if isinstance(txn, dict) else None
            if (
                isinstance(txn, dict)
                and txn.get("txn_type") == "ai_preauth"
                and isinstance(ref, str)
                and (ref == request_id or ref.startswith(request_id + "-"))
                and isinstance(txn.get("order_no"), str)
                and txn["order_no"]
            ):
                if txn["order_no"] not in found:
                    found.add(txn["order_no"])
                    page_hits += 1
        total = payload.get("total")
        offset += len(rows)
        if not rows or (isinstance(total, int) and offset >= total):
            return True, sorted(found)
        if found and page_hits == 0:
            return True, sorted(found)
    return False, []


async def _release_and_verify(
    wallet: JavaWalletClient, authorization: str, hold_no: str, request_id: str
) -> bool:
    hold = await wallet.read_hold(authorization, hold_no, request_id=request_id)
    if not isinstance(hold, dict) or hold.get("hold_no", hold_no) != hold_no:
        return False
    if hold.get("request_id") is not None and hold.get("request_id") != request_id:
        return False
    if hold.get("status") == "released":
        return True
    if hold.get("status") != "held":
        return False
    try:
        amount = Decimal(str(hold.get("amount") or "0"))
    except InvalidOperation:
        return False
    try:
        await wallet.release(
            authorization,
            WalletHold(hold_no=hold_no, amount=amount, enabled=True),
            "unsettled attempt recovery",
            request_id,
        )
    except (HTTPException, TimeoutError, httpx.HTTPError):
        pass  # Release responses can be lost; only the wallet readback is trusted.
    again = await wallet.read_hold(authorization, hold_no, request_id=request_id)
    return bool(
        isinstance(again, dict)
        and again.get("hold_no", hold_no) == hold_no
        and again.get("status") == "released"
    )


async def _recover_unbilled_attempt(
    db: Session, row: LlmClientRequest, authorization: str, *, request: Request | None
) -> None:
    """Close an unsettled attempt only after its wallet hold is verifiably released."""
    user_id, key = row.user_id, row.client_request_id
    attempts, updated_at, done_json = int(row.attempts or 1), row.updated_at, row.done_json
    saved = json.loads(done_json) if done_json else {}
    pending = saved.get("pending_hold") if isinstance(saved, dict) else None
    pending = pending if isinstance(pending, dict) else {}
    overdue = _overdue_unbilled(updated_at)
    if pending.get("pre_dispatch") is True and not overdue:
        ts = updated_at if isinstance(updated_at, datetime) else None
        if ts is not None and ts.tzinfo is None:
            ts = ts.replace(tzinfo=UTC)
        if ts is None or (datetime.now(UTC) - ts).total_seconds() < 30.0:
            return
    elif not overdue:
        return
    db.rollback()  # Release the read snapshot before external wallet HTTP calls.
    pat_user_id = getattr(request.state, "llm_pat_user_id", None) if request is not None else None
    is_pat = pat_user_id is not None
    if is_pat and pat_user_id != user_id:
        return
    request_id = ledger.attempt_request_id(user_id, key, attempts)
    wallet = JavaWalletClient(request=request) if is_pat else JavaWalletClient()
    enabled = pending.get("enabled", wallet.enabled)
    hold_no = pending.get("hold_no") if isinstance(pending.get("hold_no"), str) else ""
    released = False
    if not enabled:
        released = True
    else:
        hold_nos = [hold_no] if hold_no else []
        if not hold_nos and not is_pat and wallet.enabled and authorization:
            ok, hold_nos = await _attempt_hold_nos(wallet, authorization, request_id)
            if not ok:
                return
        if not hold_nos:
            released = not is_pat and (not wallet.enabled or bool(authorization))
        else:
            for candidate in hold_nos:
                if not await _release_and_verify(wallet, authorization, candidate, request_id):
                    return
            released = True
    if released:
        ledger.finish_released_attempt(
            db,
            user_id,
            key,
            attempts=attempts,
            expected_done=done_json,
            expected_updated_at=updated_at,
        )


async def recover_receipt(
    db: Session,
    user_id: int,
    client_request_id: str,
    authorization: str,
    *,
    operation: str | None = None,
    request: Request | None = None,
) -> dict[str, Any] | None:
    row = (
        db.query(LlmClientRequest)
        .filter_by(user_id=user_id, client_request_id=client_request_id, state="settling")
        .populate_existing()
        .one_or_none()
    )
    if row is None:
        return None
    saved = json.loads(row.done_json) if row.done_json else None
    receipt = saved.get("pending_settlement") if isinstance(saved, dict) else None
    if not isinstance(receipt, dict) or receipt.get("operation") not in {
        "chat",
        "image_generation",
        "responses",
    }:
        await _recover_unbilled_attempt(db, row, authorization, request=request)
        return None
    if operation is not None and receipt["operation"] != operation:
        return None
    pat_user_id = getattr(request.state, "llm_pat_user_id", None) if request is not None else None
    is_pat = pat_user_id is not None
    if is_pat and pat_user_id != user_id:
        return None
    # A persisted terminal BYOK receipt has no platform wallet to read back.
    # Recover the original receipt, never repeat the provider request.
    if (
        receipt["operation"] in {"chat", "responses"}
        and receipt.get("key_source") == "user_override"
    ):
        try:
            amount = Decimal(str(receipt.get("charge_amount")))
        except (InvalidOperation, ValueError, TypeError):
            return None
        if receipt.get("billed") is not False or not amount.is_finite() or amount != 0:
            return None
        if is_pat:
            JavaWalletClient(request=request).validate_pat(authorization)
        return complete_receipt(db, row, receipt)
    wallet = JavaWalletClient(request=request) if is_pat else JavaWalletClient()
    if is_pat:
        hold = await wallet.read_hold(
            authorization, receipt["hold_no"], request_id=receipt["request_id"]
        )
    else:
        hold = await wallet.read_hold(authorization, receipt["hold_no"])
    rejected = receipt["operation"] == "responses" and bool(receipt.get("rejection"))
    if hold is None or any(
        hold.get(field) != receipt.get(field)
        for field in ("hold_no", "request_id", "provider", "model")
    ):
        return None
    if rejected:
        if hold.get("status") == "held":
            releasing = (
                JavaWalletClient(request=request)
                if is_pat
                else JavaWalletClient(verify_receipt=True)
            )
            try:
                await releasing.release(
                    authorization,
                    WalletHold(
                        hold_no=receipt["hold_no"],
                        amount=Decimal(str(hold.get("amount") or 0)),
                        enabled=True,
                    ),
                    str((receipt.get("rejection") or {}).get("code") or "rejected"),
                    receipt["request_id"],
                )
            except (HTTPException, TimeoutError, httpx.HTTPError):
                return None
            hold = await wallet.read_hold(
                authorization,
                receipt["hold_no"],
                **({"request_id": receipt["request_id"]} if is_pat else {}),
            )
        if not isinstance(hold, dict) or hold.get("status") != "released":
            return None
        return complete_receipt(db, row, receipt)
    if hold.get("status") != "settled":
        return None
    try:
        settled = Decimal(str(hold.get("settled_amount")))
        if not settled.is_finite() or settled != Decimal(str(receipt["charge_amount"])):
            return None
    except InvalidOperation:
        return None
    return complete_receipt(db, row, receipt)


def response_receipt(db: Session, user_id: int, key: str) -> dict[str, Any] | None:
    """Read only this account's durable Responses terminal; never dispatch a model."""
    row = (
        db.query(LlmClientRequest)
        .filter_by(user_id=user_id, client_request_id=key, state="completed")
        .one_or_none()
    )
    if row is None:
        return None
    saved = json.loads(row.done_json or "{}")
    if saved.get("operation") != "responses" or saved.get("client_request_id") != key:
        return None
    if isinstance(rejection := saved.get("rejection"), dict):
        return {
            "rejection": {
                **rejection,
                **{
                    field: saved[field]
                    for field in ("provider", "model", "key_source", "config_revision")
                },
            }
        }
    response = (saved.get("wire") or {}).get("response")
    if not isinstance(response, dict) or response.get("status") not in {
        "completed",
        "failed",
        "incomplete",
    }:
        return None
    return {"response": response, "headers": saved.get("headers") or {}}


def response_request_state(db: Session, user_id: int, key: str, state: str) -> dict[str, Any]:
    terminal = response_receipt(db, user_id, key) if state == "completed" else None
    result = {"client_request_id": key, "state": state, **(terminal or {})}
    if state == "failed":
        row = (
            db.query(LlmClientRequest)
            .filter_by(user_id=user_id, client_request_id=key)
            .populate_existing()
            .one_or_none()
        )
        # A projected timeout or a lost terminal is not proof that execution had
        # no effect. Only the original nonexecuting state can release setup.
        # Absence is not a cancellation fence: the original POST may still be
        # in transit and acquire its first claim after this read.
        if row is not None and row.state == "failed" and not row.done_json:
            result["retry_safe"] = True
    return result
