"""Retry, approval, crash and idempotency decisions shared by task writers."""

from __future__ import annotations

import json
import random
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.domain.task_lifecycle.machine import (
    DEFAULT_MAX_ATTEMPTS,
    retry_delay_seconds,
)

RETRYABLE_CODES = frozenset({"timeout", "upstream_unavailable", "rate_limited"})


class TaskLifecycleError(ValueError):
    """A writer asked for a retry, approval or idempotency outcome the machine refuses."""


def jittered_delay(retry_number: int, *, jitter_ratio: float, rng: random.Random) -> float:
    """Delay(n) = min(1 * 2^(n-1), 30), then symmetric jitter."""
    base = retry_delay_seconds(retry_number)
    ratio = max(0.0, float(jitter_ratio))
    if ratio == 0:
        return base
    return max(0.0, base + rng.uniform(-base * ratio, base * ratio))


def failure_retries(
    attempts: int, error_code: str, *, max_attempts: int = DEFAULT_MAX_ATTEMPTS
) -> bool:
    return error_code in RETRYABLE_CODES and int(attempts) < int(max_attempts)


def settle_target(
    state: str, error_code: str, attempts: int, *, open_effects: bool
) -> tuple[str, str]:
    """Apply retry, open-effect and timeout rules to one failure write.

    Only ``timeout``, ``upstream_unavailable`` and ``rate_limited`` requeue.
    An open effect is never replayed. A timeout that will not be retried is
    stored as ``timed_out``.
    """
    from app.domain.task_lifecycle.adapters import canonical_execution_state

    target = canonical_execution_state(state)
    code = str(error_code or "")
    # An unconfirmed external effect is not cancelled by a local timeout,
    # pause or rejection. Only a verified success may close its receipt.
    if target == "unknown" or (open_effects and target != "succeeded"):
        return "unknown", "needs_verification"
    if target == "failed" and failure_retries(attempts, code):
        return "queued", code
    if target == "failed" and code == "timeout":
        return "timed_out", code
    return target, code


def empty_body() -> dict[str, Any]:
    return {
        "effects": [],
        "approver": "",
        "approval_requested_at": "",
        "history": [],
        "available_at": "",
    }


def remember(
    body: dict[str, Any], *, at: str, source: str, target: str, code: str, actor: str
) -> None:
    history = body.setdefault("history", [])
    history.append(
        {
            "at": at,
            "from": source,
            "to": target,
            "code": code,
            "actor": actor,
        }
    )


def approval_actor_allowed(body: dict[str, Any], actor: str) -> bool:
    approver = str(body.get("approver") or "")
    if not str(actor or "").strip():
        return False
    return not approver or approver == actor


class MemoryBook:
    """In-process lifecycle log for the in-memory queue."""

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str, str], dict[str, Any]] = {}
        self.idem: dict[tuple[str, str, str], tuple[str, str]] = {}

    def get(self, module: str, tenant: str, task_id: str) -> dict[str, Any]:
        return self.rows.setdefault((module, tenant, task_id), empty_body())

    def put(self, module: str, tenant: str, task_id: str, body: dict[str, Any]) -> None:
        self.rows[(module, tenant, task_id)] = body

    def claim_key(self, module: str, tenant: str, key: str, fingerprint: str, task_id: str) -> str:
        slot = (module, tenant, key)
        current = self.idem.get(slot)
        if current is None:
            self.idem[slot] = (fingerprint, task_id)
            return ""
        if current[0] != fingerprint:
            raise TaskLifecycleError("幂等键与已有任务内容冲突")
        return current[1]


def _unique_receipt_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate lifecycle receipt field")
    return fields


class SessionBook:
    """Lifecycle log stored in the same database as the task row."""

    def __init__(self, db: Session) -> None:
        self._db = db

    def get(
        self, module: str, tenant: str, task_id: str, *, strict: bool = False
    ) -> dict[str, Any]:
        row = self._db.execute(
            text(
                "SELECT body_json FROM task_lifecycle_records "
                "WHERE module=:m AND tenant_id=:t AND task_id=:id"
            ),
            {"m": module, "t": tenant, "id": task_id},
        ).first()
        return self.decode_body(row[0] if row is not None else None, strict=strict)

    @staticmethod
    def decode_body(payload: str | None, *, strict: bool = False) -> dict[str, Any]:
        if payload is None:
            return empty_body()
        try:
            if strict:
                # An ambiguous effects list must never authorize a replay. Check
                # that the entire receipt can also survive the next UTF-8 write.
                loaded = json.loads(payload, object_pairs_hook=_unique_receipt_fields)
                json.dumps(loaded, ensure_ascii=False, allow_nan=False).encode("utf-8")
            else:
                loaded = json.loads(payload)
        except (ValueError, RecursionError) as exc:
            if strict:
                raise TaskLifecycleError("审批原始回执无效，需核对原始记录") from exc
            raise
        if strict and (
            not isinstance(loaded, dict) or not isinstance(loaded.get("history", []), list)
        ):
            raise TaskLifecycleError("审批原始回执无效，需核对原始记录")
        if strict:
            effects = loaded.get("effects", [])
            if not isinstance(effects, list) or any(
                not isinstance(effect, str) or not effect.strip() for effect in effects
            ):
                raise TaskLifecycleError("原执行回执格式异常，需核对原始记录")
        return loaded if isinstance(loaded, dict) else empty_body()

    def put(self, module: str, tenant: str, task_id: str, body: dict[str, Any]) -> None:
        payload = json.dumps(body, ensure_ascii=False, sort_keys=True)
        self._db.execute(
            text(
                "INSERT INTO task_lifecycle_records(module, tenant_id, task_id, body_json) "
                "VALUES (:m, :t, :id, :body) "
                "ON CONFLICT(module, tenant_id, task_id) DO UPDATE SET body_json=:body"
            ),
            {"m": module, "t": tenant, "id": task_id, "body": payload},
        )

    def claim_key(self, module: str, tenant: str, key: str, fingerprint: str, task_id: str) -> str:
        # The unique key arbitrates concurrent processes. Keep this insert in
        # the caller's task transaction so losing admissions read a committed
        # original task, and a rolled-back admission does not consume the key.
        inserted = self._db.execute(
            text(
                "INSERT INTO task_lifecycle_idempotency"
                "(module, tenant_id, idem_key, fingerprint, task_id) "
                "VALUES (:m, :t, :k, :f, :id) "
                "ON CONFLICT(module, tenant_id, idem_key) DO NOTHING RETURNING task_id"
            ),
            {"m": module, "t": tenant, "k": key, "f": fingerprint, "id": task_id},
        ).first()
        if inserted is not None:
            return ""
        row = self._db.execute(
            text(
                "SELECT fingerprint, task_id FROM task_lifecycle_idempotency "
                "WHERE module=:m AND tenant_id=:t AND idem_key=:k"
            ),
            {"m": module, "t": tenant, "k": key},
        ).one()
        if str(row[0]) != fingerprint:
            raise TaskLifecycleError("幂等键与已有任务内容冲突")
        return str(row[1])
