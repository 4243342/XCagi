"""SQLAlchemy implementation of the durable Agent task execution queue."""

from __future__ import annotations

import random
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from time import monotonic
from typing import TYPE_CHECKING, Any, cast

from sqlalchemy import and_, or_
from sqlalchemy.orm import Session

from app.application.agent_orchestrator.queue_claim_filters import (
    claimable_fields,
    intact_approval,
    unleased_queue_row,
)
from app.application.agent_orchestrator.run_models import AgentRun, utc_now_iso
from app.application.agent_orchestrator.task_context import task_id_of_run
from app.application.agent_orchestrator.task_execution_models import (
    AgentTaskExecution,
    _approval_timeout_run,
    _deadline,
    approval_deadline_elapsed,
    approval_request_time,
    cancellation_preserves_unknown,
    require_execution_identity,
    same_execution_run,
)
from app.application.agent_orchestrator.task_models import tenant_id_of_run
from app.domain.task_lifecycle.adapters import (
    APPROVAL_STATES,
    LEASED_STATES,
    WAITING_STATES,
    canonical_execution_state,
)
from app.domain.task_lifecycle.machine import TERMINAL
from app.utils.operational_errors import RECOVERABLE_ERRORS

if TYPE_CHECKING:
    from app.db.models.agent import AgentRunRecord, AgentTaskExecutionRecord


_CLAIM_WINDOW = 8
_BUSY_SCAN_SECONDS = 0.25


def _available_claims(db: Session, query: Any) -> Iterator[tuple[AgentTaskExecutionRecord, Any]]:
    """Count readable candidates only. Bound extra work on a contended poll."""
    from app.db.models.agent import AgentTaskExecutionRecord
    from app.db.models.task_lifecycle import TaskLifecycleRecord

    rows = query.with_for_update(of=AgentTaskExecutionRecord, skip_locked=True).yield_per(1)
    deadline = monotonic() + _BUSY_SCAN_SECONDS
    readable = 0
    for scanned, (candidate, payload) in enumerate(rows, start=1):
        if payload is not None:
            # PostgreSQL cannot lock the nullable side of the outer join.
            history = (
                db.query(TaskLifecycleRecord.body_json)
                .filter_by(
                    module="agent",
                    tenant_id=str(candidate.tenant_id or ""),
                    task_id=candidate.run_id,
                )
                .with_for_update(skip_locked=True)
                .one_or_none()
            )
            if history is None:
                if scanned >= _CLAIM_WINDOW and monotonic() >= deadline:
                    return
                continue
            payload = history[0]
        yield candidate, payload
        readable += 1
        if readable == _CLAIM_WINDOW or (scanned >= _CLAIM_WINDOW and monotonic() >= deadline):
            return


def _lock_first_queue_insertion(db: Session, run_id: str) -> None:
    """PostgreSQL cannot lock an absent queue row; lock its durable parent instead."""
    from sqlalchemy import inspect

    from app.db.models.agent import AgentRunRecord

    if db.get_bind().dialect.name == "postgresql" and inspect(db.connection()).has_table(
        AgentRunRecord.__tablename__
    ):
        # A standalone queue can precede run storage. An observer can only
        # exist after the associated run is committed and visible.
        db.query(AgentRunRecord.run_id).filter_by(run_id=run_id).with_for_update().first()


def fence_unleased_observation(db: Session, run_id: str) -> bool:
    """Hold the unleased queue row until the original observation CAS commits."""
    from sqlalchemy import func

    from app.db.models.agent import AgentTaskExecutionRecord as Record

    query = db.query(Record).filter_by(run_id=run_id)
    if query.filter(
        func.coalesce(Record.lease_owner, "") == "",
        func.coalesce(Record.lease_expires_at, "") == "",
    ).update({Record.updated_at: Record.updated_at}, synchronize_session=False):
        return True
    if query.first() is not None:
        return False
    # SQLite's preceding UPDATE already owns the writer lock, even on a
    # miss. On PostgreSQL first enqueue and historical no-queue observations
    # share the parent lock. Yield if enqueue won while we were waiting.
    _lock_first_queue_insertion(db, run_id)
    return query.first() is None


def _begin_queue_write(db: Session) -> None:
    connection = db.connection()
    if connection.dialect.name == "sqlite" and not getattr(
        connection.connection.driver_connection, "in_transaction", False
    ):
        # A savepoint may never be the outer transaction of an approval write.
        connection.exec_driver_sql("BEGIN IMMEDIATE")


def _begin_poll_write(db: Session) -> None:
    """Keep a polling writer from spending other workers' leases in SQLite."""
    connection = db.connection()
    if connection.dialect.name != "sqlite":
        return
    budget = int(connection.exec_driver_sql("PRAGMA busy_timeout").scalar_one())
    try:
        if budget > 50:
            connection.exec_driver_sql("PRAGMA busy_timeout=50")
        _begin_queue_write(db)
    finally:
        if budget > 50:
            connection.exec_driver_sql(f"PRAGMA busy_timeout={budget}")


def _elapsed_approval_rows(
    db: Session, current: str, timeout_seconds: float
) -> list[AgentTaskExecutionRecord]:
    from app.db.models.agent import AgentTaskExecutionRecord as Queue
    from app.db.models.task_lifecycle import TaskLifecycleRecord as Lifecycle
    from app.domain.task_lifecycle.control import SessionBook, TaskLifecycleError

    # Read each original request time with its queue identity in one snapshot.
    # Missing legacy rows still use updated_at, invalid times remain pending.
    waiting = (
        db.query(Queue.run_id, Queue.updated_at, Lifecycle.body_json)
        .outerjoin(
            Lifecycle,
            and_(
                Lifecycle.module == "agent",
                Lifecycle.tenant_id == Queue.tenant_id,
                Lifecycle.task_id == Queue.run_id,
            ),
        )
        .filter(intact_approval(db))
    )
    due_ids = []
    for run_id, updated_at, payload in waiting.yield_per(256):
        try:
            body = SessionBook.decode_body(payload, strict=True)
        except TaskLifecycleError:
            # Keep corrupt receipts pending without blocking unrelated work.
            continue
        if approval_deadline_elapsed(
            approval_request_time(body, updated_at), current, timeout_seconds, expiry_scan=True
        ):
            due_ids.append(run_id)
    # Only due rows need full queue objects. Re-read their current state here
    # and their original clock again under the normal settlement transaction.
    rows = []
    for start in range(0, len(due_ids), 256):
        rows.extend(
            db.query(Queue)
            .filter(
                Queue.run_id.in_(due_ids[start : start + 256]),
                intact_approval(db),
            )
            .all()
        )
    return rows


