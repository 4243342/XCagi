"""Original queue claims must progress when unrelated work is stalled."""

from __future__ import annotations

import json
import threading
from types import SimpleNamespace

import pytest
from sqlalchemy.exc import InterfaceError

from app.application.agent_orchestrator import (
    subtask_contract_migration,
    task_dispatcher,
    task_execution_sql_repository,
)
from app.application.agent_orchestrator.run_models import AgentRun, utc_now_iso
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_orchestrator.task_dispatcher import AgentTaskDispatcher
from app.application.agent_orchestrator.task_execution_models import _deadline
from app.application.agent_orchestrator.task_execution_sql_repository import (
    SQLAlchemyTaskExecutionRepository,
)
from app.db.models.agent import AgentRunRecord, AgentTaskExecutionRecord
from app.domain.task_lifecycle.control import SessionBook
from app.domain.task_lifecycle.subtask_contract import SubtaskContractError
from tests.fixtures.task_admission import admission_sessions as admission_sessions


def test_slow_preflight_does_not_spend_new_worker_lease(admission_sessions, monkeypatch):
    runs = SQLAlchemyAgentRunRepository(session_factory=admission_sessions)
    queue = SQLAlchemyTaskExecutionRepository(session_factory=admission_sessions)
    run = runs.save(AgentRun("owner", "你好", status="queued"))
    queue.enqueue(run)
    clock = utc_now_iso()
    original = subtask_contract_migration.migrate_queued_subtasks

    def delayed_preflight(*args, **kwargs):
        nonlocal clock
        result = original(*args, **kwargs)
        clock = _deadline(clock, 39)
        return result

    monkeypatch.setattr(task_execution_sql_repository, "utc_now_iso", lambda: clock)
    monkeypatch.setattr(subtask_contract_migration, "migrate_queued_subtasks", delayed_preflight)
    first = queue.claim("original", lease_seconds=15)
    assert first.heartbeat_at == clock
    assert first.lease_expires_at == _deadline(clock, 15)
    assert queue.claim("other", lease_seconds=15, now=clock) is None
    assert queue.get(run.run_id).execution_count == 1


def test_slow_claim_sweep_renews_earlier_workers(admission_sessions, monkeypatch):
    runs = SQLAlchemyAgentRunRepository(session_factory=admission_sessions)
    queue = SQLAlchemyTaskExecutionRepository(session_factory=admission_sessions)
    tasks = [runs.save(AgentRun("owner", f"task-{i}", status="queued")) for i in range(3)]
    for i, task in enumerate(tasks):
        queue.enqueue(task, priority=i)
    dispatcher = AgentTaskDispatcher(
        run_repository=runs,
        execution_repository=queue,
        max_workers=3,
        lease_seconds=3,
        heartbeat_seconds=1,
        poll_seconds=10,
    )
    release = threading.Event()
    monkeypatch.setattr(dispatcher, "_execute_claim", lambda *_: release.wait(30))
    monkeypatch.setattr(dispatcher, "_recover_outcomes", lambda: None)
    monkeypatch.setattr(dispatcher, "_diagnose_runs", lambda: None)
    clock = utc_now_iso()
    elapsed = 0
    original = subtask_contract_migration.migrate_queued_subtasks

    def delayed(*args, **kwargs):
        nonlocal elapsed, clock
        result = original(*args, **kwargs)
        elapsed += 2
        clock = _deadline(clock, 2)
        return result

    monkeypatch.setattr(task_dispatcher, "time", SimpleNamespace(monotonic=lambda: elapsed))
    monkeypatch.setattr(task_execution_sql_repository, "utc_now_iso", lambda: clock)
    monkeypatch.setattr(subtask_contract_migration, "migrate_queued_subtasks", delayed)
    try:
        dispatcher._dispatch_available()
        assert dispatcher.snapshot()["active_count"] == 3
        monkeypatch.setattr(subtask_contract_migration, "migrate_queued_subtasks", original)
        assert queue.claim("peer", lease_seconds=3, now=clock) is None
        for task in tasks:
            saved = queue.get(task.run_id)
            assert saved.lease_expires_at > clock
            assert saved.execution_count == 1 and saved.recovery_count == 0
    finally:
        release.set()
        dispatcher.stop()


