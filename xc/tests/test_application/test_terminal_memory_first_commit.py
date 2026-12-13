"""Crash after the first terminal SQL commit, before any memory projection."""

import pytest

from app.application.agent_orchestrator import AgentOrchestrator
from app.application.agent_orchestrator.run_knowledge import reconcile_unavailable_terminal_memory
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_task_context import scoped_personal_memory_id
from app.application.workflow.workflow_types import PlanGraph, WorkflowNode
from app.db.models import AIConversation
from app.db.models.user import Session
from tests.fixtures.backend_ci_isolation import trusted_actors_on_engine
from tests.fixtures.task_admission import admission_sessions as admission_sessions
from tests.test_application.test_terminal_memory_recall import _context, _open_memory_stores


class ProcessExit(BaseException):
    pass


@pytest.fixture
def actors(admission_sessions, monkeypatch):
    yield from trusted_actors_on_engine(admission_sessions.kw["bind"], monkeypatch)


def test_first_commit_reopens_without_reexecuting_business(actors, monkeypatch, tmp_path):
    actor = actors(role="admin")
    context = _context(actor, "first-commit")
    monkeypatch.setenv("XCAGI_AGENT_RUNTIME_HOOKS", "1")
    monkeypatch.setenv("XCAGI_MEMORY_CAPTURE", "1")
    monkeypatch.setenv("XCAGI_USER_MEMORY_JSON_PATH", str(tmp_path / "authority.json"))
    monkeypatch.setenv("XCAGI_LONG_TERM_MEMORY_BACKEND", "legacy")
    service = _open_memory_stores(monkeypatch, tmp_path)
    repo = SQLAlchemyAgentRunRepository(session_factory=actor.factory)
    orch = AgentOrchestrator(repository=repo)
    plan = PlanGraph(
        plan_id="read",
        intent="business_db_read",
        nodes=[
            WorkflowNode(
                node_id="read_db",
                tool_id="business_db",
                action="read",
                params={"entity": "customers", "keyword": "XG"},
                risk="low",
                idempotent=True,
            )
        ],
    )
    save = repo.save
    committed = []

    def stop_after_commit(run):
        if committed:
            raise ProcessExit()
        saved = save(run)
        if saved.status in ("failed", "completed"):
            committed.append(saved.run_id)
            raise ProcessExit()
        return saved

    monkeypatch.setattr(repo, "save", stop_after_commit)
    with pytest.raises(ProcessExit):
        orch.start_run_from_plan(
            user_id=str(actor.user_id), message="查询 XG", plan=plan, runtime_context=context
        )
    (run_id,) = committed
    restarted = SQLAlchemyAgentRunRepository(session_factory=actor.factory)
    original = restarted.get(run_id)
    assert original.status == "completed"
    audit = next(e for e in reversed(original.events) if e.event_type == "run.state_changed")
    assert audit.data["reason_code"] == "run.completed"
    assert len(original.tool_calls) == 1
    owner = scoped_personal_memory_id(context)
    intent = original.metadata["memory_feedback"]
    assert intent["memory_status"] == "awaiting_delivery"
    assert not intent["remembered"]
    assert not service.list_memories(owner)
    assert (
        reconcile_unavailable_terminal_memory(
            repository=restarted, cursor={}, stopped=lambda: False
        )
        == 1
    )
    assert (
        reconcile_unavailable_terminal_memory(
            repository=restarted, cursor={}, stopped=lambda: False
        )
        == 0
    )
    final = restarted.get(run_id)
    assert final.metadata["memory_feedback"]["memory_status"] == "pending"
    assert len(service.list_memories(owner)) == 1
    with actor.factory() as db:
        assert db.query(AIConversation).count() == 2
    assert final.tool_calls == original.tool_calls
    assert final.metadata["memory_feedback"]["feedback_id"] == intent["feedback_id"]


@pytest.mark.parametrize(
    "scenario",
    [
        "retry",
        "ack_lost",
        "revoked",
        "disabled",
        "opted_out",
        "changed",
        "no_event",
        "different_session",
        "changed_revision",
        "changed_evidence",
        "damaged_history",
        "changed_tenant",
        "changed_mod",
    ],
)
def test_first_failed_delivery_requires_the_frozen_intent(actors, monkeypatch, tmp_path, scenario):
    from app.application.agent_orchestrator.run_knowledge import RunKnowledge
    from app.application.agent_orchestrator.run_models import AgentRun

    actor = actors()
    context = _context(actor, "failed-commit")
    monkeypatch.setenv("XCAGI_AGENT_RUNTIME_HOOKS", "1")
    monkeypatch.setenv("XCAGI_MEMORY_CAPTURE", "1")
    monkeypatch.setenv("XCAGI_USER_MEMORY_JSON_PATH", str(tmp_path / "authority.json"))
    monkeypatch.setenv("XCAGI_LONG_TERM_MEMORY_BACKEND", "legacy")
    service = _open_memory_stores(monkeypatch, tmp_path)
    repo = SQLAlchemyAgentRunRepository(session_factory=actor.factory)
    run = AgentRun(user_id=str(actor.user_id), message="检查失败任务", status="failed")
    run.metadata.update(
        runtime_context=context,
        task_context={"task_id": run.run_id, "root_run_id": run.run_id},
    )
    if scenario == "opted_out":
        context["memory_capture_enabled"] = False
    knowledge = RunKnowledge(repo)
    knowledge.stage_terminal_feedback(run)
    if scenario == "opted_out":
        assert "memory_feedback" not in run.metadata
        context["memory_capture_enabled"] = True
    else:
        assert run.metadata["memory_feedback"]["memory_status"] == "awaiting_delivery"
    if scenario == "changed":
        run.message = "不同的任务"
    elif scenario == "no_event":
        run.events.clear()
    elif scenario == "different_session":
        context.update(session_id="other", conversation_id="other")
    elif scenario == "changed_revision":
        context["_conversation_revision"] = 1
    elif scenario == "changed_evidence":
        run.error = "另一份结果"
    elif scenario == "damaged_history":
        run.metadata["plan_revision"] = {"superseded_step_ids": [{}]}
    elif scenario == "changed_tenant":
        context["tenant_id"] = "other"
    elif scenario == "changed_mod":
        context["active_mod_id"] = "other"
    saved = repo.save(run)
    if scenario == "revoked":
        with actor.factory.begin() as db:
            db.delete(db.get(Session, actor.session_row_id))
    elif scenario == "disabled":
        monkeypatch.setenv("XCAGI_MEMORY_CAPTURE", "0")
    elif scenario == "ack_lost":
        # Both stores committed, but the process exited before the ledger ACK.
        knowledge._write_terminal_memory(saved)
        assert saved.metadata["memory_feedback"]["memory_status"] == "pending"
        assert (
            repo.get(run.run_id).metadata["memory_feedback"]["memory_status"] == "awaiting_delivery"
        )

    def scan():
        return reconcile_unavailable_terminal_memory(
            repository=SQLAlchemyAgentRunRepository(session_factory=actor.factory),
            cursor={},
            stopped=lambda: False,
        )

    delivered = scenario in ("retry", "ack_lost")
    assert scan() == int(delivered or scenario in ("revoked", "disabled"))
    monkeypatch.setenv("XCAGI_MEMORY_CAPTURE", "1")
    assert scan() == 0
    service = _open_memory_stores(monkeypatch, tmp_path)
    assert len(service.list_memories(scoped_personal_memory_id(context))) == int(delivered)
    with actor.factory() as db:
        assert db.query(AIConversation).count() == 2 * int(delivered)
