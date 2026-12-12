"""A locked queue row must not stall unrelated workers or revive expired leases."""

from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import event
from sqlalchemy.exc import OperationalError

from app.application.agent_orchestrator import task_execution_sql_repository as sql_queue
from app.application.agent_orchestrator.run_models import AgentRun, utc_now_iso
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_orchestrator.task_execution_models import _deadline
from app.db.models.agent import AgentTaskExecutionRecord as Record
from tests.fixtures.task_admission import admission_sessions as admission_sessions


def queued(sessions, count=1):
    runs = SQLAlchemyAgentRunRepository(session_factory=sessions)
    queue = sql_queue.SQLAlchemyTaskExecutionRepository(session_factory=sessions)
    tasks = [runs.save(AgentRun("owner", f"task-{i}", status="queued")) for i in range(count)]
    for i, task in enumerate(tasks):
        queue.enqueue(task, priority=i)
    return queue, tasks


@pytest.mark.parametrize("admission_sessions", ["postgres"], indirect=True)
def test_claim_skips_busy_queue_window(admission_sessions):
    queue, tasks = queued(admission_sessions, 9)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with admission_sessions.begin() as db:
            locked = (
                db.query(Record).filter(Record.run_id != tasks[-1].run_id).with_for_update().all()
            )
            assert len(locked) == 8
            future = pool.submit(queue.claim, "free", lease_seconds=30)
            assert future.result(timeout=2).run_id == tasks[-1].run_id
            assert all(row.execution_count == 0 for row in locked)
    assert queue.claim("next", lease_seconds=30).run_id == tasks[0].run_id


def test_heartbeat_does_not_revive_a_lease_after_slow_checkout(admission_sessions, monkeypatch):
    queue, _ = queued(admission_sessions)
    clock = utc_now_iso()
    first = queue.claim("first", lease_seconds=5, now=clock)
    engine = admission_sessions.kw["bind"]

    def delay(*_):
        nonlocal clock
        clock = _deadline(clock, 6)

    monkeypatch.setattr(sql_queue, "utc_now_iso", lambda: clock)
    event.listen(engine, "checkout", delay)
    try:
        assert not queue.heartbeat(first.run_id, "first", execution_count=1, lease_seconds=30)
    finally:
        event.remove(engine, "checkout", delay)
    assert queue.get(first.run_id).lease_expires_at == first.lease_expires_at
    assert queue.claim("replacement", lease_seconds=30).execution_count == 2


def test_heartbeat_yields_to_busy_writer_and_retries_same_claim(admission_sessions):
    queue, _ = queued(admission_sessions)
    first = queue.claim("first", lease_seconds=30)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with admission_sessions.begin() as db:
            db.query(Record).filter_by(run_id=first.run_id).update(
                {Record.updated_at: Record.updated_at}
            )
            attempt = pool.submit(
                queue.heartbeat, first.run_id, "first", execution_count=1, lease_seconds=30
            )
            with pytest.raises(OperationalError):
                attempt.result(timeout=2)
    assert queue.get(first.run_id).heartbeat_at == first.heartbeat_at
    assert queue.heartbeat(first.run_id, "first", execution_count=1, lease_seconds=30)
    assert queue.get(first.run_id).execution_count == 1


@pytest.mark.parametrize("admission_sessions", ["postgres"], indirect=True)
def test_claim_does_not_reserve_neighbours(admission_sessions, monkeypatch):
    from app.application.agent_orchestrator import subtask_contract_migration as migration

    queue, tasks = queued(admission_sessions, 2)
    check = migration.block_unmigrated_candidate
    peers = []

    def observe(db, repository, candidate, *args, **kwargs):
        if candidate.run_id == tasks[0].run_id:
            peers.append(queue.claim("peer", lease_seconds=30, run_id=tasks[1].run_id))
        return check(db, repository, candidate, *args, **kwargs)

    monkeypatch.setattr(migration, "block_unmigrated_candidate", observe)
    assert queue.claim("first", lease_seconds=30).run_id == tasks[0].run_id
    assert [other.run_id for other in peers] == [tasks[1].run_id]