def _try_lock_expiry_rows(
    db: Session, record: AgentTaskExecutionRecord, *, has_runs: bool
) -> tuple[bool, AgentRunRecord | None]:
    """A background sweep may defer one busy approval, never a direct decision."""
    from sqlalchemy.exc import OperationalError

    from app.db.models.agent import AgentRunRecord, AgentTaskExecutionRecord
    from app.db.models.task_lifecycle import TaskLifecycleRecord

    try:
        # A failed NOWAIT must release locks already taken for this approval
        # without rolling back other expiries in the claim transaction.
        with db.begin_nested():
            saved = None
            if has_runs:
                saved = (
                    db.query(AgentRunRecord)
                    .filter_by(run_id=record.run_id)
                    .with_for_update(nowait=True)
                    .one_or_none()
                )
            db.query(AgentTaskExecutionRecord.run_id).filter_by(
                run_id=record.run_id
            ).with_for_update(nowait=True).one_or_none()
            db.query(TaskLifecycleRecord.task_id).filter_by(
                module="agent", tenant_id=str(record.tenant_id or ""), task_id=record.run_id
            ).with_for_update(nowait=True).one_or_none()
    except OperationalError as exc:
        state = getattr(exc.orig, "sqlstate", None) or getattr(exc.orig, "pgcode", None)
        if exc.connection_invalidated or state != "55P03":
            raise
        return False, None
    return True, saved


def _readable_approval_run(parent: AgentRun | None, record: AgentTaskExecutionRecord) -> bool:
    if parent is None or not same_execution_run(parent, record):
        return False
    for key in ("task_context", "runtime_context"):
        context = parent.metadata.get(key)
        if context is not None and not isinstance(context, dict):
            return False
    decision = parent.metadata.get("approval_decision")
    return decision is None or (
        isinstance(decision, dict) and isinstance(decision.get("decision"), str)
    )


def expire_sql_approvals(
    db: Session,
    book: Any,
    current: str,
    *,
    timeout_seconds: float,
    candidate: AgentTaskExecutionRecord | None = None,
) -> bool:
    """Settle elapsed approvals, or fence a late decision if a concurrent write wins."""
    from sqlalchemy import inspect

    from app.application.agent_orchestrator.run_record_mapping import _record_to_run
    from app.application.agent_orchestrator.run_sql_repository import (
        SQLAlchemyAgentRunRepository,
    )
    from app.db.models.agent import AgentRunRecord, AgentTaskExecutionRecord
    from app.domain.task_lifecycle.control import TaskLifecycleError, remember

    elapsed = False
    if candidate is None:
        rows = _elapsed_approval_rows(db, current, timeout_seconds)
        if not rows:
            return False
    else:
        if not (
            db.query(AgentTaskExecutionRecord.run_id)
            .filter(AgentTaskExecutionRecord.run_id == candidate.run_id, intact_approval(db))
            .first()
        ):
            raise TaskLifecycleError("审批队列记录异常，请核对原任务后再审批")
        rows = [candidate]
    if candidate is None:
        _begin_poll_write(db)
    else:
        _begin_queue_write(db)
    # Standalone queues can precede run storage. Lock run before queue, as
    # approval commits do, and recheck the original clock after acquiring locks.
    has_runs = inspect(db.connection()).has_table(AgentRunRecord.__tablename__)
    background_pg = candidate is None and db.get_bind().dialect.name == "postgresql"
    for record in rows:
        saved = None
        if background_pg:
            acquired, saved = _try_lock_expiry_rows(db, record, has_runs=has_runs)
            if not acquired:
                continue
        try:
            body = book.get("agent", str(record.tenant_id or ""), str(record.run_id), strict=True)
        except TaskLifecycleError:
            if candidate is not None:
                raise
            continue
        started = approval_request_time(body, record.updated_at)
        due = approval_deadline_elapsed(
            started, current, timeout_seconds, expiry_scan=candidate is None
        )
        if not due and candidate is None:
            continue
        # Xiaox parents park on delegated receipts, clarification or a
        # paused turn. Their child approval owns the human deadline. Read
        # the original run so rows persisted before this fix are safe too.
        if has_runs and not background_pg:
            saved = (
                db.query(AgentRunRecord)
                .filter_by(run_id=record.run_id)
                .with_for_update()
                .one_or_none()
            )
        # Standalone queues can lack run storage. A damaged existing record
        # cannot establish who owns this deadline or whether a child owns it.
        parent = _record_to_run(saved, require_object_metadata=True) if saved is not None else None
        if saved is not None and not _readable_approval_run(parent, record):
            if candidate is not None:
                raise TaskLifecycleError("审批关联的原任务无法核实，请核对原件")
            continue
        if not due:
            continue
        elapsed = True
        if parent is not None and parent.metadata.get("runtime_type") == "xiaox":
            continue
        updated = _approval_timeout_run(parent, record, current=current, requested_at=started)
        previous = str(record.state)
        # SQLite ignores FOR UPDATE. The expired snapshot must win a
        # conditional write before it can reject or replace lifecycle data.
        with db.begin_nested() as expiry:
            if (
                db.query(AgentTaskExecutionRecord)
                .filter(
                    AgentTaskExecutionRecord.run_id == record.run_id,
                    AgentTaskExecutionRecord.task_id == record.task_id,
                    AgentTaskExecutionRecord.user_id == record.user_id,
                    AgentTaskExecutionRecord.tenant_id == record.tenant_id,
                    AgentTaskExecutionRecord.state == previous,
                    intact_approval(db),
                    AgentTaskExecutionRecord.execution_count == record.execution_count,
                    AgentTaskExecutionRecord.updated_at == record.updated_at,
                    AgentTaskExecutionRecord.lease_owner == record.lease_owner,
                    AgentTaskExecutionRecord.lease_expires_at == record.lease_expires_at,
                )
                .update(
                    {
                        AgentTaskExecutionRecord.state: "rejected",
                        AgentTaskExecutionRecord.last_error_code: "approval_timeout",
                        AgentTaskExecutionRecord.finished_at: current,
                        AgentTaskExecutionRecord.updated_at: current,
                    },
                    synchronize_session=False,
                )
                != 1
            ):
                continue
            if updated is not None and parent is not None:
                runs = SQLAlchemyAgentRunRepository(auto_create=False)
                if not runs.save_if_unchanged_in_session(db, updated, parent):
                    expiry.rollback()
                    continue
                if parent.metadata.get("approval_request_db_id"):
                    from app.application.workflow.approval_persistence_writes import (
                        expire_parked_import_approval,
                    )

                    expire_parked_import_approval(db, parent, at=current)
            try:
                body = book.get(
                    "agent", str(record.tenant_id or ""), str(record.run_id), strict=True
                )
            except TaskLifecycleError:
                if candidate is not None:
                    raise
                expiry.rollback()
                continue
            remember(
                body,
                at=current,
                source=previous,
                target="rejected",
                code="approval_timeout",
                actor="",
            )
            book.put("agent", str(record.tenant_id or ""), str(record.run_id), body)

    return elapsed


