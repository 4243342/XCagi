"""Bind coherent state reads and worker writes to the same durable task storage."""

from __future__ import annotations

import copy
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.application.agent_orchestrator.run_repository import AgentRunRepository
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.agent_orchestrator.task_execution_models import TaskExecutionRepository


class WorkerLeaseLost(RuntimeError):
    pass


class TaskStorageMismatch(ValueError):
    """Run facts and execution claims cannot be read from different stores."""


def assert_shared_task_storage(run_repository: object, execution_repository: object) -> object:
    """Check the current HOST bind; explicit memory adapters remain testable together."""
    from app.application.agent_orchestrator.run_repository import InMemoryAgentRunRepository
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.agent_orchestrator.task_execution_repository import (
        InMemoryTaskExecutionRepository,
    )
    from app.application.agent_orchestrator.task_execution_sql_repository import (
        SQLAlchemyTaskExecutionRepository,
    )

    if isinstance(run_repository, ClaimedRunRepository):
        run_repository = run_repository._repository
    if isinstance(run_repository, InMemoryAgentRunRepository) and isinstance(
        execution_repository, InMemoryTaskExecutionRepository
    ):
        return None
    if not isinstance(run_repository, SQLAlchemyAgentRunRepository) or not isinstance(
        execution_repository, SQLAlchemyTaskExecutionRepository
    ):
        raise TaskStorageMismatch("task run and execution queue require matching SQL storage")
    with (
        run_repository.transaction(read_only=True) as runs,
        execution_repository.transaction(read_only=True) as executions,
    ):
        bind = runs.get_bind()
        if bind is not executions.get_bind():
            raise TaskStorageMismatch("task run and execution queue must share the HOST database")
        return bind


def execution_queue_for_runs(runs, *, execution_queue=None):
    """Use the original run database or its explicitly paired memory queue."""
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.agent_orchestrator.task_execution_repository import (
        InMemoryTaskExecutionRepository,
        local_queue_for_runs,
    )
    from app.application.agent_orchestrator.task_execution_sql_repository import (
        SQLAlchemyTaskExecutionRepository,
    )

    if isinstance(runs, ClaimedRunRepository):
        runs = runs._repository
    if execution_queue is not None:
        assert_shared_task_storage(runs, execution_queue)
        if isinstance(execution_queue, InMemoryTaskExecutionRepository) and (
            execution_queue._run_repository is not None
            and execution_queue._run_repository is not runs
        ):
            raise TaskStorageMismatch("execution queue belongs to another in-memory run store")
        return execution_queue
    if isinstance(runs, SQLAlchemyAgentRunRepository):
        return SQLAlchemyTaskExecutionRepository(
            session_factory=runs._session_factory, auto_create=runs.allows_schema_setup
        )
    return local_queue_for_runs(runs)


@contextmanager
def task_state_snapshot(
    runs: AgentRunRepository,
    queue: TaskExecutionRepository,
    *,
    expected_storage: object | None = None,
) -> Iterator[tuple[AgentRunRepository, TaskExecutionRepository]]:
    """Keep public projections on one committed view, without another state store.

    PostgreSQL READ COMMITTED otherwise changes snapshots between statements;
    sqlite3's legacy transaction mode does not begin a transaction for SELECT.
    The short-lived readers join the owning transaction and never commit it.
    Callers must finish mutations (including receipt reconciliation) beforehand.
    """
    from sqlalchemy.engine import Connection, Engine
    from sqlalchemy.orm import Session, sessionmaker

    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.agent_orchestrator.task_execution_sql_repository import (
        SQLAlchemyTaskExecutionRepository,
    )

    bind = assert_shared_task_storage(runs, queue)
    if not isinstance(runs, SQLAlchemyAgentRunRepository):
        yield runs, queue
        return
    if not isinstance(queue, SQLAlchemyTaskExecutionRepository):
        raise TaskStorageMismatch("任务和队列必须使用同一数据库")
    if not isinstance(bind, (Engine, Connection)):
        raise TaskStorageMismatch("任务状态需要 SQL 数据库绑定")
    if expected_storage is not None and bind is not expected_storage:
        raise TaskStorageMismatch("任务状态数据库已切换，不能复用旧缓存键")
    # Freeze the validated bind. Later session-factory switches cannot change
    # either this snapshot or the database identity used by its cache entry.
    with bind.connect() if isinstance(bind, Engine) else nullcontext(bind) as connection:
        if connection.in_transaction():
            raise TaskStorageMismatch("任务状态快照必须拥有独立的只读事务")
        dialect = connection.dialect.name
        restore_writes = False
        try:
            with connection.begin() as transaction:
                if dialect == "sqlite":
                    # sqlite3 legacy mode otherwise leaves SELECTs outside the
                    # logical SQLAlchemy transaction, even on the same connection.
                    driver = connection.connection.driver_connection
                    if driver is None:
                        raise TaskStorageMismatch("SQL 状态快照连接已关闭")
                    if not driver.in_transaction:
                        connection.exec_driver_sql("BEGIN")
                    restore_writes = not connection.exec_driver_sql(
                        "PRAGMA query_only"
                    ).scalar_one()
                    connection.exec_driver_sql("PRAGMA query_only = ON")
                elif dialect == "postgresql":
                    connection.exec_driver_sql(
                        "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"
                    )
                else:
                    raise TaskStorageMismatch("任务状态快照需要 SQLite 或 PostgreSQL")
                factory = sessionmaker(bind=connection, join_transaction_mode="rollback_only")

                def reader_session() -> Session:
                    if not transaction.is_active:
                        raise TaskStorageMismatch("SQL 状态快照已失效")
                    return factory()

                yield (
                    SQLAlchemyAgentRunRepository(session_factory=reader_session, auto_create=False),
                    SQLAlchemyTaskExecutionRepository(
                        session_factory=reader_session, auto_create=False
                    ),
                )
                # Some public projections deliberately catch optional child-read
                # errors. They must not publish a mixture after that read rolled
                # back the shared snapshot.
                if not transaction.is_active:
                    raise TaskStorageMismatch("SQL 状态快照已失效")
        finally:
            if restore_writes and not connection.invalidated:
                connection.exec_driver_sql("PRAGMA query_only = OFF")
                connection.rollback()