@pytest.mark.parametrize("admission_sessions", ["sqlite"], indirect=True)
def test_heartbeat_restores_pooled_writer_timeout(admission_sessions):
    queue, _ = queued(admission_sessions)
    first = queue.claim("first", lease_seconds=30)
    engine = admission_sessions.kw["bind"]
    restored = []

    def checkin(connection, _):
        restored.append(connection.execute("PRAGMA busy_timeout").fetchone()[0])

    with admission_sessions.begin() as db:
        db.query(Record).filter_by(run_id=first.run_id).update(
            {Record.updated_at: Record.updated_at}
        )
        with engine.connect() as other:
            budget = other.exec_driver_sql("PRAGMA busy_timeout").scalar_one()
        event.listen(engine, "checkin", checkin)
        try:
            with pytest.raises(OperationalError):
                queue.heartbeat(first.run_id, "first", execution_count=1, lease_seconds=30)
        finally:
            event.remove(engine, "checkin", checkin)
        assert restored == [budget]


@pytest.mark.parametrize("admission_sessions", ["postgres"], indirect=True)
@pytest.mark.parametrize("busy", ["run", "queue", "history"])
def test_locked_expiry_does_not_block_claim_or_expire_twice(admission_sessions, busy):
    from app.application.agent_orchestrator.run_models import AgentStep
    from app.db.models.agent import AgentRunRecord
    from app.db.models.task_lifecycle import TaskLifecycleRecord

    runs = SQLAlchemyAgentRunRepository(session_factory=admission_sessions)
    queue = sql_queue.SQLAlchemyTaskExecutionRepository(
        session_factory=admission_sessions, approval_timeout_seconds=1
    )

    def pending(label):
        step = AgentStep("write", "customers", "create", status="waiting_user", risk="high")
        run = AgentRun("owner", label, status="waiting_user", steps=[step])
        run.add_event("task.approval_required", data={"step_id": step.step_id})
        return queue.enqueue_waiting_approval(runs.save(run), approver="owner")

    locked = pending("busy")
    other = pending("other")
    ready = queue.enqueue(runs.save(AgentRun("owner", "ready", status="queued")))
    at = _deadline(utc_now_iso(), 60)
    before = queue.lifecycle(locked.run_id)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with admission_sessions.begin() as db:
            if busy == "history":
                row = db.query(TaskLifecycleRecord).filter_by(module="agent", task_id=locked.run_id)
            else:
                row = db.query(AgentRunRecord if busy == "run" else Record).filter_by(
                    run_id=locked.run_id
                )
            row.with_for_update().one()
            future = pool.submit(queue.claim, "worker", lease_seconds=30, now=at)
            assert future.result(timeout=2).run_id == ready.run_id
            assert queue.get(locked.run_id).state == "waiting_approval"
            assert queue.lifecycle(locked.run_id) == before
            assert "approval_timeout" not in runs.get(locked.run_id).metadata
            assert queue.get(other.run_id).last_error_code == "approval_timeout"
    for _ in range(2):
        assert queue.claim("retry", lease_seconds=30, now=at) is None
    assert queue.get(locked.run_id).last_error_code == "approval_timeout"
    assert runs.get(locked.run_id).metadata["approval_timeout"]["auto_approved"] is False
    history = queue.lifecycle(locked.run_id)["history"]
    assert sum(entry.get("code") == "approval_timeout" for entry in history) == 1
    assert queue.get(ready.run_id).execution_count == 1


@pytest.mark.parametrize("admission_sessions", ["postgres"], indirect=True)
def test_direct_late_decision_never_uses_background_deferral(admission_sessions, monkeypatch):
    runs = SQLAlchemyAgentRunRepository(session_factory=admission_sessions)
    queue = sql_queue.SQLAlchemyTaskExecutionRepository(
        session_factory=admission_sessions, approval_timeout_seconds=0
    )
    pending = runs.save(AgentRun("owner", "approve", status="waiting_user"))
    queue.enqueue_waiting_approval(pending, approver="owner")

    def unexpected(*args, **kwargs):
        pytest.fail("a direct decision must never skip the original row")

    monkeypatch.setattr(sql_queue, "_try_lock_expiry_rows", unexpected)
    assert queue.resolve_approval(pending.run_id, "approve", "owner") is None
    assert queue.get(pending.run_id).last_error_code == "approval_timeout"
    assert queue.get(pending.run_id).execution_count == 0


