"""Select due verification checkpoints using the stored task schedule."""

from typing import Any

from sqlalchemy import JSON, Float, and_, case, cast, false, func, or_
from sqlalchemy.sql.elements import ColumnElement

from app.application.agent_runtime.verification_budget import JOB_KEY, validate_runtime_time_totals
from app.domain.task_lifecycle.verification_schedule import malformed_goal_checkpoint


def readable_clock(runtime: dict[str, Any]) -> bool:
    try:
        validate_runtime_time_totals(runtime)
    except (TypeError, KeyError, ValueError, OverflowError):
        # Invalid intervals must not reach receipt refresh or the queue transaction.
        return False
    return True


def invalid_startup_checkpoint(metadata: Any, *keys: str) -> bool:
    if malformed_goal_checkpoint(metadata, *keys):
        return True
    return any(metadata.get(key) for key in keys) and not readable_clock(
        metadata.get("xiaox_runtime", {})
    )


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
