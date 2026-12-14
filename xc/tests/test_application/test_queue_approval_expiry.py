"""The real queue timeout and its original run evidence commit together."""

from __future__ import annotations

import copy
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.application.agent_orchestrator.run_models import AgentRun, AgentStep, ToolCall
from app.application.agent_orchestrator.run_repository import InMemoryAgentRunRepository
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_orchestrator.task_execution_repository import (
    InMemoryTaskExecutionRepository,
    SQLAlchemyTaskExecutionRepository,
)


@pytest.fixture(params=["memory", "sql"])
def approval_storage(request, tmp_path):
    engine = None
    if request.param == "sql":
        engine = create_engine(f"sqlite:///{tmp_path / 'approval-expiry.db'}")
        factory = sessionmaker(bind=engine)
        runs = SQLAlchemyAgentRunRepository(session_factory=factory)
        queue = SQLAlchemyTaskExecutionRepository(
            session_factory=factory, approval_timeout_seconds=1
        )
    else:
        runs = InMemoryAgentRunRepository()
        queue = InMemoryTaskExecutionRepository(run_repository=runs, approval_timeout_seconds=1)
    completed = AgentStep("read", "customers", "query", status="completed")
    call = ToolCall(
        completed.step_id,
        completed.node_id,
        completed.tool_id,
        completed.action,
        status="completed",
        output={"success": True, "data": []},
    )
    completed.output = copy.deepcopy(call.output)
    waiting = AgentStep("write", "customers", "create", status="waiting_user", risk="high")
    run = AgentRun(
        "owner",
        "read then approve",
        status="waiting_user",
        steps=[completed, waiting],
        tool_calls=[call],
        metadata={"runtime_context": {"tenant_id": "tenant"}},
    )
    run.add_event("task.approval_required", data={"step_id": waiting.step_id})
    run = runs.save(run)
    yield SimpleNamespace(runs=runs, queue=queue, run=run, engine=engine)
    if engine is not None:
        engine.dispose()


def _expire(state, queued_run=None):
    queued = state.queue.enqueue_waiting_approval(queued_run or state.run, approver="owner")
    future = (datetime.fromisoformat(queued.updated_at) + timedelta(days=2)).isoformat()
    assert state.queue.claim("worker", lease_seconds=30, now=future) is None
    return future


def test_real_queue_expiry_updates_run_task_and_survives_reopen(approval_storage):
    state = approval_storage
    original_call = state.run.tool_calls[0].to_dict()
    at = _expire(state)
    if state.engine is not None:
        state.engine.dispose()
        factory = sessionmaker(bind=state.engine)
        state.runs = SQLAlchemyAgentRunRepository(session_factory=factory, auto_create=False)
        state.queue = SQLAlchemyTaskExecutionRepository(session_factory=factory, auto_create=False)
    run = state.runs.get(state.run.run_id)
    queued = state.queue.get(run.run_id)
    assert (queued.state, queued.last_error_code) == ("rejected", "approval_timeout")
    assert run.status == "waiting_user" and run.steps[1].status == "waiting_user"
    assert run.tool_calls[0].to_dict() == original_call and len(run.tool_calls) == 1
    timeout = run.metadata["approval_timeout"]
    assert timeout["auto_approved"] is False and timeout["at"] == at
    assert (timeout["run_id"], timeout["task_id"], timeout["execution_count"]) == (
        queued.run_id,
        queued.task_id,
        queued.execution_count,
    )
    assert timeout["step_ids"] == [run.steps[1].step_id]
    assert run.to_dict()["approval_status"] == "expired"
    assert run.to_dict()["execution_status"] == "partial"
    task = state.runs.get_task(user_id="owner", tenant_id="tenant", task_id=queued.task_id)
    assert task.to_dict()["approval_status"] == "expired"
    assert task.to_dict()["approval_required"] is False
    assert state.queue.claim("another-worker", lease_seconds=30, now=at) is None
    assert (
        len(
            [
                event
                for event in state.runs.get(run.run_id).events
                if event.event_type == "approval.timed_out"
            ]
        )
        == 1
    )


