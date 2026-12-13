"""Shared SQL predicates for queue scans and the final claim update."""

from typing import Any

from sqlalchemy import and_, func
from sqlalchemy.orm import Session


def claimable_fields(db: Session) -> Any:
    from app.db.models.agent import AgentTaskExecutionRecord as Row

    # PostgreSQL INTEGER must have room for the next claim. SQLite can also
    # contain text or fractional values despite an INTEGER column declaration.
    checks = [
        func.coalesce(Row.finished_at, "") == "",
        Row.execution_count.between(0, 2**31 - 2),
        Row.recovery_count.between(0, 2**31 - 2),
    ]
    if db.get_bind().dialect.name == "sqlite":
        checks.extend(
            func.typeof(column) == "integer"
            for column in (Row.priority, Row.execution_count, Row.recovery_count)
        )
    return and_(*checks)


def unleased_queue_row() -> Any:
    from app.db.models.agent import AgentTaskExecutionRecord as Row

    return and_(
        Row.state == "queued",
        func.coalesce(Row.lease_owner, "") == "",
        func.coalesce(Row.lease_expires_at, "") == "",
        func.coalesce(Row.heartbeat_at, "") == "",
    )