@pytest.mark.parametrize("fault", [False, True])
def test_coordinator_sleep_respects_live_lease(admission_sessions, monkeypatch, fault):
    runs = SQLAlchemyAgentRunRepository(session_factory=admission_sessions)
    queue = SQLAlchemyTaskExecutionRepository(session_factory=admission_sessions)
    task = runs.save(AgentRun("owner", "active", status="queued"))
    queue.enqueue(task)
    dispatcher = AgentTaskDispatcher(
        run_repository=runs,
        execution_repository=queue,
        max_workers=1,
        lease_seconds=3,
        heartbeat_seconds=1,
        poll_seconds=10,
    )
    release = threading.Event()
    monkeypatch.setattr(dispatcher, "_execute_claim", lambda *_: release.wait(30))
    monkeypatch.setattr(dispatcher, "_recover_outcomes", lambda: None)
    monkeypatch.setattr(dispatcher, "_diagnose_runs", lambda: None)
    elapsed = 0.0
    monkeypatch.setattr(task_dispatcher, "time", SimpleNamespace(monotonic=lambda: elapsed))
    waits = []

    def wait(timeout):
        waits.append(timeout)
        if len(waits) > 1:
            return
        dispatcher._stop.set()
        release.set()
        dispatcher._active[task.run_id].thread.join(2)

    def outage():
        raise InterfaceError(None, None, ConnectionError("disconnected"))

    try:
        dispatcher._dispatch_available()
        elapsed = 0.75
        monkeypatch.setattr(dispatcher._wake, "wait", wait)
        if fault:
            monkeypatch.setattr(dispatcher, "_dispatch_available", outage)
        dispatcher._run_loop()
        assert waits == pytest.approx([0.25])
    finally:
        release.set()
        dispatcher.stop()


def _historical_child(runs, queue, sessions, index):
    old = runs.save(AgentRun("owner", f"legacy-{index}", status="queued"))
    # Original SQL rows predating frozen child contracts.
    with sessions.begin() as db:
        row = db.get(AgentRunRecord, old.run_id)
        payload = json.loads(row.payload_json)
        payload["metadata"]["runtime_context"] = {"parent_run_id": "original-parent"}
        row.payload_json = json.dumps(payload)
    return queue.enqueue(old, priority=0)


@pytest.mark.parametrize("fault", ["unavailable", "conflict"])
def test_resume_preflight_cannot_starve_independent_queue_tail(
    admission_sessions, monkeypatch, fault
):
    runs = SQLAlchemyAgentRunRepository(session_factory=admission_sessions)
    queue = SQLAlchemyTaskExecutionRepository(session_factory=admission_sessions)
    legacy = [_historical_child(runs, queue, admission_sessions, i) for i in range(8)]
    next_run = runs.save(AgentRun("owner", "你好", status="queued"))
    queue.enqueue(next_run)
    touched = []

    def unavailable(_repo, identity):
        touched.append(identity)
        if fault == "conflict":
            raise SubtaskContractError("subtask_migration_conflict", "CAS lost")
        raise ValueError("unavailable")

    monkeypatch.setattr(subtask_contract_migration, "migrate_unstarted_subtask", unavailable)
    now = utc_now_iso()
    assert queue.claim("first", lease_seconds=60, now=now) is None
    assert set(touched) == {row.run_id for row in legacy}
    claimed = queue.claim("next", lease_seconds=60, now=now)
    assert claimed is not None and claimed.run_id == next_run.run_id
    assert claimed.execution_count == 1
    for original in legacy:
        saved = queue.get(original.run_id)
        assert saved.state == "queued" and not saved.lease_owner
        assert saved.execution_count == saved.recovery_count == 0
        assert saved.available_at > now
        assert not runs.get(original.run_id).metadata.get("subtask_contract")
    assert len(touched) == 8
    assert queue.claim("later", lease_seconds=60, now=saved.available_at) is None
    assert len(touched) == 16


@pytest.mark.parametrize("state", ["running", "waiting_approval"])
def test_old_preflight_cannot_defer_a_new_lease_or_approval(admission_sessions, state):
    runs = SQLAlchemyAgentRunRepository(session_factory=admission_sessions)
    queue = SQLAlchemyTaskExecutionRepository(session_factory=admission_sessions)
    original = _historical_child(runs, queue, admission_sessions, 0)
    with admission_sessions.begin() as db:
        row = db.get(AgentTaskExecutionRecord, original.run_id)
        changed = {"state": state}
        if state == "running":
            changed.update(lease_owner="other-worker", execution_count=1)
        db.query(AgentTaskExecutionRecord).filter_by(run_id=original.run_id).update(
            changed, synchronize_session=False
        )
        assert row.state == "queued"  # simulate a stale candidate after preflight
        assert subtask_contract_migration.block_unmigrated_candidate(
            db,
            queue,
            row,
            SessionBook(db),
            {row.run_id: "subtask_migration_unavailable"},
            current=utc_now_iso(),
            owner_id="stale-observer",
        )
    actual = queue.get(original.run_id)
    assert actual.state == state
    assert actual.available_at == original.available_at
    assert actual.updated_at == original.updated_at
    assert actual.lease_owner == ("other-worker" if state == "running" else "")