@pytest.mark.parametrize("mismatch", ["owner", "tenant", "task"])
def test_expiry_cannot_modify_another_run_scope(approval_storage, mismatch):
    state = approval_storage
    foreign = copy.deepcopy(state.run)
    if mismatch == "owner":
        foreign.user_id = "other-owner"
    elif mismatch == "tenant":
        foreign.metadata["runtime_context"]["tenant_id"] = "other-tenant"
    else:
        foreign.metadata.setdefault("task_context", {})["task_id"] = "other-task"
    _expire(state, foreign)
    restored = state.runs.get(state.run.run_id)
    assert "approval_timeout" not in restored.metadata
    assert restored.to_dict() == state.run.to_dict()


def test_lost_run_cas_keeps_expiry_uncommitted(approval_storage, monkeypatch):
    state = approval_storage
    target = SQLAlchemyAgentRunRepository if state.engine is not None else state.runs
    method = "save_if_unchanged_in_session" if state.engine is not None else "save_if_unchanged"
    original = getattr(target, method)
    monkeypatch.setattr(target, method, lambda *args, **kwargs: False)
    future = _expire(state)
    assert state.queue.get(state.run.run_id).state == "waiting_approval"
    assert "approval_timeout" not in state.runs.get(state.run.run_id).metadata
    monkeypatch.setattr(target, method, original)
    assert state.queue.claim("retry-scanner", lease_seconds=30, now=future) is None
    assert state.queue.get(state.run.run_id).state == "rejected"
    assert state.runs.get(state.run.run_id).to_dict()["approval_status"] == "expired"


def test_sql_failure_after_expiry_projection_rolls_back_both_ledgers(approval_storage, monkeypatch):
    state = approval_storage
    if state.engine is None:
        pytest.skip("SQL transaction rollback")
    original = state.queue._expire_approvals

    def interrupt(*args, **kwargs):
        original(*args, **kwargs)
        raise OSError("expiry commit interrupted")

    monkeypatch.setattr(state.queue, "_expire_approvals", interrupt)
    with pytest.raises(OSError, match="expiry commit interrupted"):
        _expire(state)
    assert state.queue.get(state.run.run_id).state == "waiting_approval"
    assert "approval_timeout" not in state.runs.get(state.run.run_id).metadata
    assert state.queue.lifecycle(state.run.run_id)["history"][-1]["to"] == "waiting_approval"


@pytest.mark.parametrize("waiting", ["unspecified", "clarification", "input"])
def test_legacy_queue_mapping_cannot_invent_approval_for_input_wait(approval_storage, waiting):
    state = approval_storage
    step = AgentStep("wait", "customers", "query", status="waiting_user")
    if waiting == "clarification":
        step.tool_id, step.action = "clarify", "ask"
    elif waiting == "input":
        step.risk = "high"
        step.output = {"needs_user_input": True}
    state.run = state.runs.save(
        AgentRun(
            "owner",
            "waiting",
            status="waiting_user",
            steps=[step],
            metadata={"runtime_context": {"tenant_id": "tenant"}},
        )
    )
    _expire(state)
    restored = state.runs.get(state.run.run_id)
    assert "approval_timeout" not in restored.metadata
    assert restored.to_dict()["approval_status"] == "not_required"


def test_delegated_parent_does_not_acquire_a_childs_approval_deadline(approval_storage):
    state = approval_storage
    state.run.metadata["runtime_type"] = "xiaox"
    state.run = state.runs.save(state.run)
    _expire(state)
    assert state.queue.get(state.run.run_id).state == "waiting_approval"
    assert "approval_timeout" not in state.runs.get(state.run.run_id).metadata


def test_late_decision_expires_the_original_before_worker_poll(approval_storage, monkeypatch):
    state = approval_storage
    monkeypatch.setattr(state.queue, "_approval_timeout_seconds", 0)
    state.queue.enqueue_waiting_approval(state.run, approver="owner")
    other = state.runs.save(AgentRun("owner", "other pending review", status="waiting_user"))
    state.queue.enqueue_waiting_approval(other, approver="owner")
    assert state.queue.resolve_approval(state.run.run_id, "approve", "owner") is None
    stored = state.runs.get(state.run.run_id)
    assert stored.to_dict()["approval_status"] == "expired"
    assert state.queue.get(state.run.run_id).last_error_code == "approval_timeout"
    assert state.queue.get(other.run_id).state == "waiting_approval"
    assert state.queue.resolve_approval(state.run.run_id, "approve", "owner") is None
    reloaded = state.runs.get(state.run.run_id)
    assert len([e for e in reloaded.events if e.event_type == "approval.timed_out"]) == 1


