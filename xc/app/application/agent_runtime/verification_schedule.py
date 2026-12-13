"""Validate the saved review schedule before selecting or resuming a checkpoint."""

import sys
from typing import Any

from sqlalchemy import JSON, Float, and_, case, cast, false, func, or_
from sqlalchemy.sql.elements import ColumnElement

from app.application.agent_runtime.verification_budget import JOB_KEY


def valid_recovery_time(value: Any) -> bool:
    # math.isfinite converts integers to float and can overflow on stored JSON.
    return type(value) in (int, float) and 0 <= value <= sys.float_info.max


def valid_schedule(job: Any) -> bool:
    if not isinstance(job, dict):
        return False
    attempts = job.get("attempts")
    due = job.get("next_attempt_at")
    return type(attempts) is int and 1 <= attempts <= 3 and valid_recovery_time(due)


def due_checkpoint(column: Any, dialect: str, now: float) -> ColumnElement[bool]:
    from app.application.agent_runtime.goal_admission import INVENTORY_KEY

    payload: ColumnElement[Any]
    due: ColumnElement[Any]
    if dialect == "sqlite":
        payload = case((func.json_valid(column) == 1, column), else_="{}")
        path = f"$.metadata.{JOB_KEY}"
        state = func.json_extract(payload, f"{path}.state")
        due = func.json_extract(payload, f"{path}.next_attempt_at")
        valid = and_(
            func.json_type(payload, f"{path}.next_attempt_at").in_(("integer", "real")),
            func.json_type(payload, f"{path}.attempts") == "integer",
            func.json_extract(payload, f"{path}.attempts").between(1, 3),
        )
        missing = func.json_type(payload, path).is_(None)
        inventory = func.json_extract(payload, f"$.metadata.{INVENTORY_KEY}.state")
    elif dialect == "postgresql":
        payload = cast(case((func.pg_input_is_valid(column, "jsonb"), column), else_="{}"), JSON)
        job = func.json_extract_path(payload, "metadata", JOB_KEY)
        state = func.json_extract_path_text(job, "state")
        raw = func.json_extract_path_text(job, "next_attempt_at")
        # SQL can reorder WHERE terms. Guard the cast itself, including overflow.
        due = case((func.pg_input_is_valid(raw, "double precision"), cast(raw, Float)))
        valid = and_(
            func.json_typeof(func.json_extract_path(job, "next_attempt_at")) == "number",
            func.json_typeof(func.json_extract_path(job, "attempts")) == "number",
            func.json_extract_path_text(job, "attempts").in_(("1", "2", "3")),
        )
        missing = job.is_(None)
        inventory = func.json_extract_path_text(payload, "metadata", INVENTORY_KEY, "state")
    else:
        return false()
    # A later review supersedes its frozen inventory even during backoff.
    return or_(
        and_(state.in_(("pending", "running", "needs_work")), valid, due.between(0, now)),
        and_(missing, inventory.in_(("running", "frozen"))),
    )


def readable_review_receipts(metadata: Any) -> bool:
    """Never treat a damaged call map as an empty history on recovery."""
    if not isinstance(metadata, dict):
        return False
    if not isinstance(metadata.get("close_reason", ""), str):
        return False
    calls = metadata.get("calls", {})
    requests = metadata.get("model_requests", {})
    if not isinstance(calls, dict) or not isinstance(requests, dict):
        return False
    for key, call in calls.items():
        if not key or not isinstance(call, dict):
            return False
        child = call.get("child_task_id")
        if not isinstance(child, str) or not child.strip():
            return False
        if not isinstance(call.get("created_at", ""), str):
            return False
    return all(
        key and isinstance(row, dict) and row.get("state") in ("completed", "failed", "cancelled")
        for key, row in requests.items()
    )


def readable_review_source(run: Any) -> bool:
    """Check the original request index and result before refreshing any receipts."""
    if not isinstance(run.metadata.get("runtime_requests", {}), dict):
        return False
    if not isinstance(run.final_output, dict):
        return False
    result = run.final_output.get("xiaox_result", {})
    if not isinstance(result, dict):
        return False
    receipts = result.get("business_receipts", [])
    if not isinstance(receipts, list) or not all(isinstance(row, dict) for row in receipts):
        return False
    if not isinstance(run.metadata.get("_xiaox_queued_request", {}), dict):
        return False
    if "pending_model_checkpoint" in result:
        checkpoint = result["pending_model_checkpoint"]
        if not isinstance(checkpoint, str) or not checkpoint.strip():
            return False
    return readable_review_receipts(run.metadata.get("xiaox_runtime"))
