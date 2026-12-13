"""Real run storage, control CAS and execution checkpoints share one state path."""

from __future__ import annotations

import asyncio
import copy

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.application.agent_orchestrator.run_lifecycle import RunLifecycleMixin
from app.application.agent_orchestrator.run_models import AgentRun, AgentStep
from app.application.agent_orchestrator.run_repository import InMemoryAgentRunRepository
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_orchestrator.worker_repository import WorkerLeaseLost
from tests.test_application.test_agent_task_admission import (
    admission_sessions as admission_sessions,
)


@pytest.fixture(params=["memory", "sqlite"])
def repository(request, tmp_path):
    if request.param == "memory":
        yield InMemoryAgentRunRepository()
        return
    engine = create_engine(f"sqlite:///{tmp_path / 'resume.db'}")
    try:
        yield SQLAlchemyAgentRunRepository(session_factory=sessionmaker(bind=engine))
    finally:
        engine.dispose()


class Lifecycle(RunLifecycleMixin):
    def __init__(self, repository):
        self._repo = repository
        self.executed = []

    def _execute_ready_steps(self, run, *, runtime_context, approved_step_id=""):
        self.executed.append((run.run_id, run.status, self._repo.get(run.run_id).status))
        run.status = "completed"
        run.add_event("run.completed")

    @staticmethod
    def _release_browser_run_resources(run, *, runtime_context=None):
        pass

    @staticmethod
    def _cancel_queued_execution(run_id):
        pass


def state_history(run):
    return [
        event.data["to_status"] for event in run.events if event.event_type == "run.state_changed"
    ]