class SQLAlchemyTaskExecutionRepository:
    def __init__(
        self,
        *,
        session_factory: Callable[[], Session] | None = None,
        auto_create: bool = True,
        jitter_ratio: float = 0.2,
        approval_timeout_seconds: float = 86400.0,
        rng: random.Random | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._auto_create = auto_create
        self._jitter_ratio = jitter_ratio
        self._approval_timeout_seconds = approval_timeout_seconds
        self._rng = rng or random.Random()
        self._schema_ready = False
        self._schema_bind: object | None = None
        self._schema_lock = threading.RLock()

    def enqueue(
        self,
        run: AgentRun,
        *,
        requested_by: str = "",
        priority: int = 100,
        idempotency_key: str = "",
        fingerprint: str = "",
    ) -> AgentTaskExecution:
        self._ensure_schema()
        prior = ""
        with self._session_scope() as db:
            if idempotency_key:
                from app.domain.task_lifecycle.control import SessionBook

                prior = SessionBook(db).claim_key(
                    "agent",
                    tenant_id_of_run(run),
                    idempotency_key,
                    fingerprint or run.message,
                    run.run_id,
                )
            if not prior:
                self.enqueue_in_session(db, run, requested_by=requested_by, priority=priority)
        return cast(AgentTaskExecution, self.get(prior or run.run_id))

    def enqueue_in_session(
        self,
        db: Session,
        run: AgentRun,
        *,
        requested_by: str = "",
        priority: int = 100,
        retryable: bool = False,
        require_new: bool = False,
    ) -> None:
        """Stage queue state in the caller's transaction; never publish it early."""
        now = utc_now_iso()
        from app.db.models.agent import AgentTaskExecutionRecord

        record = db.get(AgentTaskExecutionRecord, run.run_id)
        if record is None and db.get_bind().dialect.name == "postgresql":
            _lock_first_queue_insertion(db, run.run_id)
            record = db.get(AgentTaskExecutionRecord, run.run_id)
        if require_new and record is not None:
            from app.domain.task_lifecycle.control import TaskLifecycleError

            raise TaskLifecycleError("原任务已存在执行队列，不能作为首次入队")
        require_execution_identity(run, record)
        previous = str(record.state) if record is not None else "created"
        if record is None:
            record = AgentTaskExecutionRecord(
                run_id=run.run_id,
                task_id=task_id_of_run(run),
                user_id=run.user_id,
                tenant_id=tenant_id_of_run(run),
                state="queued",
                priority=int(priority),
                available_at=now,
                requested_by=str(requested_by or "") or None,
                created_at=now,
                updated_at=now,
            )
            db.add(record)
        else:
            from app.domain.task_lifecycle.adapters import execution_requeue_allowed

            if record.last_error_code == "input_expired":
                from app.domain.task_lifecycle.control import TaskLifecycleError

                raise TaskLifecycleError("原补答已到期，请重新发起或核对原任务")
            if record.state in LEASED_STATES or not execution_requeue_allowed(
                str(record.state), retryable=retryable
            ):
                return
            # The caller may already have staged an authorized restart. Flush it
            # before fencing the enqueue against a concurrent worker claim.
            db.flush()
            from app.domain.task_lifecycle.control import TaskLifecycleError

            changed = (
                db.query(AgentTaskExecutionRecord)
                .filter_by(
                    run_id=run.run_id,
                    user_id=record.user_id,
                    tenant_id=record.tenant_id,
                    task_id=record.task_id,
                    state=record.state,
                    execution_count=record.execution_count,
                    updated_at=record.updated_at,
                    lease_owner=record.lease_owner,
                    lease_expires_at=record.lease_expires_at,
                )
                .update(
                    {
                        "state": "queued",
                        "lease_owner": None,
                        "lease_expires_at": None,
                        "heartbeat_at": None,
                        "finished_at": None,
                        "priority": int(priority),
                        "available_at": now,
                        "requested_by": str(requested_by or "") or None,
                        "last_error_code": None,
                        "updated_at": now,
                    },
                    synchronize_session=False,
                )
            )
            if changed != 1:
                raise TaskLifecycleError("执行队列已变化，不能覆盖当前认领")
            db.refresh(record)
        if previous != record.state:
            from app.domain.task_lifecycle.control import SessionBook, remember

            book = SessionBook(db)
            tenant = str(record.tenant_id or "")
            body = book.get("agent", tenant, run.run_id)
            remember(
                body,
                at=now,
                source=previous,
                target=str(record.state),
                code="task_enqueued",
                actor=str(requested_by or ""),
            )
            book.put("agent", tenant, run.run_id, body)
        if require_new:
            # Arbitrate the absent row before the caller locks the parent run.
            # A concurrent insert must fail this transaction, never become a requeue.
            db.flush()

    def get(self, run_id: str) -> AgentTaskExecution | None:
        self._ensure_schema()
        with self._session_scope(read_only=True) as db:
            from app.db.models.agent import AgentTaskExecutionRecord

            record = db.get(AgentTaskExecutionRecord, str(run_id or ""))
            return self._to_model(record) if record is not None else None

    def list_for_run_ids(self, run_ids: list[str]) -> dict[str, AgentTaskExecution]:
        self._ensure_schema()
        wanted = sorted({str(run_id or "") for run_id in run_ids if str(run_id or "")})
        if not wanted:
            return {}
        with self._session_scope(read_only=True) as db:
            from app.db.models.agent import AgentTaskExecutionRecord

            records = (
                db.query(AgentTaskExecutionRecord)
                .filter(AgentTaskExecutionRecord.run_id.in_(wanted))
                .all()
            )
            return {str(record.run_id): self._to_model(record) for record in records}

    def cron_run_ids(
        self, *, task_id: str, user_id: str, tenant_id: str, before: str = ""
    ) -> tuple[list[str], str]:
        """Page only original admissions. Creation order is a cursor, never a time slot."""
        from app.db.models.agent import AgentTaskExecutionRecord as Row

        with self._session_scope(read_only=True) as db:
            query = db.query(Row.run_id, Row.created_at).filter_by(
                task_id=task_id, user_id=user_id, tenant_id=tenant_id
            )
            if before:
                cursor = query.filter(Row.run_id == before).one_or_none()
                if cursor is None:
                    return [], ""
                query = query.filter(
                    or_(
                        Row.created_at < cursor.created_at,
                        and_(Row.created_at == cursor.created_at, Row.run_id < before),
                    )
                )
            rows = query.order_by(Row.created_at.desc(), Row.run_id.desc()).limit(21).all()
            return [row.run_id for row in rows[:20]], rows[19].run_id if len(rows) > 20 else ""

    def enqueue_waiting_approval(
        self,
        run: AgentRun,
        *,
        requested_by: str = "",
        priority: int = 100,
        approver: str = "",
    ) -> AgentTaskExecution:
        """Insert a queued row and park it for approval in one commit.

        Other workers never observe a claimable ``queued`` row. The lifecycle
        history still records ``queued → waiting_approval``.
        """
        self._ensure_schema()
        with self._session_scope() as db:
            self.enqueue_waiting_approval_in_session(
                db, run, requested_by=requested_by, priority=priority, approver=approver
            )
        stored = self.get(run.run_id)
        if stored is None:
            raise RuntimeError("审批队列行未能持久化")
        return stored

    def enqueue_waiting_approval_in_session(
        self,
        db: Session,
        run: AgentRun,
        *,
        requested_by: str = "",
        priority: int = 100,
        approver: str = "",
        require_new: bool = False,
    ) -> None:
        """Park the original run in the caller's admission transaction."""
        now = utc_now_iso()
        self.enqueue_in_session(
            db, run, requested_by=requested_by, priority=priority, require_new=require_new
        )
        db.flush()
        from app.db.models.agent import AgentTaskExecutionRecord
        from app.domain.task_lifecycle.adapters import execution_transition_allowed
        from app.domain.task_lifecycle.control import SessionBook, remember

        record = db.get(AgentTaskExecutionRecord, run.run_id)
        if record is not None and str(record.state) == "queued":
            if not execution_transition_allowed("queued", "waiting_approval"):
                raise RuntimeError("队列不能从 queued 进入 waiting_approval")
            book = SessionBook(db)
            tenant = str(record.tenant_id or "")
            body = book.get("agent", tenant, run.run_id)
            body["approver"] = str(approver or record.user_id or "")
            body["approval_requested_at"] = now
            remember(
                body,
                at=now,
                source="queued",
                target="waiting_approval",
                code="approval_required",
                actor=str(approver or ""),
            )
            book.put("agent", tenant, run.run_id, body)
            record.state = "waiting_approval"
            record.lease_owner = None
            record.lease_expires_at = None
            record.heartbeat_at = None
            record.updated_at = now

    def claim(
        self,
        owner_id: str,
        *,
        lease_seconds: float,
        now: str | None = None,
        run_id: str | None = None,
        tenant_id: str | None = None,
    ) -> AgentTaskExecution | None:
        self._ensure_schema()
        current = str(now or utc_now_iso())
        from app.application.agent_orchestrator.subtask_contract_migration import (
            block_unmigrated_candidate,
            defer_queue_candidate,
            migrate_queued_subtasks,
        )

        migration_denials = migrate_queued_subtasks(
            self, run_id=run_id, tenant_id=tenant_id, now=current
        )
        with self._session_scope() as db:
            from sqlalchemy import inspect

            from app.db.models.agent import AgentRunRecord, AgentTaskExecutionRecord
            from app.db.models.task_lifecycle import TaskLifecycleRecord as Lifecycle
            from app.domain.task_lifecycle.control import SessionBook, TaskLifecycleError, remember

            has_runs = inspect(db.connection()).has_table(AgentRunRecord.__tablename__)

            eligible = and_(
                claimable_fields(db),
                or_(
                    unleased_queue_row(),
                    and_(
                        AgentTaskExecutionRecord.state.in_(tuple(LEASED_STATES)),
                        AgentTaskExecutionRecord.lease_expires_at.is_not(None),
                        AgentTaskExecutionRecord.lease_expires_at <= current,
                    ),
                ),
            )
            candidate_filter = [AgentTaskExecutionRecord.available_at <= current, eligible]
            wanted = str(run_id or "")
            if wanted:
                candidate_filter.append(AgentTaskExecutionRecord.run_id == wanted)
            if tenant_id is not None:
                candidate_filter.append(AgentTaskExecutionRecord.tenant_id == str(tenant_id))

            query = (
                db.query(AgentTaskExecutionRecord, Lifecycle.body_json)
                .outerjoin(
                    Lifecycle,
                    and_(
                        Lifecycle.module == "agent",
                        Lifecycle.tenant_id == AgentTaskExecutionRecord.tenant_id,
                        Lifecycle.task_id == AgentTaskExecutionRecord.run_id,
                    ),
                )
                .filter(*candidate_filter)
                .order_by(
                    AgentTaskExecutionRecord.priority.asc(),
                    AgentTaskExecutionRecord.available_at.asc(),
                    AgentTaskExecutionRecord.created_at.asc(),
                    AgentTaskExecutionRecord.run_id.asc(),
                )
            )
            book = SessionBook(db)
            postgres = db.get_bind().dialect.name == "postgresql"
            if postgres:
                # Preserve approval lock order. Fetch one available queue row at
                # a time so another coordinator can still claim its neighbours.
                self._expire_approvals(db, book, current)
                candidates = _available_claims(db, query)
            else:
                snapshot = query.limit(_CLAIM_WINDOW).all()
                self._expire_approvals(db, book, current)
                if snapshot:
                    if wanted:
                        _begin_queue_write(db)
                    else:
                        _begin_poll_write(db)
                candidates = iter(snapshot)
            for candidate, payload in candidates:
                # Invalid history must not abort an entire poll or erase a
                # possible side effect. Re-read the authoritative receipt after
                # fencing, as before. This snapshot only disqualifies candidates.
                try:
                    SessionBook.decode_body(payload, strict=True)
                except TaskLifecycleError:
                    defer_queue_candidate(
                        db, candidate, current=str(now or utc_now_iso()), reason="invalid_receipt"
                    )
                    continue
                if (
                    candidate.state == "queued"
                    and has_runs
                    and block_unmigrated_candidate(
                        db,
                        self,
                        candidate,
                        book,
                        migration_denials,
                        current=str(now or utc_now_iso()),
                        owner_id=owner_id,
                    )
                ):
                    continue
                recovered = candidate.state in LEASED_STATES
                previous = str(candidate.state)
                from app.domain.task_lifecycle.machine import DEFAULT_MAX_ATTEMPTS

                effects: list[Any] = []
                ownership_mismatch = False
                if recovered:
                    # Fence the expired observation before either settling receipts
                    # or failing the row. Another worker may already own a new lease.
                    fenced = (
                        db.query(AgentTaskExecutionRecord)
                        .filter(
                            AgentTaskExecutionRecord.run_id == candidate.run_id,
                            AgentTaskExecutionRecord.state == candidate.state,
                            AgentTaskExecutionRecord.execution_count == candidate.execution_count,
                            AgentTaskExecutionRecord.lease_owner == candidate.lease_owner,
                            eligible,
                        )
                        .update(
                            {AgentTaskExecutionRecord.updated_at: candidate.updated_at},
                            synchronize_session=False,
                        )
                    )
                    if fenced != 1:
                        continue
                    from app.application.agent_runtime.verification_budget import observe_queue_time
                    from app.domain.task_lifecycle.queue_time_records import (
                        InvalidQueueTimeRecord,
                    )

                    # A later child can be unreadable after an earlier child was
                    # observed. Roll back only this candidate's timing updates.
                    try:
                        with db.begin_nested():
                            ownership_mismatch = observe_queue_time(db, candidate, now=current)
                    except InvalidQueueTimeRecord:
                        defer_queue_candidate(
                            db,
                            candidate,
                            current=str(now or utc_now_iso()),
                            reason="invalid_queue_time",
                        )
                        continue
                    effects = list(
                        book.get(
                            "agent", str(candidate.tenant_id or ""), str(candidate.run_id)
                        ).get("effects")
                        or []
                    )
                    if effects and has_runs:
                        from app.application.agent_orchestrator.elt_checkpoint_recovery import (
                            checkpoint_step,
                        )
                        from app.application.agent_orchestrator.resume_transaction import (
                            unresolved_effects,
                        )
                        from app.application.agent_orchestrator.run_record_mapping import (
                            _record_to_run,
                        )

                        saved = db.get(AgentRunRecord, candidate.run_id)
                        run = _record_to_run(saved) if saved is not None else None
                        if (
                            saved is not None
                            and run is not None
                            and same_execution_run(run, candidate)
                            and saved.user_id == run.user_id
                            and saved.status == run.status
                        ):
                            effects = unresolved_effects(db, run, clear_confirmed=True)
                            approved = checkpoint_step(run)
                            if approved is not None and set(effects) <= {approved.step_id}:
                                # Let only the exact native router reconcile. The
                                # stored effect remains open until a final receipt.
                                effects = []
                needs_verification = bool(effects) or ownership_mismatch
                exhausted = int(candidate.execution_count or 0) + 1 > DEFAULT_MAX_ATTEMPTS
                if recovered and (needs_verification or exhausted):
                    target = "unknown" if needs_verification else "failed"
                    code = "needs_verification" if needs_verification else "retries_exhausted"
                    db.query(AgentTaskExecutionRecord).filter(
                        AgentTaskExecutionRecord.run_id == candidate.run_id,
                        AgentTaskExecutionRecord.state.in_(tuple(LEASED_STATES)),
                    ).update(
                        {
                            AgentTaskExecutionRecord.state: target,
                            AgentTaskExecutionRecord.lease_owner: None,
                            AgentTaskExecutionRecord.lease_expires_at: None,
                            AgentTaskExecutionRecord.heartbeat_at: None,
                            AgentTaskExecutionRecord.last_error_code: code,
                            AgentTaskExecutionRecord.finished_at: (
                                None if needs_verification else current
                            ),
                            AgentTaskExecutionRecord.updated_at: current,
                        },
                        synchronize_session=False,
                    )
                    body = book.get("agent", str(candidate.tenant_id or ""), candidate.run_id)
                    remember(
                        body,
                        at=current,
                        source=previous,
                        target=target,
                        code=code,
                        actor=str(owner_id or ""),
                    )
                    body["history"][-1]["execution_count"] = int(candidate.execution_count or 0)
                    book.put("agent", str(candidate.tenant_id or ""), candidate.run_id, body)
                    continue
                # Eligibility and takeover stay fenced by the original scan
                # time. A slow preflight, approval sweep or receipt read must
                # not spend the new worker's lease before it has been claimed.
                claimed_at = str(now or utc_now_iso())
                updated = (
                    db.query(AgentTaskExecutionRecord)
                    .filter(
                        AgentTaskExecutionRecord.run_id == candidate.run_id,
                        AgentTaskExecutionRecord.available_at <= current,
                        eligible,
                    )
                    .update(
                        {
                            AgentTaskExecutionRecord.state: "running",
                            AgentTaskExecutionRecord.lease_owner: str(owner_id or ""),
                            AgentTaskExecutionRecord.lease_expires_at: _deadline(
                                claimed_at, lease_seconds
                            ),
                            AgentTaskExecutionRecord.heartbeat_at: claimed_at,
                            AgentTaskExecutionRecord.execution_count: (
                                AgentTaskExecutionRecord.execution_count + 1
                            ),
                            AgentTaskExecutionRecord.recovery_count: (
                                AgentTaskExecutionRecord.recovery_count + int(recovered)
                            ),
                            AgentTaskExecutionRecord.updated_at: claimed_at,
                        },
                        synchronize_session=False,
                    )
                )
                if updated != 1:
                    continue
                db.flush()
                record = db.get(AgentTaskExecutionRecord, candidate.run_id)
                if record is not None:
                    db.refresh(record)
                    body = book.get("agent", str(record.tenant_id or ""), record.run_id)
                    remember(
                        body,
                        at=claimed_at,
                        source=previous,
                        target="running",
                        code="worker_reclaimed" if recovered else "worker_claimed",
                        actor=str(owner_id or ""),
                    )
                    body["history"][-1]["execution_count"] = int(record.execution_count)
                    book.put("agent", str(record.tenant_id or ""), record.run_id, body)
                    return self._to_model(record)
        return None

    def heartbeat(
        self,
        run_id: str,
        owner_id: str,
        *,
        execution_count: int,
        lease_seconds: float,
        now: str | None = None,
    ) -> bool:
        if not owner_id or type(execution_count) is not int or execution_count < 1:
            return False
        self._ensure_schema()
        with self._session_scope() as db:
            from app.db.models.agent import AgentTaskExecutionRecord

            owned = db.query(AgentTaskExecutionRecord).filter(
                AgentTaskExecutionRecord.run_id == str(run_id or ""),
                AgentTaskExecutionRecord.state.in_(tuple(LEASED_STATES)),
                AgentTaskExecutionRecord.lease_owner == str(owner_id or ""),
                AgentTaskExecutionRecord.execution_count == execution_count,
            )
            connection = db.connection()
            if connection.dialect.name == "sqlite":
                _begin_poll_write(db)
            elif connection.dialect.name == "postgresql":
                if owned.with_for_update(skip_locked=True).one_or_none() is None:
                    return False

            # Connection checkout and writer contention count against the lease.
            current = str(now or utc_now_iso())
            updated = owned.filter(AgentTaskExecutionRecord.lease_expires_at > current).update(
                {
                    AgentTaskExecutionRecord.heartbeat_at: current,
                    AgentTaskExecutionRecord.lease_expires_at: _deadline(current, lease_seconds),
                    AgentTaskExecutionRecord.updated_at: current,
                },
                synchronize_session=False,
            )
            return updated == 1

    def finish(
        self,
        run_id: str,
        owner_id: str,
        state: str,
        *,
        execution_count: int,
        error_code: str = "",
    ) -> AgentTaskExecution | None:
        return self._transition(
            run_id,
            state,
            error_code=error_code,
            owner_id=owner_id,
            execution_count=execution_count,
            require_claim=True,
        )

    def transition(
        self,
        run_id: str,
        state: str,
        *,
        error_code: str = "",
        expected_run: AgentRun | None = None,
    ) -> AgentTaskExecution | None:
        return self._transition(run_id, state, error_code=error_code, expected_run=expected_run)

    def reconcile_xiaox_receipts(self, run_repository: Any, previous: AgentRun) -> AgentRun | None:
        from app.application.agent_orchestrator.resume_transaction import reconcile_xiaox_receipts

        return reconcile_xiaox_receipts(self, run_repository, previous)

    def park_unclaimed_in_session(self, db: Session, run_id: str) -> None:
        from app.application.agent_orchestrator.task_execution_models import (
            can_park_unclaimed_execution,
        )
        from app.db.models.agent import AgentTaskExecutionRecord

        if can_park_unclaimed_execution(db.get(AgentTaskExecutionRecord, run_id)):
            self._transition(run_id, "paused", error_code="", session=db)

    def _transition(
        self,
        run_id: str,
        state: str,
        *,
        error_code: str,
        session: Session | None = None,
        expected_run: AgentRun | None = None,
        owner_id: str = "",
        require_claim: bool = False,
        execution_count: int | None = None,
        approver: str | None = None,
        approval_actor: str | None = None,
    ) -> AgentTaskExecution | None:
        if require_claim and (
            not owner_id or type(execution_count) is not int or execution_count < 1
        ):
            return None
        if session is None:
            self._ensure_schema()
        with nullcontext(session) if session is not None else self._session_scope() as db:
            from app.db.models.agent import AgentTaskExecutionRecord
            from app.domain.task_lifecycle.adapters import execution_transition_allowed

            if require_claim:
                # SQLite ignores FOR UPDATE. A renewal between the read and CAS
                # would change updated_at and leave the finished worker running.
                _begin_queue_write(db)
            query = db.query(AgentTaskExecutionRecord).filter_by(run_id=str(run_id or ""))
            # Approval expiry locks run before queue. The conditional transition
            # below fences the approval decision against concurrent queue changes.
            if approval_actor is None:
                query = query.with_for_update()
            existing = query.one_or_none()
            # Time spent waiting for the writer lock counts against this lease.
            now = utc_now_iso()
            from app.domain.task_lifecycle.control import (
                SessionBook,
                TaskLifecycleError,
                approval_actor_allowed,
                jittered_delay,
                remember,
                settle_target,
            )

            if expected_run is not None:
                require_execution_identity(expected_run, existing)
            if existing is None:
                return None
            scoped_cancel = expected_run is not None and state == "cancelled"
            if scoped_cancel and cancellation_preserves_unknown(existing):
                return self._to_model(existing)
            if require_claim and (
                existing.state not in LEASED_STATES
                or existing.lease_owner != owner_id
                or existing.execution_count != execution_count
                or not existing.lease_expires_at
                or existing.lease_expires_at <= now
            ):
                return None
            book = SessionBook(db)
            body = book.get(
                "agent",
                str(existing.tenant_id or ""),
                str(existing.run_id),
                strict=approval_actor is not None,
            )
            if approval_actor is not None:
                if existing.state not in APPROVAL_STATES:
                    return None
                if not approval_actor_allowed(body, approval_actor):
                    raise TaskLifecycleError("无权审批该任务")
                if self.expire_approval_if_due_in_session(db, existing, book, now):
                    return None
            requested = canonical_execution_state(state)
            if not execution_transition_allowed(str(existing.state), requested):
                return None
            if canonical_execution_state(str(existing.state)) == requested:
                return self._to_model(existing)
            if require_claim and requested in WAITING_STATES and body.get("effects"):
                from sqlalchemy import inspect

                from app.application.agent_orchestrator.resume_transaction import (
                    unresolved_effects,
                )
                from app.application.agent_orchestrator.run_record_mapping import (
                    _record_to_run,
                )
                from app.application.agent_orchestrator.task_execution_models import (
                    dispatched_run_state,
                )
                from app.db.models.agent import AgentRunRecord

                # Keep the existing queue -> run lock order. Standalone queues
                # may not have run storage, and their effects remain unresolved.
                saved = (
                    db.query(AgentRunRecord)
                    .filter(AgentRunRecord.run_id == existing.run_id)
                    .with_for_update()
                    .one_or_none()
                    if inspect(db.connection()).has_table(AgentRunRecord.__tablename__)
                    else None
                )
                persisted = _record_to_run(saved) if saved is not None else None
                if (
                    saved is not None
                    and persisted is not None
                    and same_execution_run(persisted, existing)
                    and persisted.user_id == saved.user_id
                    and persisted.status == saved.status
                    and persisted.metadata.get("runtime_type") != "xiaox"
                    and dispatched_run_state(persisted)[0] == requested
                ):
                    # Read independently verified original SQL receipts only.
                    # Do not acquire delegated child locks or publish this
                    # reduction before the worker's queue CAS wins below.
                    body["effects"] = unresolved_effects(db, persisted, clear_confirmed=False)
            visible, error_code = settle_target(
                state,
                error_code,
                int(existing.execution_count or 0),
                open_effects=bool(body.get("effects")),
            )
            available_at = None
            if visible == "queued" and requested == "failed":
                available_at = _deadline(
                    now,
                    jittered_delay(
                        int(existing.execution_count or 0),
                        jitter_ratio=self._jitter_ratio,
                        rng=self._rng,
                    ),
                )
            previous = str(existing.state)
            remember(
                body,
                at=now,
                source=previous,
                target=visible,
                code=str(error_code or ""),
                actor="",
            )
            if error_code != "needs_verification":
                body["effects"] = []
            if visible in APPROVAL_STATES:
                body["approver"] = (
                    approver
                    if approver is not None
                    else body.get("approver") or str(existing.user_id or "")
                )
                body["approval_requested_at"] = now
            if available_at:
                body["available_at"] = available_at
            query = db.query(AgentTaskExecutionRecord).filter(
                AgentTaskExecutionRecord.run_id == str(run_id or ""),
                AgentTaskExecutionRecord.state == existing.state,
                AgentTaskExecutionRecord.execution_count == existing.execution_count,
                AgentTaskExecutionRecord.updated_at == existing.updated_at,
            )
            if approval_actor is not None:
                query = query.filter(intact_approval(db))
            if require_claim:
                query = query.filter(
                    AgentTaskExecutionRecord.state.in_(tuple(LEASED_STATES)),
                    AgentTaskExecutionRecord.lease_owner == str(owner_id or ""),
                    AgentTaskExecutionRecord.execution_count == execution_count,
                    AgentTaskExecutionRecord.lease_expires_at > now,
                )
            values: dict[Any, Any] = {
                AgentTaskExecutionRecord.state: visible,
                AgentTaskExecutionRecord.lease_owner: None,
                AgentTaskExecutionRecord.lease_expires_at: None,
                AgentTaskExecutionRecord.heartbeat_at: None,
                AgentTaskExecutionRecord.last_error_code: str(error_code or "")[:64] or None,
                AgentTaskExecutionRecord.updated_at: now,
            }
            if available_at:
                values[AgentTaskExecutionRecord.available_at] = available_at
                values[AgentTaskExecutionRecord.finished_at] = None
            elif visible in TERMINAL:
                values[AgentTaskExecutionRecord.finished_at] = now
            # Ownership must be checked by the UPDATE itself. Reading the owner
            # then flushing an ORM object permits an expired worker to overwrite
            # a claim acquired by another process between those two operations.
            if expected_run is not None:
                query = query.filter_by(
                    user_id=existing.user_id, tenant_id=existing.tenant_id, task_id=existing.task_id
                )
            if query.update(values, synchronize_session=False) != 1:
                if scoped_cancel:
                    from app.application.agent_orchestrator.task_execution_models import (
                        ExecutionControlConflict,
                    )

                    raise ExecutionControlConflict("执行回执已变化，请刷新后核对原任务")
                return None
            from app.application.agent_runtime.verification_budget import observe_queue_time

            if observe_queue_time(db, existing, now=now, finished=require_claim):
                raise ValueError("queue activity child ownership changed")
            # The lifecycle and open-effect log belong to the winning transition.
            # A rejected/expired worker must not publish lifecycle history or
            # erase the replacement worker's unresolved business effects.
            # A stale owner must not clear receipts even when its row CAS fails.
            book.put("agent", str(existing.tenant_id or ""), str(existing.run_id), body)
            if session is not None:
                db.refresh(existing)
                return self._to_model(existing)
        return self.get(run_id)

    def mark_open_effect(
        self, run_id: str, effect_id: str = "dispatch", *, owner_id: str, execution_count: int
    ) -> bool:
        if not owner_id or type(execution_count) is not int or execution_count < 1:
            return False
        self._ensure_schema()
        with self._session_scope() as db:
            from app.db.models.agent import AgentTaskExecutionRecord
            from app.db.models.task_lifecycle import TaskLifecycleRecord
            from app.domain.task_lifecycle.control import SessionBook

            # Verify ownership before reading history. Waiting for either row
            # consumes the lease; fence the effect with a fresh clock afterwards.
            _begin_queue_write(db)
            query = db.query(AgentTaskExecutionRecord).filter(
                AgentTaskExecutionRecord.run_id == str(run_id or ""),
                AgentTaskExecutionRecord.state.in_(tuple(LEASED_STATES)),
                AgentTaskExecutionRecord.lease_owner == owner_id,
                AgentTaskExecutionRecord.execution_count == execution_count,
            )
            record = query.with_for_update().one_or_none()
            if (
                record is None
                or not record.lease_expires_at
                or record.lease_expires_at <= utc_now_iso()
            ):
                return False
            book = SessionBook(db)
            payload = (
                db.query(TaskLifecycleRecord.body_json)
                .filter_by(
                    module="agent", tenant_id=str(record.tenant_id or ""), task_id=record.run_id
                )
                .with_for_update()
                .scalar()
            )
            body = book.decode_body(payload)
            now = utc_now_iso()
            if (
                query.filter(AgentTaskExecutionRecord.lease_expires_at > now).update(
                    {AgentTaskExecutionRecord.updated_at: now}, synchronize_session=False
                )
                != 1
            ):
                return False
            effects = set(body.get("effects") or [])
            effects.add(str(effect_id or "dispatch"))
            body["effects"] = sorted(effects)
            book.put("agent", str(record.tenant_id or ""), str(record.run_id), body)
            return True

    def request_approval(self, run_id: str, approver: str) -> AgentTaskExecution | None:
        return self._transition(
            run_id,
            "waiting_approval",
            error_code="approval_requested",
            approver=str(approver or ""),
        )

    def resolve_approval(self, run_id: str, decision: str, actor: str) -> AgentTaskExecution | None:
        from app.domain.task_lifecycle.control import TaskLifecycleError

        if decision not in {"approve", "reject"}:
            raise TaskLifecycleError("未知审批决定")
        return self._transition(
            run_id,
            "queued" if decision == "approve" else "rejected",
            error_code="approved" if decision == "approve" else "approval_rejected",
            approval_actor=actor,
        )

    def lifecycle(self, run_id: str) -> dict[str, Any]:
        self._ensure_schema()
        with self._session_scope() as db:
            from app.db.models.agent import AgentTaskExecutionRecord
            from app.domain.task_lifecycle.control import SessionBook

            record = db.get(AgentTaskExecutionRecord, str(run_id or ""))
            tenant = str(record.tenant_id or "") if record is not None else ""
            strict = record is not None and record.state in (*APPROVAL_STATES, "paused", "blocked")
            return SessionBook(db).get("agent", tenant, str(run_id or ""), strict=strict)

    def expire_approval_if_due_in_session(
        self, db: Session, record: AgentTaskExecutionRecord | None, book: Any, current: str
    ) -> bool:
        if record is None:
            return False
        if record.state in APPROVAL_STATES:
            return expire_sql_approvals(
                db, book, current, timeout_seconds=self._approval_timeout_seconds, candidate=record
            )
        # Older suspended runs may still carry a review window. Keep their
        # existing pause or block, while refusing an overdue approval.
        if record.state in {"paused", "blocked"}:
            body = book.get("agent", str(record.tenant_id or ""), str(record.run_id), strict=True)
            started = approval_request_time(body, record.updated_at)
            return approval_deadline_elapsed(started, current, self._approval_timeout_seconds)
        return False

    def _expire_approvals(self, db: Session, book: Any, current: str) -> None:
        expire_sql_approvals(db, book, current, timeout_seconds=self._approval_timeout_seconds)

    def clear(self) -> None:
        self._ensure_schema()
        with self._session_scope() as db:
            from app.application.agent_orchestrator.catalog_authority_retention import (
                catalog_retention,
                lock_catalog_cleanup,
            )
            from app.db.models.agent import AgentTaskExecutionRecord

            lock_catalog_cleanup(db)
            retained = catalog_retention(db)
            db.query(AgentTaskExecutionRecord).filter(
                AgentTaskExecutionRecord.run_id.not_in(retained.run_ids)
            ).delete(synchronize_session=False)

    @contextmanager
    def transaction(self, *, read_only: bool = False) -> Iterator[Session]:
        """Own one initialized storage transaction for cross-repository operations.

        The caller may use session-bound writes but must not commit or close the
        session. Successful writes commit once on exit; failures roll back.
        """
        self._ensure_schema()
        with self._session_scope(read_only=read_only) as db:
            yield db

    @contextmanager
    def _session_scope(self, *, read_only: bool = False) -> Iterator[Session]:
        session_factory = self._session_factory
        if session_factory is None:
            from app.db import HostSessionLocal

            # Workers and HTTP requests share one durable control database.
            session_factory = HostSessionLocal
        db = session_factory()
        try:
            yield db
            if not read_only:
                db.commit()
        except RECOVERABLE_ERRORS:
            if not read_only:
                db.rollback()
            raise
        finally:
            db.close()

    def _ensure_schema(self) -> None:
        from app.application.agent_orchestrator.task_execution_models import ensure_execution_schema

        ensure_execution_schema(self)

    @staticmethod
    def _to_model(record) -> AgentTaskExecution:
        from app.application.agent_orchestrator.task_execution_models import record_to_execution

        return record_to_execution(record)


__all__ = ["SQLAlchemyTaskExecutionRepository"]