def test_signed_grant_due_at_queue_deadline_commits_expiry_without_consumption(
    tmp_path, monkeypatch
):
    from app.application.agent_orchestrator.approval_grant import (
        ApprovalGrantError,
        issue_approval_grant,
    )
    from app.application.agent_orchestrator.approval_transaction import approve_and_enqueue
    from app.db.models.agent_approval import AgentApprovalConsumption

    monkeypatch.setenv("SECRET_KEY", "deadline-approval-test-" * 4)
    engine = create_engine(f"sqlite:///{tmp_path / 'late-signed.db'}")
    try:
        factory = sessionmaker(bind=engine)
        runs = SQLAlchemyAgentRunRepository(session_factory=factory)
        queue = SQLAlchemyTaskExecutionRepository(
            session_factory=factory, approval_timeout_seconds=0
        )
        step = AgentStep("write", "customers", "create", status="waiting_user", risk="high")
        run = AgentRun("owner", "approve", status="waiting_user", steps=[step])
        run.add_event("task.approval_required", data={"step_id": step.step_id})
        runs.save(run)
        queue.enqueue_waiting_approval(run, approver="owner")
        AgentApprovalConsumption.__table__.create(engine, checkfirst=True)
        grant = issue_approval_grant(run, principal_id="owner")["grant"]
        with pytest.raises(ApprovalGrantError, match="已超时"):
            approve_and_enqueue(
                runs,
                queue,
                run_id=run.run_id,
                token=grant,
                principal_id="owner",
                runtime_context={},
            )
        engine.dispose()
        assert queue.get(run.run_id).state == "rejected"
        assert runs.get(run.run_id).to_dict()["approval_status"] == "expired"
        assert queue.lifecycle(run.run_id)["history"][-1]["code"] == "approval_timeout"
        with factory() as db:
            assert db.query(AgentApprovalConsumption).count() == 0
        assert queue.claim("replacement-worker", lease_seconds=30) is None
    finally:
        engine.dispose()


def _replace_approval_history(state, waiting, history):
    from app.domain.task_lifecycle.control import SessionBook

    if state.engine is None:
        state.queue._book.put("agent", waiting.tenant_id, waiting.run_id, history)
    else:
        with state.queue.transaction() as db:
            SessionBook(db).put("agent", waiting.tenant_id, waiting.run_id, history)


@pytest.mark.parametrize("corrupt", ["unreadable", False, 0, [], {}, 20260101])
def test_malformed_approval_time_cannot_block_another_tenant_or_grant_execution(
    approval_storage, corrupt
):
    from app.application.agent_orchestrator.tool_permission import _approval_expired
    from app.domain.task_lifecycle.control import TaskLifecycleError

    state = approval_storage
    waiting = state.queue.enqueue_waiting_approval(state.run, approver="owner")
    run_before = state.runs.get(waiting.run_id).to_dict()
    history = state.queue.lifecycle(waiting.run_id)
    history["approval_requested_at"] = corrupt
    _replace_approval_history(state, waiting, history)

    peer = state.runs.save(
        AgentRun("peer-owner", "peer task", metadata={"runtime_context": {"tenant_id": "peer"}})
    )
    state.queue.enqueue(peer)
    future = (datetime.fromisoformat(waiting.updated_at) + timedelta(days=2)).isoformat()
    claimed = state.queue.claim("peer-worker", tenant_id="peer", lease_seconds=30, now=future)
    assert claimed is not None and claimed.run_id == peer.run_id
    assert (claimed.tenant_id, claimed.execution_count) == ("peer", 1)

    with pytest.raises(TaskLifecycleError, match="审批申请时间无效"):
        state.queue.resolve_approval(waiting.run_id, "approve", "owner")
    with pytest.raises(TaskLifecycleError, match="审批申请时间无效"):
        _approval_expired(state.queue, waiting.run_id)
    assert (
        state.queue.claim("other-worker", run_id=waiting.run_id, lease_seconds=30, now=future)
        is None
    )
    assert state.queue.get(waiting.run_id).to_dict() == waiting.to_dict()
    assert state.runs.get(waiting.run_id).to_dict() == run_before
    assert state.queue.lifecycle(waiting.run_id) == history