def test_memory_resume_rolls_back_command_run_task_and_queue_then_retries(monkeypatch):
    from app.application.agent_orchestrator.task_execution_repository import (
        InMemoryTaskExecutionRepository,
    )

    repository = InMemoryAgentRunRepository()
    queue = InMemoryTaskExecutionRepository(run_repository=repository)
    service = Lifecycle(repository)
    run = repository.save(AgentRun("owner", "retry memory publication", status="queued"))
    queue.enqueue(run, requested_by="owner")
    before = service.pause_run(run.run_id, requested_by="owner")
    queue.transition(run.run_id, "paused")
    command_before = repository.latest_task_control(run.run_id).to_dict()
    queue_before = queue.get(run.run_id).to_dict()
    original = queue.enqueue

    def fail_after_enqueue(*args, **kwargs):
        original(*args, **kwargs)
        raise RuntimeError("queue interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(queue, "enqueue", fail_after_enqueue)
        with pytest.raises(RuntimeError, match="queue interrupted"):
            service.resume_run(run.run_id, requested_by="owner", execution_queue=queue)
    assert repository.get(run.run_id).to_dict() == before.to_dict()
    assert repository.latest_task_control(run.run_id).to_dict() == command_before
    assert queue.get(run.run_id).to_dict() == queue_before
    for _ in range(2):
        assert (
            service.resume_run(run.run_id, requested_by="owner", execution_queue=queue).status
            == "queued"
        )
    commands = [row for row in repository._commands.values() if row.action == "resume"]
    assert len(commands) == 1 and commands[0].status == "applied"
    assert queue.claim("one-worker", run_id=run.run_id, lease_seconds=60)
    assert queue.claim("second-worker", run_id=run.run_id, lease_seconds=60) is None
    assert queue.get(run.run_id).execution_count == 1 and not service.executed


@pytest.mark.parametrize("first_write", ["claim", "command"])
@pytest.mark.parametrize("control", ["pause", "cancel"])
def test_sync_employee_claim_and_control_serialize_on_original_run(
    admission_sessions, first_write, control
):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from sqlalchemy import event
    from sqlalchemy.exc import OperationalError

    from app.application.agent_orchestrator.run_models import ToolCall, utc_now_iso
    from app.db.models.agent import AgentTaskCommandRecord

    repo = SQLAlchemyAgentRunRepository(session_factory=admission_sessions)
    pending = AgentRun("owner", "synchronous employee delivery", status="running")
    step = AgentStep("employee", "employee", "execute", params={"employee_id": "clerk"})
    call = ToolCall(step.step_id, step.node_id, step.tool_id, step.action, params=step.params)
    pending.steps, pending.tool_calls = [step], [call]
    original = repo.save(pending)
    claimed = copy.deepcopy(original)
    claimed.steps[0].status = "running"
    claimed.steps[0].started_at = utc_now_iso()
    claimed.steps[0].attempt_count = 1

    engine = admission_sessions.kw["bind"]
    first_sessions = sessionmaker(bind=engine)
    contender_sessions = sessionmaker(bind=engine)
    first = SQLAlchemyAgentRunRepository(session_factory=first_sessions, auto_create=False)
    contender = SQLAlchemyAgentRunRepository(session_factory=contender_sessions, auto_create=False)
    holding, release = Event(), Event()

    @event.listens_for(first_sessions, "before_commit")
    def hold_uncommitted_change(db):
        db.flush()
        holding.set()
        assert release.wait(10), "test failed to release first writer"

    @event.listens_for(contender_sessions, "after_begin")
    def limit_lock_wait(_db, _tx, conn):
        if conn.dialect.name == "postgresql":
            conn.exec_driver_sql("SET LOCAL lock_timeout = '250ms'")
        else:
            conn.exec_driver_sql("PRAGMA busy_timeout = 250")

    def write(repository, operation):
        if operation == "command":
            return repository.request_task_control(original.run_id, control, requested_by="owner")
        return repository.save_if_unchanged(claimed, original, require_uncontrolled=True)

    second_write = "command" if first_write == "claim" else "claim"
    with ThreadPoolExecutor(max_workers=1) as pool:
        first_result = pool.submit(write, first, first_write)
        try:
            assert holding.wait(10)
            assert repo.latest_task_control(original.run_id) is None
            assert repo.get(original.run_id).to_dict() == original.to_dict()
            with pytest.raises(OperationalError) as lock_failure:
                write(contender, second_write)
            db_error = lock_failure.value.orig
            if engine.dialect.name == "postgresql":
                assert db_error.sqlstate == "55P03"
            else:
                assert db_error.sqlite_errorcode == 5  # SQLITE_BUSY
        finally:
            release.set()
        committed = first_result.result(timeout=10)

    retried = write(contender, second_write)
    acquired, command = (committed, retried) if first_write == "claim" else (retried, committed)
    assert acquired is (first_write == "claim")
    assert (command.action, command.status, command.requested_by) == (control, "requested", "owner")
    assert repo.latest_task_control(original.run_id).command_id == command.command_id
    expected = claimed if acquired else original
    assert repo.get(original.run_id).to_dict() == expected.to_dict()
    assert not repo.save_if_unchanged(expected, expected, require_uncontrolled=True)
    assert repo.get(original.run_id).to_dict() == expected.to_dict()
    with admission_sessions() as db:
        assert db.query(AgentTaskCommandRecord).filter_by(run_id=original.run_id).count() == 1


@pytest.mark.parametrize(
    "queue_state,pending",
    [
        ("cancelled", None),
        ("succeeded", None),
        ("paused", "cancel"),
        ("paused", "pause"),
        ("paused", None),
    ],
)
def test_sql_resume_preserves_queue_and_control_receipts(admission_sessions, queue_state, pending):
    from sqlalchemy import select

    from app.application.agent_orchestrator.approval_grant import ApprovalGrantError
    from app.application.agent_orchestrator.task_execution_sql_repository import (
        SQLAlchemyTaskExecutionRepository,
    )
    from app.db.models.agent import AgentTaskCommandRecord

    runs = SQLAlchemyAgentRunRepository(session_factory=admission_sessions)
    queue = SQLAlchemyTaskExecutionRepository(session_factory=admission_sessions)
    service = Lifecycle(runs)
    run = runs.save(AgentRun("owner", "resume original task", status="queued"))
    queue.enqueue(run, requested_by="owner")
    if queue_state == "succeeded":
        claim = queue.claim("original-worker", run_id=run.run_id, lease_seconds=60)
        assert claim is not None
        assert (
            queue.finish(
                run.run_id, "original-worker", queue_state, execution_count=claim.execution_count
            ).state
            == queue_state
        )
    else:
        assert queue.transition(run.run_id, queue_state).state == queue_state
    service.pause_run(run.run_id, requested_by="owner")
    if pending is not None:
        runs.request_task_control(run.run_id, pending, requested_by="owner")

    def snapshot():
        table = AgentTaskCommandRecord.__table__
        with admission_sessions() as db:
            commands = db.execute(
                select(table).where(table.c.run_id == run.run_id).order_by(table.c.command_id)
            ).all()
        return (
            runs.get(run.run_id).to_dict(),
            runs.get_task(user_id="owner", task_id=run.run_id, tenant_id="").to_dict(),
            queue.get(run.run_id).to_dict(),
            queue.lifecycle(run.run_id),
            commands,
        )

    before = snapshot()
    if pending is not None or queue_state != "paused":
        with pytest.raises(ApprovalGrantError):
            service.resume_run(run.run_id, requested_by="owner", execution_queue=queue)
        assert snapshot() == before
        assert queue.claim("unexpected-worker", run_id=run.run_id, lease_seconds=60) is None
        return

    for _ in range(2):
        assert (
            service.resume_run(run.run_id, requested_by="owner", execution_queue=queue).status
            == "queued"
        )
    assert len(snapshot()[-1]) == len(before[-1]) + 1
    command = runs.latest_task_control(run.run_id)
    assert (command.action, command.status) == ("resume", "applied")
    assert queue.claim("first-worker", run_id=run.run_id, lease_seconds=60) is not None
    assert queue.claim("second-worker", run_id=run.run_id, lease_seconds=60) is None


def test_memory_resume_preserves_newer_cancel_and_rejects_foreign_queue():
    from app.application.agent_orchestrator.approval_grant import ApprovalGrantError
    from app.application.agent_orchestrator.task_execution_repository import (
        InMemoryTaskExecutionRepository,
    )

    repository = InMemoryAgentRunRepository()
    queue = InMemoryTaskExecutionRepository(run_repository=repository)
    service = Lifecycle(repository)
    run = repository.save(AgentRun("owner", "pending cancellation", status="paused"))
    cancel = repository.request_task_control(run.run_id, "cancel", requested_by="owner")
    wrong = InMemoryTaskExecutionRepository(run_repository=InMemoryAgentRunRepository())
    for candidate in (wrong, queue):
        with pytest.raises(ApprovalGrantError):
            service.resume_run(run.run_id, requested_by="owner", execution_queue=candidate)
        assert candidate.get(run.run_id) is None
    assert repository.latest_task_control(run.run_id).to_dict() == cancel.to_dict()
    assert repository.get(run.run_id).to_dict() == run.to_dict()


@pytest.mark.parametrize(
    "waiting,queue_state",
    [
        ("waiting_user", "waiting_approval"),
        ("waiting_input", "waiting_input"),
        ("waiting_auth", "waiting_auth"),
    ],
)
def test_memory_resume_restores_existing_waiting_queue(waiting, queue_state):
    from app.application.agent_orchestrator.task_execution_repository import (
        InMemoryTaskExecutionRepository,
    )

    repository = InMemoryAgentRunRepository()
    queue = InMemoryTaskExecutionRepository(run_repository=repository)
    service = Lifecycle(repository)
    run = repository.save(AgentRun("owner", "retain historical wait", status=waiting))
    queue.enqueue(run, requested_by="owner")
    queue.transition(run.run_id, "paused")
    service.pause_run(run.run_id, requested_by="owner")
    result = service.resume_run(run.run_id, requested_by="owner", execution_queue=queue)
    assert result.status == waiting and queue.get(run.run_id).state == queue_state
    assert repository.latest_task_control(run.run_id).status == "applied" and not service.executed
    assert queue.claim("no-worker", run_id=run.run_id, lease_seconds=60) is None


@pytest.fixture
def paired_queue(repository):
    from app.application.agent_orchestrator.task_execution_repository import (
        InMemoryTaskExecutionRepository,
        SQLAlchemyTaskExecutionRepository,
    )

    if isinstance(repository, SQLAlchemyAgentRunRepository):
        return SQLAlchemyTaskExecutionRepository(session_factory=repository._session_factory)
    return InMemoryTaskExecutionRepository(run_repository=repository)


@pytest.mark.parametrize(
    "kind,expected",
    [
        ("clarification", "waiting_input"),
        ("native_input", "waiting_input"),
        ("token", "waiting_auth"),
        ("approval", "waiting_approval"),
    ],
)
def test_resume_keeps_original_wait_without_execution(repository, paired_queue, kind, expected):
    service = Lifecycle(repository)
    step = AgentStep("gate", "customers", "query", status="waiting_user")
    run = AgentRun("owner", "retain original wait", status="waiting_user", steps=[step])
    if kind == "clarification":
        step.tool_id, step.action = "clarify", "ask"
    elif kind == "native_input":
        run.metadata["xiaox_runtime"] = {"waiting_input": {"question": "Which customer?"}}
    elif kind == "token":
        step.output = {"requires_token": True}
    else:
        step.risk = "high"
    repository.save(run)
    paired_queue.enqueue(run, requested_by="owner")
    assert paired_queue.transition(run.run_id, expected).state == expected
    original = paired_queue.lifecycle(run.run_id)
    assert service.pause_run(run.run_id, requested_by="owner").status == "paused"
    result = service.resume_run(run.run_id, requested_by="owner", execution_queue=paired_queue)
    assert result.status == "waiting_user"
    assert paired_queue.get(run.run_id).state == expected
    history = paired_queue.lifecycle(run.run_id)
    assert history["history"][-1]["from"] == "paused"
    assert history["history"][-1]["to"] == expected
    if kind == "approval":
        assert history["approval_requested_at"] == original["approval_requested_at"]
    assert paired_queue.claim("worker", run_id=run.run_id, lease_seconds=60) is None
    assert not service.executed


def test_direct_pause_parks_original_queue_without_a_worker(repository, paired_queue):
    queue = paired_queue
    service = Lifecycle(repository)
    run = repository.save(AgentRun("owner", "pause without a worker", status="queued"))
    queue.enqueue(run, requested_by="owner")
    assert service.pause_run(run.run_id, requested_by="owner").status == "paused"
    assert queue.get(run.run_id).state == "paused"
    assert queue.claim("must-not-claim", run_id=run.run_id, lease_seconds=60) is None
    command = repository.latest_task_control(run.run_id)
    assert (command.status, command.requested_by) == ("applied", "owner")
    # A pre-upgrade pause could leave the same run claimable. Repair only its queue.
    paused = repository.get(run.run_id).to_dict()
    queue.enqueue(run, requested_by="owner")
    assert queue.get(run.run_id).state == "queued"
    assert service.pause_run(run.run_id, requested_by="operator").to_dict() == paused
    assert repository.latest_task_control(run.run_id).to_dict() == command.to_dict()
    assert queue.get(run.run_id).state == "paused"
    assert queue.claim("late-worker", run_id=run.run_id, lease_seconds=60) is None
    assert not service.executed


def test_pre_command_pause_repairs_only_the_historical_queue(repository, paired_queue):
    service = Lifecycle(repository)
    run = repository.save(AgentRun("owner", "retained historical pause", status="paused"))
    paired_queue.enqueue(run)
    assert service.pause_run(run.run_id, requested_by="owner").to_dict() == run.to_dict()
    assert repository.latest_task_control(run.run_id) is None
    assert paired_queue.get(run.run_id).state == "paused"


def test_pause_command_is_applied_before_post_commit_cleanup(repository, paired_queue, monkeypatch):
    service = Lifecycle(repository)
    run = repository.save(AgentRun("owner", "pause before worker cleanup", status="queued"))
    paired_queue.enqueue(run)

    def fail_after_commit(_run):
        raise RuntimeError("cleanup interrupted")

    monkeypatch.setattr(service, "_release_browser_run_resources", fail_after_commit)
    with pytest.raises(RuntimeError, match="cleanup interrupted"):
        service.pause_run(run.run_id, requested_by="owner")
    assert repository.get(run.run_id).status == paired_queue.get(run.run_id).state == "paused"
    command = repository.latest_task_control(run.run_id)
    assert command.status == "applied" and command.applied_at
    assert service.pause_run(run.run_id, requested_by="owner").status == "paused"
    assert repository.latest_task_control(run.run_id).to_dict() == command.to_dict()


def test_direct_pause_preserves_live_worker(repository, paired_queue):
    service = Lifecycle(repository)
    run = repository.save(AgentRun("owner", "pause while claimed", status="queued"))
    paired_queue.enqueue(run)
    claim = paired_queue.claim("original-worker", run_id=run.run_id, lease_seconds=60)
    assert claim is not None
    assert service.pause_run(run.run_id, requested_by="owner").status == "paused"
    assert paired_queue.get(run.run_id).to_dict() == claim.to_dict()
    assert (
        paired_queue.finish(
            run.run_id, "original-worker", "paused", execution_count=claim.execution_count
        ).state
        == "paused"
    )


def test_direct_pause_rolls_back_projection_then_retries(repository, paired_queue, monkeypatch):
    service = Lifecycle(repository)
    run = repository.save(AgentRun("owner", "pause with storage interruption", status="queued"))
    queued = paired_queue.enqueue(run)
    is_sql = isinstance(repository, SQLAlchemyAgentRunRepository)
    target = type(paired_queue) if is_sql else paired_queue
    method = "park_unclaimed_in_session" if is_sql else "transition"
    original = getattr(target, method)

    def fail_after_park(*args, **kwargs):
        original(*args, **kwargs)
        raise RuntimeError("pause interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(target, method, fail_after_park)
        with pytest.raises(RuntimeError, match="pause interrupted"):
            service.pause_run(run.run_id, requested_by="owner")
    assert repository.get(run.run_id).to_dict() == run.to_dict()
    assert paired_queue.get(run.run_id).to_dict() == queued.to_dict()
    assert repository.latest_task_control(run.run_id).status == "requested"
    assert service.pause_run(run.run_id, requested_by="owner").status == "paused"
    assert paired_queue.get(run.run_id).state == "paused"
    assert repository.latest_task_control(run.run_id).status == "applied"
    assert not service.executed


def test_resume_commits_queue_and_running_before_execution(repository):
    service = Lifecycle(repository)
    run = repository.save(AgentRun("owner", "resume same run", status="running"))
    assert service.pause_run(run.run_id, requested_by="owner").status == "paused"
    result = service.resume_run(run.run_id, requested_by="owner")
    if isinstance(repository, SQLAlchemyAgentRunRepository):
        from app.application.agent_orchestrator.task_execution_sql_repository import (
            SQLAlchemyTaskExecutionRepository,
        )

        queue = SQLAlchemyTaskExecutionRepository(session_factory=repository._session_factory)
        assert result.status == queue.get(run.run_id).state == "queued"
        assert not service.executed and state_history(result) == ["running", "paused", "queued"]
        return
    assert result.status == "completed"
    assert service.executed == [(run.run_id, "running", "running")]
    assert state_history(result) == ["running", "paused", "queued", "running", "completed"]


@pytest.mark.parametrize("waiting", ["waiting_user", "waiting_input", "waiting_auth"])
def test_pause_resume_preserves_the_original_wait(repository, waiting):
    service = Lifecycle(repository)
    run = repository.save(AgentRun("owner", "retain pending input", status=waiting))
    assert service.pause_run(run.run_id, requested_by="owner").status == "paused"
    result = service.resume_run(run.run_id, requested_by="owner")
    assert result.status == waiting
    assert not service.executed
    assert state_history(result) == [waiting, "paused", waiting]


@pytest.mark.parametrize("state", ["rejected", "timed_out", "unknown"])
def test_control_does_not_reopen_terminal_or_unknown_runs(repository, state):
    service = Lifecycle(repository)
    run = repository.save(AgentRun("owner", "stopped", status=state))
    for method in (service.pause_run, service.cancel_run, service.resume_run):
        result = method(run.run_id, requested_by="owner")
        assert result.status == state
        assert result.to_dict() == run.to_dict()
    assert repository.latest_task_control(run.run_id) is None
    assert not service.executed


def test_resume_cas_loses_to_concurrent_cancel_without_executing(repository, monkeypatch):
    service = Lifecycle(repository)
    run = repository.save(AgentRun("owner", "competing control", status="paused"))
    original = repository.save_if_unchanged

    def cancel_before_resume(candidate, previous):
        stopped = copy.deepcopy(previous)
        service._mark_controlled(stopped, "cancel", requested_by="owner")
        repository.save(stopped)
        return original(candidate, previous)

    if isinstance(repository, SQLAlchemyAgentRunRepository):
        from app.application.agent_orchestrator import resume_transaction

        commit_resume = resume_transaction.resume_and_enqueue

        def cancel_before_transaction(*args, **kwargs):
            service.cancel_run(run.run_id, requested_by="owner")
            return commit_resume(*args, **kwargs)

        monkeypatch.setattr(resume_transaction, "resume_and_enqueue", cancel_before_transaction)
    else:
        monkeypatch.setattr(repository, "save_if_unchanged", cancel_before_resume)
    result = service.resume_run(run.run_id, requested_by="owner")
    assert result.status == "cancelled"
    assert not service.executed
    assert "queued" not in state_history(result)
    command = repository.latest_task_control(run.run_id)
    if isinstance(repository, SQLAlchemyAgentRunRepository):
        assert (command.action, command.status) == ("cancel", "applied")
    else:
        assert command.status == "rejected"


@pytest.mark.parametrize("control,target", [("cancel", "cancelled"), ("pause", "paused")])
def test_control_between_resume_and_lease_cannot_execute(repository, monkeypatch, control, target):
    service = Lifecycle(repository)
    run = repository.save(AgentRun("owner", "cancel before execution", status="paused"))
    if isinstance(repository, SQLAlchemyAgentRunRepository):
        from app.application.agent_orchestrator import AgentOrchestrator
        from app.application.agent_orchestrator.task_dispatcher import AgentTaskDispatcher
        from app.application.agent_orchestrator.task_execution_sql_repository import (
            SQLAlchemyTaskExecutionRepository,
        )

        queue = SQLAlchemyTaskExecutionRepository(session_factory=repository._session_factory)
        result = service.resume_run(run.run_id, requested_by="owner", execution_queue=queue)
        assert result.status == "queued"
        claim = queue.claim("dispatcher", run_id=run.run_id, lease_seconds=60)
        assert claim is not None
        result = getattr(service, control + "_run")(run.run_id, requested_by="owner")
        assert result.status == target
        monkeypatch.setattr(
            AgentOrchestrator,
            "_execute_ready_steps",
            lambda *a, **kw: pytest.fail("stopped run executed"),
        )
        AgentTaskDispatcher(run_repository=repository, execution_repository=queue)._execute_claim(
            claim, "dispatcher"
        )
        assert repository.get(run.run_id).status == target
        assert queue.get(run.run_id).state == target and not service.executed
        return
    original = repository.save_if_unchanged
    intercepted = []

    def control_before_start(candidate, previous):
        if candidate.status == "running" and not intercepted:
            intercepted.append(candidate.run_id)
            stopped = repository.get(candidate.run_id)
            service._mark_controlled(stopped, control, requested_by="owner")
            repository.save(stopped)
        return original(candidate, previous)

    monkeypatch.setattr(repository, "save_if_unchanged", control_before_start)
    result = service.resume_run(run.run_id, requested_by="owner")
    assert result.status == target
    assert intercepted == [run.run_id]
    assert not service.executed
    assert state_history(result) == ["paused", "queued", target]
    assert "execution" not in result.metadata


def test_plan_confirmation_commits_queue_before_executing(repository, monkeypatch):
    from app.application.agent_orchestrator import AgentOrchestrator

    gate = AgentStep("confirm", "clarify", "ask", {"question": "Continue?"}, status="waiting_user")
    run = repository.save(AgentRun("owner", "confirm", status="waiting_user", steps=[gate]))
    service = AgentOrchestrator.__new__(AgentOrchestrator)
    service._repo = repository
    execution = Lifecycle(repository)
    monkeypatch.setattr(service, "_execute_ready_steps", execution._execute_ready_steps)
    monkeypatch.setattr(
        service, "_release_browser_run_resources", execution._release_browser_run_resources
    )
    result = service.continue_plan_confirmation(
        run.run_id, answered_by="owner", clarification_step_id=gate.step_id, confirmed=True
    )
    assert result.status == "completed"
    assert execution.executed == [(run.run_id, "running", "running")]
    assert state_history(result) == ["waiting_user", "queued", "running", "completed"]


def test_approval_rejection_is_a_terminal_decision_without_execution(repository, monkeypatch):
    from app.application.agent_orchestrator import AgentOrchestrator

    gate = AgentStep("write", "customers", "delete", {}, risk="high", status="waiting_user")
    run = repository.save(AgentRun("owner", "reject", status="waiting_user", steps=[gate]))
    service = AgentOrchestrator.__new__(AgentOrchestrator)
    service._repo = repository
    monkeypatch.setattr(service, "_release_browser_run_resources", lambda run: None)
    result = service.reject_waiting_step(run.run_id, rejector="owner", reason="scope denied")
    assert result.status == "rejected"
    assert result.metadata["approval_decision"]["decision"] == "rejected"
    assert not result.tool_calls
    assert state_history(result) == ["waiting_user", "rejected"]


@pytest.mark.parametrize("authority", ["missing", "replacement"])
@pytest.mark.parametrize("loss_at", ["execution", "control"])
def test_execution_lease_loss_never_writes_or_releases_original_scope(
    repository, monkeypatch, authority, loss_at
):
    service = Lifecycle(repository)
    run = repository.save(AgentRun("owner", "lost original execution", status="queued"))
    controls, released, authoritative = [], [], []
    failure = WorkerLeaseLost("original execution changed")

    def lose_authority():
        if authority == "missing":
            repository.clear()
        else:
            current = repository.get(run.run_id)
            current.status, current.error = "failed", "new owner failure"
            current.metadata["execution"] = {"state": "active", "owner_id": "replacement"}
            repository.save(current)
            authoritative.append(repository.get(run.run_id).to_dict())
        raise failure

    def execute(run, **_):
        run.status, run.error = "failed", "stale owner failure"
        if loss_at == "execution":
            lose_authority()

    def apply_control(run):
        controls.append(run.run_id)
        if loss_at == "control":
            lose_authority()
        return False

    monkeypatch.setattr(service, "_execute_ready_steps", execute)
    monkeypatch.setattr(service, "_apply_requested_control", apply_control)
    monkeypatch.setattr(
        service, "_release_browser_run_resources", RunLifecycleMixin._release_browser_run_resources
    )
    monkeypatch.setattr(
        "app.application.tools.mcp.registry.release_run_browser_sessions",
        lambda scope: released.append(scope),
    )
    with pytest.raises(WorkerLeaseLost) as caught:
        service._execute_with_durable_lease(run, runtime_context={})
    current = repository.get(run.run_id)
    assert (current.to_dict() if current else None) == (authoritative[0] if authoritative else None)
    assert caught.value is failure
    assert controls == ([] if loss_at == "execution" else [run.run_id])
    assert released == []


@pytest.mark.parametrize("error_type", [RuntimeError, asyncio.CancelledError])
def test_other_execution_errors_keep_control_idle_and_resource_cleanup(
    repository, monkeypatch, error_type
):
    service = Lifecycle(repository)
    run = repository.save(AgentRun("owner", "owned execution cleanup", status="queued"))
    controls, released = [], []
    failure = error_type("owned execution failed")

    def execute(run, **_):
        run.status, run.error = "failed", "original failure"
        raise failure

    monkeypatch.setattr(service, "_execute_ready_steps", execute)
    monkeypatch.setattr(
        service, "_apply_requested_control", lambda run: controls.append(run.run_id)
    )
    monkeypatch.setattr(
        service, "_release_browser_run_resources", RunLifecycleMixin._release_browser_run_resources
    )
    monkeypatch.setattr(
        "app.application.tools.mcp.registry.release_run_browser_sessions",
        lambda scope: released.append(scope),
    )
    with pytest.raises(error_type) as caught:
        service._execute_with_durable_lease(run, runtime_context={})
    current = repository.get(run.run_id)
    assert caught.value is failure
    assert controls == [run.run_id]
    assert [scope["run_id"] for scope in released] == [run.run_id]
    assert current.status == "failed" and current.error == "original failure"
    assert current.metadata["execution"]["state"] == "idle"


@pytest.mark.parametrize(
    ("action", "scope_field"),
    [("pause", "task_id"), ("cancel", "user_id"), ("resume", "tenant_id"), ("enqueue", "task_id")],
)
def test_queue_controls_require_the_original_run_identity(
    repository, paired_queue, action, scope_field
):
    from app.application.agent_orchestrator.task_execution_models import ExecutionIdentityConflict
    from app.db.models.agent import AgentTaskExecutionRecord

    service = Lifecycle(repository)
    run = repository.save(AgentRun("owner", "retain original receipt", status="queued"))
    paired_queue.enqueue(run)
    if action == "resume":
        assert service.pause_run(run.run_id, requested_by="owner").status == "paused"
    if isinstance(repository, SQLAlchemyAgentRunRepository):
        with repository.transaction() as db:
            setattr(db.get(AgentTaskExecutionRecord, run.run_id), scope_field, "different")
    else:
        with paired_queue._lock:
            setattr(paired_queue._rows[run.run_id], scope_field, "different")

    before = repository.get(run.run_id).to_dict()
    receipt = paired_queue.get(run.run_id).to_dict()
    lifecycle = paired_queue.lifecycle(run.run_id)
    with pytest.raises(ExecutionIdentityConflict):
        if action == "enqueue":
            paired_queue.enqueue(run)
        elif action == "resume":
            service.resume_run(run.run_id, requested_by="owner", execution_queue=paired_queue)
        else:
            getattr(service, action + "_run")(run.run_id, requested_by="owner")
    assert repository.get(run.run_id).to_dict() == before
    assert paired_queue.get(run.run_id).to_dict() == receipt
    assert paired_queue.lifecycle(run.run_id) == lifecycle
    if action in {"pause", "cancel"}:
        assert repository.latest_task_control(run.run_id).status == "rejected"
    assert not service.executed


def test_cancel_rolls_back_run_and_queue_together(repository, paired_queue, monkeypatch):
    service = Lifecycle(repository)
    run = repository.save(AgentRun("owner", "cancel rollback", status="queued"))
    queued = paired_queue.enqueue(run)
    target = type(paired_queue)
    method = "_transition" if isinstance(repository, SQLAlchemyAgentRunRepository) else "transition"
    original = getattr(target, method)

    def interrupt(*args, **kwargs):
        original(*args, **kwargs)
        raise RuntimeError("cancel interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(target, method, interrupt)
        with pytest.raises(RuntimeError, match="cancel interrupted"):
            service.cancel_run(run.run_id, requested_by="owner")
    assert repository.get(run.run_id).to_dict() == run.to_dict()
    assert paired_queue.get(run.run_id).to_dict() == queued.to_dict()
    assert repository.latest_task_control(run.run_id).status == "requested"
    assert service.cancel_run(run.run_id, requested_by="owner").status == "cancelled"
    assert paired_queue.get(run.run_id).state == "cancelled"
    assert repository.latest_task_control(run.run_id).status == "applied"


@pytest.mark.parametrize("receipt_state", ["succeeded", "unknown", "open_effect", "missing"])
def test_cancellation_honors_existing_business_receipts(repository, paired_queue, receipt_state):
    from app.application.agent_orchestrator.task_execution_models import ExecutionControlConflict
    from app.application.agent_orchestrator.task_models import run_outcome_uncertain
    from app.fastapi_routes.domains.agent.route_support import project_execution_failure

    service = Lifecycle(repository)
    run = repository.save(
        AgentRun("owner", "stop without replacing business evidence", status="queued")
    )
    if receipt_state != "missing":
        paired_queue.enqueue(run)
        lease = paired_queue.claim("worker", run_id=run.run_id, lease_seconds=60)
        assert lease is not None
        if receipt_state in {"unknown", "open_effect"}:
            assert paired_queue.mark_open_effect(
                run.run_id, "original-effect", owner_id="worker", execution_count=lease.execution_count
            )
        if receipt_state != "open_effect":
            assert paired_queue.finish(
                run.run_id, "worker", receipt_state, execution_count=lease.execution_count
            )
    if receipt_state == "succeeded":
        before = paired_queue.get(run.run_id)
        with pytest.raises(ExecutionControlConflict):
            service.cancel_run(run.run_id, requested_by="owner")
        assert paired_queue.get(run.run_id) == before
        assert repository.get(run.run_id).to_dict() == run.to_dict()
        assert repository.latest_task_control(run.run_id).status == "rejected"
        return

    stopped = service.cancel_run(run.run_id, requested_by="owner")
    assert stopped.status == "cancelled"
    assert repository.latest_task_control(run.run_id).status == "applied"
    receipt = paired_queue.get(run.run_id)
    if receipt_state == "missing":
        assert receipt is None
    else:
        assert receipt.state == "unknown"
        assert "original-effect" in paired_queue.lifecycle(run.run_id)["effects"]
        public_run = project_execution_failure(stopped, receipt)
        assert public_run.metadata["reconciliation_required"] and run_outcome_uncertain(public_run)
        assert paired_queue.claim("later-worker", run_id=run.run_id, lease_seconds=60) is None
    assert not service.executed
