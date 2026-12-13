"""Bound writer acquisition in the dispatcher's reply sweep."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from time import monotonic
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from app.application.agent_orchestrator.run_models import AgentRun


@dataclass
class ReplySweep:
    # SQLite serializes independent conversations. Let short-lived writers
    # finish, but do not spend a full writer timeout on every turn in the page.
    sqlite_wait_seconds: float = 1.0


def begin_reply_write(db: Session, *, sweep: ReplySweep | None) -> None:
    from app.domain.shared_services.conversation_service import begin_conversation_write

    if sweep is None:
        begin_conversation_write(db)
        return
    connection = db.connection()
    if connection.dialect.name == "postgresql":
        # Also bound subsequent session, message and delivery receipt row locks.
        connection.exec_driver_sql(
            "SELECT set_config('lock_timeout', '50ms', true) FROM pg_settings "
            "WHERE name = 'lock_timeout' AND (setting::int = 0 OR setting::int > 50)"
        )
    elif connection.dialect.name == "sqlite":
        # BEGIN IMMEDIATE reserves the writer. Never leak a short wait into the pool.
        timeout = int(connection.exec_driver_sql("PRAGMA busy_timeout").scalar_one())
        budget = min(timeout, 500, max(0, int(sweep.sqlite_wait_seconds * 1000)))
        if budget != timeout:
            connection.exec_driver_sql(f"PRAGMA busy_timeout={budget}")
        started = monotonic()
        try:
            begin_conversation_write(db)
        finally:
            sweep.sqlite_wait_seconds -= monotonic() - started
            if budget != timeout:
                connection.exec_driver_sql(f"PRAGMA busy_timeout={timeout}")
        return
    begin_conversation_write(db)


@contextmanager
def queued_chat_source_guard(
    db: Session, run: AgentRun, *, sweep: ReplySweep | None
) -> Iterator[bool]:
    """Hold the original SQL source fence through the conversation commit."""
    from app.application.agent_orchestrator.run_repository import get_agent_run_repository
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.db.models.agent import AgentRunRecord

    repository = get_agent_run_repository()
    if not isinstance(repository, SQLAlchemyAgentRunRepository):
        yield False
        return
    with repository.transaction(read_only=True) as host_db:
        host, target = host_db.get_bind().engine, db.get_bind().engine
        shared = host is target or (
            host.url.database not in (None, "", ":memory:") and host.url == target.url
        )
        source = db if shared else host_db
        # Business writers acquire Host before Mod. Keep the same order here;
        # SQLite reserves the whole database, not merely the selected run row.
        begin_reply_write(source, sweep=sweep)
        row = source.query(AgentRunRecord).filter_by(run_id=run.run_id).with_for_update().first()
        current = repository._record_to_run(row) if row is not None else None
        matches = current is not None and current.to_dict() == run.to_dict()
        if matches and not shared:
            begin_reply_write(db, sweep=sweep)
        yield matches