@pytest.mark.parametrize("legacy", ["missing", None, ""])
def test_missing_legacy_approval_time_expires_using_original_row(approval_storage, legacy):
    state = approval_storage
    waiting = state.queue.enqueue_waiting_approval(state.run, approver="owner")
    history = state.queue.lifecycle(waiting.run_id)
    if legacy == "missing":
        del history["approval_requested_at"]
    else:
        history["approval_requested_at"] = legacy
    _replace_approval_history(state, waiting, history)
    future = (datetime.fromisoformat(waiting.updated_at) + timedelta(days=2)).isoformat()
    assert state.queue.claim("worker", lease_seconds=30, now=future) is None
    assert state.queue.get(waiting.run_id).last_error_code == "approval_timeout"
    timeout = state.runs.get(waiting.run_id).metadata["approval_timeout"]
    assert timeout["requested_at"] == waiting.updated_at


def test_bad_time_refuses_signed_approval_without_consuming_grant(approval_storage, monkeypatch):
    from app.application.agent_orchestrator.approval_grant import (
        ApprovalGrantError,
        issue_approval_grant,
    )
    from app.application.agent_orchestrator.approval_transaction import approve_and_enqueue
    from app.db.models.agent_approval import AgentApprovalConsumption
    from app.domain.task_lifecycle.control import TaskLifecycleError

    state = approval_storage
    monkeypatch.setenv("SECRET_KEY", "unreadable-approval-test-" * 3)
    waiting = state.queue.enqueue_waiting_approval(state.run, approver="owner")
    grant = issue_approval_grant(state.run, principal_id="owner")["grant"]
    history = state.queue.lifecycle(waiting.run_id)
    history["approval_requested_at"] = False
    _replace_approval_history(state, waiting, history)
    if state.engine is not None:
        AgentApprovalConsumption.__table__.create(state.engine, checkfirst=True)
    with pytest.raises(
        (ApprovalGrantError, TaskLifecycleError), match="审批申请时间无效|当前执行状态不能审批入队"
    ):
        approve_and_enqueue(
            state.runs,
            state.queue,
            run_id=waiting.run_id,
            token=grant,
            principal_id="owner",
            runtime_context={},
        )
    assert state.queue.get(waiting.run_id).to_dict() == waiting.to_dict()
    assert state.queue.lifecycle(waiting.run_id) == history
    if state.engine is not None:
        with state.queue.transaction(read_only=True) as db:
            assert db.query(AgentApprovalConsumption).count() == 0


def test_legacy_utc_timestamp_expires_at_exact_boundary():
    from app.application.agent_orchestrator.task_execution_models import approval_deadline_elapsed

    started = "2026-01-02T03:04:05"
    assert not approval_deadline_elapsed(started, "2026-01-02T11:04:05.999999+08:00", 1)
    assert approval_deadline_elapsed(started, "2026-01-02T11:04:06+08:00", 1)