@pytest.mark.parametrize("stall", ["learning", "outcome", "driver"])
def test_only_worker_available_after_queue_driver_or_observer_fault(
    admission_sessions, monkeypatch, stall
):
    runs = SQLAlchemyAgentRunRepository(session_factory=admission_sessions)
    queue = SQLAlchemyTaskExecutionRepository(session_factory=admission_sessions)
    first = runs.save(AgentRun("owner", "first", status="queued"))
    second = runs.save(AgentRun("owner", "你好", status="queued"))
    queue.enqueue(first)
    entered, release, settled = (threading.Event() for _ in range(3))
    deliveries = []

    def execute(run_id, **_):
        deliveries.append(run_id)
        current = runs.get(run_id)
        current.status = "running"
        current = runs.save(current)
        current.status = "completed"
        return runs.save(current)

    def hold(kind):
        if kind == stall and not entered.is_set():
            entered.set()
            release.wait(30)

    dispatcher = AgentTaskDispatcher(
        execution_repository=queue,
        run_repository=runs,
        max_workers=1,
        poll_seconds=0.02,
        orchestrator_factory=lambda _: SimpleNamespace(execute_dispatched_run=execute),
    )
    monkeypatch.setattr(dispatcher, "_recover_outcomes", lambda: None)
    monkeypatch.setattr(dispatcher, "_diagnose_runs", lambda: None)
    monkeypatch.setattr(
        "app.application.agent_orchestrator.recovery_learning.observe_recovery_learning",
        lambda *_: hold("learning"),
    )
    monkeypatch.setattr(
        "app.application.enterprise_cognition.outcomes.recover_terminal_outcome",
        lambda *_, **__: hold("outcome"),
    )
    claim, finish = queue.claim, queue.finish

    def fail_once(*args, **kwargs):
        if stall == "driver" and not entered.is_set():
            entered.set()
            raise InterfaceError(None, None, ConnectionError("driver disconnected"))
        return claim(*args, **kwargs)

    def observe_finish(*args, **kwargs):
        row = finish(*args, **kwargs)
        if row and row.run_id == second.run_id:
            settled.set()
        return row

    monkeypatch.setattr(queue, "claim", fail_once)
    monkeypatch.setattr(queue, "finish", observe_finish)
    try:
        dispatcher.start()
        assert entered.wait(10)
        if stall != "driver":
            assert queue.get(first.run_id).state == "succeeded"
        queue.enqueue(second)
        dispatcher.notify()
        assert settled.wait(3), dispatcher.snapshot()
        assert dispatcher.snapshot()["running"]
        assert deliveries == [first.run_id, second.run_id]
        for run in (first, second):
            row = queue.get(run.run_id)
            assert row.state == "succeeded" and row.execution_count == 1
            assert not row.lease_owner and not row.recovery_count
    finally:
        release.set()
        dispatcher.stop(timeout=5)


def test_single_claim_finishes_observers_before_returning_storage(admission_sessions, monkeypatch):
    runs = SQLAlchemyAgentRunRepository(session_factory=admission_sessions)
    queue = SQLAlchemyTaskExecutionRepository(session_factory=admission_sessions)
    run = runs.save(AgentRun("owner", "你好", status="queued"))
    queue.enqueue(run)
    claimed = queue.claim("single-worker", lease_seconds=60)
    caller = threading.current_thread()
    observed = []

    def execute(run_id, **_):
        current = runs.get(run_id)
        current.status = "running"
        current = runs.save(current)
        current.status = "completed"
        return runs.save(current)

    dispatcher = AgentTaskDispatcher(
        execution_repository=queue,
        run_repository=runs,
        orchestrator_factory=lambda _: SimpleNamespace(execute_dispatched_run=execute),
    )
    monkeypatch.setattr(
        "app.application.agent_orchestrator.recovery_learning.observe_recovery_learning",
        lambda *_: observed.append(("learn", threading.current_thread())),
    )
    monkeypatch.setattr(
        "app.application.enterprise_cognition.outcomes.recover_terminal_outcome",
        lambda *_, **__: observed.append(("outcome", threading.current_thread())),
    )
    dispatcher._execute_claim(claimed, "single-worker")
    assert queue.get(run.run_id).state == "succeeded"
    assert observed == [("learn", caller), ("outcome", caller)]
    assert dispatcher.snapshot()["recovery_readbacks"] == 0