def lock_execution_claim(db, *, run_id, owner_id, execution_count, execution=None):
    """Hold the queue row's conditional write lock until the caller commits."""
    from app.application.agent_orchestrator.run_models import utc_now_iso
    from app.db.models.agent import AgentTaskExecutionRecord

    claim = db.query(AgentTaskExecutionRecord).filter(
        AgentTaskExecutionRecord.run_id == run_id,
        AgentTaskExecutionRecord.state.in_(("running", "claimed")),
        AgentTaskExecutionRecord.lease_owner == owner_id,
        AgentTaskExecutionRecord.execution_count == execution_count,
        AgentTaskExecutionRecord.lease_expires_at > utc_now_iso(),
    )
    if execution is not None:
        claim = claim.filter_by(
            task_id=execution.task_id, user_id=execution.user_id, tenant_id=execution.tenant_id
        )
    owned = claim.update({AgentTaskExecutionRecord.lease_owner: owner_id}, synchronize_session=False)
    # The UPDATE can wait past the deadline bound in its predicate. Read the
    # locked row's actual deadline (including a renewal) before checking time again.
    deadline = (
        claim.with_entities(AgentTaskExecutionRecord.lease_expires_at).scalar()
        if owned == 1
        else None
    )
    if not deadline or deadline <= utc_now_iso():
        raise WorkerLeaseLost("worker lease expired or replaced before business write")


def locked_queue_activities(db, queued, calls):
    """Lock all timed children by ID, then the queued run, on the claim transaction."""
    from app.application.agent_orchestrator.run_record_mapping import _record_to_run
    from app.db.models.agent import AgentRunRecord as Row
    from app.domain.task_lifecycle.queue_time_records import queue_activity

    query = db.query(Row)
    order = Row.run_id.collate("C") if db.get_bind().dialect.name == "postgresql" else Row.run_id
    children = sorted({c["child_run_id"] for c in calls if c.get("child_run_id")} - {queued.run_id})
    for offset in range(0, len(children), 200):
        previews = {}
        for row in query.filter(Row.run_id.in_(children[offset : offset + 200])).order_by(order):
            child = _record_to_run(row)
            if queue_activity(child):
                previews[row.run_id] = (row.payload_json, child)
        if not previews:
            continue
        locked = query.filter(Row.run_id.in_(previews)).order_by(order).with_for_update()
        for row in locked.populate_existing():
            payload, child = previews[row.run_id]
            if payload != row.payload_json:
                child = _record_to_run(row)
            if activity := queue_activity(child):
                yield child, activity
    if queue_activity(queued):
        row = query.filter_by(run_id=queued.run_id).with_for_update().populate_existing().one_or_none()
        current = _record_to_run(row) if row is not None else None
        if activity := queue_activity(current):
            yield current, activity


class ClaimedRunRepository:
    def __init__(self, repository: SQLAlchemyAgentRunRepository, execution, owner_id):
        self._repository = repository
        self._execution = copy.deepcopy(execution)
        self._owner_id = owner_id

    @contextmanager
    def _claim_transaction(self, run):
        from app.application.agent_orchestrator.task_execution_models import same_execution_run

        if run.run_id != self._execution.run_id:
            raise WorkerLeaseLost("worker attempted to save another run")
        if not same_execution_run(run, self._execution):
            raise WorkerLeaseLost("worker attempted to change the claimed task identity")
        with self._repository.transaction() as db:
            lock_execution_claim(
                db,
                run_id=run.run_id,
                execution=self._execution,
                owner_id=self._owner_id,
                execution_count=self._execution.execution_count,
            )
            yield db

    def save(self, run):
        with self._claim_transaction(run) as db:
            self._repository.save_in_session(db, run)
        return copy.deepcopy(run)

    def save_if_unchanged(self, run, previous, *, require_uncontrolled=False) -> bool:
        if previous.run_id != run.run_id:
            return False
        with self._claim_transaction(run) as db:
            if require_uncontrolled:
                return self._repository.save_if_unchanged_in_session(
                    db, run, previous, require_uncontrolled=True
                )
            return self._repository.save_if_unchanged_in_session(db, run, previous)

    def __getattr__(self, name):
        return getattr(self._repository, name)