@pytest.mark.parametrize("admission_sessions", ["postgres"], indirect=True)
@pytest.mark.parametrize("recover", [False, True])
def test_claim_skips_busy_history_without_spending_attempt(admission_sessions, recover):
    from app.db.models.task_lifecycle import TaskLifecycleRecord

    queue, tasks = queued(admission_sessions, 2)
    first, second = tasks
    if recover:
        original = queue.claim("original", lease_seconds=3, run_id=first.run_id)
        assert queue.mark_open_effect(
            first.run_id, "write", owner_id="original", execution_count=original.execution_count
        )
    before = queue.get(first.run_id).to_dict()
    history = queue.lifecycle(first.run_id)
    at = _deadline(utc_now_iso(), 10)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with admission_sessions.begin() as db:
            db.query(TaskLifecycleRecord).filter_by(
                module="agent", task_id=first.run_id
            ).with_for_update().one()
            future = pool.submit(queue.claim, "peer", lease_seconds=30, now=at)
            assert future.result(timeout=2).run_id == second.run_id
            assert queue.get(first.run_id).to_dict() == before
            assert queue.lifecycle(first.run_id) == history
    result = queue.claim("next", lease_seconds=30, now=at)
    if recover:
        assert result is None
        assert queue.get(first.run_id).state == "unknown"
        assert queue.lifecycle(first.run_id)["effects"] == history["effects"]
    else:
        assert result.run_id == first.run_id and result.execution_count == 1


@pytest.mark.parametrize("admission_sessions", ["sqlite"], indirect=True)
@pytest.mark.parametrize("expiry", [False, True])
def test_background_claim_yields_to_sqlite_writer(admission_sessions, expiry):
    queue, tasks = queued(admission_sessions)
    if expiry:
        runs = SQLAlchemyAgentRunRepository(session_factory=admission_sessions)
        pending = runs.save(AgentRun("owner", "review", status="waiting_user"))
        queue.enqueue_waiting_approval(pending, approver="owner")
    at = _deadline(utc_now_iso(), 172800)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with admission_sessions.begin() as db:
            db.query(Record).update({Record.updated_at: Record.updated_at})
            future = pool.submit(queue.claim, "poll", lease_seconds=30, now=at)
            with pytest.raises(OperationalError):
                future.result(timeout=2)
    assert queue.get(tasks[0].run_id).execution_count == 0
    if expiry:
        assert queue.get(pending.run_id).state == "waiting_approval"
    result = queue.claim("retry", lease_seconds=30, now=at)
    assert result.run_id == tasks[0].run_id and result.execution_count == 1
    if expiry:
        assert queue.get(pending.run_id).last_error_code == "approval_timeout"


@pytest.mark.parametrize("delay_at", ["checkout", "history"])
def test_expired_worker_cannot_open_effect_after_storage_wait(
    admission_sessions, monkeypatch, delay_at
):
    queue, _ = queued(admission_sessions)
    clock = utc_now_iso()
    first = queue.claim("first", lease_seconds=5, now=clock)
    before = queue.lifecycle(first.run_id)
    engine = admission_sessions.kw["bind"]

    def delay(*args):
        nonlocal clock
        if delay_at == "checkout" or "task_lifecycle_records" in args[2]:
            clock = first.lease_expires_at

    monkeypatch.setattr(sql_queue, "utc_now_iso", lambda: clock)
    hook = "checkout" if delay_at == "checkout" else "after_cursor_execute"
    event.listen(engine, hook, delay)
    try:
        assert not queue.mark_open_effect(
            first.run_id, "late-write", owner_id="first", execution_count=first.execution_count
        )
    finally:
        event.remove(engine, hook, delay)
    assert clock == first.lease_expires_at
    assert queue.get(first.run_id).to_dict() == first.to_dict()
    assert queue.lifecycle(first.run_id) == before