def test_idle_sweep_reads_waiting_clocks_together_without_sqlite_writer_lock(tmp_path):
    from sqlalchemy import event

    from app.application.agent_orchestrator.task_execution_sql_repository import (
        expire_sql_approvals,
    )
    from app.db.models.agent import AgentTaskExecutionRecord as Queue
    from app.db.models.task_lifecycle import TaskLifecycleRecord as Lifecycle
    from app.domain.task_lifecycle.control import SessionBook

    engine = create_engine(f"sqlite:///{tmp_path / 'waiting.db'}")
    factory = sessionmaker(bind=engine)
    try:
        Queue.__table__.create(engine)
        Lifecycle.__table__.create(engine)
        with factory.begin() as db:
            for i in range(60):
                db.add(
                    Queue(
                        run_id=str(i),
                        task_id=str(i),
                        user_id="owner",
                        tenant_id=str(i % 2),
                        state="waiting_approval",
                        available_at="2020-01-01",
                        created_at="2020-01-01",
                        updated_at="2020-01-01",
                    )
                )
                SessionBook(db).put(
                    "agent", str(i % 2), str(i), {"approval_requested_at": "2026-12-09"}
                )

        statements = []

        @event.listens_for(engine, "before_cursor_execute")
        def observe(_conn, _cursor, statement, _params, _context, _many):
            statements.append(statement.strip().upper())

        with factory.begin() as db:
            assert not expire_sql_approvals(
                db, SessionBook(db), "2026-12-09T00:01:00Z", timeout_seconds=3600
            )
        assert sum(s.startswith("SELECT") for s in statements) == 1
        assert "BEGIN IMMEDIATE" not in statements
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    "payload",
    [
        "{",
        "",
        "[1]",
        "null",
        "true",
        "42",
        '"text"',
        '{"history":null}',
        '{"history":{}}',
        '{"history":"x"}',
        '{"history":1}',
        '{"history":true}',
        pytest.param('{"approver":"other","approver":"owner"}', id="duplicate"),
        pytest.param('{"history":[{"code":"\\ud800"}]}', id="surrogate"),
        pytest.param('{"history":[{"at":1e309}]}', id="overflow"),
        pytest.param('{"history":' + "[" * 10000 + "0" + "]" * 10000 + "}", id="deep-history"),
        pytest.param('{"extension":' + "[" * 10000 + "0" + "]" * 10000 + "}", id="deep-extension"),
    ],
)
def test_corrupt_sql_approval_receipt_does_not_block_peer_or_invent_history(
    approval_storage, payload, monkeypatch
):
    from sqlalchemy import text

    from app.application.agent_orchestrator.approval_grant import (
        ApprovalGrantError,
        issue_approval_grant,
    )
    from app.application.agent_orchestrator.approval_transaction import approve_and_enqueue
    from app.application.agent_orchestrator.tool_permission import _approval_expired
    from app.db.models.agent_approval import AgentApprovalConsumption
    from app.domain.task_lifecycle.control import TaskLifecycleError

    state = approval_storage
    if state.engine is None:
        pytest.skip("SQL receipt corruption")
    monkeypatch.setenv("SECRET_KEY", "corrupt-approval-test-" * 4)
    waiting = state.queue.enqueue_waiting_approval(state.run, approver="owner")
    grant = issue_approval_grant(state.run, principal_id="owner")["grant"]
    run_before = state.runs.get(waiting.run_id).to_dict()
    AgentApprovalConsumption.__table__.create(state.engine, checkfirst=True)
    scope = {"tenant": waiting.tenant_id, "run": waiting.run_id}
    with state.queue.transaction() as db:
        db.execute(
            text(
                "UPDATE task_lifecycle_records SET body_json=:payload "
                "WHERE module='agent' AND tenant_id=:tenant AND task_id=:run"
            ),
            {**scope, "payload": payload},
        )
    peer = state.runs.save(
        AgentRun("peer-owner", "peer task", metadata={"runtime_context": {"tenant_id": "peer"}})
    )
    state.queue.enqueue(peer)
    other = state.runs.save(
        AgentRun(
            "peer-owner",
            "peer approval",
            status="waiting_user",
            metadata={"runtime_context": {"tenant_id": "peer"}},
        )
    )
    state.queue.enqueue_waiting_approval(other, approver="peer-owner")
    future = (datetime.fromisoformat(waiting.updated_at) + timedelta(days=2)).isoformat()
    claimed = state.queue.claim("peer-worker", tenant_id="peer", lease_seconds=30, now=future)
    assert claimed is not None and claimed.run_id == peer.run_id
    assert state.queue.get(other.run_id).last_error_code == "approval_timeout"
    with pytest.raises(TaskLifecycleError, match="审批原始回执无效"):
        state.queue.resolve_approval(waiting.run_id, "approve", "owner")
    with pytest.raises(TaskLifecycleError, match="审批原始回执无效"):
        _approval_expired(state.queue, waiting.run_id)
    with pytest.raises((TaskLifecycleError, ApprovalGrantError)):
        approve_and_enqueue(
            state.runs,
            state.queue,
            run_id=waiting.run_id,
            token=grant,
            principal_id="owner",
            runtime_context={},
        )
    assert state.queue.get(waiting.run_id).to_dict() == waiting.to_dict()
    assert state.runs.get(waiting.run_id).to_dict() == run_before
    with state.queue.transaction(read_only=True) as db:
        stored = db.execute(
            text(
                "SELECT body_json FROM task_lifecycle_records "
                "WHERE module='agent' AND tenant_id=:tenant AND task_id=:run"
            ),
            scope,
        ).scalar_one()
        assert stored == payload
        assert db.query(AgentApprovalConsumption).count() == 0
