"""An expired approval with conflicting queue fields must not block a different tenant."""

from datetime import datetime, timedelta

import pytest

from app.application.agent_orchestrator.run_models import AgentRun, AgentStep
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_orchestrator.task_execution_sql_repository import (
    SQLAlchemyTaskExecutionRepository,
)
from app.db.models.agent import AgentTaskExecutionRecord
from app.domain.task_lifecycle.control import TaskLifecycleError
from tests.fixtures.task_admission import admission_sessions as admission_sessions


def _check_isolation(sessions, field, value):
    runs = SQLAlchemyAgentRunRepository(session_factory=sessions)
    queue = SQLAlchemyTaskExecutionRepository(session_factory=sessions)
    step = AgentStep("write", "customers", "create", status="waiting_user", risk="high")
    old = AgentRun("owner", "old", status="waiting_user", steps=[step])
    old.add_event("task.approval_required", data={"step_id": step.step_id})
    old = runs.save(old)
    waiting = queue.enqueue_waiting_approval(old, approver="owner")
    body = queue.lifecycle(old.run_id)
    peer = runs.save(AgentRun("other", "你好", metadata={"runtime_context": {"tenant_id": "peer"}}))
    queue.enqueue(peer)
    with sessions.begin() as db:
        record = db.get(AgentTaskExecutionRecord, old.run_id)
        original = getattr(record, field)
        setattr(record, field, value)

    future = (datetime.fromisoformat(waiting.updated_at) + timedelta(days=2)).isoformat()
    claimed = queue.claim("next", tenant_id="peer", lease_seconds=60, now=future)
    assert claimed and claimed.run_id == peer.run_id
    with sessions() as db:
        saved = db.get(AgentTaskExecutionRecord, old.run_id)
        assert saved.state == "waiting_approval" and getattr(saved, field) == value
    with pytest.raises(TaskLifecycleError):
        queue.resolve_approval(old.run_id, "approve", "owner")
    assert queue.lifecycle(old.run_id) == body
    assert "approval_timeout" not in runs.get(old.run_id).metadata
    with sessions.begin() as db:
        setattr(db.get(AgentTaskExecutionRecord, old.run_id), field, original)
    assert queue.claim("again", lease_seconds=60, now=future) is None
    assert queue.get(old.run_id).last_error_code == "approval_timeout"
    assert runs.get(old.run_id).metadata["approval_timeout"]["execution_count"] == 0


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("execution_count", -1),
        ("recovery_count", 2**31 - 1),
        ("lease_owner", "pending"),
        ("lease_expires_at", "2099-01-01T00:00:00Z"),
        ("heartbeat_at", "2026-01-01T00:00:00Z"),
        ("finished_at", "2026-01-01T00:00:00Z"),
    ],
)
def test_approval_conflict_does_not_block_claim(admission_sessions, field, value):
    _check_isolation(admission_sessions, field, value)


@pytest.mark.parametrize("field", ["priority", "execution_count", "recovery_count"])
@pytest.mark.parametrize("value", ["bad", 0.25])
def test_sqlite_corrupt_approval_counter(tmp_path, field, value):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    engine = create_engine(f"sqlite:///{tmp_path / 'approvals.db'}")
    try:
        _check_isolation(sessionmaker(bind=engine), field, value)
    finally:
        engine.dispose()


def test_conflict_preserves_unconsumed_decision_until_repair(admission_sessions, monkeypatch):
    import secrets

    from app.application.agent_orchestrator.approval_grant import (
        ApprovalGrantError,
        issue_approval_grant,
    )
    from app.application.agent_orchestrator.approval_transaction import approve_and_enqueue
    from app.db.models.agent_approval import AgentApprovalConsumption

    monkeypatch.setenv("SECRET_KEY", secrets.token_hex(32))
    sessions = admission_sessions
    runs = SQLAlchemyAgentRunRepository(session_factory=sessions)
    queue = SQLAlchemyTaskExecutionRepository(session_factory=sessions)
    step = AgentStep("write", "customers", "create", status="waiting_user", risk="high")
    run = AgentRun("owner", "pending", status="waiting_user", steps=[step])
    run.add_event("task.approval_required", data={"step_id": step.step_id})
    run = runs.save(run)
    queue.enqueue_waiting_approval(run, approver="owner")
    AgentApprovalConsumption.__table__.create(sessions.kw["bind"], checkfirst=True)
    grant = issue_approval_grant(run, principal_id="owner")["grant"]

    def approve():
        return approve_and_enqueue(
            runs, queue, run_id=run.run_id, token=grant, principal_id="owner", runtime_context={}
        )

    with sessions.begin() as db:
        db.get(AgentTaskExecutionRecord, run.run_id).execution_count = -1
    with pytest.raises(ApprovalGrantError):
        approve()
    with sessions.begin() as db:
        assert db.query(AgentApprovalConsumption).count() == 0
        row = db.get(AgentTaskExecutionRecord, run.run_id)
        assert row.state == "waiting_approval" and row.execution_count == -1
        row.execution_count = 0
    assert approve().run_id == run.run_id
    with pytest.raises(ApprovalGrantError):
        approve()
    with sessions() as db:
        assert db.query(AgentApprovalConsumption).count() == 1
    assert queue.claim("worker", lease_seconds=60).run_id == run.run_id
    assert queue.claim("another", lease_seconds=60) is None


@pytest.mark.parametrize("fault", ["payload", "metadata", "decision", "context"])
def test_unreadable_approval_run_does_not_create_timeout(admission_sessions, fault):
    import json

    from app.db.models.agent import AgentRunRecord

    sessions = admission_sessions
    runs = SQLAlchemyAgentRunRepository(session_factory=sessions)
    queue = SQLAlchemyTaskExecutionRepository(session_factory=sessions, approval_timeout_seconds=0)
    step = AgentStep("write", "customers", "create", status="waiting_user", risk="high")
    old = AgentRun("owner", "approval", status="waiting_user", steps=[step])
    old.add_event("task.approval_required", data={"step_id": step.step_id})
    runs.save(old)
    queue.enqueue_waiting_approval(old, approver="owner")
    body = queue.lifecycle(old.run_id)
    peer = runs.save(AgentRun("other", "正常任务"))
    queue.enqueue(peer)
    with sessions.begin() as db:
        row = db.get(AgentRunRecord, old.run_id)
        original = row.payload_json
        data = json.loads(original)
        if fault == "metadata":
            data["metadata"] = []
        elif fault == "decision":
            data["metadata"]["approval_decision"] = {"decision": []}
        elif fault == "context":
            data["metadata"]["runtime_context"] = ["invalid"]
        damaged = row.payload_json = "{" if fault == "payload" else json.dumps(data)
    assert queue.claim("next", lease_seconds=60).run_id == peer.run_id
    assert queue.get(old.run_id).state == "waiting_approval"
    with pytest.raises(TaskLifecycleError):
        queue.resolve_approval(old.run_id, "approve", "owner")
    assert queue.lifecycle(old.run_id) == body
    with sessions.begin() as db:
        row = db.get(AgentRunRecord, old.run_id)
        assert row.payload_json == damaged
        row.payload_json = original
    assert queue.claim("again", lease_seconds=60) is None
    assert queue.get(old.run_id).last_error_code == "approval_timeout"
    assert runs.get(old.run_id).to_dict()["approval_status"] == "expired"