@pytest.mark.parametrize("admission_sessions", ["postgres"], indirect=True)
def test_busy_history_window_does_not_starve_later_chat(admission_sessions):
    from app.db.models.task_lifecycle import TaskLifecycleRecord

    queue, tasks = queued(admission_sessions, 17)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with admission_sessions.begin() as db:
            locked = (
                db.query(TaskLifecycleRecord)
                .filter_by(module="agent")
                .filter(TaskLifecycleRecord.task_id.in_([task.run_id for task in tasks[:-1]]))
                .with_for_update()
                .all()
            )
            assert len(locked) == 16
            future = pool.submit(queue.claim, "peer", lease_seconds=30)
            claimed = future.result(timeout=2)
            assert claimed is not None and claimed.run_id == tasks[-1].run_id
            assert all(queue.get(task.run_id).execution_count == 0 for task in tasks[:-1])
    assert queue.claim("first", lease_seconds=30).run_id == tasks[0].run_id


@pytest.mark.parametrize("admission_sessions", ["postgres"], indirect=True)
def test_busy_scan_yields_when_poll_budget_is_spent(admission_sessions, monkeypatch):
    from app.db.models.task_lifecycle import TaskLifecycleRecord

    queue, tasks = queued(admission_sessions, 9)
    with admission_sessions.begin() as db:
        db.query(TaskLifecycleRecord).filter_by(module="agent").filter(
            TaskLifecycleRecord.task_id != tasks[-1].run_id
        ).with_for_update().all()
        with monkeypatch.context() as patch:
            ticks = iter([0.0, 1.0])
            patch.setattr(sql_queue, "monotonic", lambda: next(ticks))
            assert queue.claim("busy", lease_seconds=30) is None
        assert queue.claim("next", lease_seconds=30).run_id == tasks[-1].run_id


@pytest.mark.parametrize("admission_sessions", ["postgres"], indirect=True)
def test_readable_invalid_receipts_still_use_claim_window(admission_sessions):
    from app.db.models.task_lifecycle import TaskLifecycleRecord

    queue, tasks = queued(admission_sessions, 9)
    with admission_sessions.begin() as db:
        db.query(TaskLifecycleRecord).filter_by(module="agent").filter(
            TaskLifecycleRecord.task_id != tasks[-1].run_id
        ).update({"body_json": '{"effects":42}'})
    assert queue.claim("first", lease_seconds=30) is None
    assert queue.claim("next", lease_seconds=30).run_id == tasks[-1].run_id
    assert all(queue.get(task.run_id).execution_count == 0 for task in tasks[:-1])


def test_http_fixture_retries_the_same_claim_after_writer_contention(admission_sessions):
    from unittest.mock import Mock

    from tests.fixtures.xiaox_http_runtime import renew_http_claim

    queue, _ = queued(admission_sessions)
    first = queue.claim("original", lease_seconds=30)
    stop = Mock()
    with admission_sessions.begin() as db:
        db.query(Record).filter_by(run_id=first.run_id).update(
            {Record.updated_at: Record.updated_at}
        )

        def tick(delay):
            if stop.wait.call_count == 2:
                assert 0 < delay < 4
                db.rollback()
            return stop.wait.call_count >= 3

        stop.wait.side_effect = tick
        renew_http_claim(queue, first, "original", stop)
    saved = queue.get(first.run_id)
    assert saved.lease_owner == first.lease_owner
    assert saved.execution_count == first.execution_count
    assert saved.lease_expires_at > first.lease_expires_at


def test_http_fixture_renewal_propagates_non_lock_errors_and_stops_on_lost_claim():
    from unittest.mock import Mock

    from tests.fixtures.xiaox_http_runtime import renew_http_claim

    queue, execution, stop = Mock(), Mock(), Mock()
    stop.wait.side_effect = [False, False, True]
    queue.heartbeat.side_effect = [
        OperationalError("BEGIN IMMEDIATE", {}, RuntimeError("storage unavailable")),
        False,
    ]
    with pytest.raises(OperationalError, match="storage unavailable"):
        renew_http_claim(queue, execution, "original", stop)
    renew_http_claim(queue, execution, "original", stop)
    assert stop.wait.call_count == queue.heartbeat.call_count == 2
